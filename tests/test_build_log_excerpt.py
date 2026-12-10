"""The end of a failed environment build's log, as returned to the call's Project (#234)."""

from unittest import mock

import pytest

from nest import _logging
from nest.backends.slurm import (
    BUILD_LOG_TAIL_BYTES,
    BUILD_LOG_TAIL_CHARS,
    BUILD_LOG_TAIL_LINES,
    BuildEvent,
    BuildProgress,
    SlurmBackend,
    SlurmConfig,
    build_log_excerpt,
)
from nest.errors import InfrastructureError, SlurmJobError

WORKDIR = "/work/nestsvc/nest-main"
ENV_ID = "a" * 64


def excerpt(text: str, **kw) -> str | None:
    kw.setdefault("truncated", False)
    return build_log_excerpt(text.encode(), **kw)


def test_hides_paths_accounts_users_and_credentials():
    log = (
        f"Nest work directory does not exist: {WORKDIR}/\n"
        f"error: uv.lock pins Git dependencies, but {WORKDIR}/images/uv.sif has no git\n"
        "warning: /home/alice/.cache is not writable\n"
        "sbatch: account GOV113 over its limit; GOV1130 is someone else's\n"
        "fatal: unable to access 'https://nest:hunter2@git.example/six/'\n"
        "token ghp_abcdefghijklmnop0123456789 rejected\n"
        "\x1b[31merror\x1b[0m: no solution\x07\n"
    )
    shown = excerpt(log, paths=(WORKDIR, ""), names=("GOV113", "nestsvc"))
    assert shown is not None
    assert WORKDIR not in shown and "nestsvc" not in shown
    assert "<workdir>/images/uv.sif" in shown
    assert "/home/<user>/.cache" in shown and "alice" not in shown
    assert "account <hidden> over its limit; GOV1130" in shown
    assert "hunter2" not in shown and "https://***@git.example/six/" in shown
    assert "abcdefghijklmnop" not in shown and "ghp_***" in shown
    assert "\x1b" not in shown and "\x07" not in shown
    assert shown.endswith("error: no solution")


def test_masks_registered_secrets():
    secret = "s3cr3t-registered-value"
    _logging.register_secret(secret)
    assert excerpt(f"index rejected {secret}\n") == "index rejected ***"


def test_keeps_whole_lines_within_its_limits():
    lines = [f"line {n:04d} " + "x" * 20 for n in range(200)]
    shown = excerpt("\n".join(lines) + "\n\n")
    assert shown is not None
    assert shown.splitlines() == lines[-BUILD_LOG_TAIL_LINES:]
    wide = [f"{n:04d} " + "y" * 400 for n in range(20)]
    shown = excerpt("\n".join(wide))
    assert shown is not None and len(shown) <= BUILD_LOG_TAIL_CHARS
    assert shown.splitlines() == wide[-len(shown.splitlines()) :]
    # One line longer than the limit keeps its end.
    huge = excerpt("z" * 5000 + "END")
    assert huge is not None and len(huge) == BUILD_LOG_TAIL_CHARS and huge.endswith("END")


def test_a_truncated_read_drops_its_partial_first_line():
    assert excerpt("ial line\nwhole\n", truncated=True) == "whole"
    assert excerpt("only a part", truncated=True) is None
    assert excerpt("\n\n  \n") is None


def backend() -> SlurmBackend:
    return SlurmBackend(
        SlurmConfig(
            ssh_host="login.example",
            account="default-acct",
            worker_workdir=WORKDIR,
            work_root=f"{WORKDIR}/jobs",
            ssh_user="nestsvc",
        )
    )


def test_build_log_tail_reads_the_end_of_the_build_log():
    slurm = backend()
    log = f"cd {WORKDIR}/environments/{ENV_ID}\ncall-acct default-acct nestsvc\nerror: boom\n"
    with mock.patch.object(slurm, "read_log", return_value=log.encode()) as read:
        shown = slurm.build_log_tail(41, account="call-acct")
    read.assert_called_once_with(41, job="environment", limit=BUILD_LOG_TAIL_BYTES)
    assert shown == f"cd <workdir>/environments/{ENV_ID}\n<hidden> <hidden> <hidden>\nerror: boom"


@pytest.mark.parametrize(
    "outcome",
    [None, b"", InfrastructureError("ssh failed"), ValueError("worker_workdir is not configured")],
)
def test_build_log_tail_is_best_effort(outcome):
    slurm = backend()
    effect = (
        {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
    )
    with mock.patch.object(slurm, "read_log", **effect):
        assert slurm.build_log_tail(41) is None


def test_a_build_slurm_fails_carries_its_log_tail_apart_from_its_message():
    slurm = backend()
    events: list[BuildEvent] = []
    failure = SlurmJobError("Environment build 41 failed: FAILED", job_id=41)
    failure.slurm_state = "FAILED"
    with (
        mock.patch.object(
            slurm, "stage_environment_bytes", return_value=f"{WORKDIR}/environments/{ENV_ID}"
        ),
        mock.patch.object(slurm, "environment_ready", return_value=False),
        mock.patch.object(slurm, "build_environment", return_value=41),
        mock.patch.object(slurm, "wait_environment", side_effect=failure),
        mock.patch.object(slurm, "read_log", return_value=b"error: no solution for demo\n"),
        pytest.raises(SlurmJobError) as raised,
    ):
        slurm.prepare_environment_bytes(
            pyproject_toml=b"[project]\n",
            uv_lock=b"version = 1\n",
            progress=BuildProgress(observer=events.append),
            account="call-acct",
        )
    assert str(raised.value) == "Environment build 41 failed: FAILED"
    assert raised.value.log_tail == "error: no solution for demo"
    assert events[-1] == BuildEvent(
        "failed",
        ENV_ID,
        41,
        "Environment build 41 failed: FAILED",
        "error: no solution for demo",
    )
