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
    LogWindow,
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
    assert "\x07" not in shown
    assert shown.endswith("\x1b[31merror\x1b[0m: no solution")


def test_keeps_colour_sequences_and_strips_every_other_control_sequence():
    log = (
        "\x1b[1;32mok\x1b[0m \x1b[38;5;196mred\x1b[m \x1b[38;2;1;2;3mtrue\x1b[39m\n"
        "\x1b[2K\x1b[1Acursor\x1b[?25l moves\x1b[3;1H\n"
        "\x1b]8;;https://evil.example\x1b\\link\x1b]8;;\x1b\\ \x1b]0;title\x07titled\n"
        "\x1b(B charset \x1bM reverse \x1b[1;2 q odd \x00nul\x08bs\x7f\n"
    )
    shown = excerpt(log)
    assert shown is not None
    assert shown.split("\n") == [
        "\x1b[1;32mok\x1b[0m \x1b[38;5;196mred\x1b[m \x1b[38;2;1;2;3mtrue\x1b[39m",
        "cursor moves",
        "link titled",
        " charset  reverse  odd nulbs",
    ]


def test_a_secret_split_by_colour_is_still_masked():
    log = "ok \x1b[32mfine\x1b[0m\nurl https://u:p\x1b[31massw\x1b[0mord@git.example/x\ntoken ghp_abc\x1b[1mdef0123456789\n"
    shown = excerpt(log)
    assert shown is not None
    assert "ok \x1b[32mfine\x1b[0m" in shown
    assert "assw" not in shown and "def0123456789" not in shown
    assert "https://***@git.example/x" in shown and "ghp_***" in shown


def test_masks_header_and_query_string_credentials():
    log = (
        "GET https://pypi.example/simple/demo/?token=abc123def&page=2 failed\n"
        "  Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload\n"
        "  proxy-authorization=Basic dXNlcjpwYXNz\n"
        "fetch https://idx.example/x?foo=1&api_key=K3Y;sig=S1G#frag\n"
    )
    shown = excerpt(log)
    assert shown is not None
    for leaked in ("abc123def", "eyJhbGci", "dXNlcjpwYXNz", "K3Y", "S1G"):
        assert leaked not in shown
    assert "?token=***&page=2" in shown
    assert "Authorization: ***" in shown and "proxy-authorization=***" in shown
    assert "&api_key=***;sig=***#frag" in shown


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
    data = log.encode()
    window = LogWindow(data, 0, len(data))
    with mock.patch.object(slurm, "read_log_window", return_value=window) as read:
        shown = slurm.build_log_tail(41, account="call-acct")
    # The symlink-safe windowed read, never the plain `tail` of `read_log` (#312).
    read.assert_called_once_with(41, job="environment", limit=BUILD_LOG_TAIL_BYTES, in_attempt=None)
    assert shown == f"cd <workdir>/environments/{ENV_ID}\n<hidden> <hidden> <hidden>\nerror: boom"
    # A window that starts inside the file drops its partial first line.
    with mock.patch.object(
        slurm, "read_log_window", return_value=LogWindow(b"tial\nerror: x\n", 9, 23)
    ):
        assert slurm.build_log_tail(41) == "error: x"


@pytest.mark.parametrize(
    "outcome",
    [
        None,
        LogWindow(b"", 0, 0),
        InfrastructureError("ssh failed"),
        ValueError("worker_workdir is not configured"),
    ],
)
def test_build_log_tail_is_best_effort(outcome):
    slurm = backend()
    effect = (
        {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
    )
    with mock.patch.object(slurm, "read_log_window", **effect):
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
        mock.patch.object(
            slurm,
            "read_log_window",
            return_value=LogWindow(b"error: no solution for demo\n", 0, 28),
        ),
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
