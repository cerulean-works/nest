"""The environment build's Slurm allocation: Platform settings, sbatch flags, reservation."""

from __future__ import annotations

import shutil
import socket
import subprocess
from pathlib import Path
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


def _sbatch_args(shape: JobShapePolicy, **kwargs) -> list[str]:
    """The `sbatch` command line `build_environment` sends, via a fake transport."""
    backend = SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            partition="h200_256gpu",
            time="00:05:00",
            worker_workdir=WORKDIR,
            shape=shape,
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
    command = call.args[0]
    return command.split(" && ")[-1].split()


def test_default_build_sbatch_has_no_gpu_flag():
    args = _sbatch_args(JobShapePolicy(), account="proj", partition="h200_256gpu")
    assert "--account=proj" in args
    assert "--partition=h200_256gpu" in args
    assert f"--cpus-per-task={DEFAULT_ENV_BUILD_CPUS}" in args
    assert not [arg for arg in args if arg.startswith(("--gpus", "--gres"))]
    # The build keeps its script's time limit, not the worker default.
    assert not [arg for arg in args if arg.startswith("--time")]
    assert args[-5:] == [
        "project/scripts/environment-smoke.sbatch",
        ENV_ID,
        WORKDIR,
        "copy",
        "apptainer",
    ]


def test_site_build_sbatch_keeps_a_gpu_or_uses_its_partition():
    shape = JobShapePolicy(env_build_gpus=1, env_build_cpus=12, env_build_partition="cpu")
    args = _sbatch_args(shape, account="proj", partition="h200_256gpu")
    for flag in ("--account=proj", "--partition=cpu", "--gpus-per-node=1", "--cpus-per-task=12"):
        assert flag in args
    assert "--partition=h200_256gpu" not in args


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
    assert _sbatch_args(shape, account="proj", partition="h200_256gpu")[-2] == "hardlink"
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_legacy(NEST_SLURM_ENV_LINK_MODE="symlink"))
    assert "NEST_SLURM_ENV_LINK_MODE must be one of hardlink, copy" in str(caught.value)
    with pytest.raises(ValueError, match="env_link_mode"):
        JobShapePolicy(env_link_mode="symlink")


def test_apptainer_is_a_platform_setting_that_reaches_the_build_script():
    assert _legacy_shape().env_build_apptainer == "apptainer"
    shape = _legacy_shape(NEST_SLURM_ENV_BUILD_APPTAINER="/opt/apptainer/bin/apptainer")
    args = _sbatch_args(shape, account="proj", partition="h200_256gpu")
    assert args[-1] == "/opt/apptainer/bin/apptainer"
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
