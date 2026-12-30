"""`nest files upload|download|list|show` over the real SDK and test stand-ins."""

import io
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

import grpc
import pytest
from file_store_standin import FileStore
from file_transfer_service_standin import TransferServicer
from test_file_set_rpc import SET
from test_project_limits_rpc import _serve

from nest import cli, file_set_calls, file_transfer

IDENT = str(SET)
BUCKET = "nest-files-cli-test"


@pytest.fixture
def store():
    with FileStore(bucket=BUCKET, access_key_id="testing", secret_access_key="secret") as held:
        yield held


@pytest.fixture
def served(store):
    yield from _serve(TransferServicer(store))


def run(monkeypatch, *argv):
    """Runs the CLI with separate in-memory result and diagnostic streams."""
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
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
    assert before_pages[0].splitlines()[0] == early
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


@pytest.mark.parametrize("case", ["label", "page", "unmatched", "all_excluded"])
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
    elif case == "unmatched":
        argv = ("upload", str(root), "--exclude", "absent")
        wanted = 'The pattern "absent" of --exclude matches no file in the folder.'
        unwanted = " of exclude "
    else:
        argv = ("upload", str(root), "--exclude", "*")
        wanted = "--exclude took every file"
        unwanted = "nest: exclude took every file"

    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (2, "")
    assert wanted in err and unwanted not in err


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
