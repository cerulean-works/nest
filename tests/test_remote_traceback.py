"""The remote traceback a `RemoteExecutionError` shows its user (#327)."""

import subprocess
import sys
import textwrap

import cloudpickle

from nest import errors
from nest.client import _decode_remote_result
from nest.errors import REMOTE_TRACEBACK_LINES, RemoteExecutionError, user_traceback

# As a worker before #327 recorded it: its own frame first, then host paths.
OLD_WORKER_TRACEBACK = """\
Traceback (most recent call last):
  File "/work/nest/bundles/0123abcd/nest/worker.py", line 187, in main
    result = func(*args, **kwargs)
             ~~~~^^^^^^^^^^^^^^^^^
  File "/home/someone/proj/boom.py", line 7, in explode
    return helper()
  File "/work/nest/envs/0a1b/.venv/lib/python3.14/site-packages/numpy/_core/fromnumeric.py", \
line 3, in sum
    return _wrapreduction(a)
  File "/opt/python/lib/python3.14/json/decoder.py", line 345, in decode
ZeroDivisionError: division by zero
"""

OLD_RUNNER_TRACEBACK = """\
Traceback (most recent call last):
  File "/work/nest/bundles/0123abcd/nest/user_runner.py", line 74, in _execute
    result = func(*args, **kwargs)
  File "/work/jobs/f00d/.nest-bootstrap/nest_user_output.py", line 58, in captured
    yield
  File "/work/jobs/f00d/.nest-bootstrap/cloudpickle/cloudpickle.py", line 9, in subimport
  File "C:\\\\Users\\\\someone\\\\proj\\\\boom.py", line 7, in explode
KeyError: 'k'
"""

HOST_PATHS = ("/work/", "/home/someone", "/opt/python", "C:\\\\", "Users")


def test_the_worker_frames_and_host_paths_of_an_older_worker_are_left_out():
    shown = user_traceback(OLD_WORKER_TRACEBACK)
    assert shown == (
        "Traceback (most recent call last):\n"
        '  File "boom.py", line 7, in explode\n'
        "    return helper()\n"
        '  File "numpy/_core/fromnumeric.py", line 3, in sum\n'
        "    return _wrapreduction(a)\n"
        '  File "json/decoder.py", line 345, in decode\n'
        "ZeroDivisionError: division by zero\n"
    )
    runner = user_traceback(OLD_RUNNER_TRACEBACK)
    assert runner == (
        "Traceback (most recent call last):\n  File \"boom.py\", line 7, in explode\nKeyError: 'k'\n"
    )
    for text in (shown, runner):
        for host in HOST_PATHS:
            assert host not in text


def test_a_current_workers_traceback_is_kept_as_is():
    current = (
        "Traceback (most recent call last):\n"
        '  File "pkg/boom.py", line 10, in explode\n'
        "    return helper()\n"
        '  File "<dynamic-code>", line 5, in helper\n'
        "ZeroDivisionError: division by zero\n"
    )
    assert user_traceback(current) == current
    assert user_traceback(user_traceback(OLD_WORKER_TRACEBACK)) == user_traceback(
        OLD_WORKER_TRACEBACK
    )


def test_only_the_recorded_exception_loses_the_worker_entry_frame():
    text = textwrap.dedent("""\
        Traceback (most recent call last):
          File "/home/u/p/nest/worker.py", line 1, in main
          File "/home/u/p/a.py", line 2, in f
        KeyError: 'x'

        During handling of the above exception, another exception occurred:

        Traceback (most recent call last):
          File "/b/nest/worker.py", line 4, in main
          File "/home/u/p/a.py", line 5, in g
          File "/b/nest/worker.py", line 3, in callback
        ValueError: y
        """)
    shown = user_traceback(text)
    # A chained exception's first frame is the user's, even if named like the entry.
    assert '  File "worker.py", line 1, in main\n' in shown
    assert '  File "a.py", line 2, in f\n' in shown
    assert "line 4, in main" not in shown
    # Once the user's code is running, a worker file it calls is its business.
    assert '  File "a.py", line 5, in g\n' in shown
    assert '  File "worker.py", line 3, in callback\n' in shown
    assert "/home/u" not in shown and "/b/" not in shown


def test_a_user_frame_right_after_the_entry_is_kept_even_if_named_like_the_worker():
    text = textwrap.dedent("""\
        Traceback (most recent call last):
          File "/work/nest/bundles/abc/nest/worker.py", line 187, in main
            result = func(*args, **kwargs)
          File "/home/u/project/nest/worker.py", line 3, in train
            load()
          File "/home/u/project/cloudpickle/foo.py", line 5, in load
          File "/work/nest/bundles/abc/nest/user_output.py", line 9, in helper
        KeyError: 'x'
        """)
    assert user_traceback(text) == textwrap.dedent("""\
        Traceback (most recent call last):
          File "worker.py", line 3, in train
            load()
          File "foo.py", line 5, in load
          File "user_output.py", line 9, in helper
        KeyError: 'x'
        """)
    runner = textwrap.dedent("""\
        Traceback (most recent call last):
          File "/work/nest/bundles/abc/nest/user_runner.py", line 74, in _execute
          File "/home/u/project/cloudpickle/foo.py", line 5, in load
          File "/home/u/project/nest_user_output.py", line 6, in captured
        KeyError: 'x'
        """)
    assert user_traceback(runner) == textwrap.dedent("""\
        Traceback (most recent call last):
          File "foo.py", line 5, in load
          File "nest_user_output.py", line 6, in captured
        KeyError: 'x'
        """)


def test_the_entry_frames_own_bundle_and_bootstrap_frames_go():
    text = textwrap.dedent("""\
        Traceback (most recent call last):
          File "/work/nest/bundles/abc/nest/worker.py", line 183, in main
            func, args, kwargs = cloudpickle.load(f)
          File "/work/nest/bundles/abc/.venv/lib/python3.14/site-packages/cloudpickle/cloudpickle.py", line 9, in subimport
          File "/work/nest/bundles/abc/nest/source.py", line 2, in helper
          File "/home/u/project/mod.py", line 1, in <module>
        ModuleNotFoundError: No module named 'x'
        """)
    assert user_traceback(text) == textwrap.dedent("""\
        Traceback (most recent call last):
          File "mod.py", line 1, in <module>
        ModuleNotFoundError: No module named 'x'
        """)


def test_the_message_shows_the_traceback_or_a_marked_tail():
    error = RemoteExecutionError("builtins.KeyError", "'k'", OLD_RUNNER_TRACEBACK)
    assert error.remote_traceback == user_traceback(OLD_RUNNER_TRACEBACK)
    assert str(error).endswith("Remote traceback:\n" + error.remote_traceback)

    frames = "".join(f'  File "deep.py", line {n}, in f{n}\n' for n in range(200))
    long = "Traceback (most recent call last):\n" + frames + "RecursionError: deep\n"
    error = RemoteExecutionError("builtins.RecursionError", "deep", long)
    assert error.remote_traceback == long
    message = str(error).split("Remote traceback:\n", 1)[1]
    lines = message.splitlines()
    assert lines[0] == (
        f"[... {201 - REMOTE_TRACEBACK_LINES + 1} earlier lines of the remote traceback "
        "omitted; the exception's remote_traceback has them all ...]"
    )
    assert len(lines) == REMOTE_TRACEBACK_LINES + 1
    assert lines[-2:] == ['  File "deep.py", line 199, in f199', "RecursionError: deep"]


def test_an_uncaught_remote_error_prints_the_users_frames(tmp_path):
    """What a script that lets `.remote()` raise prints on the terminal."""
    record = {
        "__nest_remote_error_v1__": True,
        "type": "builtins.ZeroDivisionError",
        "message": "division by zero",
        "traceback": OLD_WORKER_TRACEBACK,
    }
    (tmp_path / "result.pkl").write_bytes(cloudpickle.dumps(record))
    script = (
        "import pathlib, sys\n"
        "from nest.client import _decode_remote_result\n"
        "_decode_remote_result(pathlib.Path(sys.argv[1]).read_bytes())\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "result.pkl")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 1
    remote = run.stderr.split("Remote traceback:\n", 1)[1]
    assert remote.startswith(
        "Traceback (most recent call last):\n"
        '  File "boom.py", line 7, in explode\n'
        "    return helper()\n"
    )
    assert remote.rstrip().endswith("ZeroDivisionError: division by zero")
    for host in HOST_PATHS:
        assert host not in remote
    assert "nest/worker.py" not in remote


def test_the_decoded_record_is_shown_the_same_way():
    record = {
        "__nest_remote_error_v1__": True,
        "type": "builtins.KeyError",
        "message": "'k'",
        "traceback": OLD_RUNNER_TRACEBACK,
    }
    try:
        _decode_remote_result(cloudpickle.dumps(record))
    except errors.RemoteExecutionError as exc:
        assert exc.remote_traceback == user_traceback(OLD_RUNNER_TRACEBACK)
    else:
        raise AssertionError("no RemoteExecutionError")


def test_a_current_workers_project_files_named_like_the_worker_are_kept():
    # A current worker already left its own frames out: these are the project's.
    current = textwrap.dedent("""\
        Traceback (most recent call last):
          File "nest/worker.py", line 3, in main
            run()
          File "nest/user_runner.py", line 4, in _execute
          File "cloudpickle/foo.py", line 5, in load
        KeyError: 'x'

        The above exception was the direct cause of the following exception:

        Traceback (most recent call last):
          File "nest/user_output.py", line 6, in captured
            raise ValueError("y") from exc
        ValueError: y
        """)
    assert user_traceback(current) == current


def test_an_absolute_project_file_named_like_the_worker_is_kept_unless_it_is_the_entry():
    text = textwrap.dedent("""\
        Traceback (most recent call last):
          File "/home/u/project/nest/worker.py", line 3, in train
            step()
          File "/home/u/project/cloudpickle/foo.py", line 5, in step
        KeyError: 'x'
        """)
    assert user_traceback(text) == textwrap.dedent("""\
        Traceback (most recent call last):
          File "worker.py", line 3, in train
            step()
          File "foo.py", line 5, in step
        KeyError: 'x'
        """)
    # After an older worker's entry frame, only that worker's own files go.
    legacy = textwrap.dedent("""\
        Traceback (most recent call last):
          File "/b/nest/worker.py", line 187, in main
            result = func(*args, **kwargs)
          File "/home/u/project/train.py", line 2, in run
          File "/home/u/project/nest/worker.py", line 3, in main
        KeyError: 'x'
        """)
    assert user_traceback(legacy) == textwrap.dedent("""\
        Traceback (most recent call last):
          File "train.py", line 2, in run
          File "worker.py", line 3, in main
        KeyError: 'x'
        """)
