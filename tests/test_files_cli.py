"""`nest files` commands over the real SDK, protocol and test stand-ins."""

import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import termios
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import grpc
import pytest
from file_store_standin import FileStore
from file_transfer_service_standin import TransferServicer
from test_file_set_rpc import SET
from test_file_tried_again import breaking
from test_project_limits_rpc import _serve

from nest import cli, file_set_calls, file_transfer, manifest

IDENT = str(SET)
BUCKET = "nest-files-cli-test"


@pytest.fixture
def store():
    with FileStore(bucket=BUCKET, access_key_id="testing", secret_access_key="secret") as held:
        yield held


@pytest.fixture
def served(store):
    yield from _serve(TransferServicer(store))


@pytest.fixture
def tls_served(tmp_path):
    """A real self-signed TLS store behind the same real file-set RPC stand-in."""
    key, certificate = tmp_path / "tls.key", tmp_path / "tls.crt"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        check=True,
        capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    held = FileStore(bucket=BUCKET, access_key_id="testing", secret_access_key="secret")
    held.start(context)
    try:
        servicer = TransferServicer(held)
        with contextlib.contextmanager(_serve)(servicer) as active:
            yield active, held, certificate
    finally:
        held.stop()


class Terminal(io.StringIO):
    """An in-memory stream that is a terminal for an interactive deletion."""

    def isatty(self):
        return True


def run(
    monkeypatch,
    *argv,
    terminal=False,
    answer="",
    stdin_terminal=None,
    stderr_terminal=None,
    stdin=None,
):
    """Runs the CLI with separate result and diagnostic streams."""
    stdin_tty = terminal if stdin_terminal is None else stdin_terminal
    stderr_tty = terminal if stderr_terminal is None else stderr_terminal
    out, err = io.StringIO(), Terminal() if stderr_tty else io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", stdin)
    elif terminal or stdin_terminal is not None:
        monkeypatch.setattr(sys, "stdin", Terminal(answer) if stdin_tty else io.StringIO(answer))
    code = cli.main(["files", *argv])
    return code, out.getvalue(), err.getvalue()


def continuation(err):
    """The last continuation command, which occupies one diagnostic line."""
    lines = [line for line in err.splitlines() if line.startswith("nest files ")]
    assert lines
    return lines[-1]


def parsed_continuation(command):
    """Replay a command through the supported shell and the real CLI parser."""
    script = f"set -- {command}\nprintf '%s\\0' \"$@\""
    answered = subprocess.run(["bash", "-c", script], check=True, capture_output=True)
    words = [word.decode() for word in answered.stdout.split(b"\0")[:-1]]
    assert words[0] == "nest"
    return cli._parser().parse_args(words[1:])


def folder(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    (root / "keep.txt").write_bytes(b"faces")
    (root / "also.tmp").write_bytes(b"left out")
    (root / ".env").write_bytes(b"not sent")
    return root


def uploaded_one(served, store, tmp_path, monkeypatch):
    """One sealed file, `faces`, with later store answers starting empty."""
    root = tmp_path / "input"
    root.mkdir()
    (root / "keep.txt").write_bytes(b"faces")
    assert run(monkeypatch, "upload", str(root))[0] == 0
    served.requests.clear()
    store.link_requests.clear()
    store.answers.clear()
    return tmp_path / "out"


def changing_answer(served, action):
    """Lets the stand-in complete a keep/delete before its answer is interrupted."""
    if action == "keep":
        served.service.answers["set_kept"] = replace(
            served.service._view(), kept=True, expires_at=None
        )
    else:
        served.service.answers["request_deletion"] = replace(
            served.service._view(), state="deleting"
        )


@pytest.mark.parametrize("action", ["upload", "download"])
def test_continuation_round_trips_raw_arguments_through_shell_and_parser(action):
    directory = "-dir __IDENT__ space *?[x]'\"$();\\"
    patterns = ["-secret", "glob __IDENT__ space *?'\"$();\\"]
    argv = ["files", action, "--jobs", "7", "--json"]
    if action == "upload":
        argv += ["--exclude=-secret", f"--exclude={patterns[1]}", "--", directory]
    else:
        argv += [IDENT, "--", directory]
    args = cli._parser().parse_args(argv)

    command = cli._file_command(args, IDENT)
    replayed = parsed_continuation(command)

    assert replayed.directory == directory
    assert getattr(replayed, "exclude", []) == (patterns if action == "upload" else [])
    assert (replayed.jobs, replayed.json) == (7, True)
    if action == "download":
        assert replayed.file_set_id == IDENT
    else:
        assert replayed.resume == IDENT


@pytest.mark.parametrize("action", ["upload", "download"])
def test_exact_dash_folder_requires_the_option_separator(action):
    argv = ["files", action]
    if action == "download":
        argv.append(IDENT)
    args = cli._parser().parse_args([*argv, "--", "-dir"])

    command = cli._file_command(args, IDENT)
    replayed = parsed_continuation(command)

    assert " -- -dir" in command
    assert replayed.directory == "-dir"


@pytest.mark.parametrize(
    ("action", "in_pattern"), [("upload", False), ("upload", True), ("download", False)]
)
def test_control_names_have_repeat_words_and_no_printed_command(action, in_pattern):
    directory = "folder" if in_pattern else "bad\nfolder\x1b"
    pattern = "bad\npattern\x1b" if in_pattern else "*.tmp"
    argv = ["files", action, "--jobs", "7", "--json"]
    if action == "upload":
        argv += [f"--exclude={pattern}", "--", directory]
    else:
        argv += [IDENT, "--", directory]
    args = cli._parser().parse_args(argv)

    repeated = cli._file_command(args, IDENT)

    assert repeated.startswith("Repeat the ")
    assert not repeated.startswith("nest files ")
    assert not any(letter in repeated for letter in "\n\x1b")
    assert IDENT in repeated and "--jobs 7" in repeated and "--json" in repeated
    if action == "upload":
        assert "--exclude" in repeated


def test_non_utf8_upload_folder_has_no_raw_surrogate_or_command(served, tmp_path, monkeypatch):
    root = tmp_path / os.fsdecode(b"bad-\xff")
    root.mkdir()
    (root / "a.txt").write_bytes(b"faces")

    code, out, err = run(monkeypatch, "upload", str(root))

    assert code == 0 and out.startswith(f"File set {IDENT}\n")
    assert "Repeat the upload" in err
    assert "\udcff" not in err
    assert not any(line.startswith("nest files ") for line in err.splitlines())


def test_non_utf8_negated_exclude_has_no_raw_surrogate_or_command(served, tmp_path, monkeypatch):
    root = folder(tmp_path)
    pattern = "[!\udcff]*.tmp"

    code, out, err = run(monkeypatch, "upload", str(root), "--json", f"--exclude={pattern}")

    assert code == 0 and json.loads(out)["file_set_id"] == IDENT
    assert {entry.path for entry in served.service.entries} == {".env", "keep.txt"}
    assert "Repeat the upload" in err and "--exclude" in err
    assert "\udcff" not in err
    assert not any(line.startswith("nest files ") for line in err.splitlines())


@pytest.mark.parametrize("as_json", [False, True])
def test_upload_sends_only_unexcluded_files_and_separates_output(
    served, store, tmp_path, monkeypatch, as_json
):
    root = folder(tmp_path)
    early = []
    real = file_transfer._send_file

    def checking(*args, **kwargs):
        stream = sys.stderr
        assert isinstance(stream, io.StringIO)
        early.append(stream.getvalue())
        return real(*args, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", checking)
    argv = ["upload", str(root), "--jobs", "1", "--exclude", ".env", "--exclude", "*.tmp"]
    if as_json:
        argv.append("--json")

    code, out, err = run(monkeypatch, *argv)

    assert code == 0
    assert IDENT in early[0], "the SDK names the ID before the first file is sent"
    assert "file_set_id=" not in err
    continued = parsed_continuation(continuation(err))
    assert (continued.directory, continued.resume, continued.jobs) == (str(root), IDENT, 1)
    assert continued.exclude == [".env", "*.tmp"]
    assert continued.json is as_json
    assert [entry.path for entry in served.service.entries] == ["keep.txt"]
    assert store.link_requests == ["PUT"]
    assert "X-Amz-Signature" not in out + err
    assert store.endpoint_url not in out + err
    if as_json:
        payload = json.loads(out)
        assert (payload["file_set_id"], payload["state"], payload["files"]) == (IDENT, "ready", 1)
        assert len(payload["manifest_sha256"]) == 64
    else:
        assert out.startswith(f"File set {IDENT}\n")
        assert "  state:                  ready\n" in out
        assert "  files:                  1\n" in out


def test_upload_error_and_resume_repeat_identical_excludes(served, store, tmp_path, monkeypatch):
    root = folder(tmp_path).rename(tmp_path / "input__IDENT__")
    (root / "__IDENT__").write_bytes(b"left out")
    argv = (
        "upload",
        str(root),
        "--jobs",
        "1",
        "--exclude",
        ".env",
        "--exclude",
        "*.tmp",
        "--exclude",
        "__IDENT__",
        "--json",
    )
    store.then(status=400)

    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (1, "")
    assert served.service.state == "uploading"
    continued = parsed_continuation(continuation(err))
    assert (continued.directory, continued.resume, continued.jobs) == (str(root), IDENT, 1)
    assert continued.exclude == [".env", "*.tmp", "__IDENT__"]
    assert continued.json
    assert "file_set_id=" not in err
    early = []
    before_pages = []
    real = file_transfer._send_file
    real_pages = file_set_calls.pages

    def checking(*args, **kwargs):
        stream = sys.stderr
        assert isinstance(stream, io.StringIO)
        early.append(stream.getvalue())
        return real(*args, **kwargs)

    def reading_pages(*args):
        before_pages.append(cast(io.StringIO, sys.stderr).getvalue())
        return real_pages(*args)

    monkeypatch.setattr(file_transfer, "_send_file", checking)
    monkeypatch.setattr(file_set_calls, "pages", reading_pages)
    code, out, err = run(monkeypatch, *argv, "--resume", IDENT)

    assert code == 0
    assert "resuming" not in err
    assert before_pages == [""], "nothing is printed before the set and pages were read"
    assert IDENT in early[0], "the ID is present before the first file of a resume"
    assert json.loads(out)["file_set_id"] == IDENT
    assert [entry.path for entry in served.service.entries] == ["keep.txt"]


def test_resume_before_the_first_accepted_page_repeats_the_early_counts(
    served, tmp_path, monkeypatch
):
    root = folder(tmp_path)
    argv = ("upload", str(root), "--jobs", "2", "--exclude", "*.tmp", "--json")
    real = file_set_calls._put_pages
    first = True
    before_pages = []

    def interrupt_once(*args):
        nonlocal first
        if first:
            first = False
            raise KeyboardInterrupt
        before_pages.append(cast(io.StringIO, sys.stderr).getvalue())
        return real(*args)

    monkeypatch.setattr(file_set_calls, "_put_pages", interrupt_once)
    code, _, err = run(monkeypatch, *argv)

    assert code == 130
    assert served.service.hashes == []
    early = err.splitlines()[0]
    assert "--exclude leaves them out" in early

    code, out, err = run(monkeypatch, *argv, "--resume", IDENT)

    assert code == 0
    assert json.loads(out)["file_set_id"] == IDENT
    assert "resuming" not in err
    resumed_early = before_pages[0].splitlines()[0]
    assert early.startswith("nest: sending 2 files")
    assert resumed_early.startswith("nest: the whole folder has 2 files")
    assert IDENT in resumed_early and "sending 2 files" not in resumed_early
    continued = parsed_continuation(continuation(err))
    assert continued.exclude == ["*.tmp"]
    assert (continued.jobs, continued.json) == (2, True)


def test_resume_of_a_ready_set_has_no_send_progress_or_continuation(
    served, store, tmp_path, monkeypatch
):
    root = folder(tmp_path)
    argv = ("upload", str(root), "--exclude", ".env", "--exclude", "*.tmp")
    assert run(monkeypatch, *argv)[0] == 0
    request_count = len(served.requests)
    store_request_count = len(store.link_requests)

    code, out, err = run(monkeypatch, *argv, "--resume", IDENT)

    assert code == 0 and out.startswith(f"File set {IDENT}\n")
    assert err == "", "a ready resume says neither sending nor pre-seal continuation"
    assert [name for name, _ in served.requests[request_count:]] == [
        "GetFileSet",
        "GetFileSetPages",
    ], "a ready resume puts no page, sends no file and asks for no seal"
    assert len(store.link_requests) == store_request_count


@pytest.mark.parametrize("failure", ["store", "connection"])
def test_accepted_resume_failure_keeps_the_full_command(
    served, store, tmp_path, monkeypatch, failure
):
    root = folder(tmp_path)
    argv = (
        "upload",
        str(root),
        "--jobs",
        "2",
        "--exclude",
        ".env",
        "--exclude",
        "*.tmp",
        "--json",
    )
    store.then(status=400)
    assert run(monkeypatch, *argv)[0] == 1
    assert len(served.service.hashes) == 1
    if failure == "store":
        store.then(status=400)
    else:
        served.endings["GetFileSetMissingFiles"] = [
            None,
            (grpc.StatusCode.UNAVAILABLE, "overloaded"),
        ]

    code, out, err = run(monkeypatch, *argv, "--resume", IDENT)

    assert (code, out) == ((1 if failure == "store" else 3), "")
    continued = parsed_continuation(continuation(err))
    assert (continued.directory, continued.resume, continued.jobs) == (str(root), IDENT, 2)
    assert continued.exclude == [".env", "*.tmp"] and continued.json


def test_create_without_an_answer_names_the_cli_list_command(served, tmp_path, monkeypatch):
    root = folder(tmp_path)
    served.endings["CreateFileSet"] = [(grpc.StatusCode.UNAVAILABLE, "overloaded")]

    code, out, err = run(monkeypatch, "upload", str(root))

    assert (code, out) == (1, "")
    assert "nest files list" in err
    assert "nest.file_sets" not in err
    assert not any(line.startswith("nest files upload") for line in err.splitlines())


def test_five_lost_page_answers_use_the_full_cli_resume_command(served, tmp_path, monkeypatch):
    root = folder(tmp_path)
    monkeypatch.setattr(file_set_calls._Act, "_pause", lambda self, wait: None)
    served.endings["PutFileSetPage"] = [(grpc.StatusCode.UNAVAILABLE, "overloaded")] * 5

    code, out, err = run(
        monkeypatch, "upload", str(root), "--exclude", ".env", "--exclude", "*.tmp"
    )

    assert (code, out) == (1, "")
    assert sum(name == "PutFileSetPage" for name, _ in served.requests) == 5
    assert "file_set_id=" not in err
    continued = parsed_continuation(continuation(err))
    assert (continued.directory, continued.resume) == (str(root), IDENT)
    assert continued.exclude == [".env", "*.tmp"]


def test_seal_without_an_answer_names_show_and_the_full_cli_resume_command(
    served, tmp_path, monkeypatch
):
    root = folder(tmp_path)

    def unsure(*args, **kwargs):
        raise file_set_calls.FileSetStateError(file_set_calls.SEAL_UNSURE.format(file_set_id=IDENT))

    monkeypatch.setattr(file_set_calls, "seal", unsure)
    code, out, err = run(
        monkeypatch, "upload", str(root), "--exclude", ".env", "--exclude", "*.tmp"
    )

    assert (code, out) == (1, "")
    assert f"nest files show {IDENT}" in err
    assert "nest.file_set" not in err and "file_set_id=" not in err
    assert "nest files upload DIR --resume" not in err
    continued = parsed_continuation(continuation(err))
    assert continued.exclude == [".env", "*.tmp"]


def test_download_reports_new_and_already_present_files_in_json_and_text(
    served, store, tmp_path, monkeypatch
):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    outdir = tmp_path / "output"

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir), "--json")

    assert code == 0
    payload = json.loads(out)
    assert (payload["files_written"], payload["files_already_present"]) == (3, 0)
    assert (outdir / "keep.txt").read_bytes() == b"faces"
    assert (outdir / ".env").read_bytes() == b"not sent"
    assert "X-Amz-Signature" not in out + err
    assert store.endpoint_url not in out + err

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert code == 0
    assert "  files written:          0\n" in out
    assert "  files already present:  3\n" in out
    assert "  manifest sha256:        " in out
    assert "  kept:                   no\n" in out
    assert "2026-12-31T00:00:00+00:00" in out
    assert store.link_requests.count("GET") == 3


def test_download_counts_late_identical_files_by_publication_result(
    served, store, tmp_path, monkeypatch
):
    root = tmp_path / "input"
    root.mkdir()
    bodies = {"a.txt": b"faces", "b.txt": b"other"}
    for name, body in bodies.items():
        (root / name).write_bytes(body)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    published = []
    real = file_transfer.keep_file

    def another_downloader_first(link, written, opened, ident):
        # This is after files_there: the identical destination appears late.
        (opened.path / link.path).write_bytes(bodies[link.path])
        answer = real(link, written, opened, ident)
        published.append((link.place, answer))
        return answer

    monkeypatch.setattr(file_transfer, "keep_file", another_downloader_first)
    monkeypatch.setattr(file_set_calls, "_halt", lambda stopped, seconds: False)
    store.then(status=503)  # One retry must not count a completed file twice.
    outdir = tmp_path / "output"

    code, out, _ = run(monkeypatch, "download", IDENT, str(outdir), "--jobs", "2", "--json")

    assert code == 0
    payload = json.loads(out)
    assert (payload["files_written"], payload["files_already_present"]) == (0, 2)
    assert sorted(published) == [(0, False), (1, False)]


def test_show_reports_metadata_and_escapes_hostile_labels(served, tmp_path, monkeypatch):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    served.service.label = "other member\nname\x1b[2J"

    code, out, err = run(monkeypatch, "show", IDENT)

    assert code == 0
    assert "other member\\x0aname\\x1b[2J" in out
    assert "other member\nname" not in out
    assert "\x1b" not in out
    assert "  kept:                   no\n" in out
    assert "2026-12-31T00:00:00+00:00" in out
    assert err == ""

    code, out, _ = run(monkeypatch, "show", IDENT, "--json")

    assert code == 0
    payload = json.loads(out)
    assert payload["label"] == "other member\nname\x1b[2J"
    assert payload["kept"] is False
    assert len(payload["manifest_sha256"]) == 64
    served.service.kept = True
    code, out, _ = run(monkeypatch, "show", IDENT, "--json")
    assert code == 0
    assert (json.loads(out)["kept"], json.loads(out)["expires_at"]) == (True, None)


def test_show_and_list_render_an_unauthorized_hash_as_absent(served, tmp_path, monkeypatch):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    hidden = replace(served.service._view(), label=None, manifest_sha256=None)
    monkeypatch.setattr(served.service, "get", lambda *args: hidden)
    monkeypatch.setattr(served.service, "list", lambda *args, **kwargs: [hidden])

    code, out, _ = run(monkeypatch, "show", IDENT)

    assert code == 0
    assert "not allowed to read names" in out
    assert "  kept:                   no\n" in out
    assert "2026-12-31T00:00:00+00:00" in out
    code, out, _ = run(monkeypatch, "show", IDENT, "--json")
    payload = json.loads(out)
    assert payload["manifest_sha256"] is None
    assert payload["kept"] is False and payload["expires_at"] is not None

    code, out, _ = run(monkeypatch, "list")

    assert code == 0
    assert "not-allowed-to-read-names" in out and "label=" not in out
    code, out, _ = run(monkeypatch, "list", "--json")
    payload = json.loads(out)["file_sets"][0]
    assert payload["manifest_sha256"] is None
    assert payload["kept"] is False and payload["expires_at"] is not None

    older = replace(hidden, label="from an older Controller")
    monkeypatch.setattr(served.service, "get", lambda *args: older)
    monkeypatch.setattr(served.service, "list", lambda *args, **kwargs: [older])

    code, out, _ = run(monkeypatch, "show", IDENT)

    assert code == 0
    assert "not reported" in out
    assert "  label:                  from an older Controller\n" in out
    code, out, _ = run(monkeypatch, "list")
    assert code == 0 and "manifest=not-reported-or-not-allowed-to-read-names" in out


def test_authorized_unlabeled_unsealed_set_says_not_sealed_yet(served, tmp_path, monkeypatch):
    root = folder(tmp_path)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_set_calls, "seal", interrupted)
    code, _, _ = run(monkeypatch, "upload", str(root))

    assert code == 130
    assert served.service.state == "uploading" and served.service.hashes
    served.service.label = None  # An authorized response may omit the optional label.

    code, out, err = run(monkeypatch, "show", IDENT)

    assert (code, err) == (0, "")
    assert "  state:                  uploading\n" in out
    assert "  manifest sha256:        not sealed yet\n" in out
    assert "not allowed to read names" not in out and "label:" not in out

    code, out, err = run(monkeypatch, "list")

    assert (code, err) == (0, "")
    assert "  uploading  " in out and "manifest=not-sealed-yet" in out
    assert "not-allowed-to-read-names" not in out and "label=" not in out


@pytest.mark.parametrize("state", ["deleting", "deleted"])
def test_post_seal_states_without_a_hash_do_not_say_unsealed(served, tmp_path, monkeypatch, state):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    hidden = replace(served.service._view(), label=None, manifest_sha256=None, state=state)
    monkeypatch.setattr(served.service, "get", lambda *args: hidden)
    monkeypatch.setattr(served.service, "list", lambda *args, **kwargs: [hidden])

    code, out, _ = run(monkeypatch, "show", IDENT)

    assert code == 0 and f"  state:                  {state}\n" in out
    assert "not allowed to read names" in out and "not sealed yet" not in out

    code, out, _ = run(monkeypatch, "list")

    assert code == 0 and f"  {state}  " in out
    assert "not-allowed-to-read-names" in out and "not-sealed-yet" not in out


def test_list_pages_once_exposes_the_cursor_and_escapes_labels(served, monkeypatch):
    base = served.service._view()
    expires = datetime(2027, 1, 1, tzinfo=UTC)
    served.service.listed = [
        replace(
            base,
            id=UUID(int=SET.int + number),
            state="ready",
            label="bad\nlabel" if number == 0 else f"set {number}",
            manifest_sha256=f"{number:064x}",
            kept=number % 2 == 0,
            expires_at=None if number % 2 == 0 else expires,
        )
        for number in range(101)
    ]

    code, out, err = run(monkeypatch, "list", "--json")

    assert code == 0
    payload = json.loads(out)
    cursor = payload["next_after"]
    assert len(payload["file_sets"]) == 100
    assert cursor == str(UUID(int=SET.int + 99))
    assert payload["held_bytes"] == 0
    assert err == ""

    code, out, _ = run(monkeypatch, "list")

    assert code == 0
    assert len(out.splitlines()) == 101
    assert "bad\\x0alabel" in out and "bad\nlabel" not in out
    assert out.splitlines()[-1] == (
        f"More file sets matched; next page: --page {cursor}, in a repeat of this command "
        "with every other option unchanged"
    )
    code, out, _ = run(monkeypatch, "list", "--page", cursor, "--json")
    assert code == 0
    following = json.loads(out)
    assert len(following["file_sets"]) == 1
    assert following["next_after"] is None and following["held_bytes"] is None
    served.service.listed = []
    assert run(monkeypatch, "list")[1] == "No file sets.\n"


def test_files_reads_one_real_page_and_escapes_text_but_not_json(
    served, store, tmp_path, monkeypatch
):
    monkeypatch.setattr(manifest, "PAGE_FILES", 2)
    root = tmp_path / "input"
    root.mkdir()
    for path, body in (("a.txt", b"a"), ("b.txt", b"bb"), ("c.txt", b"ccc")):
        (root / path).write_bytes(body)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    # A Controller may hold a name written before control characters were refused.
    served.service.entries[1] = replace(served.service.entries[1], path="b\nname.txt")
    before = len(served.requests)

    code, out, err = run(monkeypatch, "files", IDENT)

    assert (code, err) == (0, "")
    assert "b\\x0aname.txt" in out and "b\nname.txt" not in out
    assert "More files matched; next page: --page 1" in out
    assert [name for name, _ in served.requests[before:]] == ["GetFileSetFiles"]
    assert [request.number for name, request in served.requests[before:]] == [0]
    assert "X-Amz-Signature" not in out + err and store.endpoint_url not in out + err

    code, out, err = run(monkeypatch, "files", IDENT, "--page", "1", "--json")

    assert (code, err) == (0, "")
    payload = json.loads(out)
    assert payload["next_page"] is None
    assert [(record["place"], record["path"], record["size"]) for record in payload["files"]] == [
        (2, "c.txt", 3)
    ]
    assert [name for name, _ in served.requests[before + 1 :]] == ["GetFileSetFiles"]

    code, out, _ = run(monkeypatch, "files", IDENT, "--json")

    assert code == 0
    assert json.loads(out)["files"][1]["path"] == "b\nname.txt"
    assert json.loads(out)["next_page"] == 1
    assert [name for name, _ in served.requests[before:]] == ["GetFileSetFiles"] * 3


def test_keep_and_delete_use_the_real_rpc_and_show_the_result(served, tmp_path, monkeypatch):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    before = len(served.requests)
    kept = replace(served.service._view(), kept=True, expires_at=None)
    served.service.answers["set_kept"] = kept

    code, out, err = run(monkeypatch, "keep", IDENT)

    assert (code, err) == (0, "")
    assert "  kept:                   yes\n" in out and "  expires:                -\n" in out
    [(name, request)] = served.requests[before:]
    assert (name, request.file_set_id, request.kept) == ("SetFileSetKept", IDENT, True)

    before = len(served.requests)
    served.service.answers["set_kept"] = replace(kept, kept=False)
    code, out, _ = run(monkeypatch, "keep", IDENT, "--off")
    assert code == 0 and "  kept:                   no\n" in out
    [(name, request)] = served.requests[before:]
    assert (name, request.kept) == ("SetFileSetKept", False)

    before = len(served.requests)
    served.service.answers["request_deletion"] = replace(served.service._view(), state="deleting")
    code, out, err = run(monkeypatch, "delete", IDENT, "--remove-names", "--yes")
    assert (code, err) == (0, "") and "  state:                  deleting\n" in out
    [(name, request)] = served.requests[before:]
    assert (name, request.file_set_id, request.remove_names) == (
        "DeleteFileSet",
        IDENT,
        True,
    )


@pytest.mark.parametrize(
    ("action", "rpc"), [("keep", "SetFileSetKept"), ("delete", "DeleteFileSet")]
)
def test_lost_keep_and_delete_answers_name_the_cli_show_command(
    served, tmp_path, monkeypatch, action, rpc
):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    changing_answer(served, action)
    served.requests.clear()
    served.late[rpc] = [(grpc.StatusCode.DEADLINE_EXCEEDED, "answer lost")]
    argv = (action, IDENT, "--yes") if action == "delete" else (action, IDENT)

    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (1, "")
    assert f"`nest files show {IDENT}`" in err
    assert "nest.file_set(" not in err
    assert [name for name, _ in served.requests] == [rpc]


@pytest.mark.parametrize(
    ("action", "rpc"), [("keep", "SetFileSetKept"), ("delete", "DeleteFileSet")]
)
@pytest.mark.parametrize("spelling", ["upper-case", "hyphenless"])
def test_lost_keep_and_delete_answers_normalize_every_valid_uuid_spelling(
    served, tmp_path, monkeypatch, action, rpc, spelling
):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    normalized = str(UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"))
    view = replace(served.service._view(), id=UUID(normalized))
    monkeypatch.setattr(served.service, "_view", lambda: view)
    changing_answer(served, action)
    served.requests.clear()
    served.late[rpc] = [(grpc.StatusCode.DEADLINE_EXCEEDED, "answer lost")]
    ident = normalized.upper() if spelling == "upper-case" else UUID(normalized).hex
    argv = (action, ident, "--yes", "--remove-names") if action == "delete" else (action, ident)

    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (1, "")
    assert f"`nest files show {normalized}`" in err
    assert f"nest files show {ident}" not in err
    assert "nest.file_set(" not in err
    [(name, request)] = served.requests
    assert (name, request.file_set_id) == (rpc, normalized)
    if action == "delete":
        assert request.remove_names is True


@pytest.mark.parametrize(
    ("action", "rpc"), [("keep", "SetFileSetKept"), ("delete", "DeleteFileSet")]
)
def test_ctrl_c_after_a_real_keep_or_delete_call_names_the_show_command(
    served, tmp_path, monkeypatch, action, rpc
):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    changing_answer(served, action)
    served.requests.clear()

    def interrupt_after_the_call(answer):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_set_calls.FileSet, "_read", interrupt_after_the_call)
    argv = (action, IDENT, "--yes", "--remove-names") if action == "delete" else (action, IDENT)

    code, out, err = run(monkeypatch, *argv)

    assert code == 130, err
    assert out == ""
    assert "may have been" in err
    assert f"`nest files show {IDENT}`" in err
    assert "nest: cancelled" not in err
    [(name, request)] = served.requests
    assert name == rpc
    if action == "delete":
        assert request.remove_names is True


@pytest.mark.parametrize(
    ("action", "rpc"), [("keep", "SetFileSetKept"), ("delete", "DeleteFileSet")]
)
def test_ctrl_c_while_the_changing_act_closes_keeps_the_post_call_warning(
    served, tmp_path, monkeypatch, action, rpc
):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    normalized = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    view = replace(served.service._view(), id=UUID(normalized))
    monkeypatch.setattr(served.service, "_view", lambda: view)
    changing_answer(served, action)
    served.requests.clear()
    real_exit = file_set_calls._Act.__exit__

    def interrupt_after_closing(self, *args):
        real_exit(self, *args)
        raise KeyboardInterrupt

    monkeypatch.setattr(file_set_calls._Act, "__exit__", interrupt_after_closing)
    ident = normalized.upper()
    argv = (action, ident, "--yes", "--remove-names") if action == "delete" else (action, ident)

    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (130, "")
    assert "may have been" in err
    assert f"`nest files show {normalized}`" in err
    assert f"nest files show {ident}" not in err
    assert "nest: cancelled" not in err
    [(name, request)] = served.requests
    assert (name, request.file_set_id) == (rpc, normalized)
    if action == "delete":
        assert request.remove_names is True


@pytest.mark.parametrize(
    ("action", "rpc"), [("keep", "SetFileSetKept"), ("delete", "DeleteFileSet")]
)
def test_ctrl_c_while_the_changed_result_is_printed_keeps_the_post_call_warning(
    served, tmp_path, monkeypatch, action, rpc
):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    changing_answer(served, action)
    served.requests.clear()

    def interrupt_printing(found):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_print_file_set", interrupt_printing)
    argv = (action, IDENT, "--yes", "--remove-names") if action == "delete" else (action, IDENT)

    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (130, "")
    assert "may have been" in err
    assert f"`nest files show {IDENT}`" in err
    assert "nest: cancelled" not in err
    [(name, request)] = served.requests
    assert name == rpc
    if action == "delete":
        assert request.remove_names is True


@pytest.mark.parametrize("answer", [" YES \n", "y\n"])
def test_delete_terminal_affirmation_prompts_on_stderr_and_makes_one_request(
    served, monkeypatch, answer
):
    served.service.answers["request_deletion"] = replace(served.service._view(), state="deleting")

    code, out, err = run(monkeypatch, "delete", IDENT, terminal=True, answer=answer)

    assert code == 0 and "  state:                  deleting\n" in out
    assert err == f"Delete file set {IDENT}? This cannot be undone. [y/N] "
    assert [name for name, _ in served.requests] == ["DeleteFileSet"]


def test_delete_remove_names_prompt_says_the_label_and_file_names_go_too(served, monkeypatch):
    served.service.answers["request_deletion"] = replace(served.service._view(), state="deleting")

    code, out, err = run(
        monkeypatch, "delete", IDENT, "--remove-names", terminal=True, answer="yes\n"
    )

    assert code == 0 and "  state:                  deleting\n" in out
    assert err == (
        f"Delete file set {IDENT}? Its label and file names go too. This cannot be undone. [y/N] "
    )
    [(name, request)] = served.requests
    assert (name, request.remove_names) == ("DeleteFileSet", True)


@pytest.mark.parametrize("answer", ["no\n", "\n", ""])
def test_delete_negative_empty_or_eof_cancels_without_any_request(served, monkeypatch, answer):
    code, out, err = run(monkeypatch, "delete", IDENT, terminal=True, answer=answer)

    assert (code, out) == (1, "")
    assert err.endswith("[y/N] nest: deletion cancelled.\n")
    assert served.requests == []


def test_delete_yes_please_is_not_an_affirmative_answer(served, monkeypatch):
    code, out, err = run(monkeypatch, "delete", IDENT, terminal=True, answer="yes please\n")

    assert (code, out) == (1, "")
    assert err.endswith("[y/N] nest: deletion cancelled.\n")
    assert served.requests == []


def test_delete_unterminated_y_at_eof_cancels_without_a_request(served, monkeypatch):
    code, out, err = run(monkeypatch, "delete", IDENT, terminal=True, answer="y")

    assert (code, out) == (1, "")
    assert err.endswith("[y/N] nest: deletion cancelled.\n")
    assert served.requests == []


@pytest.mark.parametrize(
    ("stdin_terminal", "stderr_terminal"),
    [(False, True), (True, False)],
    ids=["only stdin redirected", "only stderr redirected"],
)
def test_delete_refuses_when_only_one_terminal_stream_is_redirected(
    served, monkeypatch, stdin_terminal, stderr_terminal
):
    code, out, err = run(
        monkeypatch,
        "delete",
        IDENT,
        answer="yes\n",
        stdin_terminal=stdin_terminal,
        stderr_terminal=stderr_terminal,
    )

    assert (code, out) == (2, "")
    assert "delete needs a terminal answer, or --yes" in err
    assert "[y/N]" not in err
    assert served.requests == []


def test_delete_with_closed_standard_input_is_wrong_use_without_a_traceback(served, monkeypatch):
    closed = Terminal()
    closed.close()

    code, out, err = run(monkeypatch, "delete", IDENT, stdin=closed, stderr_terminal=True)

    assert (code, out) == (2, "")
    assert "delete needs a terminal answer, or --yes" in err
    assert "Traceback" not in err and "[y/N]" not in err
    assert served.requests == []


def test_delete_drops_typed_ahead_input_before_printing_the_question(served, monkeypatch):
    class FlushingTermios:
        TCIFLUSH = 0
        calls = 0

        @classmethod
        def tcflush(cls, descriptor, queue):
            assert (descriptor, queue) == (37, cls.TCIFLUSH)
            assert cast(Terminal, sys.stderr).getvalue() == "", (
                "the question must not be printed yet"
            )
            cls.calls += 1
            sys.stdin.seek(0)
            sys.stdin.truncate(0)
            sys.stdin.write("no\n")
            sys.stdin.seek(0)

    monkeypatch.setattr(cli, "termios", FlushingTermios, raising=False)
    monkeypatch.setattr(Terminal, "fileno", lambda self: 37)

    code, out, err = run(monkeypatch, "delete", IDENT, terminal=True, answer="y\n")

    assert (code, out) == (1, "")
    assert FlushingTermios.calls == 1
    assert err.endswith("[y/N] nest: deletion cancelled.\n")
    assert served.requests == []


def test_delete_termios_error_is_clean_wrong_use_without_a_question_or_request(served, monkeypatch):
    def cannot_flush(descriptor, queue):
        raise termios.error("the terminal is gone")

    monkeypatch.setattr(cli.termios, "tcflush", cannot_flush)
    monkeypatch.setattr(Terminal, "fileno", lambda self: 37)

    code, out, err = run(monkeypatch, "delete", IDENT, terminal=True, answer="yes\n")

    assert (code, out) == (2, "")
    assert "cannot discard waiting terminal input" in err
    assert "Traceback" not in err and "[y/N]" not in err
    assert served.requests == []


def test_delete_terminal_answer_works_without_termios(served, monkeypatch):
    served.service.answers["request_deletion"] = replace(served.service._view(), state="deleting")
    monkeypatch.setattr(cli, "termios", None, raising=False)

    code, out, _ = run(monkeypatch, "delete", IDENT, terminal=True, answer=" YES \n")

    assert code == 0 and "  state:                  deleting\n" in out
    assert [name for name, _ in served.requests] == ["DeleteFileSet"]


def test_delete_does_not_sign_in_before_a_terminal_yes(served, monkeypatch):
    served.service.answers["request_deletion"] = replace(served.service._view(), state="deleting")
    answered = False
    sessions = []
    real_session = file_set_calls.client._session

    def answering(self):
        nonlocal answered
        answered = True
        return "yes\n"

    def session(*args, **kwargs):
        assert answered, "sign-in started before the terminal answer"
        sessions.append(True)
        return real_session(*args, **kwargs)

    monkeypatch.setattr(Terminal, "readline", answering)
    monkeypatch.setattr(file_set_calls.client, "_session", session)

    code, out, _ = run(monkeypatch, "delete", IDENT, terminal=True)

    assert code == 0 and "  state:                  deleting\n" in out
    assert sessions == [True]
    assert [name for name, _ in served.requests] == ["DeleteFileSet"]


def test_delete_yes_skips_the_prompt_and_nonterminal_never_asks(served, monkeypatch):
    served.service.answers["request_deletion"] = replace(served.service._view(), state="deleting")
    code, _, err = run(monkeypatch, "delete", IDENT, "--yes")
    assert (code, err) == (0, "")
    assert [name for name, _ in served.requests] == ["DeleteFileSet"]

    before = list(served.requests)
    code, out, err = run(monkeypatch, "delete", IDENT)
    assert (code, out) == (2, "")
    assert "delete needs a terminal answer, or --yes" in err
    assert "[y/N]" not in err and served.requests == before


def test_delete_invalid_id_is_refused_before_a_prompt_or_request(served, monkeypatch):
    code, out, err = run(monkeypatch, "delete", "not-a-uuid", terminal=True, answer="yes\n")

    assert (code, out) == (2, "")
    assert "ID is not a valid UUID" in err and "[y/N]" not in err
    assert served.requests == []


def test_delete_ctrl_c_makes_no_request(served, monkeypatch):
    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(Terminal, "readline", interrupted)
    code, out, err = run(monkeypatch, "delete", IDENT, terminal=True)

    assert (code, out) == (130, "")
    assert "[y/N]" in err and "nest: cancelled" in err
    assert served.requests == []


@pytest.mark.parametrize("own", [False, True])
def test_days_reports_project_or_deployment_retention(served, monkeypatch, own):
    served.service.answers["days"] = 7 if own else None

    expected = 7 if own else 30
    code, out, err = run(monkeypatch, "days")

    assert (code, err) == (0, "")
    assert f"Unkept file sets stay for {expected} days." in out
    assert f"set by Project: {'yes' if own else 'no (deployment default)'}" in out
    code, out, _ = run(monkeypatch, "days", "--json")
    assert code == 0 and json.loads(out) == {"retention_days": expected, "own": own}
    assert [name for name, _ in served.requests] == ["GetProjectFileDays"] * 2


def test_new_id_commands_validate_locally_and_refuse_bad_pages(served, monkeypatch):
    before = list(served.requests)
    for argv in (("files", "bad"), ("keep", "bad"), ("show", "bad")):
        code, out, err = run(monkeypatch, *argv)
        assert (code, out) == (2, "")
        assert "ID is not a valid UUID" in err and "file_set_id" not in err
    for page in (manifest.SET_PAGES, -1):
        code, out, err = run(monkeypatch, "files", IDENT, "--page", str(page))
        assert (code, out) == (2, "")
        assert f"--page is a whole number from 0 to {manifest.SET_PAGES - 1}." in err
        assert "The number of a page" not in err
    assert served.requests == before


@pytest.mark.parametrize("action", ["keep", "delete"])
def test_keep_and_delete_have_no_json_option(action):
    with pytest.raises(SystemExit) as refused:
        cli._parser().parse_args(["files", action, IDENT, "--json"])
    assert refused.value.code == 2


@pytest.mark.parametrize("option", ["--y", "--remove-n"])
def test_delete_rejects_abbreviated_options_as_wrong_use_without_a_request(
    served, monkeypatch, option
):
    with pytest.raises(SystemExit) as refused:
        run(monkeypatch, "delete", IDENT, option)

    assert refused.value.code == 2
    assert served.requests == []


def test_refusal_wrong_use_and_connection_errors_keep_their_exit_codes(
    served, tmp_path, monkeypatch
):
    served.endings["GetFileSet"] = [(grpc.StatusCode.NOT_FOUND, "No file set with that ID")]
    code, out, err = run(monkeypatch, "show", IDENT)
    assert (code, out) == (1, "")
    assert "NOT_FOUND" in err

    served.endings["GetFileSet"] = [
        None,
        (grpc.StatusCode.NOT_FOUND, "No file set with that ID", "not_found"),
    ]
    code, out, err = run(monkeypatch, "download", IDENT, str(tmp_path / "out"))
    assert code == 1
    assert "Take the download up again" not in err
    assert "nest files download" not in err
    assert "nest.download_files" not in err

    code, out, err = run(monkeypatch, "download", "not-a-uuid", str(tmp_path / "out"))
    assert (code, out) == (2, "")
    assert "ID is not a valid UUID" in err
    assert "file_set_id is not a valid UUID" not in err
    root = folder(tmp_path)
    code, out, err = run(monkeypatch, "upload", str(root), "--jobs", "0")
    assert (code, out) == (2, "")
    assert "jobs is from 1 to 16" in err
    code, out, err = run(monkeypatch, "upload", str(root), "--resume", "not-a-uuid")
    assert (code, out) == (2, "")
    assert "--resume is not a valid UUID" in err
    assert not served.service.entries

    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", "127.0.0.1:1")
    code, out, err = run(monkeypatch, "show", IDENT)
    assert (code, out) == (3, "")
    assert "nest:" in err


@pytest.mark.parametrize("case", ["label", "page", "unmatched", "pattern_words", "all_excluded"])
def test_validation_errors_name_actual_cli_options(served, tmp_path, monkeypatch, case):
    root = folder(tmp_path)
    if case == "label":
        argv = ("upload", str(root), "--label", "inputs", "--resume", IDENT)
        wanted = "--label names a new file set, so it is not given with --resume."
        unwanted = "file_set_id"
    elif case == "page":
        argv = ("list", "--page", "not-a-uuid")
        wanted = "--page is the ID of the last file set of the page before."
        unwanted = "after is the file_set_id"
    elif case in ("unmatched", "pattern_words"):
        pattern = "absent" if case == "unmatched" else "a of exclude b"
        argv = ("upload", str(root), "--exclude", pattern)
        wanted = f'The pattern "{pattern}" of --exclude matches no file in the folder.'
        unwanted = f'The pattern "{pattern}" of exclude '
    else:
        argv = ("upload", str(root), "--exclude", "*")
        wanted = "--exclude took every file"
        unwanted = "nest: exclude took every file"

    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (2, "")
    assert wanted in err and unwanted not in err


def test_upload_diagnostic_preserves_literal_replacement_tokens_in_a_folder(
    served, tmp_path, monkeypatch
):
    root = tmp_path / "folder `nest.file_sets()` file_set_id"
    root.mkdir()
    (root / "a.txt").write_bytes(b"faces")

    code, out, err = run(monkeypatch, "upload", str(root), "--exclude", "*")

    assert (code, out) == (2, "")
    assert err == (
        f"nest: --exclude took every file of the folder {root}, so there is no file to send.\n"
    )


def test_resume_unmatched_pattern_names_exclude_and_preserves_literal_tokens(
    served, tmp_path, monkeypatch
):
    root = folder(tmp_path)
    real_seal = file_set_calls.seal

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_set_calls, "seal", interrupted)
    assert run(monkeypatch, "upload", str(root))[0] == 130
    monkeypatch.setattr(file_set_calls, "seal", real_seal)
    pattern = "absent `nest.file_sets()` file_set_id"

    code, out, err = run(monkeypatch, "upload", str(root), "--resume", IDENT, "--exclude", pattern)

    assert (code, out) == (2, "")
    assert err == (
        f'nest: The pattern "{pattern}" of --exclude matches no file in the folder. '
        f"The ID of the file set is {IDENT}.\n"
    )


@pytest.mark.parametrize("kind", ["pattern", "folder"])
def test_resume_user_text_holding_the_whole_sdk_read_instruction_is_unchanged(
    served, tmp_path, monkeypatch, kind
):
    root = folder(tmp_path)
    real_seal = file_set_calls.seal

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_set_calls, "seal", interrupted)
    assert run(monkeypatch, "upload", str(root))[0] == 130
    monkeypatch.setattr(file_set_calls, "seal", real_seal)
    phrase = f"Read the set with `nest.file_set('{IDENT}')`"
    if kind == "pattern":
        supplied = phrase
        directory = root
        expected = f'nest: The pattern "{phrase}" of --exclude matches no file in the folder.\n'
    else:
        supplied = "*"
        directory = tmp_path / phrase
        directory.mkdir()
        (directory / "a.txt").write_bytes(b"faces")
        expected = (
            f"nest: --exclude took every file of the folder {directory}, so there is no file "
            "to send.\n"
        )

    code, out, err = run(
        monkeypatch, "upload", str(directory), "--resume", IDENT, "--exclude", supplied
    )

    assert (code, out) == (2, "")
    assert err == expected
    assert "nest files show" not in err


def test_a_file_in_the_way_has_no_take_up_again_advice(served, tmp_path, monkeypatch):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    outdir = tmp_path / "out"
    outdir.mkdir()
    (outdir / "keep.txt").write_bytes(b"different")

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "")
    assert "Take the download up again" not in err
    assert "nest files download" not in err


def test_download_permission_denial_has_no_retry_advice(served, tmp_path, monkeypatch):
    served.endings["GetFileSet"] = [(grpc.StatusCode.PERMISSION_DENIED, "denied")]

    code, out, err = run(monkeypatch, "download", IDENT, str(tmp_path / "out"))

    assert (code, out) == (1, "")
    assert "Take the download up again" not in err
    assert "nest files download" not in err


def test_download_of_a_non_ready_set_has_no_retry_advice(served, tmp_path, monkeypatch):
    root = folder(tmp_path)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_set_calls, "seal", interrupted)
    assert run(monkeypatch, "upload", str(root))[0] == 130

    code, out, err = run(monkeypatch, "download", IDENT, str(tmp_path / "out"))

    assert (code, out) == (1, "")
    assert "Take the download up again" not in err
    assert "nest files download" not in err


@pytest.mark.parametrize("failure", ["folder_is_file", "http_400"])
def test_permanent_download_failures_have_no_retry_advice(
    served, store, tmp_path, monkeypatch, failure
):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0
    outdir = tmp_path / "out"
    if failure == "folder_is_file":
        outdir.write_bytes(b"not a folder")
    else:
        store.then(status=400)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == ((2 if failure == "folder_is_file" else 1), "")
    assert "Take the download up again" not in err
    assert "nest files download" not in err


@pytest.mark.parametrize("failure", ["connection", "store"])
def test_transient_download_failures_print_exact_retry_advice(
    served, store, tmp_path, monkeypatch, failure
):
    outdir = tmp_path / "out"
    if failure == "connection":
        served.endings["GetFileSet"] = [(grpc.StatusCode.UNAVAILABLE, "overloaded")]
    else:
        root = tmp_path / "input"
        root.mkdir()
        (root / "keep.txt").write_bytes(b"faces")
        assert run(monkeypatch, "upload", str(root))[0] == 0
        store.then(times=3, status=503)
        monkeypatch.setattr(file_set_calls, "_halt", lambda *args: False)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir), "--jobs", "2", "--json")

    assert (code, out) == ((3 if failure == "connection" else 1), "")
    assert "nest: the files that are whole are kept. Take the download up again as follows\n" in err
    continued = parsed_continuation(continuation(err))
    assert (continued.file_set_id, continued.directory) == (IDENT, str(outdir))
    assert (continued.jobs, continued.json) == (2, True)


def test_real_connection_refusal_gets_retry_advice(served, store, tmp_path, monkeypatch):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)
    store.stop()
    try:
        code, out, err = run(monkeypatch, "download", IDENT, str(outdir))
    finally:
        store.start()

    assert (code, out) == (1, "")
    assert "the file store could not be reached" in err
    assert "Take the download up again" in err


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        TimeoutError("The read timed out"),
    ],
    ids=["reset", "read timeout"],
)
def test_real_answer_read_errors_get_retry_advice(served, store, tmp_path, monkeypatch, error):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)
    asked = []
    breaking(monkeypatch, error, asked)
    monkeypatch.setattr(file_set_calls, "_halt", lambda *args: False)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "") and asked == ["GET"] * 3
    assert "answer of the file store could not be read" in err
    assert "Take the download up again" in err
    assert store.link_requests == []


def test_real_short_bodies_get_retry_advice(served, store, tmp_path, monkeypatch):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)
    store.then(times=3, short=2)
    monkeypatch.setattr(file_set_calls, "_halt", lambda *args: False)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "") and store.link_requests == ["GET"] * 3
    assert "3 bytes fewer than the size of the file" in err
    assert "Take the download up again" in err


def test_three_real_refused_links_get_retry_advice(served, store, tmp_path, monkeypatch):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)
    store.refuse_links = 3
    monkeypatch.setattr(file_set_calls, "_halt", lambda *args: False)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "") and store.link_requests == ["GET"] * 3
    assert "was refused" in err and "Take the download up again" in err


def test_controller_timeout_and_unavailable_file_store_get_retry_advice(
    served, store, tmp_path, monkeypatch
):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)
    served.endings["GetFileSet"] = [(grpc.StatusCode.DEADLINE_EXCEEDED, "deadline")]

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "")
    assert "Take the download up again" in err

    served.endings.clear()
    served.requests.clear()
    served.endings["GetFileSetDownloadLinks"] = [
        (grpc.StatusCode.UNAVAILABLE, "file store unavailable", "file_store")
    ]
    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))
    assert (code, out) == (1, "")
    assert "Take the download up again" in err
    assert [name for name, _ in served.requests].count("GetFileSetDownloadLinks") == 1


@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EDQUOT], ids=["ENOSPC", "EDQUOT"])
def test_real_no_room_write_errors_get_retry_advice(served, store, tmp_path, monkeypatch, number):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)

    def full(out, block):
        raise OSError(number, os.strerror(number))

    monkeypatch.setattr(file_transfer, "_write", full)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "") and store.link_requests == ["GET"]
    assert "has no space left" in err and "Take the download up again" in err


def test_real_preflight_no_room_gets_retry_advice_without_a_store_request(
    served, store, tmp_path, monkeypatch
):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)
    monkeypatch.setattr(file_transfer, "free_bytes", lambda root: 0)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "") and store.link_requests == []
    assert "Nothing was written" in err and "Take the download up again" in err


def fail_at_file_stage(monkeypatch, stage, number):
    """Makes temporary-file creation or the final rename fail with `number`."""

    def full(*args, **kwargs):
        raise OSError(number, os.strerror(number), "temporary.part")

    if stage == "create":
        monkeypatch.setattr(file_transfer, "_created", full)
        return

    def no_link(*args, **kwargs):
        raise OSError(errno.EPERM, "A link cannot be made here")

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "rename", full)


@pytest.mark.parametrize("stage", ["create", "final rename"])
@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EDQUOT], ids=["ENOSPC", "EDQUOT"])
def test_real_no_room_at_creation_or_final_rename_gets_retry_advice(
    served, store, tmp_path, monkeypatch, stage, number
):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)
    fail_at_file_stage(monkeypatch, stage, number)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "")
    assert "has no space left" in err and "Take the download up again" in err
    assert store.link_requests == ([] if stage == "create" else ["GET"])
    assert [path for path in outdir.rglob("*") if not path.is_dir()] == []


@pytest.mark.parametrize("stage", ["create", "final rename"])
def test_permanent_creation_and_final_rename_errors_keep_errno_and_get_no_advice(
    served, store, tmp_path, monkeypatch, stage
):
    outdir = uploaded_one(served, store, tmp_path, monkeypatch)
    fail_at_file_stage(monkeypatch, stage, errno.EROFS)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "")
    assert os.strerror(errno.EROFS) in err
    assert "Take the download up again" not in err and "nest files download" not in err
    assert store.link_requests == ([] if stage == "create" else ["GET"])
    assert [path for path in outdir.rglob("*") if not path.is_dir()] == []


def fail_at_subfolder_creation(monkeypatch, number):
    """Makes the one subfolder of a nested download fail before any store read."""
    real_mkdir = os.mkdir

    def full(name, *args, **kwargs):
        if name != "nested":
            return real_mkdir(name, *args, **kwargs)
        raise OSError(number, os.strerror(number), name)

    monkeypatch.setattr(os, "mkdir", full)


def uploaded_nested(served, store, tmp_path, monkeypatch):
    """One sealed nested file and an empty existing download root."""
    root = tmp_path / "input"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "keep.txt").write_bytes(b"faces")
    assert run(monkeypatch, "upload", str(root))[0] == 0
    served.requests.clear()
    store.link_requests.clear()
    outdir = tmp_path / "out"
    outdir.mkdir()
    return outdir


@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EDQUOT], ids=["ENOSPC", "EDQUOT"])
def test_real_no_room_while_a_download_subfolder_is_made_gets_retry_advice(
    served, store, tmp_path, monkeypatch, number
):
    outdir = uploaded_nested(served, store, tmp_path, monkeypatch)
    fail_at_subfolder_creation(monkeypatch, number)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "")
    assert "has no space left" in err and "Take the download up again" in err
    assert store.link_requests == []
    assert [name for name, _ in served.requests] == [
        "GetFileSet",
        "GetFileSetPages",
        "GetFileSetFiles",
    ]
    assert list(outdir.iterdir()) == []


def test_permanent_subfolder_creation_error_keeps_errno_and_gets_no_advice(
    served, store, tmp_path, monkeypatch
):
    outdir = uploaded_nested(served, store, tmp_path, monkeypatch)
    fail_at_subfolder_creation(monkeypatch, errno.EROFS)

    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (1, "")
    assert os.strerror(errno.EROFS) in err
    assert "Take the download up again" not in err and "nest files download" not in err
    assert store.link_requests == []
    assert list(outdir.iterdir()) == []


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl makes no certificate")
def test_real_tls_certificate_failure_never_gets_retry_advice(tls_served, tmp_path, monkeypatch):
    served, store, _certificate = tls_served
    entries = [manifest.Entry("keep.txt", 5, hashlib.sha256(b"faces").hexdigest())]
    page = manifest.page(entries, 0)
    page_hash = manifest.page_hash(page)
    served.service.entries = entries
    served.service.hashes = [page_hash]
    served.service.state = "ready"
    store._store(f"sets/{IDENT}/pages/0-{page_hash}", page)
    store._store(f"sets/{IDENT}/files/000000", b"faces")
    store.link_requests.clear()

    code, out, err = run(monkeypatch, "download", IDENT, str(tmp_path / "out"))

    assert (code, out) == (1, "") and store.link_requests == []
    assert "the file store could not be reached" in err
    assert "Take the download up again" not in err
    assert "nest files download" not in err


def test_parser_refuses_missing_exclude_and_unknown_options():
    with pytest.raises(SystemExit) as refused:
        cli.main(["files", "upload", "folder", "--exclude"])
    assert refused.value.code == 2
    with pytest.raises(SystemExit) as refused:
        cli.main(["files", "list", "--unknown"])
    assert refused.value.code == 2


@pytest.mark.parametrize("action", ["upload", "download"])
def test_ctrl_c_gives_a_cli_continuation_with_original_excludes(
    served, tmp_path, monkeypatch, action
):
    root = folder(tmp_path)
    if action == "download":
        assert run(monkeypatch, "upload", str(root))[0] == 0
        argv = ("download", IDENT, str(tmp_path / "out"))
    else:
        argv = ("upload", str(root), "--exclude", ".env", "--exclude", "*.tmp")

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_set_calls, "as_completed", interrupted)
    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (130, "")
    continued = parsed_continuation(continuation(err))
    if action == "upload":
        assert (continued.directory, continued.resume) == (str(root), IDENT)
        assert continued.exclude == [".env", "*.tmp"]
        assert "file_set_id=" not in err
    else:
        assert (continued.file_set_id, continued.directory) == (IDENT, str(tmp_path / "out"))
        assert "nest.download_files" not in err
    assert "nest: cancelled" in err
    assert "X-Amz-Signature" not in err


def test_control_characters_in_the_upload_folder_have_no_printed_command(
    served, tmp_path, monkeypatch
):
    root = tmp_path / "bad\nfolder\x1b"
    root.mkdir()
    (root / "a.txt").write_bytes(b"faces")

    code, out, err = run(monkeypatch, "upload", str(root))

    assert code == 0
    assert out.startswith(f"File set {IDENT}\n")
    assert "Repeat the upload" in err
    assert not any(line.startswith("nest files ") for line in err.splitlines())
    assert "bad\nfolder" not in err and "\x1b" not in err


def test_control_characters_in_the_download_folder_have_no_printed_command(
    served, tmp_path, monkeypatch
):
    root = folder(tmp_path)
    assert run(monkeypatch, "upload", str(root))[0] == 0

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(file_set_calls, "as_completed", interrupted)
    outdir = tmp_path / "bad\nfolder\x1b"
    code, out, err = run(monkeypatch, "download", IDENT, str(outdir))

    assert (code, out) == (130, "")
    assert "Repeat the download" in err
    assert not any(line.startswith("nest files ") for line in err.splitlines())
    assert "bad\nfolder" not in err and "\x1b" not in err
