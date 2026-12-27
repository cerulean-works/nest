"""An environment build from the wheel store, as the Controller sees it (#435)."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from nest.backends import slurm
from nest.backends.slurm import SlurmAccounting, SlurmBackend, SlurmConfig, member_build_log
from nest.errors import InfrastructureError, SlurmJobError
from nest.wheel_store import build_end

STORE, LIST = "/data/nest-store", "1" * 64


@pytest.mark.parametrize(
    ("state", "exit_code", "result", "marked"),
    [
        ("FAILED", (1, 0), "shared_failure", False),
        ("FAILED", (6, 0), "shared_failure", True),
        ("FAILED", (8, 0), "shared_failure", False),
        # Of one node, perhaps: the next run builds on another.
        ("FAILED", (7, 0), "own_failure", False),
        ("FAILED", (9, 0), "own_failure", False),
        ("FAILED", (4, 0), "own_failure", False),
        ("FAILED", (6, 9), "own_failure", False),
        ("FAILED", (0, 9), "own_failure", False),
        ("FAILED", None, "own_failure", True),
        # A run that is cancelled, or a node that fails, never ends the others' wait.
        ("CANCELLED by 1000", (6, 0), "own_failure", False),
        ("CANCELLED", None, "own_failure", False),
        ("TIMEOUT", (0, 0), "own_failure", False),
        ("OUT_OF_MEMORY", (1, 0), "own_failure", False),
        ("NODE_FAIL", (1, 0), "own_failure", False),
        (None, (1, 0), "own_failure", False),
        ("", None, "own_failure", False),
    ],
)
def test_what_a_failed_build_means_for_the_others(state, exit_code, result, marked):
    assert build_end(state, exit_code) == (result, marked)


def _backend() -> SlurmBackend:
    return SlurmBackend(
        SlurmConfig(ssh_host="hpc", account="a", partition="p", worker_workdir="/work")
    )


class Clock:
    """Stands in for `time`: a pause and a slow query only move the clock."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _fail(
    backend: SlurmBackend, records: list, wheel_store, *, state="FAILED", query=0.0
) -> tuple[SlurmJobError, mock.Mock, float]:
    """A build that the queue reports as failed, and accounting's answers: the last one is
    repeated, and each takes `query` seconds. Also gives the seconds it all took."""
    clock, answers = Clock(), list(records)

    def answer(job_id):
        clock.now += query
        found = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(found, Exception):
            raise found
        return found

    error = SlurmJobError("Environment build 9 failed: FAILED")
    error.slurm_state = state
    window = mock.Mock(data=f"cannot use {STORE}/builds/9\n".encode(), offset=0)
    with (
        mock.patch.object(backend, "stage_environment_bytes", return_value="/work/environments/e"),
        mock.patch.object(backend, "environment_ready", return_value=False),
        mock.patch.object(backend, "build_environment", return_value=9) as build,
        mock.patch.object(backend, "wait_environment", side_effect=error),
        mock.patch.object(backend, "read_log_window", return_value=window),
        mock.patch.object(backend, "accounting", side_effect=answer) as accounting,
        mock.patch.object(slurm, "time", clock),
        pytest.raises(SlurmJobError) as caught,
    ):
        backend.prepare_environment_bytes(
            pyproject_toml=b"[project]", uv_lock=b"version = 1", wheel_store=wheel_store
        )
    assert build.call_args.kwargs["wheel_store"] == wheel_store
    return caught.value, accounting, clock.now


@pytest.mark.parametrize(
    ("record", "exit_code"),
    [
        (SlurmAccounting(job_id=9, state="FAILED", exit_code="6:0"), (6, 0)),
        (SlurmAccounting(job_id=9, state="FAILED", exit_code="0:9"), (0, 9)),
        (SlurmAccounting(job_id=9, state="FAILED", exit_code="canary"), None),
        (SlurmAccounting(job_id=9, state="CANCELLED by 1", exit_code="6:0"), None),
    ],
)
def test_the_error_has_the_exit_status_and_hides_the_store(record, exit_code):
    error, accounting, seconds = _fail(_backend(), [record], (STORE, LIST))
    assert (accounting.call_count, seconds) == (1, 0)  # Final: not asked again.
    assert error.exit_code == exit_code
    assert error.log_tail == "cannot use <workdir>/builds/9"
    assert STORE not in str(error)


def test_without_a_store_accounting_is_not_asked():
    error, accounting, _ = _fail(_backend(), [None], None)
    assert error.exit_code is None and not accounting.called


RUNNING = SlurmAccounting(job_id=9, state="RUNNING", exit_code="0:0")
FAILED = SlurmAccounting(job_id=9, state="FAILED", exit_code="6:0")
DOWN = InfrastructureError("sacct down")


@pytest.mark.parametrize("early", [[RUNNING], [None], [DOWN], [None, DOWN, RUNNING, RUNNING]])
def test_accounting_that_lags_behind_the_queue_is_asked_again(early):
    error, accounting, seconds = _fail(_backend(), [*early, FAILED], (STORE, LIST))
    assert error.exit_code == (6, 0)
    assert (accounting.call_count, seconds) == (len(early) + 1, 3 * len(early))


@pytest.mark.parametrize("answer", [RUNNING, None, DOWN])
def test_the_exit_status_is_not_waited_for_for_ever(answer):
    error, accounting, seconds = _fail(_backend(), [answer], (STORE, LIST))
    assert error.exit_code is None  # Its zero is no exit status.
    assert (accounting.call_count, seconds) == (5, 12)


def test_a_query_that_hangs_is_not_repeated():
    error, accounting, seconds = _fail(_backend(), [DOWN], (STORE, LIST), query=60)
    assert error.exit_code is None
    assert (accounting.call_count, seconds) == (1, 60)


def test_a_cancelled_build_needs_no_exit_status():
    error, accounting, _ = _fail(_backend(), [FAILED], (STORE, LIST), state="CANCELLED")
    assert error.exit_code is None and not accounting.called


def test_the_store_and_the_list_reach_the_build_script():
    backend = _backend()
    env_dir = "/work/environments/" + "e" * 64
    for wheel_store in (None, (STORE, LIST)):
        with mock.patch.object(backend, "_submit_pinned", return_value=9) as submit:
            backend.build_environment(env_dir, wheel_store=wheel_store)
        arguments = submit.call_args.kwargs["script_args"]
        assert arguments[5:] == (wheel_store or ())


def test_a_member_never_sees_which_node_cannot_use_the_store():
    """The lines come from the script itself, so a new one can't be forgotten here."""
    script = Path(slurm.__file__).parents[3] / "scripts" / "environment-smoke.sbatch"
    named = [
        line.split('"')[1]
        for line in script.read_text().replace("\\\n", " ").splitlines()
        if "store_failed " in line and "$(hostname)" in line
    ]
    assert len(named) == 3
    for text in named:
        log = f"before\nerror: {text.replace('$(hostname)', 'node-canary')}.\nafter"
        assert member_build_log(log) == "before\nafter"
