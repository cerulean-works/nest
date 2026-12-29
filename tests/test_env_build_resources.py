"""The environment build's Slurm allocation: Platform settings, sbatch flags, reservation."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from nest.backends.slurm import (
    SlurmBackend,
    SlurmConfig,
    environment_build_allocation,
)
from nest.config import (
    DEFAULT_ENV_BUILD_CPUS,
    DEFAULT_ENV_BUILD_GPUS,
    ConfigError,
    JobShapePolicy,
    load_controller_config,
)

ENV_ID = "a" * 64
BUILD_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "environment-smoke.sbatch"
WORKDIR = "/nest"


def _legacy(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "hpc",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": WORKDIR,
        **extra,
    }


def _platform(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_PLATFORMS": "lab",
        "NEST_PLATFORM_LAB_LOGIN_NODES": "lab-login",
        "NEST_PLATFORM_LAB_ACCOUNT": "lab",
        "NEST_PLATFORM_LAB_WORKDIR": WORKDIR,
        **extra,
    }


def _legacy_shape(**extra) -> JobShapePolicy:
    profile = load_controller_config(_legacy(**extra)).provider
    assert profile is not None
    return profile.shape


# Settings


def test_default_build_asks_for_no_gpu_and_four_cpus():
    shape = _legacy_shape()
    assert (shape.env_build_gpus, shape.env_build_cpus, shape.env_build_partition) == (
        DEFAULT_ENV_BUILD_GPUS,
        DEFAULT_ENV_BUILD_CPUS,
        None,
    )
    assert (DEFAULT_ENV_BUILD_GPUS, DEFAULT_ENV_BUILD_CPUS) == (0, 4)


def test_legacy_settings_restore_the_old_allocation():
    shape = _legacy_shape(
        NEST_SLURM_ENV_BUILD_GPUS="1",
        NEST_SLURM_ENV_BUILD_CPUS="12",
        NEST_SLURM_ENV_BUILD_PARTITION="h200_256gpu",
    )
    assert (shape.env_build_gpus, shape.env_build_cpus, shape.env_build_partition) == (
        1,
        12,
        "h200_256gpu",
    )
    assert shape.summary()["env_build_cpus"] == 12


def test_platform_fields_are_accepted_by_the_strict_name_check():
    config = load_controller_config(
        _platform(NEST_PLATFORM_LAB_ENV_BUILD_CPUS="2", NEST_PLATFORM_LAB_ENV_BUILD_PARTITION="cpu")
    )
    shape = config.platforms["lab"].shape
    assert (shape.env_build_gpus, shape.env_build_cpus, shape.env_build_partition) == (0, 2, "cpu")


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"NEST_SLURM_ENV_BUILD_GPUS": "-1"}, "NEST_SLURM_ENV_BUILD_GPUS"),
        ({"NEST_SLURM_ENV_BUILD_GPUS": "one"}, "NEST_SLURM_ENV_BUILD_GPUS"),
        ({"NEST_SLURM_ENV_BUILD_CPUS": "0"}, "NEST_SLURM_ENV_BUILD_CPUS"),
        ({"NEST_SLURM_ENV_BUILD_CPUS": "99999999"}, "NEST_SLURM_ENV_BUILD_CPUS"),
        (
            {"NEST_SLURM_CPUS_PER_NODE": "8", "NEST_SLURM_ENV_BUILD_CPUS": "12"},
            "ENV_BUILD_CPUS (12) exceeds",
        ),
        (
            {"NEST_SLURM_MAX_GPUS": "1", "NEST_SLURM_ENV_BUILD_GPUS": "2"},
            "ENV_BUILD_GPUS (2) exceeds",
        ),
        (
            {"NEST_SLURM_ENV_BUILD_PARTITION": "cpu;rm -rf"},
            "ENV_BUILD_PARTITION has unsupported characters",
        ),
        *(
            ({"NEST_SLURM_ENV_BUILD_APPTAINER": value}, "NEST_SLURM_ENV_BUILD_APPTAINER must be")
            for value in ("bin/apptainer", "/opt/../apptainer", "$(id)", "-x", "/a b")
        ),
    ],
)
def test_invalid_build_settings_are_refused(settings, message):
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_legacy(**settings))
    assert message in str(caught.value)


def test_platform_field_typo_is_refused():
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_platform(NEST_PLATFORM_LAB_ENV_BUILD_GPU="1"))
    assert "NEST_PLATFORM_LAB_ENV_BUILD_GPU" in str(caught.value)


def test_policy_refuses_impossible_values():
    with pytest.raises(ValueError):
        JobShapePolicy(env_build_cpus=0)
    with pytest.raises(ValueError):
        JobShapePolicy(env_build_gpus=-1)


# Allocation and sbatch flags


def test_allocation_takes_the_platform_values_and_explicit_overrides():
    policy = JobShapePolicy()
    assert environment_build_allocation(policy, partition="gpu") == (0, 4, "gpu")
    assert environment_build_allocation(policy, 2, 8, "gpu") == (2, 8, "gpu")
    site = JobShapePolicy(env_build_gpus=1, env_build_cpus=12, env_build_partition="cpu")
    assert environment_build_allocation(site, partition="gpu") == (1, 12, "cpu")
    assert environment_build_allocation(site) == (1, 12, "cpu")


def test_a_platform_without_gpus_refuses_gpus_in_a_build_allocation():
    shape = JobShapePolicy(no_gpus=True, gpu_free=True)
    assert environment_build_allocation(shape, partition="cpu") == (0, 4, "cpu")
    with pytest.raises(ValueError, match="without GPUs"):
        environment_build_allocation(shape, gpu=1)
    with pytest.raises(ValueError, match="without GPUs"):
        environment_build_allocation(shape, gpu=2, partition="cpu")
    with pytest.raises(ValueError, match="without GPUs"):
        environment_build_allocation(JobShapePolicy(no_gpus=True, env_build_gpus=1))


def _sbatch_args(shape: JobShapePolicy, compute_network: str = "full", **kwargs) -> list[str]:
    """The `sbatch` command line `build_environment` sends, via a fake transport."""
    return _build_command(shape, compute_network, **kwargs).split(" && ")[-1].split()


def _build_command(shape: JobShapePolicy, compute_network: str = "full", **kwargs) -> str:
    """The whole remote command `build_environment` sends, via a fake transport."""
    backend = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            partition="h200_256gpu",
            time="00:05:00",
            worker_workdir=WORKDIR,
            work_root=f"{WORKDIR}/jobs",
            shape=shape,
            compute_network=compute_network,
        )
    )
    result = mock.Mock(returncode=0, stdout=b"12345\n", stderr=b"")
    with (
        mock.patch.object(backend, "_require_session"),
        mock.patch.object(backend.transport, "run", return_value=result) as run,
    ):
        job_id = backend.build_environment(f"{WORKDIR}/environments/{ENV_ID}", **kwargs)
    assert job_id == 12345
    [call] = run.call_args_list
    return call.args[0]


def test_a_build_for_an_attempt_writes_its_log_into_the_attempts_own_directory():
    execution_id = "b" * 32
    command = _build_command(JobShapePolicy(), log_in_attempt=(execution_id, 2))
    directory = f"{WORKDIR}/jobs/{execution_id}/attempts/2"
    # Made before sbatch, in the same shell: if that fails, nothing is submitted.
    assert f"mkdir -p -- {directory} && echo nest-sbatch-started && sbatch " in command
    assert f"--output={directory}/env-%j.out" in command.split()
    # Without an attempt, the script's own #SBATCH --output applies, as before.
    assert "--output" not in _build_command(JobShapePolicy())


def test_default_build_sbatch_has_no_gpu_flag():
    args = _sbatch_args(JobShapePolicy(), account="proj", partition="h200_256gpu")
    assert "--account=proj" in args
    assert "--partition=h200_256gpu" in args
    assert f"--cpus-per-task={DEFAULT_ENV_BUILD_CPUS}" in args
    assert not [arg for arg in args if arg.startswith(("--gpus", "--gres"))]
    # The build keeps its script's time limit, not the worker default.
    assert not [arg for arg in args if arg.startswith("--time")]
    assert args[-6:] == [
        "project/scripts/environment-smoke.sbatch",
        ENV_ID,
        WORKDIR,
        "copy",
        "apptainer",
        "full",
    ]


def test_site_build_sbatch_keeps_a_gpu_or_uses_its_partition():
    shape = JobShapePolicy(env_build_gpus=1, env_build_cpus=12, env_build_partition="cpu")
    args = _sbatch_args(shape, account="proj", partition="h200_256gpu")
    for flag in ("--account=proj", "--partition=cpu", "--gpus-per-node=1", "--cpus-per-task=12"):
        assert flag in args
    assert "--partition=h200_256gpu" not in args


def test_an_explicit_gpu_build_on_a_gpu_platform_is_unchanged():
    args = _sbatch_args(JobShapePolicy(), gpu=2)
    assert "--gpus-per-node=2" in args


def test_a_default_build_on_a_platform_without_gpus_has_no_gpu_flag():
    args = _sbatch_args(JobShapePolicy(no_gpus=True, gpu_free=True))
    assert not [arg for arg in args if arg.startswith(("--gpus", "--gres"))]


def test_a_build_with_gpus_on_a_platform_without_gpus_is_refused():
    backend = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            partition="h200_256gpu",
            time="00:05:00",
            worker_workdir=WORKDIR,
            shape=JobShapePolicy(no_gpus=True, gpu_free=True),
        )
    )
    with (
        mock.patch.object(backend, "_require_session") as session,
        mock.patch.object(backend.transport, "run") as run,
        pytest.raises(ValueError, match="without GPUs"),
    ):
        backend.build_environment(f"{WORKDIR}/environments/{ENV_ID}", gpu=1)
    session.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("entry", ["prepare_environment", "prepare_environment_bytes"])
def test_explicit_build_gpus_are_refused_before_staging_on_a_platform_without_gpus(tmp_path, entry):
    backend = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            worker_workdir=WORKDIR,
            shape=JobShapePolicy(no_gpus=True, gpu_free=True),
        )
    )
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (tmp_path / "uv.lock").write_text("version = 1\n")
    with (
        mock.patch.object(backend, "stage_environment_bytes") as stage,
        mock.patch.object(backend, "environment_ready") as ready,
        mock.patch.object(backend.transport, "run") as run,
        pytest.raises(ValueError, match="without GPUs"),
    ):
        if entry == "prepare_environment":
            backend.prepare_environment(str(tmp_path), gpu=1)
        else:
            backend.prepare_environment_bytes(pyproject_toml=b"x", uv_lock=b"y", gpu=1)
    stage.assert_not_called()
    ready.assert_not_called()
    run.assert_not_called()


def test_negative_build_counts_are_refused_before_submission():
    with pytest.raises(ValueError):
        _sbatch_args(JobShapePolicy(), gpu=-1)


@pytest.mark.parametrize("partition", [None, "cpu"])
def test_cache_not_ready_names_the_build_partition(partition):
    from nest.errors import InfrastructureError

    backend = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            worker_workdir=WORKDIR,
            shape=JobShapePolicy(env_build_partition=partition),
        )
    )
    env_dir = f"{WORKDIR}/environments/{ENV_ID}"
    with (
        mock.patch.object(backend, "stage_environment_bytes", return_value=env_dir),
        mock.patch.object(backend, "environment_ready", return_value=False),
        mock.patch.object(backend, "build_environment", return_value=7),
        mock.patch.object(backend, "wait_environment"),
        pytest.raises(InfrastructureError) as caught,
    ):
        backend.prepare_environment_bytes(pyproject_toml=b"", uv_lock=b"")
    assert "cache is not ready" in str(caught.value)
    # A checkout older than the Controller writes no ready mark: the error says so.
    assert "update each Platform's checkout before the Controller" in str(caught.value)
    assert ("ENV_BUILD_PARTITION 'cpu'" in str(caught.value)) == (partition is not None)


def test_default_build_cpus_fit_a_small_node():
    # An unset ENV_BUILD_CPUS never refuses a Platform that loaded before.
    assert _legacy_shape(NEST_SLURM_CPUS_PER_NODE="2").env_build_cpus == 2
    assert _legacy_shape(NEST_SLURM_CPUS_PER_NODE="104").env_build_cpus == DEFAULT_ENV_BUILD_CPUS
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_legacy(NEST_SLURM_CPUS_PER_NODE="2", NEST_SLURM_ENV_BUILD_CPUS="4"))
    assert "ENV_BUILD_CPUS (4) exceeds" in str(caught.value)


def test_link_mode_is_a_platform_setting_that_reaches_the_build_script():
    assert _legacy_shape().env_link_mode == "copy"
    shape = _legacy_shape(NEST_SLURM_ENV_LINK_MODE="Hardlink")
    assert shape.env_link_mode == "hardlink"
    assert _sbatch_args(shape, account="proj", partition="h200_256gpu")[-3] == "hardlink"
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_legacy(NEST_SLURM_ENV_LINK_MODE="symlink"))
    assert "NEST_SLURM_ENV_LINK_MODE must be one of hardlink, copy" in str(caught.value)
    with pytest.raises(ValueError, match="env_link_mode"):
        JobShapePolicy(env_link_mode="symlink")


def test_apptainer_is_a_platform_setting_that_reaches_the_build_script():
    # Unset: builds run the Platform's CONTAINER_EXECUTABLE, `apptainer` by default (#485).
    assert _legacy_shape().env_build_apptainer is None
    assert _sbatch_args(JobShapePolicy(), account="proj", partition="h200_256gpu")[-2] == (
        "apptainer"
    )
    shape = _legacy_shape(NEST_SLURM_ENV_BUILD_APPTAINER="/opt/apptainer/bin/apptainer")
    args = _sbatch_args(shape, account="proj", partition="h200_256gpu")
    assert args[-2] == "/opt/apptainer/bin/apptainer"
    platform = load_controller_config(
        _platform(NEST_PLATFORM_LAB_ENV_BUILD_APPTAINER="/usr/local/bin/apptainer")
    ).provider
    assert platform is not None
    assert platform.shape.env_build_apptainer == "/usr/local/bin/apptainer"
    with pytest.raises(ValueError, match="env_build_apptainer"):
        JobShapePolicy(env_build_apptainer="apptainer; id")


# The build script on a node without apptainer (#376)


def _run_build_script(tmp_path, apptainer: str | None) -> subprocess.CompletedProcess[str]:
    workdir = tmp_path / "nest"
    workdir.mkdir()
    # A PATH with what the script runs before its check, and no apptainer.
    tools = tmp_path / "bin"
    tools.mkdir()
    hostname, bash = shutil.which("hostname"), shutil.which("bash")
    assert hostname is not None and bash is not None
    (tools / "hostname").symlink_to(hostname)
    args = [ENV_ID, str(workdir), "copy"] + ([apptainer] if apptainer is not None else [])
    return subprocess.run(
        [bash, str(BUILD_SCRIPT), *args],
        env={"PATH": str(tools)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("apptainer", [None, "apptainer", "/nonexistent/bin/apptainer"])
def test_a_build_on_a_node_without_apptainer_fails_fast_naming_the_node(tmp_path, apptainer):
    result = _run_build_script(tmp_path, apptainer)
    assert result.returncode == 4
    looked_for = apptainer or "apptainer"
    host = socket.gethostname()
    assert result.stderr.splitlines()[0] == (
        f"error: apptainer not found on {host} (looked for '{looked_for}')."
    )
    assert "NEST_SLURM_ENV_BUILD_APPTAINER" in result.stderr
    assert "ENV_BUILD_PARTITION" in result.stderr
    # It stopped before uv sync, and before it created anything in the work directory.
    assert "uv sync" not in result.stderr + result.stdout
    assert list((tmp_path / "nest").iterdir()) == []


# Build placement: ENV_BUILD_EXCLUDE and ENV_BUILD_CONSTRAINT (#403)

_GOOD_EXCLUDE = ["gpu01", "gpu[01-04,07]", "gpu[01-04],cpu12-a.example", "n1,n2"]
_BAD_EXCLUDE = [
    "-",
    ".",
    "-x",
    "gpu[5-1]",
    "gpu[1-2-3]",
    "gpu[[1]]",
    "gpu01;id",
    "gpu[01-",
    "$(id)",
    "a b",
    "gpu[]",
    "gpu[a]",
    ",n1",
    "n1,",
    "`x`",
]
_GOOD_CONSTRAINT = [
    "[(rack1|rack2)*1&(rack3)*2]",
    "(a|b)*2",
    "a100",
    "a100&ib",
    "(a100|h100)&ib",
    "[rack1|rack2]",
    "gpu*2&ib",
    "a^b",
]
_BAD_CONSTRAINT = [
    "gpu?x",
    "a100**2",
    "a100*2foo",
    "a100(foo)",
    "a()b",
    "a&(b)c",
    "rack1*0",
    "a|b)",
    "[a|b",
    "a100;id",
    "&a100",
    "a100&",
    "a&&b",
    "(a100",
    "a100)",
    "$(id)",
    "a b",
    "a|",
]


@pytest.mark.parametrize("value", _GOOD_EXCLUDE)
def test_exclude_accepts_slurm_hostlists(value):
    assert _legacy_shape(NEST_SLURM_ENV_BUILD_EXCLUDE=value).env_build_exclude == value
    assert JobShapePolicy(env_build_exclude=value).env_build_exclude == value


@pytest.mark.parametrize("value", _BAD_EXCLUDE)
def test_exclude_refuses_anything_else_at_startup(value):
    with pytest.raises(ConfigError, match="ENV_BUILD_EXCLUDE"):
        load_controller_config(_legacy(NEST_SLURM_ENV_BUILD_EXCLUDE=value))
    with pytest.raises(ConfigError, match="ENV_BUILD_EXCLUDE"):
        load_controller_config(_platform(NEST_PLATFORM_LAB_ENV_BUILD_EXCLUDE=value))
    with pytest.raises(ValueError, match="env_build_exclude"):
        JobShapePolicy(env_build_exclude=value)


@pytest.mark.parametrize("value", _GOOD_CONSTRAINT)
def test_constraint_accepts_feature_expressions(value):
    assert _legacy_shape(NEST_SLURM_ENV_BUILD_CONSTRAINT=value).env_build_constraint == value


@pytest.mark.parametrize("value", _BAD_CONSTRAINT)
def test_constraint_refuses_anything_else_at_startup(value):
    with pytest.raises(ConfigError, match="ENV_BUILD_CONSTRAINT"):
        load_controller_config(_legacy(NEST_SLURM_ENV_BUILD_CONSTRAINT=value))
    with pytest.raises(ValueError, match="env_build_constraint"):
        JobShapePolicy(env_build_constraint=value)


def test_platform_form_reaches_the_shape_and_diagnostics():
    platform = load_controller_config(
        _platform(
            NEST_PLATFORM_LAB_ENV_BUILD_EXCLUDE="gpu[01-02]",
            NEST_PLATFORM_LAB_ENV_BUILD_CONSTRAINT="a100",
        )
    ).provider
    assert platform is not None
    summary = platform.shape.summary()
    assert summary["env_build_exclude"] == "gpu[01-02]"
    assert summary["env_build_constraint"] == "a100"


def test_build_sbatch_has_exclude_and_constraint_only_when_set():
    args = _sbatch_args(JobShapePolicy(), account="proj")
    assert not [a for a in args if a.startswith(("--exclude", "--constraint"))]
    shape = JobShapePolicy(env_build_exclude="gpu[01-02]", env_build_constraint="a100&ib")
    args = _sbatch_args(shape, account="proj")
    assert "--exclude=gpu[01-02]" in args or "'--exclude=gpu[01-02]'" in args
    assert "--constraint=a100&ib" in args or "'--constraint=a100&ib'" in args


def test_a_users_own_submission_never_gets_the_build_placement():
    backend = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            partition="p",
            time="00:05:00",
            shape=JobShapePolicy(env_build_exclude="gpu01", env_build_constraint="a100"),
        )
    )
    result = mock.Mock(returncode=0, stdout=b"7\n", stderr=b"")
    with (
        mock.patch.object(backend, "_require_session"),
        mock.patch.object(backend.transport, "run", return_value=result) as run,
    ):
        backend.submit(workdir="/w", script="worker.sbatch", gpu=1)
    command = run.call_args.args[0]
    assert "--exclude" not in command and "--constraint" not in command


def test_missing_apptainer_node_is_recorded_and_exclude_suggested(caplog):
    backend = SlurmBackend(SlurmConfig(ssh_host="hpc", account="a", partition="p"))
    tail = "error: apptainer not found on node42 (looked for 'apptainer')."
    with caplog.at_level("WARNING"):
        out = backend._suggest_exclude(5, tail)
    assert "node=node42" in caplog.text
    assert out is not None and "set node42 in the Platform" in out
    assert backend._suggest_exclude(5, "other failure") == "other failure"
    # Build output (the Project's) naming a healthy node is not the script's own line.
    spoof = "uv: apptainer not found on gpu07 (looked for 'x')"
    assert backend._suggest_exclude(5, spoof) == spoof
    assert backend._suggest_exclude(5, None) is None
    excluded = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="a",
            partition="p",
            shape=JobShapePolicy(env_build_exclude="node42"),
        )
    )
    assert excluded._suggest_exclude(5, tail) == tail
    other = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="a",
            partition="p",
            shape=JobShapePolicy(env_build_exclude="node[01-09],gpu1"),
        )
    )
    assert "add node42 in" in (other._suggest_exclude(5, tail) or "")
    ranged = "error: apptainer not found on node05 (looked for 'apptainer')."
    assert other._suggest_exclude(5, ranged) == ranged


# Worker placement: WORKER_EXCLUDE (#410)


@pytest.mark.parametrize("value", _GOOD_EXCLUDE)
def test_worker_exclude_accepts_slurm_hostlists(value):
    assert _legacy_shape(NEST_SLURM_WORKER_EXCLUDE=value).worker_exclude == value
    platform = load_controller_config(_platform(NEST_PLATFORM_LAB_WORKER_EXCLUDE=value)).provider
    assert platform is not None and platform.shape.worker_exclude == value
    assert JobShapePolicy(worker_exclude=value).summary()["worker_exclude"] == value


@pytest.mark.parametrize("value", _BAD_EXCLUDE)
def test_worker_exclude_refuses_anything_else_at_startup(value):
    with pytest.raises(ConfigError, match="WORKER_EXCLUDE"):
        load_controller_config(_legacy(NEST_SLURM_WORKER_EXCLUDE=value))
    with pytest.raises(ConfigError, match="WORKER_EXCLUDE"):
        load_controller_config(_platform(NEST_PLATFORM_LAB_WORKER_EXCLUDE=value))
    with pytest.raises(ValueError, match="worker_exclude"):
        JobShapePolicy(worker_exclude=value)


def test_worker_exclude_is_independent_of_the_build_exclude():
    shape = JobShapePolicy(env_build_exclude="gpu01", worker_exclude="gpu02")
    assert "--exclude=gpu01" in " ".join(_sbatch_args(shape, account="proj"))
    assert "gpu02" not in " ".join(_sbatch_args(shape, account="proj"))
    assert "worker_exclude" not in JobShapePolicy().summary() or (
        JobShapePolicy().summary()["worker_exclude"] is None
    )


def _worker_submit_kwargs(shape: JobShapePolicy, **call: Any) -> dict[str, Any]:
    """The keyword arguments `submit_payload` hands the worker `sbatch`."""
    backend = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            partition="p",
            time="00:05:00",
            worker_workdir=WORKDIR,
            work_root=f"{WORKDIR}/jobs",
            shape=shape,
        )
    )
    with (
        mock.patch.object(backend, "_require_session"),
        mock.patch.object(backend, "_submit_pinned", return_value=9) as pinned,
        mock.patch.object(
            backend.transport, "run", return_value=mock.Mock(returncode=0, stdout=b"", stderr=b"")
        ),
    ):
        backend.submit_payload(b"x", gpu=0, worker_protocol=99, **call)
    return dict(pinned.call_args.kwargs)


def test_a_distributed_worker_sbatch_gets_exclude_only_when_set():
    assert "exclude" not in _worker_submit_kwargs(JobShapePolicy(), nodes=2)
    kwargs = _worker_submit_kwargs(JobShapePolicy(worker_exclude="gpu[01-02]"), nodes=2)
    assert kwargs["nodes"] == 2 and kwargs["exclude"] == "gpu[01-02]"


def test_the_collector_logs_the_hint_for_a_final_127_record_and_keeps_going(caplog):
    from nest.accounting import AccountingCollector
    from nest.db.connection import DatabaseError

    backend = SlurmBackend(SlurmConfig(ssh_host="hpc", account="a", partition="p"))
    collector = AccountingCollector(
        mock.Mock(), backend, mock.Mock(), interval=1, batch=1, deadline=1
    )
    with (
        mock.patch("nest.accounting.record_slurm_observation") as observe,
        caplog.at_level("WARNING"),
    ):
        collector._observe(5, _record("127:0", "gpu07"))
        assert observe.called
        assert "WORKER_EXCLUDE" in caplog.text and "gpu07" in caplog.text
        # A failed observation write neither hides the hint nor raises.
        caplog.clear()
        observe.side_effect = DatabaseError("down")
        collector._observe(6, _record("127:0", "gpu08"))
        assert "gpu08" in caplog.text
        caplog.clear()
        collector._observe(7, _record("1:0", "gpu09"))
        assert "WORKER_EXCLUDE" not in caplog.text


def test_worker_sbatch_gets_exclude_only_when_set():
    assert "exclude" not in _worker_submit_kwargs(JobShapePolicy())
    assert _worker_submit_kwargs(JobShapePolicy(worker_exclude="gpu[01-02]"))["exclude"] == (
        "gpu[01-02]"
    )


def _submitted_command(shape: JobShapePolicy, **kwargs) -> str:
    backend = SlurmBackend(
        SlurmConfig(ssh_host="hpc", account="a", partition="p", time="00:05:00", shape=shape)
    )
    result = mock.Mock(returncode=0, stdout=b"7\n", stderr=b"")
    with (
        mock.patch.object(backend, "_require_session"),
        mock.patch.object(backend.transport, "run", return_value=result) as run,
    ):
        backend.submit(workdir="/w", script="worker.sbatch", gpu=1, **kwargs)
    return run.call_args.args[0]


def test_submit_passes_the_worker_exclude_as_sbatch_exclude():
    command = _submitted_command(JobShapePolicy(), exclude="gpu[01-02]")
    assert "--exclude=gpu[01-02]" in command or "'--exclude=gpu[01-02]'" in command
    assert "--exclude" not in _submitted_command(JobShapePolicy())


@pytest.mark.parametrize(
    "flag",
    ["--exclude=gpu01", "-x", "--nodelist=gpu01", "-w", "--nodelist", "--exclude", "-x=gpu01"],
)
def test_a_user_exclude_or_nodelist_option_is_refused_never_merged(flag):
    # No user option can carry an exclude or node list, so none can override the operator's.
    from nest import slurm_options

    assert not slurm_options.is_allocation_flag(flag)
    with pytest.raises(ValueError, match="allocation options"):
        _submitted_command(JobShapePolicy(worker_exclude="bad01"), allocation_options=(flag,))
    for name in ("exclude", "nodelist", "nodes_exclude"):
        with pytest.raises(slurm_options.SlurmOptionError):
            slurm_options.SlurmOptions.parse({"sbatch": {name: "gpu01"}})


def _record(exit_code: str | None, node: str | None, state: str = "FAILED"):
    from nest.backends.slurm import SlurmJobAccounting

    return SlurmJobAccounting(job_id=77, state=state, exit_code=exit_code, node_list=node)


def test_a_worker_exiting_127_suggests_worker_exclude():
    def backend(**shape):
        return SlurmBackend(
            SlurmConfig(ssh_host="hpc", account="a", partition="p", shape=JobShapePolicy(**shape))
        )

    hint = backend().suggest_worker_exclude(_record("127:0", "gpu07"))
    assert hint is not None and "set gpu07 in the Platform's WORKER_EXCLUDE" in hint
    hint = backend(worker_exclude="gpu[01-02]").suggest_worker_exclude(_record("127:0", "gpu07"))
    assert hint is not None and "add gpu07 in the Platform" in hint
    assert (
        backend(worker_exclude="gpu[05-09]").suggest_worker_exclude(_record("127:0", "gpu07"))
        is None
    )
    # Other exits, signals, unknown or listed nodes give no hint.
    assert backend().suggest_worker_exclude(_record("1:0", "gpu07")) is None
    assert backend().suggest_worker_exclude(_record("127:9", "gpu07")) is None
    assert backend().suggest_worker_exclude(_record("127:0", None)) is None
    assert backend().suggest_worker_exclude(_record("127:0", "gpu[07-08]")) is None
    assert backend().suggest_worker_exclude(_record(None, "gpu07")) is None


def test_only_the_apptainer_check_exits_4(tmp_path):
    # #427: the Controller attributes exit status 4 to the operator. Past the check, the
    # build runs the caller's code (a dependency, uv, the verify step's Python), which
    # can exit 4 and print the check's line: the script then leaves with 1.
    workdir = tmp_path / "nest"
    (workdir / "images").mkdir(parents=True)
    (workdir / "images" / "uv-python314.sif").write_bytes(b"image")
    (workdir / "environments" / ENV_ID).mkdir(parents=True)
    (workdir / "environments" / ENV_ID / "uv.lock").write_text("version = 1\n")
    tools = tmp_path / "bin"
    tools.mkdir()
    apptainer = tools / "apptainer"
    apptainer.write_text(
        "#!/bin/sh\necho \"error: apptainer not found on gpu07 (looked for 'x').\" >&2\nexit 4\n"
    )
    apptainer.chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, str(BUILD_SCRIPT), ENV_ID, str(workdir), "copy", str(apptainer)],
        env={"PATH": f"{tools}{os.pathsep}/usr/bin{os.pathsep}/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert "Environment cache miss" in output
    assert "error: apptainer not found on gpu07" in output
    assert result.returncode == 1, output
