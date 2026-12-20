"""The Python minor version a call is pickled and unpickled with.

cloudpickle loads a call only in the Python minor version that pickled it. The client
refuses a project whose `requires-python` excludes its own Python before anything is
sent, records its major.minor in `ExecuteRequest.python_version` (field 13), the
Controller stages it beside `input.pkl`, and the worker compares it with the
interpreter that would unpickle the call, reporting
`nest.errors.PythonVersionMismatchError` instead of crashing. The environment build
uses the image's own Python, and environment IDs do not change.
"""

import contextlib
import pickle
import sys
from pathlib import Path
from typing import cast

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from test_controller import controller_at_free_port

import nest
from nest import outcome, python_version, worker
from nest.backends.slurm import environment_id
from nest.errors import (
    ERROR_KIND_METADATA,
    PythonVersionMismatchError,
    PythonVersionUnverifiedError,
    RemoteExecutionError,
)
from nest.proto import execution_pb2

CLIENT = f"{sys.version_info.major}.{sys.version_info.minor}"
OTHER = f"{sys.version_info.major}.{sys.version_info.minor - 1}"
# Matched by name: the worker bundle's absolute path, or the legacy checkout's.
BUILD_SCRIPT = "scripts/environment-smoke.sbatch"
WORKER_SCRIPT = "scripts/worker.sbatch"

PYPROJECT = '[project]\nname = "demo"\nversion = "0"\nrequires-python = "{spec}"\n'
LOCK = 'version = 1\nrequires-python = "{spec}"\n'


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path)


@pytest.fixture
def slurm_controller(monkeypatch, hpc):
    with controller_at_free_port(**hpc.controller_settings()) as (_, stub, address):
        monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
        yield stub


def _project(tmp_path: Path, pyproject: str, lock: str) -> Path:
    directory = tmp_path / "project"
    directory.mkdir()
    (directory / "pyproject.toml").write_text(pyproject)
    (directory / "uv.lock").write_text(lock)
    return directory


def _jobs(hpc, script):
    return [call for call in hpc.calls("sbatch") if call["script"].endswith(script)]


# Client side


@pytest.mark.parametrize(
    ("pyproject", "lock", "name"),
    [
        (PYPROJECT.format(spec=f"<{CLIENT}"), LOCK.format(spec=">=3.10"), "pyproject.toml"),
        (PYPROJECT.format(spec=">=3.10"), LOCK.format(spec=f"=={OTHER}.*"), "uv.lock"),
        (PYPROJECT.format(spec=f"~={OTHER}.0"), "version = 1\n", "pyproject.toml"),
    ],
)
def test_project_excluding_the_client_python_is_refused(pyproject, lock, name):
    with pytest.raises(PythonVersionMismatchError) as caught:
        python_version.check_project(pyproject.encode(), lock.encode())
    message = str(caught.value)
    assert name in message
    assert f"must use Python {CLIENT}" in message
    assert "uv lock" in message
    assert message.endswith("Nothing was sent")
    assert isinstance(caught.value, ValueError)


@pytest.mark.parametrize(
    ("pyproject", "lock"),
    [
        (PYPROJECT.format(spec=f">={CLIENT}"), LOCK.format(spec=f">={CLIENT}")),
        (PYPROJECT.format(spec=f"=={CLIENT}.*"), LOCK.format(spec=">=3.10,<4")),
        # Pickles are compatible within a minor version: a patch-level floor above
        # this client's own patch release is still accepted.
        (
            PYPROJECT.format(spec=f">={CLIENT}.{sys.version_info.micro + 1}"),
            LOCK.format(spec=f">={CLIENT}.{sys.version_info.micro + 1}"),
        ),
        # No specifier, or one uv itself reports, is left to uv.
        ('[project]\nname = "demo"\n', "version = 1\n"),
        (PYPROJECT.format(spec="not a specifier"), "not = [toml"),
        (b"\xff\xfe".decode("latin-1"), ""),
    ],
)
def test_project_allowing_the_client_python_passes(pyproject, lock):
    python_version.check_project(pyproject.encode(), lock.encode())


def test_check_interpreter():
    python_version.check_interpreter(None, OTHER)  # nothing recorded: older client
    python_version.check_interpreter(CLIENT, CLIENT)
    with pytest.raises(PythonVersionMismatchError, match=f"pickled by Python {CLIENT}") as caught:
        python_version.check_interpreter(CLIENT, OTHER)
    assert "uv lock" in str(caught.value)
    with pytest.raises(PythonVersionMismatchError, match="Platform's Nest worker") as caught:
        python_version.check_interpreter(CLIENT, OTHER, user_environment=False)
    assert "requires-python" not in str(caught.value)


def test_build_request_records_the_client_version(tmp_path):
    from nest.client import build_request
    from nest.remote import Resources

    project = _project(
        tmp_path, PYPROJECT.format(spec=f">={CLIENT}"), LOCK.format(spec=f">={CLIENT}")
    )
    request = build_request(lambda: 1, Resources(), project, (), {})
    assert request.python_version == CLIENT
    assert request.environment.uv_lock == LOCK.format(spec=f">={CLIENT}").encode()
    assert build_request(lambda: 1, Resources(), None, (), {}).python_version == CLIENT


def test_mismatched_project_is_refused_before_anything_is_sent(slurm_controller, hpc, tmp_path):
    project = _project(
        tmp_path, PYPROJECT.format(spec=f"=={OTHER}.*"), LOCK.format(spec=f"=={OTHER}.*")
    )

    with pytest.warns(DeprecationWarning, match="project= is deprecated"):

        @nest.remote(project=project)
        def ping():
            return "pong"

    with pytest.raises(PythonVersionMismatchError):
        ping.remote()
    assert hpc.request_ssh_calls() == []
    assert hpc.calls("sbatch") == []


# Matching projects: unchanged environment, pinned build, recorded version


def test_matching_project_runs_with_an_unchanged_environment_id(slurm_controller, hpc, tmp_path):
    pyproject = PYPROJECT.format(spec=f">={CLIENT}")
    lock = LOCK.format(spec=f">={CLIENT}")
    project = _project(tmp_path, pyproject, lock)

    with pytest.warns(DeprecationWarning, match="project= is deprecated"):

        @nest.remote(project=project)
        def version():
            return f"{sys.version_info.major}.{sys.version_info.minor}"

    assert version.remote() == CLIENT
    [build] = _jobs(hpc, BUILD_SCRIPT)
    # The same formula as before: an existing environment is not rebuilt.
    assert build["args"][0] == environment_id(pyproject.encode(), lock.encode())
    # The build uses the image's own Python, never a downloaded or managed one.
    [sync] = [call for call in hpc.calls("uv") if call["argv"][0] == "sync"]
    assert sync["env"]["UV_PYTHON_PREFERENCE"] == "only-system"
    assert sync["env"]["UV_PYTHON_DOWNLOADS"] == "never"
    # The Controller staged the client's version beside the payload.
    [staged] = hpc.base.rglob(python_version.VERSION_FILE)
    assert staged.read_text() == CLIENT
    assert (staged.parent / "input.pkl").is_file()


# Worker side


@pytest.mark.parametrize("with_project", [True, False])
def test_worker_reports_a_mismatch_before_unpickling(
    slurm_controller, hpc, tmp_path, monkeypatch, with_project
):
    project = (
        _project(tmp_path, PYPROJECT.format(spec=">=3.10"), LOCK.format(spec=">=3.10"))
        if with_project
        else None
    )
    marker = tmp_path / "ran"

    # The client claims another minor version than the remote interpreter runs.
    monkeypatch.setattr(python_version, "client_version", lambda: OTHER)

    deprecated = (
        pytest.warns(DeprecationWarning, match="project= is deprecated")
        if with_project
        else contextlib.nullcontext()
    )
    with deprecated:

        @nest.remote(project=project)
        def touch():
            marker.write_text("ran")
            return "ran"

    with pytest.raises(RemoteExecutionError) as caught:
        touch.remote()
    error = caught.value
    assert error.remote_type == "nest.errors.PythonVersionMismatchError"
    assert f"pickled by Python {OTHER}" in error.remote_message
    assert f"runs Python {CLIENT}" in error.remote_message
    assert "did not run" in error.remote_message
    if with_project:
        # The remedy is the project's requires-python, never another client Python.
        assert "requires-python" in error.remote_message
        assert "call from" not in error.remote_message
    else:
        # Without a project there is no requires-python to change.
        assert "requires-python" not in error.remote_message
        assert f"call from a Python {CLIENT} client" in error.remote_message
    assert not marker.exists()
    assert len(_jobs(hpc, WORKER_SCRIPT)) == 1


def test_controller_refuses_an_invalid_python_version(slurm_controller, hpc):
    with pytest.raises(grpc.RpcError) as caught:
        slurm_controller.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 1, (), {})), python_version="3.14; id"
            ),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "invalid_python_version"
    assert hpc.calls("sbatch") == []


def test_a_request_without_a_version_still_runs(slurm_controller, hpc):
    # An older client sends no python_version: nothing is staged or checked.
    response = slurm_controller.Execute(
        execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 7, (), {}))),
        timeout=60,
    )
    assert cloudpickle.loads(response.result) == 7
    assert list(hpc.base.rglob(python_version.VERSION_FILE)) == []


# Worker side: an unverifiable version fails closed


def _interpreter(tmp_path: Path, body: str) -> str:
    """A fake user interpreter: a shell script that ignores its arguments."""
    path = tmp_path / "bin" / "python"
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


def _job(tmp_path: Path, staged: str | None) -> Path:
    job = tmp_path / "job"
    job.mkdir(parents=True)
    if staged is not None:
        (job / python_version.VERSION_FILE).write_text(staged)
    return job


def test_absent_version_checks_nothing(tmp_path):
    # Legacy client or Controller: not even the interpreter is asked.
    worker.check_python_version(_job(tmp_path, None), str(tmp_path / "missing-python"))


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("exit 1", "exited with status 1"),
        ("echo not-a-version", "exited with status 0 without reporting it"),
        ("true", "without reporting it"),
        ("exec sleep 30", "did not report it within"),
    ],
)
def test_unverifiable_interpreter_fails_closed(tmp_path, monkeypatch, body, reason):
    monkeypatch.setattr(worker, "PYTHON_PROBE_TIMEOUT", 0.5)
    with pytest.raises(PythonVersionUnverifiedError, match=reason):
        worker.check_python_version(_job(tmp_path, CLIENT), _interpreter(tmp_path, body))


def test_missing_interpreter_fails_closed(tmp_path):
    with pytest.raises(PythonVersionUnverifiedError, match="could not be started"):
        worker.check_python_version(_job(tmp_path, CLIENT), str(tmp_path / "missing-python"))


def test_malformed_staged_version_fails_closed(tmp_path):
    with pytest.raises(PythonVersionUnverifiedError, match="not a major.minor"):
        worker.check_python_version(_job(tmp_path, "3.14; id"), None)


@pytest.mark.parametrize("sidecar", ["not utf-8", "unreadable"])
def test_unreadable_staged_version_is_unverified(tmp_path, sidecar):
    job = _job(tmp_path, None)
    path = job / python_version.VERSION_FILE
    if sidecar == "unreadable":
        path.mkdir()  # An OSError other than FileNotFoundError, whoever runs the test.
    else:
        path.write_bytes(b"\xff\xfe")
    with pytest.raises(PythonVersionUnverifiedError, match="could not be read"):
        worker.check_python_version(job, None)


def test_probe_output_that_is_not_utf8_is_unverified(tmp_path):
    interpreter = _interpreter(tmp_path, r"printf '\377\376'")
    with pytest.raises(PythonVersionUnverifiedError, match="without reporting it"):
        worker.check_python_version(_job(tmp_path, CLIENT), interpreter)


def test_a_mismatch_is_not_reported_as_unverified(tmp_path):
    with pytest.raises(PythonVersionMismatchError) as caught:
        worker.check_python_version(_job(tmp_path, OTHER), None)
    assert type(caught.value) is PythonVersionMismatchError


def test_probe_tolerates_a_startup_line(tmp_path):
    interpreter = _interpreter(tmp_path, f"echo 'site banner'; echo {CLIENT}")
    worker.check_python_version(_job(tmp_path, CLIENT), interpreter)
    with pytest.raises(PythonVersionMismatchError, match=f"runs Python {CLIENT}"):
        worker.check_python_version(_job(tmp_path / "other", OTHER), interpreter)


@pytest.mark.parametrize("body", ["exit 1", "echo garbage", f"echo {OTHER}"])
def test_worker_never_runs_the_call_when_the_check_fails(tmp_path, monkeypatch, body):
    job = _job(tmp_path, CLIENT)
    marker = tmp_path / "ran"
    # The fake interpreter records whether the runner was ever launched.
    interpreter = _interpreter(
        tmp_path,
        f'case "$2" in -c) {body};; *) touch {marker};; esac',
    )
    (job / "input.pkl").write_bytes(cloudpickle.dumps((marker.touch, (), {})))
    output = job / "output.pkl"
    monkeypatch.delenv("NEST_GPU_REQUESTED", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["nest.worker", str(job / "input.pkl"), str(output), interpreter]
    )
    monkeypatch.chdir(tmp_path)

    assert worker.main() == 0
    assert not marker.exists()
    record = pickle.loads(output.read_bytes())
    kind = "Mismatch" if body == f"echo {OTHER}" else "Unverified"
    assert record["type"] == f"nest.errors.PythonVersion{kind}Error"
    assert "did not run" in record["message"]
    assert outcome.parse((job / outcome.OUTCOME_FILE).read_bytes()).status == outcome.RAISED
