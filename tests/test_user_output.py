"""The function's own output, apart from the worker job's log (#287)."""

import os
import subprocess
import sys

import cloudpickle
import pytest

from nest import outcome, user_output


def run_worker(tmp_path, func, *, user_python: bool) -> subprocess.CompletedProcess:
    """Runs `nest.worker` as the worker script does; its stdout and stderr are the job log."""
    input_path, output_path = tmp_path / "input.pkl", tmp_path / "output.pkl"
    input_path.write_bytes(cloudpickle.dumps((func, (), {})))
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
