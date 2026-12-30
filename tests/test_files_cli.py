"""`nest files upload|download|list|show` over the real SDK and test stand-ins."""

import io
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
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


def folder(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    (root / "keep.txt").write_bytes(b"faces")
    (root / "also.tmp").write_bytes(b"left out")
    (root / ".env").write_bytes(b"not sent")
    return root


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
    assert f"nest files upload {root} --resume {IDENT} --jobs 1" in err
    assert "--exclude .env --exclude '*.tmp'" in err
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
    root = folder(tmp_path)
    argv = ("upload", str(root), "--jobs", "1", "--exclude", ".env", "--exclude", "*.tmp")
    store.then(status=400)

    code, out, err = run(monkeypatch, *argv)

    assert (code, out) == (1, "")
    assert served.service.state == "uploading"
    assert f"nest files upload {root} --resume {IDENT} --jobs 1" in err
    assert "--exclude .env --exclude '*.tmp'" in err
    assert "file_set_id=" not in err
    early = []
    real = file_transfer._send_file

    def checking(*args, **kwargs):
        stream = sys.stderr
        assert isinstance(stream, io.StringIO)
        early.append(stream.getvalue())
        return real(*args, **kwargs)

    monkeypatch.setattr(file_transfer, "_send_file", checking)
    code, out, err = run(monkeypatch, *argv, "--resume", IDENT)

    assert code == 0
    assert err.startswith(f"nest: resuming file set {IDENT}.")
    assert IDENT in early[0]
    assert "--exclude .env --exclude '*.tmp'" in err
    assert out.startswith(f"File set {IDENT}\n")
    assert [entry.path for entry in served.service.entries] == ["keep.txt"]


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

    served.endings["GetFileSet"] = [(grpc.StatusCode.NOT_FOUND, "No file set with that ID")]
    code, out, err = run(monkeypatch, "download", IDENT, str(tmp_path / "out"))
    assert code == 1
    assert f"nest files download {IDENT} {tmp_path / 'out'}" in err
    assert "nest.download_files" not in err

    code, out, err = run(monkeypatch, "download", "not-a-uuid", str(tmp_path / "out"))
    assert (code, out) == (2, "")
    assert "file_set_id is not a valid UUID" in err
    code, out, err = run(monkeypatch, "upload", str(folder(tmp_path)), "--jobs", "0")
    assert (code, out) == (2, "")
    assert "jobs is from 1 to 16" in err
    assert not served.service.entries

    monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", "127.0.0.1:1")
    code, out, err = run(monkeypatch, "show", IDENT)
    assert (code, out) == (3, "")
    assert "nest:" in err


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
    if action == "upload":
        assert f"nest files upload {root} --resume {IDENT}" in err
        assert "--exclude .env --exclude '*.tmp'" in err
        assert "file_set_id=" not in err
    else:
        assert f"nest files download {IDENT} {tmp_path / 'out'}" in err
        assert "nest.download_files" not in err
    assert "nest: cancelled" in err
    assert "X-Amz-Signature" not in err


def test_continuation_escapes_control_characters_in_the_folder(served, tmp_path, monkeypatch):
    root = tmp_path / "bad\nfolder\x1b"
    root.mkdir()
    (root / "a.txt").write_bytes(b"faces")

    code, out, err = run(monkeypatch, "upload", str(root))

    assert code == 0
    assert out.startswith(f"File set {IDENT}\n")
    assert "bad\\x0afolder\\x1b" in err
    assert "bad\nfolder" not in err
    assert "\x1b" not in err
