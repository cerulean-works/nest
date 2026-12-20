"""The function's own output, apart from the worker job's log (#287)."""

import os
import subprocess
import sys
from pathlib import Path

import cloudpickle
import pytest

from nest import code_files, outcome, user_output

CLIENT_ROOT = Path("/Users/someone/work/proj")
"""The caller's source project, on the caller's machine."""


def run_worker(tmp_path, func, *, user_python: bool) -> subprocess.CompletedProcess:
    """
    Runs `nest.worker` as the worker script does; its stdout and stderr are the job
    log. The call is pickled as the SDK does, for a caller's project at `CLIENT_ROOT`.
    """
    input_path, output_path = tmp_path / "input.pkl", tmp_path / "output.pkl"
    input_path.write_bytes(code_files.dumps((func, (), {}), CLIENT_ROOT, {}))
    argv = [sys.executable, "-m", "nest.worker", str(input_path), str(output_path)]
    if user_python:
        argv.append(sys.executable)
    return subprocess.run(
        argv, env={**os.environ, "NEST_LOG_LEVEL": "INFO"}, capture_output=True, check=True
    )


@pytest.mark.parametrize("user_python", [False, True])
def test_the_functions_stdout_and_stderr_go_to_its_own_file_in_order(tmp_path, user_python):
    def chatty():
        import os
        import subprocess
        import sys

        print("out 1")
        print("err 1", file=sys.stderr)
        sys.stdout.write("out 2\n")
        os.write(2, b"err 2 from the file descriptor\n")
        subprocess.run([sys.executable, "-c", "print('from a child process')"], check=True)
        return 42

    job = run_worker(tmp_path, chatty, user_python=user_python)
    assert (tmp_path / "user.out").read_bytes() == (
        b"out 1\nerr 1\nout 2\nerr 2 from the file descriptor\nfrom a child process\n"
    )
    log = job.stdout + job.stderr
    # The worker's own lines stay in the job log, and none of the function's do.
    assert b"Worker execution" in log
    for line in (b"out 1", b"err 1", b"err 2", b"from a child process"):
        assert line not in log
    assert cloudpickle.loads((tmp_path / "output.pkl").read_bytes()) == 42


@pytest.mark.parametrize("user_python", [False, True])
def test_a_raised_exception_is_in_the_output_with_its_traceback(tmp_path, user_python):
    def boom():
        print("before")
        raise KeyError("detail 41aa")

    run_worker(tmp_path, boom, user_python=user_python)
    text = (tmp_path / "user.out").read_text()
    assert text.startswith("before\n")
    assert "Traceback (most recent call last)" in text
    assert "KeyError: 'detail 41aa'" in text
    assert outcome.parse((tmp_path / "outcome.json").read_bytes()).raised


def test_a_retry_in_the_same_directory_starts_a_new_file(tmp_path):
    (tmp_path / "user.out").write_bytes(b"an earlier attempt\n")

    def ok():
        print("this attempt")

    run_worker(tmp_path, ok, user_python=False)
    assert (tmp_path / "user.out").read_bytes() == b"this attempt\n"


def test_captured_restores_both_descriptors_and_line_buffering(tmp_path):
    before = (os.fstat(1).st_ino, os.fstat(2).st_ino)
    buffering = sys.stdout.line_buffering
    with user_output.captured(tmp_path):
        os.write(1, b"one\n")
        assert os.fstat(1).st_ino == os.fstat(2).st_ino == (tmp_path / "user.out").stat().st_ino
    assert (os.fstat(1).st_ino, os.fstat(2).st_ino) == before
    assert sys.stdout.line_buffering == buffering
    assert (tmp_path / "user.out").read_bytes() == b"one\n"


def test_captured_never_follows_a_symbolic_link(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_bytes(b"keep")
    (tmp_path / "user.out").symlink_to(target)
    with pytest.raises(OSError), user_output.captured(tmp_path):
        pass
    assert target.read_bytes() == b"keep"


def test_separates_output_by_protocol():
    assert not outcome.separates_output(None)
    assert not outcome.separates_output(outcome.SOURCE_PROTOCOL)
    assert outcome.separates_output(outcome.USER_OUTPUT_PROTOCOL)
    assert outcome.SCRIPT_PROTOCOL >= outcome.USER_OUTPUT_PROTOCOL


# What the user sees of a traceback (#327).

BOOM = """\
import json


def helper():
    return 1 / 0


def explode():
    print("about to fail")
    return helper()


def parse():
    return json.loads("not json")


def chained():
    try:
        helper()
    except ZeroDivisionError as exc:
        raise ValueError("wrapped") from exc
"""

CLIENT_FILE = str(CLIENT_ROOT / "pkg" / "boom.py")
"""Where the function was defined on the caller's machine; not a path on the worker."""


def _client_function(name: str, filename: str = CLIENT_FILE):
    """A function as cloudpickle sends one defined in the caller's `__main__` script."""
    namespace = {"__name__": "__main__"}
    exec(compile(BOOM, filename, "exec"), namespace)  # noqa: S102 - A script, as defined
    return namespace[name]


def _ship_source(job_dir) -> None:
    """The caller's project as the worker extracts it: `<job>/source/pkg/boom.py`."""
    (job_dir / "source" / "pkg").mkdir(parents=True)
    (job_dir / "source" / "pkg" / "boom.py").write_text(BOOM)


def _shown(tmp_path, func, *, user_python: bool) -> tuple[str, str, str]:
    """The Console Output, the traceback the SDK raises with, and the worker log."""
    job = run_worker(tmp_path, func, user_python=user_python)
    record = cloudpickle.loads((tmp_path / "output.pkl").read_bytes())
    log = (job.stdout + job.stderr).decode()
    return (tmp_path / "user.out").read_text(), record["traceback"], log


def _assert_no_host_path(text: str, tmp_path) -> None:
    for host in (str(tmp_path), sys.prefix, os.path.dirname(os.__file__), "/Users/someone"):
        assert host not in text
    for internal in ("nest/worker.py", "user_output.py", "user_runner.py", "cloudpickle"):
        assert internal not in text


@pytest.mark.parametrize("user_python", [False, True])
def test_a_traceback_shows_the_users_frames_with_project_paths_and_lines(tmp_path, user_python):
    _ship_source(tmp_path)
    output, traceback_text, log = _shown(
        tmp_path, _client_function("explode"), user_python=user_python
    )
    expected = (
        "Traceback (most recent call last):\n"
        '  File "pkg/boom.py", line 10, in explode\n'
        "    return helper()\n"
        '  File "pkg/boom.py", line 5, in helper\n'
        "    return 1 / 0\n"
        "           ~~^~~\n"
        "ZeroDivisionError: division by zero\n"
    )
    assert traceback_text == expected
    assert output == "about to fail\n" + expected
    _assert_no_host_path(output, tmp_path)
    # The worker log names the failure's type only: a platform administrator may
    # read it without reading the output (#430), so no message or traceback.
    assert "User function failed" in log
    assert "error_type=builtins.ZeroDivisionError" in log
    assert "division by zero" not in log
    assert "Traceback" not in log


@pytest.mark.parametrize("user_python", [False, True])
def test_a_file_outside_the_project_shows_no_host_directory(tmp_path, user_python):
    _ship_source(tmp_path)
    output, traceback_text, _ = _shown(tmp_path, _client_function("parse"), user_python=user_python)
    # The standard library's own frames, relative to it; the user's, to the project.
    assert '  File "pkg/boom.py", line 14, in parse\n' in traceback_text
    assert '  File "json/__init__.py", line ' in traceback_text
    assert "json.decoder.JSONDecodeError" in traceback_text or "JSONDecodeError" in traceback_text
    for text in (output, traceback_text):
        _assert_no_host_path(text, tmp_path)


@pytest.mark.parametrize("user_python", [False, True])
def test_chained_exceptions_lose_the_worker_frames_too(tmp_path, user_python):
    _ship_source(tmp_path)
    _, traceback_text, _ = _shown(tmp_path, _client_function("chained"), user_python=user_python)
    assert traceback_text.count("Traceback (most recent call last):") == 2
    assert "The above exception was the direct cause" in traceback_text
    assert '  File "pkg/boom.py", line 19, in chained\n' in traceback_text
    assert '  File "pkg/boom.py", line 21, in chained\n' in traceback_text
    assert traceback_text.rstrip().endswith("ValueError: wrapped")
    _assert_no_host_path(traceback_text, tmp_path)


def test_an_older_sdks_caller_path_is_found_in_the_project(tmp_path, monkeypatch):
    # An SDK before #327 with cloudpickle 3.1.2 sent the caller's absolute path.
    monkeypatch.setattr(code_files._Names, "filename", lambda self, code: code.co_filename)
    _ship_source(tmp_path)
    _, traceback_text, _ = _shown(tmp_path, _client_function("explode"), user_python=False)
    assert '  File "pkg/boom.py", line 10, in explode\n    return helper()\n' in traceback_text
    _assert_no_host_path(traceback_text, tmp_path)


def test_without_the_projects_file_its_path_is_shown_without_lines(tmp_path):
    # No source shipped: the path in the project and the line number, no source line.
    _, traceback_text, _ = _shown(tmp_path, _client_function("explode"), user_python=False)
    assert '  File "pkg/boom.py", line 10, in explode\n' in traceback_text
    assert '  File "pkg/boom.py", line 5, in helper\nZeroDivisionError' in traceback_text
    _assert_no_host_path(traceback_text, tmp_path)


def test_a_project_relative_name_is_read_only_from_that_file(tmp_path):
    # `pkg/boom.py` was left out of the archive: another `boom.py` is not its source.
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "boom.py").write_text("# another file\n" * 20)
    _, traceback_text, _ = _shown(tmp_path, _client_function("explode"), user_python=False)
    assert '  File "pkg/boom.py", line 10, in explode\n  File "pkg/boom.py", line 5' in (
        traceback_text
    )
    assert "another file" not in traceback_text


def test_a_name_that_is_not_a_file_is_kept(tmp_path):
    _, traceback_text, _ = _shown(
        tmp_path, _client_function("explode", "<dynamic-code>"), user_python=False
    )
    assert '  File "<dynamic-code>", line 10, in explode\n' in traceback_text
    _assert_no_host_path(traceback_text, tmp_path)


def test_format_exception_leaves_out_only_the_leading_internal_frames():
    namespace = {}
    source = "def user(callback):\n    return callback()\n"
    exec(compile(source, CLIENT_FILE, "exec"), namespace)  # noqa: S102 - The user's code

    def callback():
        raise KeyError("in a callback")

    try:
        namespace["user"](callback)  # This file stands in for the worker.
    except KeyError as exc:
        text = user_output.format_exception(exc, internal=[__file__])
    this_file = os.path.basename(__file__)
    # This file's first frame goes; its later one, called by the user's code, stays.
    assert text.count(f'File "{this_file}"') == 1
    assert text.index('File "boom.py", line 2, in user') < text.index(", in callback")
    assert "test_format_exception_leaves_out" not in text


def test_format_exception_never_raises(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("formatting failed")

    monkeypatch.setattr(user_output.traceback.TracebackException, "from_exception", broken)
    assert user_output.format_exception(KeyError("k")) == "KeyError: 'k'\n"


@pytest.mark.parametrize("user_python", [False, True])
def test_a_project_file_named_like_the_worker_keeps_its_frames_through_the_sdk(
    tmp_path, user_python
):
    from nest.errors import RemoteExecutionError

    (tmp_path / "source" / "nest").mkdir(parents=True)
    (tmp_path / "source" / "nest" / "worker.py").write_text(BOOM)
    func = _client_function("chained", str(CLIENT_ROOT / "nest" / "worker.py"))
    _, traceback_text, _ = _shown(tmp_path, func, user_python=user_python)
    for line in (19, 21):
        assert f'  File "nest/worker.py", line {line}, in chained\n' in traceback_text
    assert '  File "nest/worker.py", line 5, in helper\n' in traceback_text
    error = RemoteExecutionError("builtins.ValueError", "wrapped", traceback_text)
    assert error.remote_traceback == traceback_text
