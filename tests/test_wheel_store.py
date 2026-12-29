"""The wheel store of a Platform without a compute network (#435): `wheel_store.py`, its
login-node script, and the environment build that installs from it.

The real script runs in a local bash, as SSH would run it, against a local HTTPS server.
`tools` puts programs that fail in front of the login node's own.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shlex
import shutil
import signal
import ssl
import subprocess
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import UUID, uuid4

import pytest
from fine_timestamps import fine_directory

from nest import wheel_store
from nest.backends.slurm import SlurmBackend, SlurmConfig
from nest.backends.transport import CommandResult, SlurmTransport
from nest.errors import SSHError
from nest.wheel_selection import Wheel
from nest.wheel_store import (
    StoreFile,
    WheelStore,
    WheelStoreError,
    aside_path,
    check_store_path,
    download_record,
)

REPOSITORY = Path(__file__).resolve().parents[1]
HOST = "files.example.test"
SYSTEM = "/usr/bin:/bin"
DATA = bytes(range(256)) * 1200  # 307,200 bytes: more than one buffer of curl.
PLATFORM = UUID("11111111-2222-4333-8444-555555555555")


def _wheel(data: bytes = DATA, name: str = "demo-1.0-py3-none-any.whl", **changes: Any) -> Wheel:
    digest = hashlib.sha256(data).hexdigest()
    wheel = Wheel("demo", "1.0", name, f"https://{HOST}/{name}", digest, len(data))
    return replace(wheel, **changes)


class LocalShell(SlurmTransport):
    """Runs a command as sshd does: the account's shell, the input on stdin."""

    target = "login"
    timeout = 60.0

    def __init__(self) -> None:
        self.environment = {"PATH": "/nowhere", "HOME": "/nowhere", "https_proxy": "http://x:1"}
        self.profile = ""
        self.cut: int | None = None
        self.timeouts: list[float | None] = []
        self.processes: list[subprocess.Popen[bytes]] = []
        # Where to write the PID of each shell started, if a test needs it.
        self.record: Path | None = None
        # Where the script finds the machine's ID. Without one, a node has only its name.
        self.machine_id = "/nonexistent"
        # The seconds since the script's start, if a test sets them. See `Node.clock`.
        self.clock: Path | None = None

    def script(self, input: bytes | None) -> bytes:
        """The script, with the test's machine ID instead of this machine's."""
        real = b"\nMACHINE_ID=/etc/machine-id\n"
        assert input is not None and input.count(real) == 1
        return input.replace(real, f"\nMACHINE_ID={self.machine_id}\n".encode())

    def run(self, command, input=None, *, timeout=None):
        self.timeouts.append(timeout)
        input = self.script(input)
        if self.clock is not None:
            # Bash counts SECONDS itself until it is unset. Read before every command.
            assert input.endswith(b"\nmain\n")
            clock = f"unset SECONDS\nset -T\ntrap 'read -r SECONDS < {self.clock}' DEBUG\n"
            input = input.removesuffix(b"main\n") + clock.encode() + b"main\n"
        process = subprocess.Popen(
            ["/bin/bash", "-c", self.profile + command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.environment,
            start_new_session=True,
        )
        self.processes.append(process)
        if self.record is not None:
            # Before the shell gets its script, so before any tool runs.
            self.record.write_text(f"{process.pid}\n")
        out, err = process.communicate(input[: self.cut], timeout=60)
        return CommandResult(process.returncode, out, err)


class Server(ThreadingHTTPServer):
    """Serves `files` over HTTPS, and misbehaves as `mode` says."""

    daemon_threads = True

    def __init__(self, context: ssl.SSLContext):
        super().__init__(("127.0.0.1", 0), Handler)
        self.socket = context.wrap_socket(self.socket, server_side=True)
        self.files: dict[str, bytes] = {}
        self.mode = ""
        self.requests: list[tuple[str, str | None]] = []

    def handle_error(self, request, client_address):
        pass


class Handler(BaseHTTPRequestHandler):
    server: Server  # ty: ignore[incompatible-mutable-override]

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        mode, body = self.server.mode, self.server.files.get(self.path)
        wanted = self.headers.get("Range")
        self.server.requests.append((self.path, wanted))
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "https://169.254.169.254/")
            self.send_header("Content-Length", "9")
            self.end_headers()
            self.wfile.write(b"redirect!")
            return
        if body is None or mode == "error":
            self.send_error(404 if body is None else 503)
            return
        start = int(wanted.removeprefix("bytes=").rstrip("-")) if wanted else 0
        if start and mode != "no ranges":
            if start >= len(body):
                self.send_response(416)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            body = body[start:]
        else:
            self.send_response(200)
        if mode == "too much":
            body += b"x" * 5000
        if mode == "corrupt":
            body = b"\xff" + body[1:]
        if mode != "no length":
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if mode == "cut":
            body = body[:100_000]
        if mode == "slow":
            self.wfile.write(body[:50_000])
            self.wfile.flush()
            # Until the client gives up, which is long before the end of this wait.
            self.connection.settimeout(60)
            self.rfile.read(1)
            return
        self.wfile.write(body)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    path = tmp_path_factory.mktemp("tls")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"]
        + ["-nodes", "-days", "2", "-subj", "/CN=test", "-addext", f"subjectAltName=DNS:{HOST}"]
        + ["-keyout", str(path / "key"), "-out", str(path / "cert")],
        check=True,
        capture_output=True,
    )
    return path


@pytest.fixture
def server(certificate):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate / "cert", certificate / "key")
    server = Server(context)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


class Node:
    """A login node: its tools, its SSH and a store."""

    def __init__(self, root: Path, certificate: Path, server: Server):
        self.tools = root / "tools"
        self.tools.mkdir()
        self.path = root / "fs" / "store"
        self.work = root / "work"
        self.path.parent.mkdir()
        self.shell = LocalShell()
        self.certificate = certificate
        self.server = server
        self.store = WheelStore(
            self.shell,
            str(self.path),
            str(self.work),
            PLATFORM,
            tools=f"{self.tools}:{SYSTEM}",
        )
        # The only change to curl: where the test's host is, and whom to trust.
        self.tool(
            "curl",
            f'exec {shutil.which("curl", path=SYSTEM)} "$@" --cacert {certificate}/cert '
            f"--connect-to {HOST}:443:127.0.0.1:{server.server_address[1]}",
        )

    def tool(self, name: str, body: str) -> None:
        path = self.tools / name
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)

    def kill_shell(self) -> str:
        """For a tool's body: kills the shell that `LocalShell` started and recorded,
        and nothing without a record or if that isn't the leader of the tool's own
        session. The tool runs in it, so no other process can have its PID meanwhile."""
        self.shell.record = self.tools.parent / "shell"
        return (
            f"{{ read -r shell < {self.shell.record} && [[ $shell =~ ^[1-9][0-9]{{0,9}}$ ]] && "
            '(( shell > 1 && shell == $(ps -o sid= -p $$) )) && kill -KILL "$shell"; }'
        )

    def clock(self) -> Callable[[int], str]:
        """The script's time stands still from here on, however slow this machine is. The
        shell that this returns, for a fake tool, lets so many seconds pass."""
        path = self.shell.clock = self.tools.parent / "clock"
        path.write_text("0\n")
        return lambda seconds: f"echo $(( $(< {path}) + {seconds} )) > {path}"

    def serve(self, wheel: Wheel, data: bytes = DATA) -> Wheel:
        self.server.files[f"/{wheel.filename}"] = data
        return wheel

    def download(self, wheel: Wheel) -> int:
        self.store.prepare([wheel])
        assert self.store.fetch(wheel).state == "complete"
        return self.store.verify(wheel)

    def final(self, wheel: Wheel) -> Path:
        return self.path / "wheels" / wheel.sha256

    def partial(self, wheel: Wheel, node: str | None = None) -> Path:
        node = node or "".join(c if c.isalnum() or c == "-" else "_" for c in os.uname().nodename)
        tag = hashlib.sha256(
            f"{'-' if wheel.size is None else wheel.size} {wheel.url}".encode()
        ).hexdigest()[:32]
        return self.path / "partial" / f"{wheel.sha256}.{tag}.{node[:64]}"

    def reason(self, step, *args) -> str:
        with pytest.raises(WheelStoreError) as caught:
            step(*args)
        return caught.value.reason

    def assert_no_bad_wheel(self) -> None:
        for path in (self.path / "wheels").glob("*"):
            assert hashlib.sha256(path.read_bytes()).hexdigest() == path.name


MARKER_AGE = wheel_store.MARKER_AGE


@pytest.fixture(autouse=True)
def old_store(monkeypatch):
    """The cleanup may begin at once. Only tests of that rule wait for the real time."""
    monkeypatch.setattr(wheel_store, "MARKER_AGE", timedelta(0))


@pytest.fixture
def tmp_path(tmp_path):
    """The store sees from the times of its directories that names changed."""
    with fine_directory(tmp_path, executable=True) as directory:
        yield directory


@pytest.fixture
def node(tmp_path, certificate, server):
    return Node(tmp_path, certificate, server)


# The steps ----------------------------------------------------------------------


def test_a_wheel_is_downloaded_checked_and_listed(node):
    wheel, other = node.serve(_wheel()), _wheel(b"other", "other-1.0-py3-none-any.whl")
    assert node.store.prepare([wheel, other]).present == (False, False)
    assert oct(node.path.stat().st_mode & 0o7777) == "0o700"
    fetched = node.store.fetch(wheel)
    assert (fetched.state, fetched.size, fetched.gained) == ("complete", len(DATA), len(DATA))
    assert not node.final(wheel).exists()
    assert node.store.verify(wheel) == len(DATA)
    assert node.final(wheel).read_bytes() == DATA
    assert not node.partial(wheel).exists()
    state = node.store.prepare([other, wheel])
    assert state.present == (False, True)
    assert state.used >= len(DATA) and state.free > 0
    assert node.store.fetch(wheel).state == "present"
    assert len(node.server.requests) == 1
    digest = node.store.write_list([wheel, other])
    text = (node.path / "lists" / digest).read_bytes()
    assert hashlib.sha256(text).hexdigest() == digest
    assert node.store.write_list([other, wheel]) == digest
    assert node.store.write_list([]) == hashlib.sha256(b"").hexdigest()
    # Only the hash of a large file gets more than the usual time.
    assert set(node.shell.timeouts) == {None, wheel_store.VERIFY_SECONDS}


def test_the_record_for_the_audit_log_has_no_url():
    a, b = _wheel(), _wheel(b"b", url="https://b.test/secret/path.whl", size=None)
    record = download_record([(a, 5), (b, 7), (a, 1)])
    assert (record.files, record.bytes, record.hosts) == (3, 13, ("b.test", HOST))
    assert "secret" not in repr(record)


@pytest.mark.parametrize(("mode", "seconds"), [("cut", None), ("slow", 10)])
def test_the_next_slice_continues(node, mode, seconds):
    """The server ends the first one, or the slice's own time does. Some bytes have to come
    before that, also on a slow machine."""
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.server.mode = mode
    first = node.store.fetch(wheel, seconds=seconds)
    assert first.state == "partial" and 0 < first.size < len(DATA)
    assert first.gained == first.size
    node.server.mode = ""
    second = node.store.fetch(wheel)
    assert second.state == "complete" and second.gained == len(DATA) - first.size
    assert node.server.requests[-1][1] == f"bytes={first.size}-"
    node.store.verify(wheel)


def test_a_server_without_ranges_starts_again(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.server.mode = "cut"
    node.store.fetch(wheel)
    node.server.mode = "no ranges"
    again = node.store.fetch(wheel)
    assert (again.state, again.size, again.gained) == ("partial", 0, 0)
    assert node.store.fetch(wheel).state == "complete"
    node.store.verify(wheel)


@pytest.mark.parametrize(
    ("mode", "size", "reason"),
    [
        ("redirect", "known", "http_status"),
        ("error", "known", "http_status"),
        ("too much", "known", "too_large"),
        ("no length", "small", "too_large"),
        ("", "large", "damaged"),
    ],
)
@pytest.mark.parametrize("resumed", [False, True])
def test_a_wrong_answer_leaves_nothing_wrong(node, mode, size, reason, resumed):
    wheel = node.serve(_wheel())
    changed = {"known": len(DATA), "small": 150_000, "large": len(DATA) + 1}[size]
    asked = replace(wheel, size=changed)
    node.store.prepare([wheel])
    if resumed:
        node.partial(asked).write_bytes(DATA[:1000])
    node.server.mode = mode
    assert node.reason(node.store.fetch, asked) == reason
    # Either gone, or what it was: never with bytes of another answer.
    part = node.partial(asked)
    assert not part.exists() or part.read_bytes() == DATA[: part.stat().st_size]
    node.server.mode = ""
    assert node.download(wheel) == len(DATA)


def test_the_largest_size_applies_with_and_without_a_size(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    small = WheelStore(
        node.shell,
        str(node.path),
        str(node.work),
        PLATFORM,
        max_wheel_bytes=100_000,
        tools=f"{node.tools}:{SYSTEM}",
    )
    assert node.reason(small.fetch, wheel) == "too_large"
    assert node.server.requests == []
    for mode in ("", "no length"):
        node.server.mode = mode
        assert node.reason(small.fetch, replace(wheel, size=None)) == "too_large"
        assert not node.partial(replace(wheel, size=None)).exists()
    node.partial(replace(wheel, size=None)).write_bytes(DATA)
    assert node.reason(small.verify, replace(wheel, size=None)) == "too_large"


def test_an_unknown_size_works_also_after_a_cut_before_the_check(node):
    wheel = node.serve(_wheel(size=None))
    node.store.prepare([wheel])
    assert node.store.fetch(wheel).state == "complete"
    assert node.store.fetch(wheel).state == "complete"  # The server says 416.
    assert node.store.verify(wheel) == len(DATA)


def test_a_server_with_a_shorter_file_is_not_asked_forever(node):
    wheel = node.serve(_wheel(), DATA[:1000])
    node.store.prepare([wheel])
    node.partial(wheel).write_bytes(DATA[:2000])
    assert node.reason(node.store.fetch, wheel) == "damaged"
    assert not node.partial(wheel).exists()


def test_a_wrong_hash_is_removed_and_downloaded_again(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.server.mode = "corrupt"
    node.store.fetch(wheel)
    assert node.reason(node.store.verify, wheel) == "damaged"
    assert not node.partial(wheel).exists() and not node.final(wheel).exists()
    node.server.mode = ""
    node.download(wheel)


def test_an_untrusted_certificate_and_plain_http_are_refused(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    port = node.server.server_address[1]
    curl = shutil.which("curl", path=SYSTEM)
    node.tool("curl", f'exec {curl} "$@" --connect-to {HOST}:443:127.0.0.1:{port}')
    assert node.reason(node.store.fetch, wheel) == "tls"
    for url in (f"http://{HOST}/x.whl", "file:///etc/passwd", f"https://{HOST}/a b", "-K/x"):
        with pytest.raises(ValueError):
            node.store.fetch(replace(wheel, url=url))
    assert node.server.requests == []


def test_a_download_makes_no_progress_while_the_server_is_away(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.partial(wheel).write_bytes(DATA[:1000])
    curl = shutil.which("curl", path=SYSTEM)
    node.tool("curl", f'exec {curl} "$@" --connect-to {HOST}:443:127.0.0.1:1')
    result = node.store.fetch(wheel)
    assert (result.state, result.size, result.gained) == ("partial", 1000, 0)


# What the login node sends and gets ----------------------------------------------


def test_every_program_gets_an_empty_input(node):
    wheel = node.serve(_wheel())
    for name in (
        "find",
        "realpath",
        "flock",
        "uname",
        "timeout",
        "df",
        "chmod",
        "ln",
        "rm",
        "mkdir",
    ):
        node.tool(
            name, f'cat >> {node.tools}/swallowed; exec {shutil.which(name, path=SYSTEM)} "$@"'
        )
    node.download(wheel)
    node.store.write_list([wheel])
    assert (node.tools / "swallowed").read_bytes() == b""


def test_a_script_cut_off_anywhere_does_nothing(node, monkeypatch):
    sent = []
    monkeypatch.setattr(node.shell, "run", lambda *a, **k: sent.append(a) or CommandResult(0))
    assert node.reason(node.store.prepare, [_wheel()]) == "no_answer"
    [(command, script)] = sent
    monkeypatch.undo()
    lines = script.splitlines(keepends=True)
    assert lines[-1] == b"main\n"
    ends, total = [], 0
    for line in lines[:-1]:
        total += len(line)
        ends += [total, total - len(line) // 2]
    # The shell that reads the script, with its environment. The login shell and `env` that
    # start it never see the script, and starting them each time takes longer than this test.
    path = f"{node.tools}:{SYSTEM}"
    start, shell = shlex.split(command)[:5], shlex.split(command)[5:]
    assert start == ["exec", "/usr/bin/env", "-i", f"PATH={path}", "LC_ALL=C"]
    environment = {"PATH": path, "LC_ALL": "C"}
    assert shell[0] == "bash"
    # Every line's end and middle.
    for cut in [*ends, total + 1, total + 2, total + 3]:
        done = subprocess.run(
            shell, input=script[:cut], env=environment, capture_output=True, check=False
        )
        assert b"nest-wheel-store" not in done.stdout, cut
        assert not node.path.exists(), cut
    # Only the last line's newline may be missing.
    done = subprocess.run(
        ["/bin/bash", "-c", command], input=script[:-1], capture_output=True, check=False
    )
    assert b" ok used=" in done.stdout


def test_a_profile_that_prints_is_ignored_and_never_quoted(node, caplog):
    node.shell.profile = "echo 'Welcome canary'; printf 'nest-wheel-store 00 ok have=1'; "
    assert node.store.prepare([_wheel()]).present == (False,)
    for output in (
        b"canary\n",
        b"",
        b"nest-wheel-store N ok used=1 free=1 have=0 parts=- canary\n",
        b"nest-wheel-store N ok used=1 free=1 have=0 parts=-\n" * 2,
        b"nest-wheel-store N canary\n",
        b"nest-wheel-store N ok used=1 free=x have=0 parts=-\n",
        b"nest-wheel-store N ok used=1 free=1 have=00 parts=-\n",
        b"nest-wheel-store N ok used=1 free=1\n",
        b"nest-wheel-store N busy\n",  # Its status would be 10.
        b"c" * 300_000 + b"\nnest-wheel-store N ok used=1 free=1 have=0 parts=-\n",
    ):

        def run(command, input, *, timeout=None, output=output):
            nonce = input.split(b"\nNONCE=")[1].split(b"\n")[0]
            return CommandResult(0, output.replace(b"store N", b"store " + nonce), b"canary")

        node.shell.run = run
        with pytest.raises(WheelStoreError) as caught:
            node.store.prepare([_wheel()])
        assert caught.value.reason == "no_answer"
        assert "canary" not in str(caught.value) + caplog.text


def test_an_ssh_failure_is_an_ssh_failure(node):
    node.shell.profile = "exit 255; "
    with pytest.raises(SSHError):
        node.store.prepare([])


def test_the_login_environment_does_not_choose_the_tools(node, monkeypatch, tmp_path):
    # Production passes no `tools`: the script then uses the system's directories only.
    evil = tmp_path / "evil"
    evil.mkdir()
    for name in ("find", "bash", "env", "du"):
        (evil / name).write_text(f"#!/bin/bash\ntouch {evil}/ran\n")
        (evil / name).chmod(0o755)
    node.shell.environment = {"PATH": f"{evil}:{SYSTEM}", "BASH_ENV": f"{evil}/env"}
    monkeypatch.setenv("PATH", f"{evil}:{SYSTEM}")
    WheelStore(node.shell, str(node.path), str(node.work), PLATFORM).prepare([])
    # The account's own shell reads BASH_ENV before Nest's command, so only that one ran.
    (evil / "ran").unlink(missing_ok=True)
    del node.shell.environment["BASH_ENV"]
    WheelStore(node.shell, str(node.path), str(node.work), PLATFORM).prepare([])
    assert not (evil / "ran").exists()


@pytest.mark.parametrize(
    "path", ["", "/", "/store", "a/b", "/a/../b", "/a/./b", "/a//b", "/a/b/", "/a/$(id)", "/a/b c"]
)
def test_a_store_path_is_plain(path):
    with pytest.raises(ValueError):
        check_store_path(path)


def test_only_plain_values_are_sent(node):
    bad: list[dict[str, Any]] = [{"sha256": "a" * 63}, {"sha256": "A" * 64}, {"size": -1}]
    for changes in bad:
        for step in (node.store.fetch, node.store.verify, lambda w: node.store.prepare([w])):
            with pytest.raises(ValueError):
                step(_wheel(**changes))
    for name in ("../x.whl", "-x.whl", ".x.whl", "a/b.whl", "a b.whl", "x.zip", "x\n.whl"):
        with pytest.raises(ValueError):
            node.store.write_list([_wheel(filename=name)])
    with pytest.raises(ValueError):
        node.store.write_list([_wheel(), _wheel(b"other")])
    assert node.shell.timeouts == []


# Unsafe stores -------------------------------------------------------------------


def _identity(path: Path) -> tuple[int, ...]:
    """What a change would show. Not the access time, which following a symlink updates."""
    found = path.lstat()
    return (found.st_ino, found.st_mode, found.st_uid, found.st_mtime_ns, found.st_ctime_ns)


DIRECTORIES = ["store", "wheels", "partial", "lists", "builds"]


@pytest.mark.parametrize("rule", ["symlink", "type", "owner", "mode"])
@pytest.mark.parametrize("what", DIRECTORIES)
def test_an_unsafe_directory_is_refused_and_left_alone(node, caplog, what, rule):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    path = node.path if what == "store" else node.path / what
    if rule == "mode":
        path.chmod(0o770)
    elif rule == "owner":
        find = shutil.which("find", path=SYSTEM)
        node.tool("find", f'[[ "$1" == {path} && "$3" == 0 ]] && echo "d 1 700 2 9" || {find} "$@"')
    else:
        aside = path.with_name("aside")
        path.rename(aside)
        path.symlink_to(aside) if rule == "symlink" else path.write_text("")
    before = _identity(path)
    for step in (lambda w: node.store.prepare([w]), node.store.fetch, node.store.verify):
        with pytest.raises(WheelStoreError) as caught:
            step(wheel)
        assert caught.value.reason == "unsafe"
        assert caught.value.fields == {"rule": rule, "what": what}
    assert _identity(path) == before
    assert wheel_store._RULES[rule] in caplog.text and f"part={what}" in caplog.text
    assert node.server.requests == []


def test_a_symlinked_parent_is_refused_with_advice(node, caplog, tmp_path):
    (tmp_path / "link").symlink_to(node.path.parent)
    store = WheelStore(node.shell, str(tmp_path / "link" / "store"), str(node.work), PLATFORM)
    with pytest.raises(WheelStoreError) as caught:
        store.prepare([])
    assert caught.value.fields == {"rule": "realpath", "what": "store"}
    assert "set the path `realpath` prints" in caplog.text


@pytest.mark.parametrize("rule", ["symlink", "type", "owner"])
@pytest.mark.parametrize("what", ["wheel", "partial", "lock", "list"])
def test_an_unsafe_file_is_refused_and_left_alone(node, tmp_path, what, rule):
    wheel = node.serve(_wheel())
    node.download(wheel)
    digest = node.store.write_list([wheel])
    path = {
        "wheel": node.final(wheel),
        "partial": node.partial(wheel),
        "lock": node.path / "lock",
        "list": node.path / "lists" / digest,
    }[what]
    if what == "partial":
        node.final(wheel).rename(path)
    outside = tmp_path / "outside"
    outside.write_bytes(DATA)
    if rule == "owner":
        find = shutil.which("find", path=SYSTEM)
        node.tool(
            "find",
            f'[[ "$1" == {path} ]] && echo "f 1 600 1 {len(DATA)}" && exit\n'
            f'{find} "$@" | sed "s/^f {os.getuid()} \\(.* {path.name}\\)$/f 1 \\1/"',
        )
    else:
        path.unlink()
        path.symlink_to(outside) if rule == "symlink" else path.mkdir()
    steps = {
        "wheel": [lambda: node.store.prepare([wheel]), lambda: node.store.fetch(wheel)]
        + [lambda: node.store.verify(wheel), lambda: node.store.verify(wheel, check=ID)],
        "partial": [lambda: node.store.fetch(wheel), lambda: node.store.verify(wheel)],
        "lock": [lambda: node.store.fetch(wheel), lambda: node.store.write_list([])],
        "list": [lambda: node.store.write_list([wheel])],
    }[what]
    before = _identity(path)
    for step in steps:
        with pytest.raises(WheelStoreError) as caught:
            step()
        assert caught.value.reason == "unsafe"
        assert caught.value.fields == {"rule": rule, "what": what}
    assert _identity(path) == before
    assert outside.read_bytes() == DATA


def test_a_partial_file_with_another_link_is_not_continued(node, tmp_path):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.partial(wheel).write_bytes(DATA[:1000])
    os.link(node.partial(wheel), tmp_path / "other")
    assert node.store.fetch(wheel).gained == len(DATA)
    assert (tmp_path / "other").read_bytes() == DATA[:1000]


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize(
    ("store", "work", "refused"),
    [
        ("a/nest", "a/nest", True),
        ("a/nest/store", "a/nest", True),
        ("a/nest/not/yet", "a/nest", True),
        ("a/nest", "a/nest/work", True),
        ("a/nest-store", "a/nest", False),
        ("a/nest", "a/nest-store", False),
    ],
)
def test_a_store_must_be_separate_from_the_work_directory(
    node, tmp_path, caplog, store, work, refused, linked
):
    (tmp_path / work).mkdir(parents=True)
    (tmp_path / store).parent.mkdir(parents=True, exist_ok=True)
    before = sorted(tmp_path.rglob("*"))
    work_dir = tmp_path / work
    if linked:
        work_dir = node.tools / "work-link"
        work_dir.symlink_to(tmp_path / work)
        before = sorted(tmp_path.rglob("*"))
    wheels = WheelStore(node.shell, str(tmp_path / store), str(work_dir), PLATFORM)
    if not refused:
        wheels.prepare([])
        assert (tmp_path / store / "wheels").is_dir()
        return
    for step in (lambda: wheels.prepare([]), lambda: wheels.fetch(_wheel())):
        with pytest.raises(WheelStoreError) as caught:
            step()
        assert caught.value.reason == "unsafe"
        assert caught.value.fields == {"rule": "workdir", "what": "store"}
    assert "choose a directory beside it" in caplog.text
    assert sorted(tmp_path.rglob("*")) == before


def test_a_missing_parent_and_a_missing_store_are_reported(node):
    assert node.reason(node.store.fetch, _wheel()) == "missing"
    assert not node.path.exists()
    node.path.parent.rmdir()
    assert node.reason(node.store.prepare, []) == "missing"


# Whose store it is ----------------------------------------------------------------


def _store(node: Node, platform: UUID) -> WheelStore:
    tools = f"{node.tools}:{SYSTEM}"
    return WheelStore(node.shell, str(node.path), str(node.work), platform, tools=tools)


TOKEN = "7" * 32


def _file(path: str, **changes: Any) -> StoreFile:
    return replace(StoreFile(path, "1", "1.0", 1, 1, 1, timedelta()), **changes)


def _steps(store: WheelStore, wheel: Wheel) -> list[Callable[[], Any]]:
    return [
        lambda: store.prepare([wheel]),
        lambda: store.fetch(wheel),
        lambda: store.verify(wheel),
        lambda: store.write_list([wheel]),
        lambda: store.survey("wheels"),
        lambda: store.set_aside([_file(f"wheels/{'a' * 64}")], TOKEN),
        lambda: store.settle([(f"wheels/.gc.{TOKEN}.{'a' * 64}", True)]),
        lambda: store.sweep(),
    ]


def _refused(steps: list[Callable[[], Any]], rule: str) -> None:
    for step in steps:
        with pytest.raises(WheelStoreError) as caught:
            step()
        assert caught.value.reason == "unsafe"
        assert caught.value.fields == {"rule": rule, "what": "marker"}


def _contents(node: Node) -> list[tuple[Any, ...]]:
    return sorted((str(path), *_identity(path)) for path in node.path.rglob("*"))


def test_a_store_belongs_to_one_platform_of_one_deployment(node, caplog):
    wheel = node.serve(_wheel())
    node.download(wheel)
    [name] = _marks(node)
    assert name == str(PLATFORM)
    before = _contents(node)
    _refused(_steps(_store(node, uuid4()), wheel), "platform")
    assert _contents(node) == before and len(node.server.requests) == 1
    assert wheel_store._RULES["platform"] in caplog.text
    assert str(PLATFORM) not in caplog.text
    assert node.store.prepare([wheel]).present == (True,)
    assert _marks(node) == [name]


def _marks(node: Node, *, left: int = 0) -> list[str]:
    """The names in the marker. Of other claims, `left` may be left in the store."""
    others = list(node.path.glob(".nest-store.*"))
    assert len(others) == left, others
    marker = node.path / ".nest-store"
    assert not any(any(path.iterdir()) for path in marker.iterdir() if path.is_dir())
    return sorted(path.name for path in marker.iterdir())


def _refuses(node: Node, rule: str) -> None:
    """Every step refuses the store, and changes nothing."""
    before = _contents(node)
    _refused(_steps(node.store, _wheel()), rule)
    assert _contents(node) == before


@pytest.mark.parametrize(
    "name",
    ["0" * 8 + str(PLATFORM)[8:], str(PLATFORM)[:20], f"{PLATFORM}\n", f"{PLATFORM}x"]
    + [f".{PLATFORM}", f"{PLATFORM}\n{PLATFORM}", "a b", ".x"],
)
@pytest.mark.parametrize("beside", [True, False])
def test_any_other_name_in_the_marker_is_refused(node, name, beside):
    """Also one that appears later, and beside the right one."""
    node.store.prepare([])
    marker = node.path / ".nest-store"
    (marker / name).mkdir(mode=0o700)
    if not beside:
        (marker / str(PLATFORM)).rmdir()
    _refuses(node, "platform")


def test_a_file_beside_the_name_is_refused(node):
    node.store.prepare([])
    (node.path / ".nest-store" / "note").touch()
    _refuses(node, "platform")


@pytest.mark.parametrize("which", ["marker", "name"])
@pytest.mark.parametrize("rule", ["symlink", "dangling", "file", "fifo", "owner", "mode"])
def test_an_unsafe_marker_is_refused(node, tmp_path, which, rule):
    node.store.prepare([])
    path = node.path / ".nest-store"
    if which == "name":
        path /= str(PLATFORM)
    if rule == "owner":
        find = shutil.which("find", path=SYSTEM)
        node.tool(
            "find",
            f'[[ "$1 $2 $3" == "{path} -maxdepth 0" ]] && echo "d 1 700 2 40" || {find} "$@"',
        )
    elif rule == "mode":
        path.chmod(0o750)
    else:
        aside = tmp_path / "aside"
        path.rename(aside)
        if rule in ("symlink", "dangling"):
            path.symlink_to(aside if rule == "symlink" else tmp_path / "none")
        else:
            path.touch() if rule == "file" else os.mkfifo(path)
    rules = {"dangling": "symlink", "file": "type", "fifo": "type"}
    _refuses(node, rules.get(rule, rule))


@pytest.mark.parametrize("empty", [True, False])
def test_only_prepare_makes_a_marker(node, empty):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    marker = node.path / ".nest-store"
    (marker / str(PLATFORM)).rmdir()
    if not empty:
        marker.rmdir()
    before = _contents(node)
    for step in _steps(node.store, wheel)[1:]:
        with pytest.raises(WheelStoreError) as caught:
            step()
        assert (caught.value.reason, caught.value.fields) == ("missing", {"what": "marker"})
    assert node.server.requests == [] and _contents(node) == before
    node.download(wheel)
    assert _marks(node) == [str(PLATFORM)]


CLAIM = '[[ "$1" == -T && "${!#}" == */.nest-store ]]'


def _claiming(node: Node, body: str) -> None:
    """Runs `body` instead of the `mv` with which a `prepare` claims the store, after it saw
    that no name is there. `real` is the login node's own `mv`."""
    mv = shutil.which("mv", path=SYSTEM)
    node.tool("mv", f'real() {{ {mv} "$@"; }}\n{CLAIM} || {{ real "$@"; exit; }}\n{body}')


def _reason(store: WheelStore) -> str:
    try:
        store.prepare([])
        return "ok"
    except WheelStoreError as error:
        return " ".join([error.reason, *error.fields.values()])


def _at_once(node: Node, *stores: WheelStore) -> dict[WheelStore, str]:
    """`prepare` of each, which all have seen an empty store before one of them claims it."""
    here = node.tools.parent / f"here-{uuid4()}"
    here.mkdir()
    _claiming(
        node,
        f"touch {here}/$$\nfor (( i = 0; i < 1000; i++ )); do\n"
        f"found=({here}/*); (( ${{#found[@]}} < {len(stores)} )) || break; sleep 0.02\ndone\n"
        'real "$@"',
    )
    reasons: dict[WheelStore, str] = {}
    threads = [
        threading.Thread(target=lambda store=store: reasons.update({store: _reason(store)}))
        for store in stores
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(list(here.iterdir())) == len(stores)
    (node.tools / "mv").unlink()
    return reasons


@pytest.mark.parametrize("empty", [True, False])
def test_of_deployments_that_start_at_once_exactly_one_owns_the_store(node, empty):
    """Also when a killed step left an empty marker."""
    if empty:
        node.store.prepare([])
        (node.path / ".nest-store" / str(PLATFORM)).rmdir()
    ids = [uuid4() for _ in range(3)]
    stores = [_store(node, id) for id in ids]
    reasons = _at_once(node, *stores)
    assert sorted(reasons.values()) == ["ok"] + ["unsafe platform marker"] * 2
    [owner] = _marks(node)
    for id, store in zip(ids, stores, strict=True):
        assert (reasons[store] == "ok") == (str(id) == owner)
        if str(id) == owner:
            assert store.prepare([]).present == ()
        else:
            _refused(_steps(store, _wheel()), "platform")
    assert _marks(node) == [owner]


def test_two_login_nodes_of_one_platform_can_start_at_once(node):
    reasons = _at_once(node, node.store, _store(node, PLATFORM))
    assert set(reasons.values()) == {"ok"} and _marks(node) == [str(PLATFORM)]


def test_a_store_that_got_a_name_meanwhile_keeps_it(node):
    """The other deployment makes its marker between this one's look and its claim."""
    marker = node.path / ".nest-store"
    theirs = marker / str(uuid4())
    _claiming(node, f'/bin/mkdir -p -m 700 {marker} {theirs}; real "$@"')
    assert _reason(node.store) == "unsafe platform marker"
    assert _marks(node) == [theirs.name]


@pytest.mark.parametrize("sees", ["nothing", "an error"])
def test_a_deployment_that_does_not_see_the_winner_does_not_own_the_store(node, sees):
    """A network filesystem may show it an old listing."""
    winner = uuid4()
    _store(node, winner).prepare([])
    find = shutil.which("find", path=SYSTEM)
    node.tool(
        "find",
        f'[[ "$1 $2" != "{node.path}/.nest-store -mindepth" ]] || exit {int(sees != "nothing")}\n'
        f'exec {find} "$@"',
    )
    assert _reason(node.store) == ("tool_failed mv" if sees == "nothing" else "tool_failed find")
    assert _marks(node) == [str(winner)]


@pytest.mark.parametrize("what", ["file", "fifo", "link", "dangling"])
def test_only_a_directory_is_ever_replaced(node, tmp_path, what):
    """It appears between the look and the claim."""
    path = node.path / ".nest-store"
    make = {
        "file": f"touch {path}",
        "fifo": f"mkfifo {path}",
        "link": f"ln -s {tmp_path} {path}",
        "dangling": f"ln -s {tmp_path}/none {path}",
    }[what]
    _claiming(node, f'{make}; real "$@"')
    before = sorted(tmp_path.iterdir())
    rule = "symlink" if what in ("link", "dangling") else "type"
    assert _reason(node.store) == f"unsafe {rule} marker"
    assert not path.is_dir() or path.is_symlink()
    assert sorted(tmp_path.iterdir()) == before and list(node.path.glob(".nest-store.*")) == []


@pytest.mark.parametrize("theirs", [False, True])
def test_a_claim_that_was_copied_is_not_trusted(node, theirs):
    """Where a directory can't be renamed, `mv` makes a new one and copies. Another
    deployment can do that at the same moment."""
    marker, other = node.path / ".nest-store", uuid4()
    come = f"/bin/mkdir -m 700 {marker}/{other}" if theirs else ":"
    _claiming(node, f'/bin/cp -r "$3" "$4"; {come}; rm -r "$3"')
    assert _reason(node.store) == "tool_failed mv"
    (node.tools / "mv").unlink()
    if theirs:
        _refused(_steps(node.store, _wheel()), "platform")
    else:
        node.store.prepare([])
        assert _marks(node) == [str(PLATFORM)]


@pytest.mark.parametrize("renamed", [False, True])
def test_a_kill_at_the_claim_leaves_no_half_made_marker(node, renamed):
    """Before the rename, and after it."""
    naming, go = node.tools / "naming", node.tools / "go"
    first = 'real "$@"; ' if renamed else ""
    _claiming(node, f"{first}touch {naming}\n{_hold(go)}\nexit 1")
    reasons: list[str] = []
    step = threading.Thread(target=lambda: reasons.append(node.reason(node.store.prepare, [])))
    step.start()
    try:
        _wait_for(naming)
        node.shell.processes[-1].kill()
        node.shell.processes[-1].wait(30)
    finally:
        # The fake `mv` has the step's output open, so the step ends with it.
        go.touch()
        step.join()
    assert reasons == ["no_answer"]
    (node.tools / "mv").unlink()
    if renamed:
        assert _marks(node) == [str(PLATFORM)]
        node.store.prepare([])
        assert _marks(node) == [str(PLATFORM)]
        return
    assert not (node.path / ".nest-store").exists()
    [left] = node.path.glob(".nest-store.*")
    before = _identity(left)
    # The next one makes its own: the age of this one is not that of the claim.
    node.store.prepare([])
    assert _marks(node, left=1) == [str(PLATFORM)] and _identity(left) == before
    _days_later(node, 2)
    assert node.store.sweep() == (1, 0, 0) and not left.exists()


def test_an_answer_that_was_lost_after_the_rename_is_no_failure(node):
    _claiming(node, 'real "$@"; exit 1')
    node.store.prepare([])
    assert _marks(node) == [str(PLATFORM)]


def test_a_marker_that_could_not_be_read_is_not_taken_for_an_empty_one(node):
    node.store.prepare([])
    marker, theirs = node.path / ".nest-store", uuid4()
    (marker / str(PLATFORM)).rename(marker / str(theirs))
    find = shutil.which("find", path=SYSTEM)
    node.tool("find", f'[[ "$1 $2" != "{marker} -mindepth" ]] || exit 1\nexec {find} "$@"')
    claimed = node.tools / "claimed"
    node.tool("mv", f"touch {claimed}; exit 1")
    assert _reason(node.store) == "tool_failed find"
    assert _marks(node) == [str(theirs)] and not claimed.exists()


@pytest.mark.parametrize(("tool", "when"), [("mkdir", 1), ("mkdir", 2), ("mv", 1)])
def test_a_claim_that_cannot_be_made_is_reported(node, tool, when):
    node.store.prepare([])
    (node.path / ".nest-store" / str(PLATFORM)).rmdir()
    log = node.tools.parent / "log"
    node.tool(
        tool,
        f"echo x >> {log}; (( $(wc -l < {log}) != {when} )) || exit 1\n"
        f'exec {shutil.which(tool, path=SYSTEM)} "$@"',
    )
    assert _reason(node.store) == f"tool_failed {tool}"
    assert _marks(node) == []


# The cleanup's steps ----------------------------------------------------------------

A, B, C = ("a" * 64, "b" * 64, "c" * 64)
KINDS = ["wheels", "lists", "partial"]


def _stored(node: Node, kind: str, sha256: str = A, data: bytes = b"data") -> Path:
    name = f"{sha256}.{'1' * 32}.login-1" if kind == "partial" else sha256
    path = node.path / kind / name
    path.write_bytes(data)
    return path


def _seen(node: Node, what: str) -> dict[str, StoreFile]:
    return {file.path: file for file in node.store.survey(what).files}


def _aside(node: Node, *paths: Path, token: str = TOKEN) -> list[Path]:
    """Sets these files aside, and returns where they are."""
    files = [_seen(node, path.parent.name)[f"{path.parent.name}/{path.name}"] for path in paths]
    assert node.store.set_aside(files, token) == (True,) * len(files)
    return [node.path / aside_path(file.path, token) for file in files]


def _disk(*paths: Path) -> int:
    """What these files take there, as the store's size counts them."""
    return sum(path.stat().st_blocks for path in paths) * 512


def _below(node: Node, path: Path) -> str:
    return str(path.relative_to(node.path))


@pytest.fixture
def cleaned(node):
    """A node whose store is there."""
    node.store.prepare([])
    return node


@pytest.mark.parametrize("kind", KINDS)
def test_a_survey_names_what_the_store_gave_a_name(cleaned, kind, tmp_path):
    node = cleaned
    path = _stored(node, kind)
    os.utime(path, (time.time() - 5000, time.time() - 5000))
    os.link(path, tmp_path / "link")
    shared = _stored(node, kind, B, b"")
    folder = node.path / kind
    # Not Nest's: only counted.
    (folder / "README").touch()
    (folder / f"x\n{path.name}").touch()
    (folder / path.name.replace("a", "A", 1)).touch()
    (folder / path.name.replace(A, C)).symlink_to(path)
    (folder / path.name.replace(A, "d" * 64)).mkdir()
    os.mkfifo(folder / path.name.replace(A, "e" * 64))
    # Private ones of the steps.
    (folder / f".gc.{TOKEN}.{path.name}").touch()
    found = node.store.survey(kind)
    assert [file.path for file in found.files] == [_below(node, path), _below(node, shared)]
    assert (found.more, found.other) == (False, 6)
    [file, empty] = found.files
    status = path.stat()
    assert (file.inode, file.size, file.links) == (str(status.st_ino), 4, 2)
    assert (file.disk, empty.disk) == (_disk(path), 0) and file.disk > 4
    assert 5000 <= file.age.total_seconds() < 5100 and empty.age.total_seconds() < 100
    assert (file.kind, file.sha256) == (kind, A)


def test_a_survey_goes_on_where_the_last_one_ended(cleaned):
    names = sorted(hashlib.sha256(bytes([n])).hexdigest() for n in range(7))
    for name in names:
        _stored(cleaned, "wheels", name)
    seen, after, looks = [], "", 0
    while True:
        found = cleaned.store.survey("wheels", after=after, limit=3)
        seen += [file.sha256 for file in found.files]
        looks += 1
        if not found.more:
            break
        after = found.files[-1].path
    assert (seen, looks) == (names, 3)
    assert cleaned.store.survey("wheels", after=f"wheels/{names[-1]}").files == ()
    assert cleaned.store.survey("lists") == wheel_store.Survey((), False, 0)


def test_a_full_survey_fits_into_the_answer(cleaned):
    for number in range(501):
        name = f"{hashlib.sha256(bytes([number % 256, number // 256])).hexdigest()}.{'1' * 32}"
        (cleaned.path / "partial" / f".gc.{TOKEN}.{name}.{'n' * 64}").touch()
    found = cleaned.store.survey("aside")
    assert len(found.files) == 500 and found.more


@pytest.mark.parametrize("kind", KINDS)
def test_a_file_is_set_aside_and_comes_back(cleaned, kind):
    path = _stored(cleaned, kind)
    before = _identity(path)[:4]  # Without the change time, which a rename sets.
    [private] = _aside(cleaned, path)
    assert not path.exists() and private.read_bytes() == b"data"
    assert _seen(cleaned, kind) == {}
    assert _seen(cleaned, "aside").keys() == {_below(cleaned, private)}
    item = (_below(cleaned, private), False)
    assert cleaned.store.settle([item]) == ("back",)
    assert _identity(path)[:4] == before and not private.exists()
    assert cleaned.store.settle([item]) == ("gone",)
    assert _identity(path)[:4] == before


@pytest.mark.parametrize("kind", KINDS)
def test_a_file_is_deleted_only_by_its_private_name(cleaned, kind):
    path = _stored(cleaned, kind)
    [private] = _aside(cleaned, path)
    path.write_bytes(b"new")
    assert cleaned.store.settle([(_below(cleaned, private), True)]) == ("deleted",)
    assert path.read_bytes() == b"new" and not private.exists()


def test_only_the_file_that_was_seen_is_set_aside(cleaned):
    path = _stored(cleaned, "wheels")
    [file] = _seen(cleaned, "wheels").values()
    others = [
        replace(file, inode=str(int(file.inode) + 1)),
        replace(file, modified="1.0"),
        replace(file, size=5),
        replace(file, path=f"wheels/{B}"),
    ]
    moves = cleaned.tools / "moves"
    cleaned.tool(
        "mv", f'echo "${{@: -2:1}}" >> {moves}; exec {shutil.which("mv", path=SYSTEM)} "$@"'
    )
    assert cleaned.store.set_aside([*others, file], TOKEN) == (False,) * 4 + (True,)
    # Not even for a moment.
    assert moves.read_text().split() == [str(path)]
    # The same token again, as after a lost answer.
    assert cleaned.store.set_aside([file], TOKEN) == (False,)
    path.write_bytes(b"data")
    [file] = _seen(cleaned, "wheels").values()
    assert cleaned.store.set_aside([file], TOKEN) == (False,)
    assert path.exists()


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("again", [False, True])
def test_a_file_that_came_in_between_goes_back(cleaned, tmp_path, links, again):
    """It gets the name after the last look and before the rename."""
    path = _stored(cleaned, "wheels")
    [file] = _seen(cleaned, "wheels").values()
    newer, newest = tmp_path / "newer", tmp_path / "newest"
    newer.write_bytes(b"newer")
    newest.write_bytes(b"newest")
    mv = shutil.which("mv", path=SYSTEM)
    then = f"{mv} {newest} {path}" if again else ":"
    done = tmp_path / "done"
    cleaned.tool(
        "mv",
        f'[[ ! -e {done} ]] || exec {mv} "$@"\ntouch {done}; {mv} -f {newer} {path}\n'
        f'{mv} "$@"; {then}',
    )
    if not links:
        cleaned.tool("ln", "exit 1")
    assert cleaned.store.set_aside([file], TOKEN) == (False,)
    assert path.read_bytes() == (b"newest" if again else b"newer")
    assert _seen(cleaned, "aside") == {}


@pytest.mark.parametrize("links", [True, False])
def test_putting_back_never_replaces_a_newer_file(cleaned, links):
    path = _stored(cleaned, "wheels")
    [private] = _aside(cleaned, path)
    path.write_bytes(b"newer")
    if not links:
        cleaned.tool("ln", "exit 1")
    assert cleaned.store.settle([(_below(cleaned, private), False)]) == ("back",)
    assert path.read_bytes() == b"newer" and not private.exists()


@pytest.mark.parametrize("links", [True, False])
def test_a_file_with_another_link_goes_back(cleaned, tmp_path, links):
    """A build took it before it was set aside, or meanwhile by a way nobody knows."""
    path = _stored(cleaned, "wheels")
    [private] = _aside(cleaned, path)
    os.link(private, tmp_path / "build")
    if not links:
        cleaned.tool("ln", "exit 1")
    assert cleaned.store.settle([(_below(cleaned, private), True)]) == ("back",)
    assert path.samefile(tmp_path / "build") and not private.exists()


def test_a_file_that_cannot_go_back_stays_aside(cleaned):
    path = _stored(cleaned, "wheels")
    [private] = _aside(cleaned, path)
    for name in ("ln", "mv"):
        cleaned.tool(name, "exit 1")
    item = (_below(cleaned, private), False)
    assert cleaned.store.settle([item]) == ("aside",)
    assert private.exists() and not path.exists()
    for name in ("ln", "mv"):
        (cleaned.tools / name).unlink()
    assert cleaned.store.settle([item]) == ("back",) and path.exists()


@pytest.mark.parametrize("delete", [True, False])
def test_one_file_that_cannot_be_settled_does_not_stop_the_others(cleaned, delete):
    paths = [_stored(cleaned, "wheels", sha256) for sha256 in (A, B, C)]
    private = _aside(cleaned, *paths)
    for name in ("ln", "mv", "rm"):
        real = shutil.which(name, path=SYSTEM)
        cleaned.tool(name, f'[[ "$*" != *"{private[0]}"* ]] || exit 1\nexec {real} "$@"')
    items = [(_below(cleaned, path), delete) for path in private]
    end = "deleted" if delete else "back"
    assert cleaned.store.settle(items) == ("aside", end, end)
    assert [path.exists() for path in private] == [True, False, False]
    assert [path.exists() for path in paths] == [False, not delete, not delete]
    for name in ("ln", "mv", "rm"):
        (cleaned.tools / name).unlink()
    assert cleaned.store.settle(items) == (end, "gone", "gone")


def test_a_private_name_that_cannot_be_removed_is_not_settled(cleaned):
    """The file has its own name back, and the other one stays."""
    path = _stored(cleaned, "wheels")
    [private] = _aside(cleaned, path)
    cleaned.tool("rm", "exit 1")
    item = (_below(cleaned, private), False)
    assert cleaned.store.settle([item]) == ("aside",)
    assert path.samefile(private)
    (cleaned.tools / "rm").unlink()
    assert cleaned.store.settle([item]) == ("back",)
    assert path.stat().st_nlink == 1 and not private.exists()


def test_a_step_killed_between_the_two_names_is_finished_by_the_next(cleaned):
    path = _stored(cleaned, "wheels")
    [private] = _aside(cleaned, path)
    os.link(private, path)  # `ln` was done, and `rm` wasn't.
    assert cleaned.store.settle([(_below(cleaned, private), True)]) == ("back",)
    assert path.stat().st_nlink == 1 and not private.exists()


def test_a_wheels_receipts_go_with_it(node):
    wheel = node.serve(_wheel())
    other = node.serve(_wheel(b"other", "other-1.0-py3-none-any.whl"), b"other")
    checks = [wheel_store.new_check() for _ in range(2)]
    for which, check in zip((wheel, other), checks, strict=True):
        node.download(which)
        node.store.verify(which, check=check)
    receipts = node.path / "partial"
    assert len(list(receipts.glob(".checked.*"))) == 2
    [private] = _aside(node, node.final(wheel))
    assert [p.name for p in receipts.iterdir()] == [f".checked.{other.sha256}.{checks[1]}"]
    node.final(wheel).write_bytes(b"wrong")
    # The old check can't speak for the new file.
    assert node.reason(lambda: node.store.verify(wheel, check=checks[0])) == "damaged"
    assert private.exists()


def test_other_steps_do_not_see_what_is_aside(node):
    wheel = node.serve(_wheel())
    node.download(wheel)
    [private] = _aside(node, node.final(wheel))
    assert node.store.prepare([wheel]).present == (False,)
    assert node.reason(node.store.verify, wheel) == "missing"
    node.download(wheel)
    assert private.exists() and len(node.server.requests) == 2


def test_nothing_is_set_aside_when_the_time_is_over(cleaned):
    """The Controller has given the step up, and settles what it did until then."""
    for sha256 in (A, B, C):
        _stored(cleaned, "wheels", sha256)
    files = list(_seen(cleaned, "wheels").values())
    passes = cleaned.clock()
    half = int(wheel_store.SETTLE_SECONDS / 2)
    cleaned.tool("mv", f'{passes(half // 2 + 1)}; exec {shutil.which("mv", path=SYSTEM)} "$@"')
    assert cleaned.store.set_aside(files, TOKEN) == (True, True, False)


@pytest.mark.parametrize(
    "path",
    ["wheels/../lock", "../x", f"wheels/{A}/../../lock", f"builds/{A}", ".nest-store", "lock"]
    + [f"wheels/.gc.{TOKEN}.{A}", f"wheels/.aside.{A}.n.1.2", f"lists/{A}"],
)
def test_the_script_takes_only_paths_of_its_kind(cleaned, path):
    before = _contents(cleaned)
    line = f"{path} 1 1.0 1"
    with pytest.raises(WheelStoreError) as caught:
        cleaned.store._step(
            "take", {"WHAT": "wheels", "TOKEN": TOKEN, "TAKE": line, "MARKER_AGE": "0"}
        )
    assert caught.value.fields == {"tool": "bash"}
    if ".gc." not in path:
        with pytest.raises(WheelStoreError) as caught:
            cleaned.store._step("settle", {"SETTLE": f"delete {path}", "MARKER_AGE": "0"})
        assert caught.value.fields == {"tool": "bash"}
    assert [row for row in _contents(cleaned) if "/lock" not in row[0]] == [
        row for row in before if "/lock" not in row[0]
    ]


def test_wrong_calls_of_the_cleanup_never_reach_the_store(cleaned):
    calls = len(cleaned.shell.timeouts)
    file = _file(f"wheels/{A}")
    for call in (
        lambda: cleaned.store.survey("environments"),
        lambda: cleaned.store.survey("wheels", limit=501),
        lambda: cleaned.store.set_aside([file, _file(f"lists/{A}")], TOKEN),
        lambda: cleaned.store.set_aside([file] * 21, TOKEN),
        lambda: cleaned.store.set_aside([_file(f"wheels/.gc.{TOKEN}.{A}")], TOKEN),
        lambda: cleaned.store.set_aside([], TOKEN),
        lambda: cleaned.store.settle([]),
    ):
        with pytest.raises(ValueError):
            call()
    assert len(cleaned.shell.timeouts) == calls


def _private(node: Node) -> dict[str, Path]:
    """A file of each kind that a killed step may leave."""
    paths = {
        "wheel": node.path / "wheels" / f".aside.{A}.login-1.12.345",
        "list": node.path / "lists" / f".aside.{A}.login-1.12.345",
        "receipt": node.path / "partial" / f".checked.{A}.{'2' * 32}",
        "new list": node.path / "lists" / f".{A}.login-1.12",
    }
    for name, path in paths.items():
        path.write_bytes(b"" if name == "receipt" else b"left")
    return paths


def _later(node: Node, time: str) -> None:
    """What the store's server says the time is, from now on."""
    node.tool("touch", f'exec {shutil.which("touch", path=SYSTEM)} -d "+{time}" "$@"')


def _days_later(node: Node, days: int) -> None:
    _later(node, f"{days} days")


def test_what_killed_steps_left_goes_after_a_day(cleaned):
    paths = _private(cleaned)
    for path in paths.values():
        # A rename doesn't change the modification time: it may have happened just now.
        os.utime(path, (1, 1))
    assert cleaned.store.sweep() == (0, 0, 0)
    assert all(path.exists() for path in paths.values())
    _days_later(cleaned, 2)
    size = _disk(*paths.values())
    assert size > 12 and cleaned.store.sweep() == (4, size, 0)
    assert not any(path.exists() for path in paths.values())
    assert (cleaned.path / ".nest-store").exists() and (cleaned.path / "lock").exists()
    cleaned.store.prepare([])


def _claim(node: Node, number: int, *names: object) -> Path:
    """The private directory of a claim, as a `prepare` that was killed leaves it."""
    path = node.path / f".nest-store.login-1.12.{number}"
    path.mkdir(mode=0o700)
    for name in names:
        (path / str(name)).mkdir(mode=0o700)
    return path


def test_claims_that_were_never_made_go_after_a_day(cleaned):
    """This Platform's, another's, and one that was killed before it made the name."""
    ours, theirs = _claim(cleaned, 1, PLATFORM), _claim(cleaned, 2, uuid4())
    claims = [ours, theirs, _claim(cleaned, 3)]
    for path in claims:
        os.utime(path, (1, 1))
    assert cleaned.store.sweep() == (0, 0, 0) and all(path.exists() for path in claims)
    _later(cleaned, "2 days")
    late = time.time() + 2 * 86400 - 3600
    os.utime(theirs, (late, late))
    assert cleaned.store.sweep() == (2, 0, 0)
    assert [path for path in claims if path.exists()] == [theirs]
    assert _marks(cleaned, left=1) == [str(PLATFORM)]


@pytest.mark.parametrize("deep", [False, True])
def test_a_claim_with_anything_else_in_it_stays(cleaned, deep):
    """And doesn't keep the rest from being cleaned."""
    paths = _private(cleaned)
    strange, plain = _claim(cleaned, 1, PLATFORM), _claim(cleaned, 2, PLATFORM)
    note = (strange / str(PLATFORM) if deep else strange) / "note"
    note.write_bytes(b"x")
    named = _claim(cleaned, 3, "other")
    _days_later(cleaned, 2)
    size = _disk(*paths.values())
    assert cleaned.store.sweep() == (5, size, 2)
    assert note.read_bytes() == b"x" and (named / "other").is_dir()
    assert not plain.exists() and not any(path.exists() for path in paths.values())


def test_a_claim_stays_when_another_deployment_comes(cleaned):
    claim, find = _claim(cleaned, 1, PLATFORM), shutil.which("find", path=SYSTEM)
    theirs = cleaned.path / ".nest-store" / str(uuid4())
    # Its name comes when this step has just looked into the claim.
    cleaned.tool("find", f'{find} "$@" || exit\n[[ "$1" != "{claim}" ]] || mkdir {theirs}')
    _days_later(cleaned, 2)
    _refused([lambda: cleaned.store.sweep()], "platform")
    assert (claim / str(PLATFORM)).is_dir()


@pytest.mark.parametrize("removed", [1, 2])
def test_a_claim_is_removed_no_further_when_another_deployment_comes(cleaned, removed):
    """Between its two names, and between the last one and the directory itself."""
    claim = _claim(cleaned, 1, PLATFORM, uuid4())
    _claimed(cleaned, "rmdir", after=removed)
    _days_later(cleaned, 2)
    _refused([lambda: cleaned.store.sweep()], "platform")
    assert len(list(claim.iterdir())) == 2 - removed


def test_a_claim_that_vanishes_during_the_look_is_no_failure(cleaned):
    """Another login node sweeps the same store."""
    claim, find = _claim(cleaned, 1, PLATFORM), shutil.which("find", path=SYSTEM)
    other = _claim(cleaned, 2, PLATFORM)
    cleaned.tool("find", f'[[ "$1" != "{claim}" ]] || rm -r "$1"\nexec {find} "$@"')
    _days_later(cleaned, 2)
    assert cleaned.store.sweep() == (1, 0, 0)
    assert not claim.exists() and not other.exists()


def test_a_file_that_changed_since_is_not_swept(cleaned):
    paths = _private(cleaned)
    late = time.time() + 2 * 86400 - 3600
    os.utime(paths["wheel"], (late, late))
    _days_later(cleaned, 2)
    assert cleaned.store.sweep()[0] == 3 and paths["wheel"].exists()


@pytest.mark.parametrize("kind", ["wheels", "lists"])
def test_the_two_kinds_of_private_files_never_mix(cleaned, kind):
    """`check_final` sets damaged files aside, and they never come back. The cleanup sets
    good ones aside, and they are never deleted by age."""
    [good] = _aside(cleaned, _stored(cleaned, kind))
    damaged = cleaned.path / kind / f".aside.{A}.login-1.12.345"
    damaged.write_bytes(b"damaged")
    assert _seen(cleaned, "aside").keys() == {_below(cleaned, good)}
    with pytest.raises(WheelStoreError):
        cleaned.store.settle([(_below(cleaned, damaged), False)])
    _days_later(cleaned, 400)
    size = _disk(damaged)
    assert cleaned.store.sweep() == (1, size, 0)
    assert good.exists() and not damaged.exists()
    assert cleaned.store.settle([(_below(cleaned, good), False)]) == ("back",)
    assert (cleaned.path / kind / A).read_bytes() == b"data"


def _claimed(node: Node, tool: str, *, after: int) -> None:
    """Another deployment's name appears in the marker once `tool` ran so often."""
    theirs, log = node.path / ".nest-store" / str(uuid4()), node.tools / f"{tool}.log"
    log.touch()
    node.tool(
        tool,
        f'{shutil.which(tool, path=SYSTEM)} "$@"; status=$?; echo >> {log}\n'
        f"(( $(wc -l < {log}) != {after} )) || /bin/mkdir -m 700 {theirs}\n"
        "exit $status",
    )


def test_no_step_touches_a_file_after_another_deployment_came(cleaned):
    """Between any two steps of the cleanup."""
    store, theirs = cleaned.store, cleaned.path / ".nest-store" / str(uuid4())
    for sha256 in (A, B):
        _stored(cleaned, "wheels", sha256)
    [first, second] = _seen(cleaned, "wheels").values()
    assert store.set_aside([first], TOKEN) == (True,)
    _private(cleaned)
    _days_later(cleaned, 2)
    theirs.mkdir(mode=0o700)
    before = _contents(cleaned)
    aside = aside_path(first.path, TOKEN)
    steps: list[Callable[[], Any]] = [
        lambda: store.survey("wheels"),
        lambda: store.set_aside([second], TOKEN),
        lambda: store.settle([(aside, True)]),
        lambda: store.settle([(aside, False)]),
        lambda: store.sweep(),
    ]
    _refused(steps, "platform")
    assert _contents(cleaned) == before
    theirs.rmdir()
    assert store.settle([(aside, False)]) == ("back",)


def test_setting_aside_stops_when_another_deployment_comes(cleaned):
    for sha256 in (A, B):
        _stored(cleaned, "wheels", sha256)
    files = list(_seen(cleaned, "wheels").values())
    _claimed(cleaned, "mv", after=1)
    _refused([lambda: cleaned.store.set_aside(files, TOKEN)], "platform")
    assert not (cleaned.path / "wheels" / A).exists() and (cleaned.path / "wheels" / B).exists()


def test_receipts_stay_when_another_deployment_comes(cleaned):
    _stored(cleaned, "wheels")
    receipt = cleaned.path / "partial" / f".checked.{A}.{'2' * 32}"
    receipt.touch()
    files = list(_seen(cleaned, "wheels").values())
    _claimed(cleaned, "flock", after=1)
    _refused([lambda: cleaned.store.set_aside(files, TOKEN)], "platform")
    assert receipt.exists() and (cleaned.path / "wheels" / A).exists()


def test_a_wheel_stays_when_another_deployment_comes_after_its_receipts(cleaned):
    _stored(cleaned, "wheels")
    (cleaned.path / "partial" / f".checked.{A}.{'2' * 32}").touch()
    files = list(_seen(cleaned, "wheels").values())
    _claimed(cleaned, "rm", after=1)
    _refused([lambda: cleaned.store.set_aside(files, TOKEN)], "platform")
    assert (cleaned.path / "wheels" / A).exists()


def test_another_file_does_not_go_back_when_another_deployment_comes(cleaned, tmp_path):
    path = _stored(cleaned, "wheels")
    [file] = _seen(cleaned, "wheels").values()
    newer = tmp_path / "newer"
    newer.write_bytes(b"newer")
    mv, theirs = shutil.which("mv", path=SYSTEM), cleaned.path / ".nest-store" / str(uuid4())
    cleaned.tool("mv", f'{mv} -f {newer} {path}; {mv} "$@"; /bin/mkdir -m 700 {theirs}')
    _refused([lambda: cleaned.store.set_aside([file], TOKEN)], "platform")
    assert not path.exists()
    assert (cleaned.path / aside_path(file.path, TOKEN)).read_bytes() == b"newer"


@pytest.mark.parametrize("delete", [True, False])
def test_settling_stops_when_another_deployment_comes(cleaned, delete):
    paths = [_stored(cleaned, "wheels", sha256) for sha256 in (A, B)]
    private = _aside(cleaned, *paths)
    # Putting back removes the private name as well.
    _claimed(cleaned, "rm", after=1)
    items = [(_below(cleaned, path), delete) for path in private]
    _refused([lambda: cleaned.store.settle(items)], "platform")
    assert not private[0].exists() and private[1].exists()
    assert paths[0].exists() != delete and not paths[1].exists()


def test_a_sweep_stops_when_another_deployment_comes(cleaned):
    paths = _private(cleaned)
    _days_later(cleaned, 2)
    _claimed(cleaned, "rm", after=2)
    _refused([lambda: cleaned.store.sweep()], "platform")
    assert sum(path.exists() for path in paths.values()) == 2


def _young(store: WheelStore, files: list[StoreFile], aside: str) -> bool:
    """Whether every step of the cleanup says that the store is too young, and keeps all."""
    answers = []
    for step in (lambda: store.set_aside(files, TOKEN), lambda: store.sweep()):
        try:
            step()
            answers.append(False)
        except WheelStoreError as error:
            assert (error.reason, error.fields) == ("too_young", {})
            answers.append(True)
    [end] = store.settle([(aside, True)])
    answers.append(end == "back")
    assert len(set(answers)) == 1, answers
    return answers[0]


@pytest.mark.parametrize(
    ("later", "changed", "young"),
    [
        ("0 days", None, True),
        ("86340 seconds", None, True),
        ("86401 seconds", None, False),
        # A restored copy keeps the old modification time, and isn't older for that.
        ("86340 seconds", -10 * 86400, True),
        # Removed, and made again an hour before.
        ("48 hours", 47 * 3600, True),
        ("48 hours", 23 * 3600, False),
        # The server's clock was set back.
        ("0 days", 48 * 3600, True),
    ],
)
def test_nothing_is_cleaned_before_the_name_is_a_day_old(
    cleaned, monkeypatch, caplog, later, changed, young
):
    for sha256 in (A, B):
        _stored(cleaned, "wheels", sha256)
    [first, second] = _seen(cleaned, "wheels").values()
    receipt = cleaned.path / "partial" / f".checked.{B}.{'2' * 32}"
    receipt.touch()
    assert cleaned.store.set_aside([first], TOKEN) == (True,)
    left = _private(cleaned)["wheel"]
    monkeypatch.setattr(wheel_store, "MARKER_AGE", MARKER_AGE)
    if changed is not None:
        when = time.time() + changed
        os.utime(cleaned.path / ".nest-store" / str(PLATFORM), (when, when))
    _later(cleaned, later)
    assert _young(cleaned.store, [second], aside_path(first.path, TOKEN)) == young
    assert (cleaned.path / "wheels" / A).exists() == young
    assert ((cleaned.path / "wheels" / B).exists(), receipt.exists()) == (young, young)
    assert left.exists() == young
    # It is no failure.
    assert caplog.text == ""


def test_files_go_back_without_asking_for_the_time(cleaned, monkeypatch):
    path = _stored(cleaned, "wheels")
    [private] = _aside(cleaned, path)
    monkeypatch.setattr(wheel_store, "MARKER_AGE", MARKER_AGE)
    cleaned.tool("touch", "exit 1")
    item = _below(cleaned, private)
    with pytest.raises(WheelStoreError):
        cleaned.store.settle([(item, True)])
    assert private.exists()
    assert cleaned.store.settle([(item, False)]) == ("back",) and path.exists()


@pytest.mark.parametrize("answer", ["", "x y", "1.0", "canary 1.0"])
def test_a_name_whose_age_is_not_known_stops_the_cleanup(cleaned, answer):
    path = _stored(cleaned, "wheels")
    files = list(_seen(cleaned, "wheels").values())
    find = shutil.which("find", path=SYSTEM)
    cleaned.tool(
        "find", f'[[ "$*" != *"/{PLATFORM} "*"%C@"* ]] || {{ echo "{answer}"; exit; }}\n{find} "$@"'
    )
    for step in (lambda: cleaned.store.set_aside(files, TOKEN), lambda: cleaned.store.sweep()):
        with pytest.raises(WheelStoreError) as caught:
            step()
        assert caught.value.fields == {"tool": "find"}
    assert path.exists()


def test_other_names_are_never_swept(cleaned, tmp_path):
    others = [
        cleaned.path / "wheels" / A,
        cleaned.path / "wheels" / ".aside.x",
        cleaned.path / "wheels" / f".{A}.login-1.12",
        cleaned.path / "partial" / f".aside.{A}.login-1.12.345",
        cleaned.path / "builds" / f".aside.{A}.login-1.12.345",
        cleaned.path / "partial" / f"{A}.{'1' * 32}.login-1",
        cleaned.path / f".aside.{A}.login-1.12.345",
        cleaned.path / ".nest-store.login-1.12.345",
        cleaned.path / "other",
    ]
    for path in others:
        path.write_bytes(b"x")
    full = cleaned.path / "partial" / f".checked.{B}.{'2' * 32}"
    full.write_bytes(b"x")
    link = cleaned.path / "wheels" / f".aside.{B}.login-1.12.345"
    link.symlink_to(tmp_path)
    folder = cleaned.path / "lists" / f".{B}.login-1.12"
    folder.mkdir()
    # Nothing that looks like a claim, but isn't one.
    linked = cleaned.path / ".nest-store.login-1.12.7"
    linked.symlink_to(tmp_path)
    folders = [
        cleaned.path / ".nest-store.login-1.12",
        cleaned.path / ".nest-store.login-1.12.x",
        cleaned.path / "x.nest-store.login-1.12.345",
        cleaned.path / "wheels" / ".nest-store.login-1.12.345",
    ]
    for path in folders:
        path.mkdir()
    _days_later(cleaned, 400)
    assert cleaned.store.sweep() == (0, 0, 0)
    assert all(path.exists() for path in [*others, full, link, folder, linked, *folders])


# The store's size -----------------------------------------------------------------

GIB = 1024**3


def _du(node: Node) -> int:
    done = subprocess.run(["du", "-s", "-B1", node.path], capture_output=True, check=True)
    return int(done.stdout.split()[0])


def _walks(node: Node, walk: str = 'real "$@"', listing: str = 'real "$@"') -> Callable[[], str]:
    """Runs `walk` instead of the `find` that walks the store without the flat directories,
    and `listing` instead of the one that lists those, where `$listing` counts from 1.
    `real` is the login node's own `find`. Returns a `w` and an `l` for each."""
    log = node.tools.parent / "walks"
    log.touch()
    node.tool(
        "find",
        f'real() {{ {shutil.which("find", path=SYSTEM)} "$@"; }}\n'
        f'if [[ "$1 $2" == "{node.path} -ignore_readdir_race" ]]; then\n'
        f"printf w >> {log}\n{walk}\n"
        f'elif [[ "$1 $2" == "{node.path}/wheels {node.path}/partial" && "$4" != -maxdepth ]]; then\n'
        f"printf l >> {log}; listing=$(tr -d w < {log} | wc -c)\n{listing}\n"
        'else real "$@"; fi',
    )
    return log.read_text


def _absent() -> Wheel:
    """A wheel the store doesn't have, so that it is measured."""
    return _wheel(b"absent", "absent-1.0-py3-none-any.whl")


def test_the_size_is_what_the_disk_has_and_links_count_once(node):
    wheel = node.serve(_wheel())
    node.download(wheel)
    for job in ("1", "2"):
        (node.path / "builds" / job).mkdir()
        os.link(node.final(wheel), node.path / "builds" / job / wheel.filename)
    (node.path / "wheels" / ".aside.x").write_bytes(b"a" * 50_000)
    (node.path / "partial" / "old.name.node").write_bytes(b"p" * 50_000)
    (node.path / "lists" / "large").write_bytes(b"l" * 50_000)
    (node.path / "builds" / "2" / "copy").write_bytes(DATA)
    # Only the store's own directories are left out of the walk, and nothing at all.
    for place in ("", "builds/wheels", "builds/2/partial", "other/lists", "wheels/deep/er"):
        (node.path / place).mkdir(parents=True, exist_ok=True)
        (node.path / place / "file").write_bytes(b"f" * 50_000)
    with (node.path / "partial" / "sparse").open("wb") as file:
        file.truncate(GIB)
    assert node.store.prepare([_absent()]).used == _du(node)


def test_a_store_that_has_everything_is_not_measured(node):
    wheel = node.serve(_wheel())
    node.download(wheel)
    walks = _walks(node)
    assert node.store.prepare([wheel]).used is None
    assert node.store.prepare([]).used is None
    assert walks() == ""
    used = node.store.prepare([wheel, _absent()]).used
    assert used is not None and used > 0 and walks() == "wl"


def test_files_that_vanish_during_the_walk_do_not_fail_it(node):
    """`find` has read the names and waits, because nobody reads what it prints. Then a
    build ends and removes its directory."""
    node.store.prepare([])
    build = node.path / "builds" / "9"
    build.mkdir()
    for number in range(8000):
        (build / f"{number}").touch()
    walks = _walks(
        node,
        f'set -o pipefail; real "$@" | {{ IFS= read -r line; sleep 1; rm -r {build}; '
        'printf "%s\\n" "$line"; cat; }',
    )
    used = node.store.prepare([_absent()]).used
    assert used is not None and used >= _du(node)
    assert walks() == "wl" and not build.exists()


def test_files_that_vanish_during_a_listing_do_not_fail_it(node):
    node.store.prepare([])
    for number in range(8000):
        (node.path / "partial" / f"{number}").touch()
    walks = _walks(
        node,
        listing='(( listing == 1 )) || { real "$@"; exit; }\n'
        f'set -o pipefail; real "$@" | {{ IFS= read -r line; sleep 1; real {node.path}/partial '
        '-type f -delete; printf "%s\\n" "$line"; cat; }',
    )
    used = node.store.prepare([_absent()]).used
    assert used is not None and used >= _du(node)
    assert walks() == "wll" and list((node.path / "partial").iterdir()) == []


@pytest.mark.parametrize("where", ["builds", "wheels"])
@pytest.mark.parametrize("what", ["directory", "missing start"])
def test_an_error_that_is_no_vanished_file_fails_the_step(node, where, what):
    node.store.prepare([])
    closed = node.path / where / "9"
    closed.mkdir()
    fail = f'shift; real {node.path}/none "$@"'
    if what == "directory":
        closed.chmod(0)
    elif where == "builds":
        _walks(node, fail)
    else:
        _walks(node, listing=fail)
    try:
        with pytest.raises(WheelStoreError) as caught:
            node.store.prepare([_absent()])
        assert (caught.value.reason, caught.value.fields) == ("tool_failed", {"tool": "find"})
    finally:
        closed.chmod(0o700)


def _missed(path: Path) -> str:
    """A listing that doesn't see a file, because it is renamed and gets its name back."""
    return (
        f"mv {path} {path}.x; sleep 0.05; mv {path}.x {path}\n"
        f'real "$@" | grep -v ":$(stat -c %i {path}) "'
    )


@pytest.mark.parametrize("where", ["wheels", "partial", "lists"])
def test_a_listing_that_missed_a_renamed_file_is_done_again(node, where):
    node.store.prepare([])
    path = node.path / where / "file"
    path.write_bytes(DATA)
    walks = _walks(node, listing=f'if (( listing > 1 )); then real "$@"; exit; fi\n{_missed(path)}')
    assert node.store.prepare([_absent()]).used == _du(node)
    assert walks() == "wll"


def test_names_that_change_while_the_builds_are_walked_need_no_second_listing(node):
    """The flat directories are only looked at after that."""
    node.store.prepare([])
    path = node.path / "partial" / "file"
    path.write_bytes(DATA)
    deleted = node.path / "lists" / "file"
    deleted.write_bytes(DATA)
    walks = _walks(node, f'real "$@"; mv {path} {node.path}/wheels/file; rm {deleted}')
    assert node.store.prepare([_absent()]).used == _du(node)
    assert walks() == "wl"


def test_names_that_never_stop_changing_count_too_much_and_not_too_little(node):
    """Every listing misses another file."""
    node.store.prepare([])
    files = [node.path / "wheels" / f"file{n}" for n in range(1, 6)]
    for path in files:
        path.write_bytes(DATA)
    walks = _walks(node, listing=_missed(node.path / "wheels" / "file$listing"))
    assert node.store.prepare([_absent()]).used == _du(node)
    assert walks() == "wlllll"


def test_a_file_deleted_between_two_listings_still_counts(node):
    """Too much for a moment, never too little."""
    node.store.prepare([])
    path = node.path / "wheels" / "file"
    path.write_bytes(DATA)
    blocks = path.stat().st_blocks * 512
    walks = _walks(node, listing=f'real "$@"; status=$?; rm -f {path}; exit $status')
    assert node.store.prepare([_absent()]).used == _du(node) + blocks
    assert walks() == "wll"


@pytest.mark.parametrize("sizes", [(200_000, 0), (0, 200_000)])
def test_of_a_file_whose_size_changes_the_larger_one_counts(node, sizes):
    """A partial file that starts again gets smaller, and keeps its inode."""
    node.store.prepare([])
    path = node.path / "partial" / "file"
    path.write_bytes(b"x" * sizes[0])
    head = f"head -c {sizes[1]} /dev/zero"
    walks = _walks(
        node,
        listing=f'real "$@"\n(( listing > 1 )) || {{ {head} > {path}; touch {path}.x; rm {path}.x; }}',
    )
    used = node.store.prepare([_absent()]).used
    after = path.stat().st_blocks * 512
    path.write_bytes(b"x" * 200_000)
    larger = path.stat().st_blocks * 512
    assert used == _du(node) and walks() == "wll"
    assert after == (larger if sizes[1] else 0)


HALF = int(wheel_store.PREPARE_SECONDS / 2)  # How long the store may be measured.


def _limits(node: Node, body: str) -> Callable[[], list[str]]:
    """Runs `body` instead of `timeout`; `$call` counts from 1, and `real` is the login
    node's own. Returns the options that each call got."""
    log = node.tools.parent / "limits"
    node.tool(
        "timeout",
        f'real() {{ {shutil.which("timeout", path=SYSTEM)} "$@"; }}\n'
        f'echo "$1 $2 $3" >> {log}; call=$(wc -l < {log})\n{body}',
    )
    return lambda: log.read_text().splitlines()


def test_a_store_that_is_too_slow_to_measure_has_no_size(node):
    """The real `timeout` ends the walk, when one second is left."""
    node.store.prepare([])
    passes = node.clock()
    # Before the walk, while the script looks at the names.
    _names(node, "partial", f'real "$@"; {passes(HALF - 1)}')
    find = node.tools / "find"
    names = find.read_text().removesuffix("\n").split("\n", 1)[1]
    # What the walk printed until then is no size. It would end well after half a minute.
    find.write_text(
        f'#!/bin/bash\nif [[ "$1" == {node.path} && "$2" != -maxdepth ]]; then\n'
        f"echo 1:1 8; exec sleep 30\nfi\n{names}\n"
    )
    limits = _limits(node, f'real "$@"; status=$?; {passes(1)}; exit $status')
    state = node.store.prepare([_absent()])
    assert state.used is None and state.present == (False,) and state.free > 0
    assert limits() == ["-k 5 1"]


@pytest.mark.parametrize("listings", [0, 1, 2])
def test_a_size_from_a_single_listing_during_which_names_changed_is_not_known(node, listings):
    """The first listing misses a file, and then the time is over: before the next listing,
    or during it, after a line that must not count."""
    node.store.prepare([])
    path = node.path / "wheels" / "file"
    path.write_bytes(DATA)
    passes = node.clock()
    miss = f'if (( listing > 1 )); then real "$@"; else {_missed(path)}; fi\ntouch {path}.$listing'
    ends = f"{{ echo 1:1 99999; {passes(HALF)}; exit 124; }}"
    walks = _walks(node, listing=miss)
    limits = _limits(node, f'(( call <= {listings} + 1 )) || {ends}; real "$@"; {passes(10)}')
    used = node.store.prepare([_absent()]).used
    assert walks() == "w" + "l" * listings
    assert used == (_du(node) if listings == 2 else None)
    assert limits() == [f"-k 5 {HALF - 10 * n}" for n in range(listings + 2)]


@pytest.mark.parametrize(("seconds", "known"), [(HALF, False), (HALF - 1, True)])
def test_nothing_begins_once_the_time_is_over(node, seconds, known):
    """`timeout 0` would be no limit at all."""
    node.store.prepare([])
    passes = node.clock()
    walks = _walks(node, f'real "$@"; {passes(seconds)}')
    # A slow machine may need more than the one second that the last listing gets.
    limits = _limits(node, 'shift 3; real -k 5 60 "$@"')
    assert (node.store.prepare([_absent()]).used is not None) == known
    assert walks() == ("wl" if known else "w")
    assert limits() == [f"-k 5 {HALF}"] + ["-k 5 1"] * known


@pytest.mark.parametrize("status", [124, 137])
@pytest.mark.parametrize("where", ["walk", "listing"])
def test_a_find_that_ends_early_like_a_timeout_is_a_failure(node, where, status):
    node.store.prepare([])
    _walks(node, **{where: f'real "$@"; exit {status}'})
    assert node.reason(node.store.prepare, [_absent()]) == "tool_failed"


@pytest.mark.parametrize("line", ["canary", "1:2 x", "1:2", "1 2", "a[$(touch hit)]:1 1", ""])
@pytest.mark.parametrize("where", ["walk", "listing"])
def test_a_line_that_is_no_size_is_a_failure(node, where, line):
    node.store.prepare([])
    _walks(node, **{where: f"real \"$@\"; printf '%s\\n' '{line}'; exit 0"})
    if line:
        assert node.reason(node.store.prepare, [_absent()]) == "tool_failed"
    _walks(node, **{where: "exit 0"})
    assert node.reason(node.store.prepare, [_absent()]) == "tool_failed"


def _names(node: Node, where: str, body: str) -> None:
    """Runs `body` when `find` lists the names in a directory; `$look` counts from 1."""
    log = node.tools.parent / "looks"
    node.tool(
        "find",
        f'real() {{ {shutil.which("find", path=SYSTEM)} "$@"; }}\n'
        f'[[ "$1" == {node.path}/{where} && "$2" != -maxdepth ]] || {{ real "$@"; exit; }}\n'
        f"echo x >> {log}; look=$(wc -l < {log})\n{body}",
    )


def test_a_wheel_that_is_renamed_during_the_look_is_there(node):
    wheel = node.serve(_wheel())
    node.download(wheel)
    path = node.final(wheel)
    _names(
        node,
        "wheels",
        f'if (( look == 1 )); then mv {path} {path}.x; real "$@"; mv {path}.x {path}\n'
        'else real "$@"; fi',
    )
    assert node.store.prepare([wheel]).present == (True,)


def test_slow_looks_at_the_names_leave_time_for_the_answer(node):
    wheel = node.serve(_wheel())
    node.download(wheel)
    looks, passes = node.tools.parent / "looks", node.clock()
    _names(node, "wheels", f'real "$@"; touch {node.path}/wheels/x$look; {passes(HALF // 2 + 1)}')
    state = node.store.prepare([wheel, _absent()])
    assert state.present == (True, False) and state.used is None
    assert len(looks.read_text().split()) == 2


def test_a_wheel_that_is_deleted_during_the_look_is_not_there(node):
    wheel = node.serve(_wheel())
    node.download(wheel)
    _names(node, "wheels", f'real "$@"; status=$?; rm -f {node.final(wheel)}; exit $status')
    assert node.store.prepare([wheel]).present == (False,)


def test_prepare_says_how_much_of_each_missing_wheel_is_there(node, tmp_path):
    def wheel(name: str, **changes: Any) -> Wheel:
        return node.serve(_wheel(name.encode() * 1000, f"{name}-1-py3-none-any.whl", **changes))

    stored, part, whole, unsized, none = (wheel(name) for name in ("s", "p", "w", "u", "n"))
    unsized = replace(unsized, size=None)
    large, empty, linked, foreign = (wheel(name) for name in ("l", "e", "k", "f"))
    node.store.prepare([stored])
    node.final(stored).write_bytes(b"s" * 1000)
    node.partial(stored).write_bytes(b"s" * 10)  # The wheel is there already.
    node.partial(part).write_bytes(b"p" * 400)
    node.partial(part, "another-node").write_bytes(b"p" * 999)
    node.partial(replace(part, url=f"https://{HOST}/other.whl")).write_bytes(b"p" * 998)
    node.partial(whole).write_bytes(b"w" * 1000)
    node.partial(unsized).write_bytes(b"u" * 5000)
    node.partial(large).write_bytes(b"l" * 1001)  # `fetch` starts this one again.
    node.partial(empty).touch()
    (tmp_path / "outside").write_bytes(b"k" * 500)
    node.partial(linked).symlink_to(tmp_path / "outside")
    node.partial(foreign).mkdir()
    asked = [none, stored, part, whole, unsized, large, empty, linked, foreign]
    state = node.store.prepare(asked)
    assert state.present == tuple(w is stored for w in asked)
    assert state.partial == (0, 0, 400, 1000, 5000, 0, 0, 0, 0)


def test_the_answer_has_room_for_many_partial_files(node):
    wheels = [_wheel(b"%d" % n, f"p{n}-1-py3-none-any.whl", size=10**12) for n in range(2100)]
    node.store.prepare([])
    for wheel in wheels:
        node.partial(wheel).write_bytes(b"x")
    state = node.store.prepare(wheels)
    assert state.partial == (1,) * 2000 + (0,) * 100


@pytest.mark.parametrize(
    "parts", ["0_5", "2_5", "1_5-1_5", "1_5-9_5", "1", "1_", "_5", "1_5-", "-1_5", "1_5_5", "1_x"]
)
def test_a_wrong_partial_size_is_no_answer(node, monkeypatch, parts):
    def run(command, input, *, timeout=None):
        nonce = input.split(b"\nNONCE=")[1].split(b"\n")[0].decode()
        line = f"nest-wheel-store {nonce} ok used=1 free=1 have=10 parts={parts}\n"
        return CommandResult(0, line.encode())

    monkeypatch.setattr(node.shell, "run", run)
    assert node.reason(node.store.prepare, [_wheel(), _absent()]) == "no_answer"


# Verify ----------------------------------------------------------------------------


@pytest.mark.parametrize("damage", ["hash", "size"])
def test_a_damaged_wheel_is_removed_and_replaced_only_by_a_checked_one(node, damage):
    wheel = node.serve(_wheel())
    node.download(wheel)
    final = node.final(wheel)
    final.chmod(0o600)
    final.write_bytes(b"\xff" + DATA[1:] if damage == "hash" else DATA[:-1])
    # A size is seen at once; a hash only when the wheel is checked.
    assert node.store.prepare([wheel]).present == (damage == "hash",)
    assert node.reason(node.store.verify, wheel) == "damaged"
    assert not final.exists()
    node.download(wheel)
    assert final.read_bytes() == DATA


@pytest.mark.parametrize("change", ["append", "replace", "remove"])
def test_a_file_that_changes_while_it_is_checked_gets_no_final_name(node, change):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    part = node.partial(wheel)
    act = {
        "append": f"chmod u+w {part}; echo x >> {part}",
        "replace": f"cp {part} {part}.new; mv -f {part}.new {part}",
        "remove": f"rm -f {part}",
    }[change]
    node.tool("sha256sum", f'{shutil.which("sha256sum", path=SYSTEM)} "$@"; {act}')
    assert node.reason(node.store.verify, wheel) == "changed"
    assert not node.final(wheel).exists()
    (node.tools / "sha256sum").unlink()
    node.download(wheel)


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("first", ["good", "damaged"])
def test_two_login_nodes_finish_the_same_wheel(node, links, first):
    # `flock` may not work across nodes: the other one finishes between check and name.
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    source = node.path / "other"
    source.write_bytes(DATA if first == "good" else b"\xff" + DATA[1:])
    final = node.final(wheel)
    ln = shutil.which("ln", path=SYSTEM)
    if links:
        node.tool("ln", f'cp {source} {final}; exec {ln} "$@"')
    else:
        node.tool("ln", "exit 1")
        node.tool("mv", f'cp {source} {final}; exec {shutil.which("mv", path=SYSTEM)} "$@"')
    if first == "good":
        assert node.store.verify(wheel) == len(DATA)
        assert not node.partial(wheel).exists()
    else:
        assert node.reason(node.store.verify, wheel) == "changed"
    node.assert_no_bad_wheel()


def test_a_filesystem_without_hard_links_works(node):
    node.tool("ln", "exit 1")
    wheel = node.serve(_wheel())
    node.download(wheel)
    node.store.write_list([wheel])
    assert node.final(wheel).read_bytes() == DATA


def test_a_verify_killed_between_name_and_cleanup_is_finished_by_the_next(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    os.link(node.partial(wheel), node.final(wheel))
    assert node.store.verify(wheel) == len(DATA)
    assert not node.partial(wheel).exists()
    assert node.final(wheel).stat().st_nlink == 1


def test_a_busy_lock_is_its_own_answer(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    with subprocess.Popen(["flock", node.path / "lock", "sleep", "60"]) as holder:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if (node.path / "lock").exists() and subprocess.run(
                ["flock", "-n", node.path / "lock", "true"], check=False
            ).returncode:
                break
            time.sleep(0.02)
        assert node.reason(node.store.fetch, wheel) == "busy"
        assert node.reason(node.store.verify, wheel) == "busy"
        assert node.store.prepare([wheel]).present == (False,)
        subprocess.run(["pkill", "-P", str(holder.pid)], check=False)
        holder.kill()


# Every tool fails in turn ----------------------------------------------------------

USES = {
    "prepare": ["uname", "mkdir", "find", "realpath", "timeout", "df"],
    "fetch": ["uname", "find", "realpath", "flock", "curl"],
    "verify": ["uname", "find", "realpath", "flock", "chmod", "sha256sum", "rm"],
    "list": ["uname", "find", "realpath", "flock", "sha256sum", "rm"],
}


def _step(node: Node, step: str, wheel: Wheel):
    return {
        "prepare": lambda: node.store.prepare([wheel]),
        "fetch": lambda: node.store.fetch(wheel),
        "verify": lambda: node.store.verify(wheel),
        "list": lambda: node.store.write_list([wheel]),
    }[step]


@pytest.mark.parametrize("how", ["exit 1", "exit 127", "kill -KILL $$", "echo canary; exit 0"])
@pytest.mark.parametrize(("step", "tool"), [(s, t) for s, tools in USES.items() for t in tools])
def test_a_failing_tool_is_reported_and_the_next_run_recovers(node, step, tool, how):
    wheel = node.serve(_wheel())
    if step != "prepare":
        node.store.prepare([wheel])
    if step in ("verify", "list"):
        node.store.fetch(wheel)
    node.tool(tool, how) if tool != "curl" else node.tool("curl", how)
    harmless = how.startswith("echo") and tool in ("uname", "flock", "chmod", "rm")
    if (step, tool) == ("verify", "uname") and harmless:
        # Another node's name: that node has no partial file.
        assert node.reason(node.store.verify, wheel) == "missing"
    elif tool == "curl" and how.startswith("kill"):
        # As a slice that was cut off.
        assert node.store.fetch(wheel).gained == 0
    elif harmless:
        _step(node, step, wheel)()
    else:
        with pytest.raises(WheelStoreError) as caught:
            _step(node, step, wheel)()
        assert "canary" not in str(caught.value)
        if tool == "curl" and how in ("exit 1", "exit 127"):
            assert caught.value.reason == "tool_failed"
        elif tool == "curl":
            assert caught.value.fields == {"tool": "curl"}
        else:
            assert caught.value.reason == "tool_failed"
            # `timeout` only runs `find`.
            assert caught.value.fields == {"tool": "find" if tool == "timeout" else tool}
    if node.path.exists() and (node.path / "wheels").exists():
        node.assert_no_bad_wheel()
    shutil.copy(node.tools / tool, node.tools / "unused")
    (node.tools / tool).unlink()
    if tool == "curl":
        port, cert = node.server.server_address[1], node.certificate
        node.tool(
            "curl",
            f'exec {shutil.which("curl", path=SYSTEM)} "$@" --cacert {cert}/cert '
            f"--connect-to {HOST}:443:127.0.0.1:{port}",
        )
    if not node.final(wheel).exists():
        node.download(wheel)
    node.store.write_list([wheel])
    assert node.final(wheel).read_bytes() == DATA


def test_no_name_can_be_given_without_ln_and_mv(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    for name in ("ln", "mv"):
        node.tool(name, "exit 1")
    with pytest.raises(WheelStoreError) as caught:
        node.store.verify(wheel)
    assert caught.value.fields == {"tool": "mv"}
    assert not node.final(wheel).exists()
    (node.tools / "mv").unlink()
    assert node.store.verify(wheel) == len(DATA)


def test_a_full_disk_removes_only_the_partial_file(node):
    done, wheel = node.serve(_wheel(b"done", "a-1-py3-none-any.whl"), b"done"), None
    node.download(done)
    wheel = node.serve(_wheel())
    # As curl ends when it can't write: status 23, some bytes on disk.
    node.tool("curl", f"head -c 9 /dev/zero > {node.partial(wheel)}; printf 200; exit 23")
    assert node.reason(node.store.fetch, wheel) == "store_full"
    assert not node.partial(wheel).exists()
    assert node.final(done).read_bytes() == b"done"


@pytest.mark.parametrize("step", ["fetch", "verify"])
def test_a_step_killed_midway_is_continued(node, step):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    if step == "verify":
        node.store.fetch(wheel)
        node.tool("sha256sum", f"touch {node.tools}/started; exec sleep 60")
    else:
        node.server.mode = "slow"
    errors: list[BaseException] = []

    def run():
        try:
            _step(node, step, wheel)()
        except WheelStoreError as error:
            errors.append(error)

    before = len(node.shell.processes)
    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        part = node.partial(wheel)
        if (node.tools / "started").exists() or (
            step == "fetch" and part.exists() and part.stat().st_size
        ):
            break
        time.sleep(0.02)
    shell = node.shell.processes[before]
    assert shell.returncode is None  # Not reaped, so its PID is still its own.
    os.killpg(shell.pid, signal.SIGKILL)
    thread.join()
    assert [e.reason for e in errors if isinstance(e, WheelStoreError)] == ["no_answer"]
    assert not node.final(wheel).exists()
    (node.tools / "sha256sum").unlink(missing_ok=True)
    node.server.mode = ""
    node.download(wheel)
    assert node.final(wheel).read_bytes() == DATA


# Two runs whose locks disagree about one wheel ----------------------------------------


def _snapshot(path: Path) -> tuple[Any, ...]:
    found = path.stat()
    return path.read_bytes(), found.st_ino, found.st_mtime_ns, found.st_size


OTHER_SIZES = {"larger": len(DATA) + 1, "smaller": 1_000, "none": 0}


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("size", OTHER_SIZES)
def test_a_wrong_size_in_a_lock_never_removes_a_stored_wheel(node, size, links):
    if not links:
        node.tool("ln", "exit 1")
    wheel = node.serve(_wheel())
    other = replace(wheel, size=OTHER_SIZES[size])
    node.download(wheel)
    before, requests = _snapshot(node.final(wheel)), len(node.server.requests)
    for _ in range(2):
        assert node.store.prepare([other, wheel]).present == (False, True)
        fetched = node.store.fetch(other)
        assert (fetched.state, fetched.size, fetched.gained) == ("complete", len(DATA), 0)
        with pytest.raises(WheelStoreError) as caught:
            node.store.verify(other)
        assert (caught.value.reason, caught.value.fields) == ("wrong_size", {})
        assert _snapshot(node.final(wheel)) == before
    assert len(node.server.requests) == requests  # Nothing was downloaded again.
    assert node.store.fetch(wheel).state == "present"
    assert node.store.verify(wheel) == len(DATA)


@pytest.mark.parametrize("size", OTHER_SIZES)
def test_a_damaged_wheel_is_removed_whatever_the_locks_size(node, size):
    wheel = node.serve(_wheel())
    node.download(wheel)
    node.final(wheel).chmod(0o600)
    node.final(wheel).write_bytes(b"\xff" + DATA[1:])
    other = replace(wheel, size=OTHER_SIZES[size])
    assert node.store.fetch(other).state == "complete"
    assert node.reason(node.store.verify, other) == "damaged"
    assert not node.final(wheel).exists()
    node.download(wheel)


def _other_lock(node: Node, wheel: Wheel, how: str) -> Wheel:
    """The same hash with another size, or a URL that serves another file."""
    if how in OTHER_SIZES:
        return replace(wheel, size=OTHER_SIZES[how])
    other = b"y" * {"shorter file": 1_000, "same length": len(DATA), "longer file": 400_000}[how]
    node.server.files["/other.whl"] = other
    return replace(wheel, url=f"https://{HOST}/other.whl")


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("done", ["part", "all"])
@pytest.mark.parametrize("how", [*OTHER_SIZES, "shorter file", "same length", "longer file"])
def test_another_lock_never_touches_a_running_download(node, how, done, links):
    if not links:
        node.tool("ln", "exit 1")
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.server.mode = "cut" if done == "part" else ""
    first = node.store.fetch(wheel)
    assert first.state == ("partial" if done == "part" else "complete")
    node.server.mode = ""
    part = node.partial(wheel)
    before = _snapshot(part)
    other = _other_lock(node, wheel, how)
    for _ in range(3):
        for step in (lambda: node.store.prepare([other]), lambda: node.store.fetch(other)):
            try:
                step()
            except WheelStoreError as error:
                assert error.reason in ("damaged", "too_large")
        assert node.reason(node.store.verify, other) in ("damaged", "missing")
        assert _snapshot(part) == before
    assert not node.final(wheel).exists()
    # The first download goes on where it was.
    second = node.store.fetch(wheel)
    assert (second.state, second.gained) == ("complete", len(DATA) - first.size)
    if done == "part":
        assert node.server.requests[-1] == (f"/{wheel.filename}", f"bytes={first.size}-")
    assert node.store.verify(wheel) == len(DATA)
    assert node.final(wheel).read_bytes() == DATA


def test_verify_removes_only_its_own_partial_file(node):
    wheel = node.serve(_wheel())
    other = _other_lock(node, wheel, "larger")
    node.store.prepare([wheel])
    node.partial(other).write_bytes(DATA[:5_000])
    node.download(wheel)
    assert not node.partial(wheel).exists()
    assert node.partial(other).read_bytes() == DATA[:5_000]
    # Also once the wheel is stored.
    node.store.verify(wheel)
    assert node.partial(other).exists()


def test_the_script_checks_the_names_it_builds_paths_from(node, monkeypatch):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    good = node.store._wheel(wheel)
    assert "URL" not in good  # `verify` has no use for it.
    for change in ({"TAG": "../x"}, {"TAG": ""}, {"TAG": "a" * 31}, {"SHA": "../" + "a" * 61}):
        monkeypatch.setattr(node.store, "_wheel", lambda w, change=change: {**good, **change})
        for step in (node.store.fetch, node.store.verify):
            with pytest.raises(WheelStoreError) as caught:
                step(wheel)
            assert caught.value.fields == {"tool": "bash"}
    assert node.server.requests == []


# Two login nodes repair one file -------------------------------------------------------


class Stored:
    """A wheel or a list with its final name, and the step that checks it."""

    def __init__(self, node: Node, kind: str):
        self.node = node
        self.wheel = node.serve(_wheel())
        node.store.prepare([self.wheel])
        # A lock that says yes to everyone, as on some shared filesystems.
        node.tool("flock", "exit 0")
        self.good, self.path = DATA, node.final(self.wheel)
        if kind == "list":
            self.good = f"{self.wheel.sha256}  {self.wheel.filename}\n".encode()
            self.path = node.path / "lists" / hashlib.sha256(self.good).hexdigest()
        self.kind = kind
        self.bad = b"\xff" + self.good[1:]
        self.path.write_bytes(self.bad)
        self.files = node.path.parent / "files"
        self.files.mkdir()
        (self.files / "good").write_bytes(self.good)
        (self.files / "bad").write_bytes(self.bad)

    def answer(self, node: Node | None = None) -> tuple[str, str | None]:
        """Runs the step, on this node or another one, and returns `ok` or its reason, and
        the tool that failed."""
        store = (node or self.node).store
        try:
            if self.kind == "wheel":
                store.verify(self.wheel)
            else:
                store.write_list([self.wheel])
        except WheelStoreError as error:
            return error.reason, error.fields.get("tool")
        return "ok", None

    def step(self) -> str:
        """Runs the step and returns `ok` or its reason."""
        return self.answer()[0]

    def appears(self, which: str) -> str:
        """Shell: another node gives a file the final name, in one move. Never with this
        node's own `mv`, which a test may have replaced."""
        new, mv = self.files / "new", shutil.which("mv", path=SYSTEM)
        return f"cp {self.files / which} {new}; {mv} -fT {new} {self.path}"

    def after_hash(self, **actions: str) -> None:
        """Does something right after the nth hash: `h1="..."`, or `every="..."`."""
        count = self.files / "count"
        cases = " ".join(
            f"{name[1:]}) {act} ;;" for name, act in actions.items() if name != "every"
        )
        self.node.tool(
            "sha256sum",
            f'{shutil.which("sha256sum", path=SYSTEM)} "$@"; status=$?\n'
            f"echo >> {count}; n=$(wc -l < {count})\n"
            f"case $n in {cases} esac\n{actions.get('every', '')}\nexit $status",
        )

    def private(self) -> list[Path]:
        return [p for p in self.path.parent.iterdir() if p.name.startswith(".")]


@pytest.fixture(params=["wheel", "list"])
def stored(node, request):
    return Stored(node, request.param)


@pytest.fixture(params=["links", "no links"])
def links(node, request):
    if request.param == "no links":
        node.tool("ln", "exit 1")


@pytest.mark.usefixtures("links")
def test_a_good_file_placed_after_the_hash_is_not_deleted(stored):
    inode = (stored.files / "inode").as_posix()
    stored.after_hash(h1=f"{stored.appears('good')}; stat -c %i {stored.path} > {inode}")
    assert stored.step() == "ok"
    assert stored.path.read_bytes() == stored.good
    assert stored.path.stat().st_ino == int(Path(inode).read_text())
    assert stored.private() == []


@pytest.mark.parametrize("damaged", [DATA[:-5], DATA + b"x" * 5], ids=["short", "long"])
@pytest.mark.parametrize("lock", [0, 1, None], ids=["right size", "wrong size", "no size"])
def test_the_size_is_that_of_the_hashed_file(node, damaged, lock):
    stored = Stored(node, "wheel")
    stored.path.write_bytes(damaged)
    # Another node repairs the file between the first look at it and the hash.
    looked = stored.files / "looked"
    node.tool(
        "find",
        f'{shutil.which("find", path=SYSTEM)} "$@"; status=$?\n'
        f'if [[ "$1" == {stored.path} && ! -e {looked} ]]; then\n'
        f"touch {looked}; {stored.appears('good')}\nfi\nexit $status",
    )
    wheel = replace(stored.wheel, size=None if lock is None else len(DATA) + lock)
    if lock:
        assert node.reason(node.store.verify, wheel) == "wrong_size"
    else:
        assert node.store.verify(wheel) == len(DATA)
    assert looked.exists()
    assert stored.path.read_bytes() == DATA and stored.private() == []


def test_a_partial_files_size_is_that_of_the_hashed_file(node):
    wheel = node.serve(_wheel(size=None))
    node.store.prepare([wheel])
    part = node.partial(wheel)
    part.write_bytes(DATA[:-5])
    (node.path / "rest").write_bytes(DATA[-5:])
    # A step whose lock didn't hold writes the end after the first look.
    looked = node.path / "looked"
    node.tool(
        "find",
        f'{shutil.which("find", path=SYSTEM)} "$@"; status=$?\n'
        f'if [[ "$1" == {part} && ! -e {looked} ]]; then\n'
        f"touch {looked}; cat {node.path}/rest >> {part}\nfi\nexit $status",
    )
    assert node.store.verify(wheel) == len(DATA)


@pytest.mark.usefixtures("links")
@pytest.mark.parametrize("again", ["good", "bad"])
def test_a_file_that_appears_again_before_the_restore_is_checked(stored, again):
    stored.after_hash(h1=stored.appears("good"), h2=stored.appears(again))
    assert stored.step() == "ok"
    assert stored.path.read_bytes() == stored.good
    assert stored.private() == []


@pytest.mark.parametrize("record", [None, "", "0", "1", "-5", "text", "other", "session"])
def test_a_tool_kills_only_the_leader_of_its_own_session(node, record):
    body = node.kill_shell()
    if record is not None:
        node.shell.record.write_text(f"{os.getpid() if record == 'other' else record}\n")
    # Its kill only writes down what it would signal. $$ is a session leader here. The
    # marker shares the body's line, so it shows that bash could parse and ran that line.
    script = (
        f'kill() {{ echo "$*"; }}\n'
        f"[[ {shlex.quote(str(record))} != session ]] || echo $$ > {node.shell.record}\n"
        "echo ran >&2; "
    )
    done = subprocess.run(
        ["bash", "-c", script + body],
        capture_output=True,
        text=True,
        check=False,
        start_new_session=True,
    )
    assert done.stderr.startswith("ran\n"), done.stderr
    assert bool(done.stdout) == (record == "session")
    assert (done.returncode == 0) == (record == "session")


@pytest.mark.usefixtures("links")
@pytest.mark.parametrize("replaced", [True, False])
def test_a_kill_after_the_rename_is_recovered_by_the_next_run(stored, replaced):
    if replaced:
        stored.after_hash(h1=stored.appears("good"))
    mv = shutil.which("mv", path=SYSTEM)
    stored.node.tool("mv", f'{mv} "$@"; [[ "$*" != *.aside.* ]] || {stored.node.kill_shell()}')
    assert stored.step() == "no_answer"
    assert stored.node.shell.processes[-1].returncode == -signal.SIGKILL
    assert not stored.path.exists()
    [private] = stored.private()
    assert private.read_bytes() == (stored.good if replaced else stored.bad)
    for name in ("mv", "sha256sum"):
        (stored.node.tools / name).unlink(missing_ok=True)
    # What is left never counts as the file.
    assert stored.node.store.prepare([stored.wheel]).present == (False,)
    if stored.kind == "wheel":
        assert stored.step() == "missing"
        stored.node.download(stored.wheel)
    assert stored.step() == "ok"
    assert stored.path.read_bytes() == stored.good
    assert stored.private() == [private]


def test_a_file_that_another_node_removed_was_not_removed_here(stored):
    stored.after_hash(h1=f"rm -f {stored.path}")
    assert stored.step() == ("missing" if stored.kind == "wheel" else "ok")
    assert stored.private() == []


def test_a_wrong_file_that_comes_back_each_time_ends_the_step(stored):
    stored.after_hash(every=stored.appears("bad"))
    assert stored.step() == "changed"
    assert len((stored.files / "count").read_text()) == 10
    assert stored.private() == []


def test_a_good_copy_is_kept_when_wrong_files_keep_coming(stored):
    stored.after_hash(
        h1=stored.appears("good"), every=f"[ $n = 1 ] || {{ {stored.appears('bad')}; }}"
    )
    assert stored.step() == "changed"
    [private] = stored.private()
    assert private.read_bytes() == stored.good


def test_of_two_good_copies_only_one_is_kept(stored):
    good, bad = stored.appears("good"), stored.appears("bad")
    stored.after_hash(h1=good, h2=bad, h3=good)
    assert stored.step() == "ok"
    assert stored.path.read_bytes() == stored.good
    assert stored.private() == []


def test_a_rename_that_always_fails_is_reported(stored):
    stored.node.tool("mv", "exit 1")
    assert stored.step() == "tool_failed"
    assert stored.path.read_bytes() == stored.bad and stored.private() == []


def test_a_link_that_appears_after_the_hash_is_neither_followed_nor_deleted(stored):
    target = stored.files / "good"
    stored.after_hash(h1=f"ln -sfT {target} {stored.path}")
    assert stored.step() == "unsafe"
    assert stored.path.is_symlink() and stored.path.readlink() == target
    assert target.read_bytes() == stored.good
    assert stored.private() == []


@pytest.mark.parametrize("tool", ["mv", "sha256sum", "ln", "rm"])
@pytest.mark.parametrize("found", ["good", "bad"])
def test_a_tool_that_fails_during_a_repair_leaves_no_wrong_file(stored, tool, found):
    # The tool fails from the first hash on; mv only when it gives the file its name back,
    # which it does on a filesystem without hard links.
    failed = stored.files / "failed"
    stored.after_hash(h1=f"{stored.appears(found)}; touch {failed}")
    fails = f"[[ -e {failed} ]]"
    if tool == "mv":
        stored.node.tool("ln", "exit 1")
        fails += ' && [[ "${@: -1}" != *.aside.* ]]'
    if tool == "sha256sum":
        run = (stored.node.tools / tool).read_text().split("\n", 1)[1]
    else:
        run = f'exec {shutil.which(tool, path=SYSTEM)} "$@"'
    stored.node.tool(tool, f"if {fails}; then exit 1; fi\n{run}")
    outcome = stored.step()
    left = [p.read_bytes() for p in stored.private()]
    if stored.path.exists():
        assert stored.path.read_bytes() == stored.good
    elif found == "good":
        assert stored.good in left
    assert outcome in ("tool_failed", "ok", "missing", "damaged")
    if outcome == "ok":
        assert stored.path.read_bytes() == stored.good
    if outcome == "damaged":
        assert found == "bad" and not stored.path.exists()


def _wait(path: Path) -> str:
    """Shell: waits until the file is there, for at most half a minute. Never with a node's
    own `sleep`, which shows that the step itself waits."""
    sleep = shutil.which("sleep", path=SYSTEM)
    return f"for _ in {{1..3000}}; do [[ ! -e {path} ]] || break; {sleep} 0.01; done"


def _hold(gate: Path, seconds: float = 120) -> str:
    """Shell for a fake program: waits until `gate` exists. If its folder is gone, or after
    `seconds`, which is longer than any test needs, the program ends with an error. So
    nothing is left running, however the test ends."""
    sleep = shutil.which("sleep", path=SYSTEM)
    return (
        f"for (( tries = {round(seconds / 0.05)}; ; tries-- )); do\n"
        f"[[ ! -e {gate} ]] || break\n"
        f"[[ -d {gate.parent} ]] && (( tries > 0 )) || exit 1\n"
        f"{sleep} 0.05\ndone"
    )


@pytest.mark.parametrize("end", ["gate", "folder", "time"])
def test_a_held_fake_always_ends(tmp_path, end):
    """Only an open gate lets it go on."""
    folder = tmp_path / "folder"
    folder.mkdir()
    script = f"echo waits\n{_hold(folder / 'gate', 0.2 if end == 'time' else 60)}\necho went on"
    with subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE, text=True) as fake:
        assert fake.stdout is not None and fake.stdout.readline() == "waits\n"
        if end == "gate":
            (folder / "gate").touch()
        elif end == "folder":
            folder.rmdir()
        try:
            stdout, _ = fake.communicate(timeout=20)
        finally:
            fake.kill()
    assert (fake.returncode, stdout) == ((0, "went on\n") if end == "gate" else (1, ""))


def _wait_for(path: Path) -> None:
    end = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < end, f"{path.name} never came"
        time.sleep(0.01)


def _placing(node: Node) -> str:
    """The tool that gives a file its final name."""
    return "mv" if (node.tools / "ln").exists() else "ln"


def _wait_seconds(monkeypatch, node: Node, seconds: int) -> None:
    """Half of a step's time is for waiting, so a step gets twice as much."""
    monkeypatch.setattr(wheel_store, "VERIFY_SECONDS", 2.0 * seconds)
    monkeypatch.setattr(node.shell, "timeout", 2.0 * seconds)


def _taken_when_placed(stored: Stored) -> Path:
    """Another node takes the file aside as soon as this one has placed it. Returns where
    it is then."""
    tool, taken = _placing(stored.node), stored.files / "taken"
    stored.node.tool(
        tool,
        f'{shutil.which(tool, path=SYSTEM)} "$@"; status=$?\n'
        f'if [[ "${{@: -1}}" == "{stored.path}" && ! -e {taken} ]]; then\n'
        f"/usr/bin/mv -T {stored.path} {taken}\nfi\nexit $status",
    )
    if stored.kind == "wheel":
        stored.node.partial(stored.wheel).write_bytes(DATA)
    return taken


@pytest.mark.usefixtures("links")
@pytest.mark.parametrize("killed", [False, True])
def test_a_placed_file_that_is_taken_aside_is_waited_for(stored, other, monkeypatch, killed):
    """The other node hashed the wrong file, and renames the good one that replaced it. It
    puts it back, or is killed before that."""
    node, files = stored.node, stored.files
    hashed, placed, aside, waits, back = (
        files / name for name in ("hashed", "placed", "aside", "waits", "back")
    )
    tool = _placing(node)
    if tool == "mv":
        shutil.copy(node.tools / "ln", other.tools / "ln")
    # This node goes on after placing its file only when the other one has taken it.
    node.tool(
        tool,
        f'{shutil.which(tool, path=SYSTEM)} "$@"; status=$?\n'
        f'if [[ "${{@: -1}}" == "{stored.path}" ]]; then touch {placed}; {_wait(aside)}; fi\n'
        "exit $status",
    )
    node.tool("sleep", f'echo >> {waits}; exec {shutil.which("sleep", path=SYSTEM)} "$@"')
    other.tool(
        "sha256sum",
        f'{shutil.which("sha256sum", path=SYSTEM)} "$@"; status=$?\n'
        f"if [[ ! -e {hashed} ]]; then touch {hashed}; {_wait(placed)}; fi\nexit $status",
    )
    # And the other one looks at what it took only when this node waits for it.
    other.tool(
        "mv",
        f'{shutil.which("mv", path=SYSTEM)} "$@"; status=$?\n'
        f'if [[ "${{@: -1}}" == *.aside.* ]]; then touch {aside}; {_wait(back)}; fi\n'
        "exit $status",
    )
    if killed:
        _wait_seconds(monkeypatch, node, 15)
    if stored.kind == "wheel":
        node.partial(stored.wheel).write_bytes(DATA)
    answers: dict[str, tuple[str, str | None]] = {}

    def run(name: str, one: Node) -> None:
        answers[name] = stored.answer(one)

    first = threading.Thread(target=run, args=("first", other))
    second = threading.Thread(target=run, args=("second", node))
    started = ended = time.monotonic()
    first.start()
    try:
        _wait_for(hashed)
        started = time.monotonic()
        second.start()
        while second.is_alive() and not waits.exists():
            time.sleep(0.01)
        assert "second" not in answers, f"{answers} while the name was empty"
        assert aside.exists() and not stored.path.exists()
        if killed:
            # The step's own process group, which this test started and which still runs.
            step = other.shell.processes[-1]
            assert step.returncode is None
            os.killpg(step.pid, signal.SIGKILL)
            second.join()
            ended = time.monotonic()
    finally:
        back.touch()
        first.join()
        if second.ident is not None:
            second.join()
    if not killed:
        assert answers == {"first": ("ok", None), "second": ("ok", None)}
        assert stored.path.read_bytes() == stored.good and stored.private() == []
        return
    assert answers == {
        "first": ("no_answer", None),
        "second": ("tool_failed", "finalname"),
    }
    # It waited until its 15 seconds were over (bash may count the first one too early) and
    # no longer: each nap takes a fifth of a second or more. A slow machine only makes the
    # time longer and the naps fewer.
    assert ended - started > 14
    assert len(waits.read_text()) <= 15 * 5 + 1
    monkeypatch.undo()
    # The good file is left under a name that never counts, and the next run gets another.
    assert not stored.path.exists()
    [private] = stored.private()
    assert private.read_bytes() == stored.good
    for name in ("mv", "ln"):
        (node.tools / name).unlink(missing_ok=True)
    if stored.kind == "wheel":
        assert node.store.prepare([stored.wheel]).present == (False,)
        assert stored.answer() == ("missing", None)
        node.download(stored.wheel)
    assert stored.answer() == ("ok", None)
    assert stored.path.read_bytes() == stored.good and stored.private() == [private]


@pytest.mark.usefixtures("links")
def test_a_file_that_comes_back_within_the_time_is_waited_for(stored, monkeypatch):
    """The other node needs four seconds, and this step may wait for much longer."""
    _wait_seconds(monkeypatch, stored.node, 100)
    taken, naps = _taken_when_placed(stored), stored.files / "naps"
    # Nothing is back after the first nap, so the step has to decide to go on waiting.
    stored.node.tool(
        "sleep",
        f"echo >> {naps}; if [[ $(wc -l < {naps}) == 1 ]]; then\n"
        f"exec {shutil.which('sleep', path=SYSTEM)} 4\nfi\n/usr/bin/mv -T {taken} {stored.path}",
    )
    assert stored.answer() == ("ok", None)
    assert len(naps.read_text()) == 2
    assert stored.path.read_bytes() == stored.good and stored.private() == []


@pytest.mark.usefixtures("links")
def test_all_of_a_step_counts_towards_its_time_to_wait(stored, monkeypatch):
    """The first hash alone needs longer than this step may wait, so it doesn't wait."""
    _wait_seconds(monkeypatch, stored.node, 2)
    sleep = shutil.which("sleep", path=SYSTEM)
    stored.after_hash(h1=f"{sleep} 4")
    taken, waits = _taken_when_placed(stored), stored.files / "waits"
    stored.node.tool("sleep", f'touch {waits}; exec {sleep} "$@"')
    assert stored.answer() == ("tool_failed", "finalname")
    assert not waits.exists()
    assert taken.read_bytes() == stored.good and not stored.path.exists()


@pytest.mark.usefixtures("links")
def test_a_dangling_link_that_appears_during_the_wait_is_refused_at_once(stored, monkeypatch):
    _wait_seconds(monkeypatch, stored.node, 100)
    taken, naps, link = _taken_when_placed(stored), stored.files / "naps", stored.files / "nothing"
    ln = shutil.which("ln", path=SYSTEM)
    # A second nap would end the wait with a good file.
    stored.node.tool(
        "sleep",
        f"echo >> {naps}; [[ -L {stored.path} ]] || exec {ln} -sT {link} {stored.path}\n"
        f"exec /usr/bin/mv -fT {taken} {stored.path}",
    )
    assert stored.answer() == ("unsafe", None)
    assert len(naps.read_text()) == 1
    assert stored.path.readlink() == link and not link.exists()
    assert taken.read_bytes() == stored.good and stored.private() == []


@pytest.mark.usefixtures("links")
@pytest.mark.parametrize("which", ["good", "bad"])
@pytest.mark.parametrize("at_once", [True, False])
def test_another_file_under_the_name_is_hashed_before_it_counts(stored, which, at_once):
    """The placed file is taken aside, and another node's file has the name instead."""
    node, taken, hashes = stored.node, stored.files / "taken", stored.files / "hashes"
    tool = _placing(node)
    appears = stored.appears(which)
    node.tool(
        tool,
        f'{shutil.which(tool, path=SYSTEM)} "$@"; status=$?\n'
        f'if [[ "${{@: -1}}" == "{stored.path}" && ! -e {taken} ]]; then\n'
        f"/usr/bin/mv -T {stored.path} {taken}; echo > {hashes}\n"
        f"{appears if at_once else ':'}\nfi\nexit $status",
    )
    node.tool("sleep", f"[[ -e {stored.path} ]] || {{ {appears}; }}")
    node.tool(
        "sha256sum",
        f"[[ ! -e {hashes} ]] || echo >> {hashes}\n"
        f'exec {shutil.which("sha256sum", path=SYSTEM)} "$@"',
    )
    if stored.kind == "wheel":
        node.partial(stored.wheel).write_bytes(DATA)
    assert stored.answer() == ("ok" if which == "good" else "changed", None)
    assert len(hashes.read_text()) > 1
    assert taken.read_bytes() == stored.good
    if which == "good":
        assert stored.path.read_bytes() == stored.good
    else:
        assert not stored.path.exists()
    assert stored.private() == []


@pytest.mark.parametrize("differs", ["inode", "size", "time"])
def test_a_file_that_differs_in_one_thing_is_not_the_placed_one(stored, differs):
    """The wrong file under the name shares all but one of the inode, size and modification
    time with the placed one. A new file can get the inode of a file that is gone."""
    path, wrong = stored.path, stored.files / "wrong"
    wrong.write_bytes(stored.bad + (b"x" if differs == "size" else b""))
    ln, mv = (shutil.which(name, path=SYSTEM) for name in ("ln", "mv"))
    if differs == "inode":
        change = f"touch -r {path} {wrong}; {mv} -fT {wrong} {path}"
    else:
        change = f"touch -r {path} {path}.time; chmod u+w {path}; cat {wrong} > {path}; "
        change += f"touch -r {path}.time {path}" if differs == "size" else f"touch -d @1 {path}"
        change += f"; rm {path}.time"
    stored.node.tool(
        "ln",
        f'{ln} "$@"; status=$?\n'
        f'if [[ $status == 0 && "${{@: -1}}" == "{path}" ]]; then {change}; fi\nexit $status',
    )
    if stored.kind == "wheel":
        stored.node.partial(stored.wheel).write_bytes(DATA)
    # Found damaged and taken away, and never `ok`.
    assert stored.answer() == ("changed", None)
    assert not path.exists() and stored.private() == []


def test_half_of_a_steps_time_is_for_waiting(node):
    scripts, run = [], node.shell.run

    def note(command, input=None, *, timeout=None):
        scripts.append(((input or b"").decode(), timeout))
        return run(command, input, timeout=timeout)

    node.shell.run = note
    node.store.prepare([_wheel()])
    [(script, timeout)] = scripts
    assert f"\nWAIT_SECONDS={int((timeout or node.shell.timeout) / 2)}\n" in script


@pytest.mark.usefixtures("links")
@pytest.mark.parametrize("removed", [False, True])
def test_a_good_copy_that_is_lost_again_is_not_missing(stored, removed):
    """A good file that this step took aside goes back, is taken aside by another node, and
    is taken again between the wait and the next look. Also after a wrong file was removed."""
    node, taken, back = stored.node, stored.files / "taken", stored.files / "back"
    good, bad = stored.appears("good"), stored.appears("bad")
    if removed:
        stored.after_hash(h2=bad, h3=good)
    else:
        stored.after_hash(h1=good)
    tool = _placing(node)
    node.tool(
        tool,
        f'{shutil.which(tool, path=SYSTEM)} "$@"; status=$?\n'
        f'if [[ "${{@: -1}}" == "{stored.path}" && ! -e {taken} ]]; then\n'
        f"/usr/bin/mv -T {stored.path} {taken}\nfi\nexit $status",
    )
    node.tool("sleep", f"[[ -e {back} ]] || {{ {good}; touch {back}; }}")
    node.tool(
        "find",
        f'if [[ "$1" == "{stored.path}" && -e {back} ]]; then rm -f {stored.path}; fi\n'
        f'exec {shutil.which("find", path=SYSTEM)} "$@"',
    )
    assert stored.answer() == ("changed", None)
    assert back.exists() and taken.read_bytes() == stored.good
    assert not stored.path.exists() and stored.private() == []


def test_a_file_that_appears_at_the_last_try_is_checked(stored):
    """The rename moves nothing five times, and the last time because another node's file
    has the name by then."""
    calls = stored.files / "calls"
    stored.node.tool("ln", "exit 1")
    stored.node.tool(
        "mv",
        f'[[ "${{@: -1}}" == "{stored.path}" ]] || exec {shutil.which("mv", path=SYSTEM)} "$@"\n'
        f"echo >> {calls}; [[ $(wc -l < {calls}) != 5 ]] || {{ {stored.appears('good')}; }}\n"
        "exit 1",
    )
    if stored.kind == "wheel":
        stored.node.partial(stored.wheel).write_bytes(DATA)
    assert stored.answer() == ("ok", None)
    assert len(calls.read_text()) == 5
    assert stored.path.read_bytes() == stored.good and stored.private() == []


@pytest.mark.parametrize("tool", ["ln", "mv"])
def test_a_name_that_is_taken_and_free_again_is_tried_again(stored, tool):
    """Another node's file is there when this one is placed, and is taken aside before this
    step looks at it."""
    seen, taken = stored.files / "seen", stored.files / "taken"
    if tool == "mv":
        stored.node.tool("ln", "exit 1")
    real = shutil.which(tool, path=SYSTEM)
    stored.node.tool(
        tool,
        f'if [[ "${{@: -1}}" != "{stored.path}" || -e {seen} ]]; then exec {real} "$@"; fi\n'
        f'touch {seen}; {stored.appears("good")}\n{real} "$@"; status=$?\n'
        f"/usr/bin/mv -fT {stored.path} {taken}\nexit $status",
    )
    if stored.kind == "wheel":
        stored.node.partial(stored.wheel).write_bytes(DATA)
    assert stored.answer() == ("ok", None)
    assert taken.read_bytes() == stored.good
    assert stored.path.read_bytes() == stored.good and stored.private() == []


@pytest.mark.parametrize("tool", ["find", "sha256sum"])
def test_a_file_that_is_gone_only_for_the_tool_is_looked_at_again(stored, tool):
    """Another node takes the file away before the tool sees it, and a good one is there
    when the step looks why the tool failed. For the hash the tool fails by itself, as it
    does when a network filesystem loses the file while it is read: bash opens the file
    before the tool starts, so no tool can stand between the two looks."""
    seen = stored.files / "seen"
    real = shutil.which(tool, path=SYSTEM)
    this = f'"$1" == "{stored.path}"' if tool == "find" else "1 == 1"
    fails = f'{real} "$@"; status=$?' if tool == "find" else "status=1"
    stored.node.tool(
        tool,
        f'if [[ -e {seen} || ! ( {this} ) ]]; then exec {real} "$@"; fi\n'
        f"touch {seen}; rm -f {stored.path}\n{fails}\n{stored.appears('good')}\nexit $status",
    )
    assert stored.answer() == ("ok", None)
    assert seen.exists()
    assert stored.path.read_bytes() == stored.good and stored.private() == []


@pytest.mark.parametrize("tool", ["find", "sha256sum"])
def test_a_look_that_always_fails_is_reported(stored, tool):
    calls = stored.files / "calls"
    this = f'"$1" == "{stored.path}"' if tool == "find" else "1 == 1"
    stored.node.tool(
        tool,
        f"if [[ {this} ]]; then echo >> {calls}; exit 1; fi\n"
        f'exec {shutil.which(tool, path=SYSTEM)} "$@"',
    )
    assert stored.answer() == ("tool_failed", tool)
    assert len(calls.read_text()) == 5
    assert stored.path.read_bytes() == stored.bad and stored.private() == []


@pytest.mark.parametrize("how", ["exit 1", "exit 0"], ids=["fails", "moves nothing"])
@pytest.mark.parametrize("found", ["bad", "good"])
def test_a_file_that_can_never_be_placed_is_reported(stored, how, found):
    """Whether it is new, or a good one that was taken aside."""
    calls = stored.files / "calls"
    if found == "good":
        stored.after_hash(h1=stored.appears("good"))
    if stored.kind == "wheel":
        stored.node.partial(stored.wheel).write_bytes(DATA)
    stored.node.tool("ln", "exit 1")
    stored.node.tool(
        "mv",
        f'if [[ "$1" == -nT && "${{@: -1}}" == "{stored.path}" ]]; then\n'
        f"echo >> {calls}; {how}\nfi\n"
        f'exec {shutil.which("mv", path=SYSTEM)} "$@"',
    )
    assert stored.answer() == ("tool_failed", "mv")
    assert len(calls.read_text()) <= 5
    # Nothing has the final name, and what there was is kept.
    assert not stored.path.exists()
    left = stored.private()
    if stored.kind == "wheel" and found == "bad":
        assert left == [] and stored.node.partial(stored.wheel).read_bytes() == DATA
    else:
        assert [p.read_bytes() for p in left] == [stored.good]


@pytest.mark.usefixtures("links")
@pytest.mark.parametrize("then", ["is taken again", "can't go back"])
def test_a_link_that_goes_back_is_refused_without_a_wait(stored, then):
    """What isn't a regular file goes back as it was, and nothing waits for it."""
    node, taken, waits = stored.node, stored.files / "taken", stored.files / "waits"
    link = stored.files / "nothing"
    real_ln = shutil.which("ln", path=SYSTEM)
    stored.after_hash(h1=f"{real_ln} -sfT {link} {stored.path}")
    tool = _placing(node)
    if then == "is taken again":
        does = (
            f'{shutil.which(tool, path=SYSTEM)} "$@"; status=$?\n'
            f"/usr/bin/mv -T {stored.path} {taken}\nexit $status"
        )
    else:
        does = "exit 1"
        node.tool("ln", "exit 1")
        tool = "mv"
    node.tool(
        tool,
        f'if [[ "${{@: -1}}" == "{stored.path}" ]]; then\n{does}\nfi\n'
        f'exec {shutil.which(tool, path=SYSTEM)} "$@"',
    )
    node.tool("sleep", f"touch {waits}")
    assert stored.answer() == ("unsafe", None)
    assert not waits.exists()
    left = [taken] if then == "is taken again" else stored.private()
    assert [p.readlink() for p in left if p.is_symlink()] == [link]


@pytest.mark.usefixtures("links")
@pytest.mark.parametrize("kind", ["link", "pipe"])
def test_what_goes_back_never_replaces_another_nodes_file(stored, kind):
    """The name got something that isn't a regular file after the hash. When that was taken
    aside, another node placed a good file."""
    link, new = stored.files / "nothing", stored.files / "unsafe"
    ln, mv = (shutil.which(name, path=SYSTEM) for name in ("ln", "mv"))
    make = f"{ln} -sT {link} {new}" if kind == "link" else f"mkfifo {new}"
    stored.after_hash(h1=f"{make}; {mv} -fT {new} {stored.path}")
    stored.node.tool(
        "mv",
        f'{mv} "$@"; status=$?\n'
        f'if [[ "${{@: -1}}" == *.aside.* ]]; then {stored.appears("good")}; fi\nexit $status',
    )
    assert stored.answer() == ("unsafe", None)
    # Not opened before it is known to be a regular file: a pipe would block.
    assert stored.path.is_file() and not stored.path.is_symlink()
    assert stored.path.read_bytes() == stored.good
    [private] = stored.private()
    assert private.readlink() == link if kind == "link" else private.is_fifo()


@pytest.mark.usefixtures("links")
@pytest.mark.parametrize("both", [True, False])
def test_two_real_processes_repair_the_same_file(stored, tmp_path, certificate, server, both):
    node, wheel = stored.node, stored.wheel
    root = tmp_path / "second"
    root.mkdir()
    other = Node(root, certificate, server)
    other.path = node.path
    other.store = WheelStore(
        other.shell, str(node.path), str(node.work), PLATFORM, tools=f"{other.tools}:{SYSTEM}"
    )
    for name in ("flock", "ln"):
        if (node.tools / name).exists():
            shutil.copy(node.tools / name, other.tools / name)
    other.tool("uname", "echo other-node")
    sha256sum = shutil.which("sha256sum", path=SYSTEM)
    for one in (node, other):
        # Shifts the two against each other, differently each time.
        pause = 'sleep "0.0$((RANDOM % 4))"'
        one.tool("sha256sum", f'{pause}; {sha256sum} "$@"; status=$?; {pause}; exit $status')
    repaired = 0
    for _ in range(25):
        stored.path.unlink(missing_ok=True)
        stored.path.write_bytes(stored.bad)
        node.partial(wheel).write_bytes(DATA)
        if both:
            node.partial(wheel, "other-node").write_bytes(DATA)
        results: dict[str, str] = {}

        def run(name: str, one: Node, results=results) -> None:
            try:
                if stored.kind == "wheel":
                    one.store.verify(wheel)
                else:
                    one.store.write_list([wheel])
                results[name] = "ok"
            except WheelStoreError as error:
                results[name] = error.reason

        threads = [
            threading.Thread(target=run, args=(name, one))
            for name, one in (("first", node), ("second", other))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert set(results.values()) <= {"ok", "changed", "missing", "damaged"}, results
        if "ok" in results.values():
            repaired += 1
            assert stored.path.read_bytes() == stored.good, results
        assert not stored.path.exists() or stored.path.read_bytes() == stored.good
        assert stored.private() == []
    assert repaired >= 20


# The name of a login node ------------------------------------------------------------------

MACHINES = "0123456789abcdef" * 2, "fedcba9876543210" * 2


def _machine(node: Node, text: str | bytes) -> str:
    """Gives the node a machine ID. Returns what follows the node's name."""
    path = node.tools.parent / "machine-id"
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    node.shell.machine_id = str(path)
    return hashlib.sha256(path.read_bytes().strip()).hexdigest()[:8]


@pytest.fixture
def twin(other):
    """The other login node, with the same name as the first one."""
    (other.tools / "uname").unlink()
    return other


def test_two_nodes_with_one_name_never_share_a_partial_file(node, twin):
    wheel = node.serve(_wheel())
    name = node.partial(wheel).name.rpartition(".")[2]
    mine, theirs = (
        node.partial(wheel, f"{name[:55]}-{_machine(one, f'{id}\n')}")
        for one, id in zip((node, twin), MACHINES, strict=True)
    )
    node.store.prepare([wheel])
    node.server.mode = "cut"
    first = node.store.fetch(wheel)
    assert [p.name for p in (node.path / "partial").iterdir()] == [mine.name]
    # It neither counts nor continues the other one's file.
    assert twin.store.prepare([wheel]).partial == (0,)
    second = twin.store.fetch(wheel)
    assert second.gained == second.size > 0 and node.server.requests[-1][1] is None
    assert (mine.stat().st_size, theirs.stat().st_size) == (first.size, second.size)
    # The same name and ID continue it.
    assert node.store.prepare([wheel]).partial == (first.size,)
    node.server.mode = ""
    assert node.store.fetch(wheel).gained == len(DATA) - first.size
    assert node.server.requests[-1][1] == f"bytes={first.size}-"
    assert node.store.verify(wheel) == len(DATA)
    assert not mine.exists() and theirs.stat().st_size == second.size


def test_a_machine_id_is_never_shown(node):
    wheel = node.serve(_wheel())
    _machine(node, f"{MACHINES[0]}\n")
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    names = " ".join(str(path) for path in node.path.rglob("*"))
    assert MACHINES[0] not in names and MACHINES[0][:8] not in names


@pytest.mark.parametrize(
    "text",
    ["", "\n", "uninitialized\n", MACHINES[0][:31], MACHINES[0] + "0\n", MACHINES[0] + " \n"]
    + ["g" * 32, f"\n{MACHINES[0]}\n", b"\xff" * 32, "0" * 100_000],
)
def test_a_node_without_a_usable_machine_id_has_only_its_name(node, text):
    wheel = node.serve(_wheel())
    _machine(node, text)
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    assert node.partial(wheel).exists()


@pytest.mark.parametrize("what", ["missing", "unreadable", "directory", "fifo", "link", "device"])
def test_a_machine_id_that_cannot_be_read_blocks_nothing(node, tmp_path, what):
    wheel = node.serve(_wheel())
    _machine(node, MACHINES[0])
    path = Path(node.shell.machine_id)
    if what == "unreadable":
        path.chmod(0)
    else:
        path.unlink()
    if what == "directory":
        path.mkdir()
    elif what == "fifo":
        os.mkfifo(path)
    elif what == "link":
        os.mkfifo(tmp_path / "pipe")
        path.symlink_to(tmp_path / "pipe")
    elif what == "device":
        path.symlink_to("/dev/zero")
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    assert node.partial(wheel).exists()


@pytest.mark.parametrize("text", [MACHINES[0], f"{MACHINES[0]}\n", f"{MACHINES[0]}\nmore\n"])
def test_a_machine_id_may_end_with_its_file(node, text):
    wheel = node.serve(_wheel())
    _machine(node, text)
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    assert not node.partial(wheel).exists()


def test_a_failing_hash_of_the_machine_id_is_reported(node):
    """Otherwise the node would have another name for one step."""
    _machine(node, MACHINES[0])
    for how in ("exit 1", "kill -KILL $$", "echo canary", "exit 0"):
        node.tool("sha256sum", how)
        with pytest.raises(WheelStoreError) as caught:
            node.store.prepare([])
        assert caught.value.fields == {"tool": "sha256sum"}


@pytest.mark.parametrize("length", [1, 54, 55, 56, 64, 100])
def test_a_long_node_name_keeps_its_hash_and_is_known_to_the_cleanup(node, length):
    wheel = node.serve(_wheel())
    node.tool("uname", f"echo {'n' * length}")
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    old = node.partial(wheel, "n" * length)
    name = f"{'n' * min(length, 55)}-{_machine(node, MACHINES[0])}"
    assert len(name) <= 64
    new = node.partial(wheel, name)
    node.store.fetch(wheel)
    # Files with only the node's name, as nodes without an ID have, are known too.
    found = node.store.survey("partial")
    assert {file.path for file in found.files} == {_below(node, old), _below(node, new)}
    assert found.other == 0
    # What a check killed at the right moment leaves.
    node.final(wheel).write_bytes(b"wrong")
    node.tool("rm", node.kill_shell())
    assert node.reason(node.store.verify, wheel) == "no_answer"
    (node.tools / "rm").unlink()
    [left] = (node.path / "wheels").glob(".aside.*")
    assert f".{name}." in left.name
    unfinished = node.path / "lists" / f".{A}.{name}.12"
    unfinished.touch()
    _days_later(node, 2)
    size = _disk(left)
    assert node.store.sweep() == (2, size, 0)
    assert not left.exists() and not unfinished.exists() and old.exists() and new.exists()


# A stored wheel that must be checked again -----------------------------------------------

ID, OTHER_ID = "1" * 32, "2" * 32


def _receipt(node: Node, wheel: Wheel, check: str = ID) -> Path:
    return node.path / "partial" / f".checked.{wheel.sha256}.{check}"


def _receipts(node: Node) -> list[str]:
    return sorted(p.name for p in (node.path / "partial").glob(".checked.*"))


def _hashes(node: Node, before: str = "") -> Callable[[], int]:
    """Counts the node's hashes from now on, each after the shell text `before`."""
    count = node.tools / "hashes"
    count.write_text("")
    real = shutil.which("sha256sum", path=SYSTEM)
    node.tool("sha256sum", f'echo >> {count}\n{before}\nexec {real} "$@"')
    return lambda: len(count.read_text())


@pytest.fixture
def other(node, tmp_path, certificate, server):
    """Another login node with the same store, where `flock` sees no other node's lock."""
    root = tmp_path / "second"
    root.mkdir()
    other = Node(root, certificate, server)
    other.path = node.path
    other.store = WheelStore(
        other.shell, str(node.path), str(node.work), PLATFORM, tools=f"{other.tools}:{SYSTEM}"
    )
    other.tool("uname", "echo other-node")
    for one in (node, other):
        one.tool("flock", "exit 0")
    return other


@pytest.mark.parametrize("size", [len(DATA), None, 5, len(DATA) + 5])
def test_asking_for_a_check_again_answers_the_same_without_hashing(node, size):
    wheel = node.serve(_wheel())
    node.download(wheel)
    asked, hashes = replace(wheel, size=size), _hashes(node)

    def verify(check: str | None) -> str | int:
        try:
            return node.store.verify(asked, check=check)
        except WheelStoreError as error:
            return error.reason

    expected = len(DATA) if size in (None, len(DATA)) else "wrong_size"
    assert [verify(ID), hashes(), _receipts(node)] == [expected, 1, [_receipt(node, wheel).name]]
    assert [verify(ID), hashes()] == [expected, 1]
    # Only the same check.
    assert [verify(OTHER_ID), hashes()] == [expected, 2]
    assert [verify(None), hashes()] == [expected, 3]
    assert len(_receipts(node)) == 2
    assert node.final(wheel).read_bytes() == DATA


def test_only_a_check_of_the_final_file_leaves_a_receipt(node):
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    hashes = _hashes(node)
    assert node.store.verify(wheel, check=ID) == len(DATA)  # It places its own file.
    assert _receipts(node) == []
    assert node.store.verify(wheel) == len(DATA)  # Not asked for.
    assert _receipts(node) == []
    assert node.store.verify(wheel, check=ID) == len(DATA)
    assert _receipts(node) == [_receipt(node, wheel).name] and hashes() == 3


@pytest.mark.parametrize("theirs", ["good", "bad"])
def test_when_another_node_was_first_its_file_is_what_counts(node, theirs):
    stored = Stored(node, "wheel")
    stored.path.unlink()
    node.partial(stored.wheel).write_bytes(DATA)
    stored.after_hash(h1=stored.appears(theirs))
    if theirs == "good":
        assert node.store.verify(stored.wheel, check=ID) == len(DATA)
        assert _receipts(node) == [_receipt(node, stored.wheel).name]
    else:
        assert node.reason(lambda: node.store.verify(stored.wheel, check=ID)) == "changed"
        assert _receipts(node) == []


@pytest.mark.usefixtures("links")
def test_a_file_that_got_its_name_back_leaves_no_receipt(node):
    """It was hashed under a private name."""
    stored = Stored(node, "wheel")
    stored.after_hash(h1=stored.appears("good"))
    assert node.store.verify(stored.wheel, check=ID) == len(DATA)
    assert _receipts(node) == []


@pytest.mark.parametrize("found", ["damaged", "missing"])
def test_a_file_from_an_older_check_does_not_count_as_checked(node, other, found):
    """The other node has hashed its own file and stops just before it gives it the final
    name. A check that begins now gets no `ok` from that file's presence."""
    wheel = node.serve(_wheel())
    node.download(wheel)
    assert node.store.verify(wheel, check=OTHER_ID) == len(DATA)
    node.final(wheel).unlink()
    other.partial(wheel, "other-node").write_bytes(DATA)
    hashed, go = other.tools / "hashed", other.tools / "go"
    real = shutil.which("ln", path=SYSTEM)
    other.tool("ln", f'touch {hashed}\n{_hold(go)}\nexec {real} "$@"')
    results: list[int] = []
    older = threading.Thread(target=lambda: results.append(other.store.verify(wheel, check=None)))
    older.start()
    deadline = time.monotonic() + 20
    while not hashed.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    if found == "damaged":
        node.final(wheel).write_bytes(b"\xff" + DATA[1:])
    assert node.reason(lambda: node.store.verify(wheel, check=ID)) == found
    go.touch()
    older.join(20)
    assert results == [len(DATA)]
    assert node.store.prepare([wheel]).present == (True,)
    # It is there, but neither this check nor the one before the damage speaks for it.
    assert _receipts(node) == ([] if found == "damaged" else [_receipt(node, wheel, OTHER_ID).name])
    hashes = _hashes(node, before="exit 1")
    assert node.reason(lambda: node.store.verify(wheel, check=ID)) == "tool_failed"
    # Tried again each time, because the file is still there.
    assert hashes() == 5
    hashes = _hashes(node)
    assert node.store.verify(wheel, check=ID) == len(DATA) and hashes() == 1


def test_a_wrong_wheel_takes_only_its_own_receipts_with_it(node):
    wheel, neighbour = node.serve(_wheel()), _wheel(b"other", "other-1.0-py3-none-any.whl")
    node.serve(neighbour, b"other")
    for one in (wheel, neighbour):
        node.download(one)
        for check in (ID, OTHER_ID):
            node.store.verify(one, check=check)
    node.final(wheel).chmod(0o600)
    node.final(wheel).write_bytes(b"\xff" + DATA[1:])
    # Before the wheel goes, also if the step ends in between.
    mv = shutil.which("mv", path=SYSTEM)
    node.tool("mv", f'{mv} "$@"; {node.kill_shell()}')
    assert node.reason(node.store.verify, wheel) == "no_answer"
    assert node.shell.processes[-1].returncode == -signal.SIGKILL
    assert _receipts(node) == [_receipt(node, neighbour, c).name for c in (ID, OTHER_ID)]


@pytest.mark.parametrize("found", ["stored", "damaged", "downloaded"])
def test_a_check_that_outlives_ssh_still_decides(node, monkeypatch, found):
    """A hash that takes longer than SSH waits, but ends on the login node."""
    wheel = node.serve(_wheel())
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    if found != "downloaded":
        node.store.verify(wheel)
    if found == "damaged":
        node.final(wheel).chmod(0o600)
        node.final(wheel).write_bytes(b"\xff" + DATA[1:])
    hashes = _hashes(node, before="sleep 1")
    left: list[subprocess.Popen[bytes]] = []

    def cut_off(command, input, *, timeout=None):
        process = subprocess.Popen(
            ["/bin/bash", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL
        )
        assert process.stdin is not None
        process.stdin.write(node.shell.script(input))
        process.stdin.close()
        left.append(process)
        time.sleep(0.5)
        raise SSHError("timed out")

    with monkeypatch.context() as patch:
        patch.setattr(node.shell, "run", cut_off)
        with pytest.raises(SSHError):
            node.store.verify(wheel, check=ID)
    # While it runs, asking again waits for it.
    assert node.reason(lambda: node.store.verify(wheel, check=ID)) == "busy"
    left[0].wait(30)
    before = hashes()
    if found == "damaged":
        assert node.reason(lambda: node.store.verify(wheel, check=ID)) == "missing"
        assert not node.final(wheel).exists()
        return
    assert node.store.verify(wheel, check=ID) == len(DATA)
    # The step that placed its own file left no receipt: the file is hashed once more.
    assert hashes() - before == (found == "downloaded")


def test_a_receipt_without_its_wheel_proves_nothing(node):
    wheel = node.serve(_wheel())
    node.download(wheel)
    node.store.verify(wheel, check=ID)
    node.final(wheel).unlink()
    assert node.reason(lambda: node.store.verify(wheel, check=ID)) == "missing"
    node.store.fetch(wheel)
    hashes = _hashes(node)
    assert node.store.verify(wheel, check=ID) == len(DATA) and hashes() == 1


@pytest.mark.parametrize("what", ["link", "dangling", "directory", "not empty", "other's"])
def test_anything_but_an_empty_file_of_ours_is_no_receipt(node, tmp_path, what):
    wheel = node.serve(_wheel())
    node.download(wheel)
    path, outside = _receipt(node, wheel), tmp_path / "outside"
    if what in ("link", "dangling"):
        if what == "link":
            outside.touch()
        path.symlink_to(outside)
    elif what == "directory":
        path.mkdir()
    else:
        path.write_bytes(b"x" if what == "not empty" else b"")
    if what == "other's":
        find = shutil.which("find", path=SYSTEM)
        node.tool("find", f'[[ "$1" == {path} ]] && echo "f 1 600 1 0" && exit\n{find} "$@"')
    before, hashes = _identity(path), _hashes(node)
    for n in (1, 2):
        assert node.store.verify(wheel, check=ID) == len(DATA)
        assert hashes() == n
    assert _identity(path) == before
    assert outside.exists() == (what == "link") and (what != "link" or not outside.read_bytes())


def test_a_receipt_that_cannot_be_written_costs_only_another_hash(node):
    wheel = node.serve(_wheel())
    node.download(wheel)
    hashes = _hashes(node, before=f"chmod 500 {node.path}/partial")
    assert node.store.verify(wheel, check=ID) == len(DATA)
    (node.path / "partial").chmod(0o700)
    if os.geteuid():
        assert _receipts(node) == []
        assert node.store.verify(wheel, check=ID) == len(DATA) and hashes() == 2
        (node.path / "partial").chmod(0o700)


@pytest.mark.parametrize("there", [True, False])
def test_a_receipt_changes_no_other_step(node, there):
    wheel = node.serve(_wheel())
    node.download(wheel)
    node.store.verify(wheel, check=ID)
    if not there:
        node.final(wheel).unlink()
    before = _identity(_receipt(node, wheel))
    assert node.store.prepare([wheel]).present == (there,)
    fetched = node.store.fetch(wheel)
    assert (fetched.state, fetched.gained) == (("present", 0) if there else ("complete", len(DATA)))
    assert node.store.verify(wheel) == len(DATA)
    assert _identity(_receipt(node, wheel)) == before
    assert [p.name for p in (node.path / "partial").iterdir()] == _receipts(node)


@pytest.mark.parametrize("bad", ["", "-", ID[1:], ID + "1", "../" + ID, "A" * 32, ID + "\n"])
def test_an_id_is_checked_here_and_in_the_script(node, monkeypatch, bad):
    wheel = node.serve(_wheel())
    node.download(wheel)
    with pytest.raises(ValueError, match="check's ID"):
        node.store.verify(wheel, check=bad)
    if bad in ("", "-"):
        return  # What the script gets without an ID.
    monkeypatch.setattr(wheel_store, "_CHECK", re.compile(r"(?s).*"))
    with pytest.raises(WheelStoreError) as caught:
        node.store.verify(wheel, check=bad)
    assert caught.value.fields == {"tool": "bash"}
    assert list((node.path / "partial").iterdir()) == []


def test_every_check_gets_a_new_id(node):
    ids = {wheel_store.new_check() for _ in range(100)}
    assert len(ids) == 100 and all(wheel_store._CHECK.fullmatch(one) for one in ids)


def test_a_partial_file_left_read_only_is_continued(node):
    """`verify` was cut off after it had made the file read-only."""
    wheel = node.serve(_wheel(size=None))
    node.store.prepare([wheel])
    node.partial(wheel).write_bytes(DATA[:1000])
    node.partial(wheel).chmod(0o400)
    assert node.store.fetch(wheel).gained == len(DATA) - 1000
    assert node.store.verify(wheel) == len(DATA)


# The answer's shape -------------------------------------------------------------------

ANSWERS = {
    ("prepare", "ok"): "used=1 free=2 have=1 parts=-",
    ("prepare", "ok "): "used=- free=2 have=0 parts=0_5",
    ("fetch", "ok"): "state=complete size=5 gained=5",
    ("fetch", "ok "): "state=partial size=5 gained=5 curl=28",
    ("fetch", "ok  "): "state=present size=5 gained=0",
    ("verify", "ok"): "state=stored size=5",
    ("list", "ok"): "",
    **{
        (step, reason): fields
        for step in ("prepare", "fetch", "verify", "list")
        for reason, fields in {
            "busy": "",
            "unsafe": "rule=owner what=store",
            "tool_failed": "tool=find",
            "missing": "what=parent",
            "damaged": "rule=hash",
            "too_large": "",
            "http_status": "code=404",
            "tls": "curl=60",
            "store_full": "",
            "changed": "",
            "wrong_size": "",
        }.items()
    },
}


def _outcome(node: Node, monkeypatch, step: str, reason: str, fields: list[str]) -> str:
    """What `step` makes of an answer: `ok`, the reason of its error, or `no_answer`."""

    def run(command, input, *, timeout=None):
        nonce = input.split(b"\nNONCE=")[1].split(b"\n")[0].decode()
        line = " ".join(["nest-wheel-store", nonce, reason, *fields])
        return CommandResult(wheel_store._STATUS[reason], line.encode() + b"\n")

    monkeypatch.setattr(node.shell, "run", run)
    try:
        _step(node, step, _wheel())()
    except WheelStoreError as error:
        return error.reason
    return "ok"


@pytest.mark.parametrize(("step", "reason"), ANSWERS)
def test_an_answer_has_exactly_its_fields(node, monkeypatch, step, reason):
    fields = ANSWERS[step, reason].split()
    reason = reason.strip()

    def outcome(changed: list[str]) -> str:
        return _outcome(node, monkeypatch, step, reason, changed)

    assert outcome(fields) == reason
    assert outcome([*fields, "evil=1"]) == "no_answer"
    assert outcome([*fields, ""]) == "no_answer"
    for known in (
        "used=1",
        "have=-",
        "state=stored",
        "what=store",
        "tool=rm",
        "curl=1",
        "code=200",
    ):
        if known.split("=")[0] not in {f.split("=")[0] for f in fields}:
            assert outcome([*fields, known]) == "no_answer", known
    for i, field in enumerate(fields):
        name = field.split("=")[0]
        others = [*fields[:i], *fields[i + 1 :]]
        assert outcome(others) == "no_answer", name
        assert outcome([*fields, field]) == "no_answer", name
        for value in ("", "-1", "x-y", "X", "1-", "9" * 19, "canary"):
            if (
                name in ("tool", "what")
                and value == "canary"
                or name == "tool"
                and value[:1] == "9"
            ):
                continue  # A word like any other.
            assert outcome([*others, f"{name}={value}"]) == "no_answer", (name, value)


@pytest.mark.parametrize(
    ("wheels", "have", "present"),
    [
        (0, "-", ()),
        (0, "0", None),
        (0, "--", None),
        (1, "1", (True,)),
        (1, "0", (False,)),
        (1, "-", None),
        (1, "-1", None),
        (1, "1-", None),
        (1, "2", None),
        (1, "10", None),
        (2, "01", (False, True)),
        (2, "1-1", None),
        (2, "1", None),
        (2, "--", None),
    ],
)
def test_have_is_one_digit_for_each_wheel(node, monkeypatch, wheels, have, present):
    def run(command, input, *, timeout=None):
        nonce = input.split(b"\nNONCE=")[1].split(b"\n")[0].decode()
        return CommandResult(
            0, f"nest-wheel-store {nonce} ok used=1 free=1 have={have} parts=-\n".encode()
        )

    asked = [_wheel(bytes([n])) for n in range(wheels)]
    assert node.store.prepare(asked).present == (False,) * wheels
    monkeypatch.setattr(node.shell, "run", run)
    if present is None:
        assert node.reason(node.store.prepare, asked) == "no_answer"
    else:
        assert node.store.prepare(asked).present == present


def test_the_script_sends_exactly_the_fields_the_controller_expects():
    script = Path(wheel_store._SCRIPT).read_text().replace("\\\n", " ")
    steps = ("prepare", "fetch", "verify", "survey", "take", "settle", "sweep")
    functions = {name: name for name in steps}
    functions["write_list"] = "list"
    success: dict[str, set[frozenset[str]]] = {step: set() for step in functions.values()}
    refusal: dict[str, set[frozenset[str]]] = {}
    function = ""
    for line in script.splitlines():
        if named := re.match(r"(\w+)\(\) \{", line):
            function = named[1]
        for reason, rest in re.findall(r"(?:^|[ {])result ([a-z_]+)([^;}]*)", line.split(" #")[0]):
            sent = frozenset(re.findall(r'[ "]([a-z]+)=', rest))
            if reason == "ok":
                success[functions[function]].add(sent)
            else:
                refusal.setdefault(reason, set()).add(sent)
    expected = {step: {frozenset(names)} for step, names in wheel_store._SUCCESS.items()}
    expected["fetch"].add(frozenset({*wheel_store._SUCCESS["fetch"], "curl"}))
    assert success == expected
    assert refusal == {reason: {frozenset(f)} for reason, f in wheel_store._REFUSAL.items()}


# The time of a slice --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("timeout", "longest", "default"),
    [(60.0, 45, 25), (600.0, 585, 25), (30.0, 15, 15), (16.5, 1, 1)],
)
def test_a_slice_ends_before_the_ssh_timeout(node, timeout, longest, default):
    seen = []
    curl = (node.tools / "curl").read_text().splitlines()[1]
    node.tool("curl", f'echo "$@" >> {node.tools}/arguments\n{curl}')
    node.shell.timeout = timeout
    wheel = node.serve(_wheel(size=None))
    node.store.prepare([wheel])
    node.store.fetch(wheel)
    node.store.fetch(wheel, seconds=longest)
    for line in (node.tools / "arguments").read_text().splitlines():
        words = line.split()
        seen.append(int(words[words.index("--max-time") + 1]))
    assert seen == [default, longest]
    for seconds in (longest + 1, 10_000, 0, -1):
        with pytest.raises(ValueError, match="download step"):
            node.store.fetch(wheel, seconds=seconds)


def test_a_timeout_too_short_for_a_slice_is_refused(node):
    node.shell.timeout = 15.0
    with pytest.raises(ValueError, match="SSH timeout"):
        node.store.fetch(_wheel())


# The environment build -------------------------------------------------------------

BUILD = REPOSITORY / "scripts" / "environment-smoke.sbatch"
ENV_ID = "a" * 64


def _package(name: str, body: str = "") -> tuple[Wheel, bytes]:
    """A real wheel."""
    info = f"{name}-1.0.dist-info"
    files = {
        f"{name}.py": body or f"NAME = {name!r}\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = ""
    for path, text in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=")
        record += f"{path},sha256={digest.decode()},{len(text)}\n"
    files[f"{info}/RECORD"] = record + f"{info}/RECORD,,\n"
    from io import BytesIO

    out = BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for path, text in files.items():
            archive.writestr(path, text)
    data = out.getvalue()
    return _wheel(data, f"{name}-1.0-py3-none-any.whl"), data


class Build:
    """A compute node with the real uv and an `apptainer` that maps the bind mounts."""

    def __init__(self, node: Node, root: Path):
        self.node, self.base, self.bin = node, root / "work", root / "bin"
        self.bin.mkdir()
        (self.base / "images").mkdir(parents=True)
        (self.base / "images" / "uv-python314.sif").write_bytes(b"image")
        self.directory = self.base / "environments" / ENV_ID
        self.directory.mkdir(parents=True)
        (self.directory / "uv.lock").write_text("version = 1\n")
        self.wheels = []
        node.store.prepare([])
        for name in ("alpha", "beta"):
            wheel, data = _package(name)
            node.final(wheel).write_bytes(data)
            node.final(wheel).chmod(0o400)
            self.wheels.append(wheel)
        self.list = node.store.write_list(self.wheels)
        self.tool(
            "apptainer",
            r"""
            shift; home= wheels=
            while [[ "$1" == --* ]]; do case "$1" in
                --cleanenv) shift ;;
                --home) home=$2; shift 2 ;;
                --bind) case "$2" in
                    *:/wheels:ro) wheels=${2%%:*} ;;
                    *:/workspace) work=${2%%:*} ;; esac; shift 2 ;;
                *) shift 2 ;; esac; done
            shift; args=()
            [[ -z "$wheels" ]] || ls "$wheels" > "$LOG/mounted"
            for a; do a=${a//\/workspace/$work}; args+=("${a//\/wheels/$wheels}"); done
            cd "$work"; exec env -i PATH="$PATH" HOME="$home" LOG="$LOG" \
                UV_CACHE_DIR="$work/cache/uv" "${args[@]}"
            """,
        )
        uv = shutil.which("uv")
        self.tool("uv", f'echo "$@" >> "$LOG/uv"; exec {uv} "$@"')

    def tool(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)

    def run(self, *, listed: str | None = None, store: Path | None = None, job: str = "7"):
        arguments = [ENV_ID, str(self.base), "copy", "apptainer", "none"]
        arguments += [str(store or self.node.path), listed or self.list]
        return subprocess.run(
            ["bash", str(BUILD), *arguments],
            env={
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "HOME": str(self.base),
                "SLURM_JOB_ID": job,
                "LOG": str(self.bin.parent),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    @property
    def runtime(self) -> Path:
        [runtime] = (self.directory / "runtimes").iterdir()
        return runtime

    def assert_refused(self, done, status: int) -> None:
        assert done.returncode == status, done.stdout + done.stderr
        assert "the runtime was not marked ready" in done.stderr
        assert str(self.node.path) not in done.stdout + done.stderr
        assert not (self.runtime / ".ready").exists() and not (self.runtime / ".venv").exists()
        assert not (self.bin.parent / "uv").exists()
        assert not (self.base / "cache" / "uv" / "wheels").exists()


@pytest.fixture
def build(node, tmp_path):
    if shutil.which("uv") is None:
        pytest.skip("needs uv")
    return Build(node, tmp_path)


@pytest.mark.parametrize("links", [True, False])
def test_a_build_installs_exactly_the_listed_wheels(build, tmp_path, links):
    extra, data = _package("extra")
    build.node.final(extra).write_bytes(data)
    if not links:
        build.tool("ln", "exit 1")
    done = build.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Wheels checked: 2" in done.stdout
    [site] = build.runtime.glob(".venv/lib/python3*/site-packages")
    assert {p.name for p in site.glob("*.dist-info")} == {
        "alpha-1.0.dist-info",
        "beta-1.0.dist-info",
    }
    # Wheels only and offline: no index, no dependency lookup and no build.
    [install] = [line for line in (tmp_path / "uv").read_text().splitlines() if " install " in line]
    assert {"--no-index", "--no-deps", "--no-build"} <= set(install.split())
    assert (tmp_path / "mounted").read_text().split() == sorted(w.filename for w in build.wheels)
    # Its own files, no shared cache, and nothing left in the store.
    assert (site / "alpha.py").stat().st_nlink == 1
    assert list((build.base / "cache" / "uv").iterdir()) == []
    assert not (build.runtime / ".build-home").exists()
    assert list((build.node.path / "builds").iterdir()) == []
    build.node.assert_no_bad_wheel()
    # A ready environment needs no store.
    shutil.rmtree(build.node.path)
    again = build.run()
    assert again.returncode == 0 and "Environment cache hit" in again.stdout


def test_a_build_of_no_wheels_makes_an_empty_environment(build):
    done = build.run(listed=build.node.store.write_list([]))
    assert done.returncode == 0, done.stdout + done.stderr
    assert (build.runtime / ".ready").exists()


@pytest.mark.parametrize("problem", ["missing", "damaged", "symlink", "list gone", "list changed"])
@pytest.mark.parametrize("links", [True, False])
def test_a_wheel_or_list_that_is_not_right_stops_the_build(build, problem, links):
    wheel = build.node.final(build.wheels[1])
    listed = build.node.path / "lists" / build.list
    if not links:
        build.tool("ln", "exit 1")
    if problem == "missing":
        wheel.unlink()
    elif problem == "damaged":
        wheel.chmod(0o600)
        wheel.write_bytes(b"\xff" + wheel.read_bytes()[1:])
    elif problem == "symlink":
        wheel.rename(wheel.with_name("x"))
        wheel.symlink_to(wheel.with_name("x"))
    elif problem == "list gone":
        listed.unlink()
    else:
        listed.chmod(0o600)
        listed.write_text(listed.read_text().splitlines(keepends=True)[0])
    build.assert_refused(build.run(), wheel_store.BUILD_WHEELS_CHANGED_EXIT[0])
    assert list((build.node.path / "builds").iterdir()) == []


@pytest.mark.parametrize(
    "names",
    [["../x.whl"], ["-x.whl"], [".x.whl"], ["a/b.whl"], ["x.zip"], ["é.whl"], ["x.whl", "x.whl"]],
)
def test_the_job_checks_the_names_itself(build, names):
    sha = build.wheels[0].sha256
    text = "".join(f"{sha}  {name}\n" for name in names).encode()
    digest = hashlib.sha256(text).hexdigest()
    (build.node.path / "lists" / digest).write_bytes(text)
    build.assert_refused(build.run(listed=digest), 6)
    assert list((build.node.path / "builds").iterdir()) == []


@pytest.mark.parametrize(
    "problem",
    ["not there", "symlink", "symlinked parent", "open to a group", "read-only", "no job"],
)
def test_a_store_the_job_cannot_use_has_its_own_status(build, tmp_path, problem):
    store, job = build.node.path, "7"
    if problem == "not there":
        store = tmp_path / "elsewhere"
    elif problem == "symlink":
        store = tmp_path / "link"
        store.symlink_to(build.node.path)
    elif problem == "symlinked parent":
        (tmp_path / "link").symlink_to(build.node.path.parent)
        store = tmp_path / "link" / "store"
    elif problem == "open to a group":
        (store / "wheels").chmod(0o770)
    elif problem == "read-only":
        build.tool(
            "mkdir",
            f'[[ "$*" == */builds/* ]] && exit 1; {shutil.which("mkdir", path=SYSTEM)} "$@"',
        )
    else:
        job = ""
    build.assert_refused(build.run(store=store, job=job), wheel_store.BUILD_STORE_UNUSABLE_EXIT[0])


@pytest.mark.parametrize("how", ["df", "cp"])
def test_no_space_for_copies_is_a_full_store(build, how):
    build.tool("ln", "exit 1")
    build.tool("df", "echo Avail; echo 5") if how == "df" else build.tool("cp", "exit 1")
    if how == "df":
        build.tool("cp", f"touch {build.bin}/copied; exit 1")
    build.assert_refused(build.run(), wheel_store.BUILD_STORE_FULL_EXIT[0])
    assert not (build.bin / "copied").exists()
    assert list((build.node.path / "builds").iterdir()) == []


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize(
    "tool",
    ["find", "realpath", "cat", "sha256sum", "cut", "mkdir", "ln", "df", "tail", "tr", "cp", "rm"]
    + ["hostname", "apptainer", "none"],
)
def test_no_failing_program_shows_the_stores_path(build, tool, links):
    if not links:
        build.tool("ln", "exit 1")
    # Fails, naming the store, wherever the store is involved.
    canary = f"echo '{tool}: cannot use {build.node.path}/builds/7' >&2"
    if tool in ("mkdir", "rm", "cat", "find", "cp"):
        real = shutil.which(tool, path=SYSTEM)
        build.tool(tool, f'[[ "$*" == *{build.node.path}* ]] || exec {real} "$@"\n{canary}; exit 1')
    elif tool in ("sha256sum", "cut"):
        # The script uses these before it comes to the store, which starts with `realpath`.
        real, begun = shutil.which(tool, path=SYSTEM), build.bin / "begun"
        build.tool("realpath", f'touch {begun}; exec {shutil.which("realpath", path=SYSTEM)} "$@"')
        build.tool(tool, f'[[ -e {begun} ]] || exec {real} "$@"\n{canary}; echo x; exit 1')
    elif tool != "none":
        build.tool(tool, f"{canary}; echo x; exit 1")
    if tool == "hostname":
        (build.node.path / "lists").chmod(0o770)
    # A job that ran before under the same ID, so `rm` has work at the start too.
    (build.node.path / "builds" / "7").mkdir(mode=0o700)
    done = build.run()
    text = done.stdout + done.stderr
    assert str(build.node.path) not in text
    if tool == "apptainer":
        assert "cannot use" not in text  # Of its trial start nothing is shown.
    if tool in ("none", "ln") or (links and tool in ("df", "tail", "tr", "cp")):
        assert done.returncode == 0, text
    elif not links and tool in ("df", "tail", "tr"):
        assert done.returncode == 0, text  # Unknown space: the copies show it.
    else:
        expected = {"cat": 6, "sha256sum": 6, "cut": 6, "cp": 8, "apptainer": 9}
        assert done.returncode == expected.get(tool, 7), text
        assert "the runtime was not marked ready" in text
        assert not (build.runtime / ".ready").exists()


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("where", ["inside", "same", "around", "beside"])
def test_the_job_refuses_a_store_that_is_not_separate(build, tmp_path, where, linked):
    moved = {
        "inside": build.base / "store",
        "same": tmp_path / "work",
        "around": tmp_path / "around",
        "beside": tmp_path / "work-store",
    }[where]
    if where == "same":
        for part in build.node.path.iterdir():
            part.rename(moved / part.name)
        moved.chmod(0o700)
    else:
        build.node.path.rename(moved)
    if where == "around":
        build.base = build.base.rename(moved / "work")
        build.directory = build.base / "environments" / ENV_ID
    if linked:
        (tmp_path / "work-link").symlink_to(build.base)
        build.base = tmp_path / "work-link"
    done = build.run(store=moved)
    if where == "beside":
        assert done.returncode == 0, done.stdout + done.stderr
        return
    assert done.returncode == wheel_store.BUILD_STORE_UNUSABLE_EXIT[0], done.stderr
    assert "not separate from the work directory" in done.stderr
    assert list((moved / "builds").iterdir()) == []
    assert not (build.runtime / ".venv").exists()


def test_a_requeued_job_replaces_what_its_killed_run_left(build):
    left = build.node.path / "builds" / "7"
    left.mkdir(mode=0o700)
    (left / "evil-1.0-py3-none-any.whl").write_bytes(b"x")
    done = build.run()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "evil" not in (build.bin.parent / "mounted").read_text()


@pytest.mark.parametrize("status", [4, 5, 6, 7, 8, 9])
def test_a_package_cannot_make_the_stores_statuses(build, status):
    evil, data = _package("evil")
    # Runs when the verify step starts the environment's Python.
    pth = f"import os; os._exit({status})\n"
    from io import BytesIO

    out = BytesIO(data)
    with zipfile.ZipFile(out, "a") as archive:
        archive.writestr("evil.pth", pth)
    evil = _wheel(out.getvalue(), evil.filename)
    build.node.final(evil).write_bytes(out.getvalue())
    done = build.run(listed=build.node.store.write_list([evil]))
    assert done.returncode == 1


def test_a_failed_installation_is_not_the_stores_fault(build):
    broken = _wheel(b"not a zip", "broken-1.0-py3-none-any.whl")
    build.node.final(broken).write_bytes(b"not a zip")
    done = build.run(listed=build.node.store.write_list([broken]))
    assert done.returncode == 1
    assert "installing the wheels failed" in done.stderr
    assert not (build.runtime / ".ready").exists() and not (build.runtime / ".venv").exists()


@pytest.mark.parametrize(
    ("store", "listed"),
    [("/a/$(id)", "b" * 64), ("/a/../b", "b" * 64), ("/a/b", "x"), ("/a/b", "")],
)
def test_the_build_refuses_odd_store_arguments(tmp_path, store, listed):
    done = subprocess.run(
        ["bash", str(BUILD), ENV_ID, str(tmp_path), "copy", "apptainer", "none", store, listed],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1 and "Invalid wheel store or list" in done.stdout
    assert list(tmp_path.iterdir()) == []


def test_the_scripts_statuses_are_the_controllers():
    text = wheel_store._SCRIPT.read_text()
    block = text[text.index('case "$1" in') : text.index("esac")]
    found = {
        line.split(")")[0].strip(): int(line.split("exit ")[1].split(" ")[0])
        for line in block.splitlines()
        if "exit" in line
    }
    assert found == wheel_store._STATUS


def test_the_build_job_gets_the_store_only_when_there_is_one():
    config = SlurmConfig(ssh_host="hpc", account="a", partition="p", compute_network="none")
    backend = SlurmBackend(replace(config, worker_workdir="/work"))
    with mock.patch.object(backend, "_submit_pinned", return_value=9) as submit:
        backend.build_environment(f"/work/environments/{ENV_ID}")
        backend.build_environment(
            f"/work/environments/{ENV_ID}", wheel_store=("/fast/store", "b" * 64)
        )
    without, with_store = (call.kwargs["script_args"] for call in submit.call_args_list)
    assert without[0] == ENV_ID and without[-1] == "none" and len(without) == 5
    assert with_store == (*without, "/fast/store", "b" * 64)
