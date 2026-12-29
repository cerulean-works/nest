"""CPU-only Platforms: a Platform with no GPUs at all (`NEST_PLATFORM_<ID>_GPU=none`, #460).

Startup refuses every setting that only makes sense with GPUs and requires
`PARTITION` and `MEMORY_PER_CPU`; every worker job, distributed or not, is submitted
with no GPU directive at all (a copy of the worker script without its `#SBATCH` GPU
default, and no GPU flag); a call with GPUs is refused (`platform_has_no_gpu`,
`FAILED_PRECONDITION`) before anything is registered or submitted, before any GPU
limit or cap is read; `memory=` above what the CPUs hold is refused
(`shape_memory_per_cpu`); and Slurm's refusal reaches the user sanitized
(`slurm_submission_refused`). GPU Platforms submit exactly as before.

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node. No real Slurm job runs.
"""

import dataclasses
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import cast
from unittest import mock

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from test_call_partition import PARTITION_LIMITS
from test_controller import controller_at_free_port
from test_cpu_only_calls import _CpuBase
from test_registry_admission import OPS
from test_slurm_allocation import _profiles as _slurm_profile_document

import nest
from nest import config_file
from nest.admission import AdmissionRefusedError, SubmissionRequest, checked_batch_script
from nest.authz import Principal
from nest.backends.slurm import (
    _GPU_DIRECTIVE_CHECK,
    _STRIP_GPU_DIRECTIVES,
    InvalidShapeError,
    SlurmBackend,
    SlurmConfig,
    WorkerShape,
    batch_script_gpu_requests,
    batch_script_translated_directives,
    batch_script_unsupported_character,
    batch_script_unsupported_directive,
    batch_script_unsupported_option,
    check_worker_shape,
    submission_refusal,
    worker_shape,
)
from nest.config import (
    ConfigError,
    JobShapePolicy,
    PartitionPolicy,
    PlatformProfile,
    load_controller_config,
)
from nest.controller import _warn_cpu_only_defaults
from nest.db.executions import ResolvedOption
from nest.errors import (
    ERROR_KIND_METADATA,
    INFRASTRUCTURE_ERRORS,
    ControllerRefusalError,
    RemoteCommandError,
    SlurmSubmissionRefusedError,
)
from nest.gpu_types import GpuTypeCapability
from nest.proto import execution_pb2
from nest.slurm_options import NodeSize, SlurmOptions, parse_profiles

# Module-level helpers run remotely, where this test module cannot be imported.
cloudpickle.register_pickle_by_value(sys.modules[__name__])

CPU_SHAPE = JobShapePolicy(cpus_per_node=64, memory_per_cpu_mb=1024, gpu_free=True, no_gpus=True)


# Configuration -------------------------------------------------------------------------


def _settings(**extra):
    settings = {
        "NEST_EXECUTOR": "slurm",
        "NEST_PLATFORMS": "cpuonly",
        "NEST_DEFAULT_PLATFORM": "cpuonly",
        "NEST_PLATFORM_CPUONLY_LOGIN_NODES": "login.example.edu",
        "NEST_PLATFORM_CPUONLY_ACCOUNT": "lab",
        "NEST_PLATFORM_CPUONLY_WORKDIR": "/work/nest",
        "NEST_PLATFORM_CPUONLY_PARTITION": "compute",
        "NEST_PLATFORM_CPUONLY_GPU": "none",
        "NEST_PLATFORM_CPUONLY_MEMORY_PER_CPU": "2G",
        **extra,
    }
    return {name: value for name, value in settings.items() if value is not None}


def _platform(**extra) -> PlatformProfile:
    profile = load_controller_config(_settings(**extra)).platform
    assert profile is not None
    return profile


def _problems(**extra) -> str:
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_settings(**extra))
    return str(caught.value)


def test_gpu_none_marks_every_partition_gpu_less():
    profile = _platform(
        NEST_PLATFORM_CPUONLY_PARTITIONS="bigmem",
        NEST_PLATFORM_CPUONLY_PARTITION_BIGMEM_MEMORY_PER_CPU="8G",
    )
    assert profile.cpu_only and profile.gpu == "none"
    bigmem = profile.partition_policy("bigmem")
    assert bigmem is not None
    for shape in (profile.shape, bigmem.shape):
        assert (shape.no_gpus, shape.gpu_free, shape.cpu_partition) == (True, True, None)
    assert (profile.shape.memory_per_cpu_mb, bigmem.shape.memory_per_cpu_mb) == (2048, 8192)
    assert profile.shape.summary()["no_gpus"] is True


def test_gpu_unset_keeps_gpu_platforms_unchanged():
    profile = _platform(NEST_PLATFORM_CPUONLY_GPU=None)
    assert (profile.gpu, profile.cpu_only) == ("available", False)
    assert (profile.shape.no_gpus, profile.shape.gpu_free) == (False, False)
    explicit = _platform(
        NEST_PLATFORM_CPUONLY_GPU="Available", NEST_PLATFORM_CPUONLY_MEMORY_PER_CPU=None
    )
    assert explicit == dataclasses.replace(explicit, gpu="available")
    assert not explicit.cpu_only


def test_the_gpu_setting_must_be_a_known_value():
    assert "NEST_PLATFORM_CPUONLY_GPU must be one of available, none" in _problems(
        NEST_PLATFORM_CPUONLY_GPU="0"
    )


def test_an_explicit_partition_is_required():
    text = _problems(NEST_PLATFORM_CPUONLY_PARTITION=None)
    assert "NEST_PLATFORM_CPUONLY_GPU=none needs NEST_PLATFORM_CPUONLY_PARTITION" in text


def test_an_account_is_required():
    assert "NEST_PLATFORM_CPUONLY_ACCOUNT is required" in _problems(
        NEST_PLATFORM_CPUONLY_ACCOUNT=None
    )
    assert "NEST_PLATFORM_CPUONLY_ACCOUNT has unsupported characters" in _problems(
        NEST_PLATFORM_CPUONLY_ACCOUNT="lab;id"
    )


def test_memory_per_cpu_is_required():
    text = _problems(NEST_PLATFORM_CPUONLY_MEMORY_PER_CPU=None)
    assert "NEST_PLATFORM_CPUONLY_GPU=none needs NEST_PLATFORM_CPUONLY_MEMORY_PER_CPU" in text


@pytest.mark.parametrize(
    "extra, setting",
    [
        ({"NEST_PLATFORM_CPUONLY_MEMORY_PER_GPU": "200G"}, "MEMORY_PER_GPU"),
        ({"NEST_PLATFORM_CPUONLY_MAX_GPUS": "8"}, "MAX_GPUS"),
        ({"NEST_PLATFORM_CPUONLY_GPU_TYPES": "{}"}, "GPU_TYPES"),
        ({"NEST_PLATFORM_CPUONLY_GPU_TYPES_FILE": "/etc/nest/gpu-types.json"}, "GPU_TYPES_FILE"),
        ({"NEST_PLATFORM_CPUONLY_CPU_PARTITION": "compute"}, "CPU_PARTITION"),
        (
            {"NEST_PLATFORM_CPUONLY_CPU_ONLY_ON_GPU_PARTITION": "hold_gpu"},
            "CPU_ONLY_ON_GPU_PARTITION",
        ),
        (
            {
                "NEST_PLATFORM_CPUONLY_PARTITIONS": "bigmem",
                "NEST_PLATFORM_CPUONLY_PARTITION_BIGMEM_MEMORY_PER_GPU": "100G",
            },
            "PARTITION_BIGMEM_MEMORY_PER_GPU",
        ),
        (
            {
                "NEST_PLATFORM_CPUONLY_PARTITIONS": "bigmem",
                "NEST_PLATFORM_CPUONLY_PARTITION_BIGMEM_MAX_GPUS": "4",
            },
            "PARTITION_BIGMEM_MAX_GPUS",
        ),
    ],
)
def test_gpu_settings_refuse_startup(extra, setting):
    text = _problems(**extra)
    assert f"NEST_PLATFORM_CPUONLY_{setting}" in text
    assert "NEST_PLATFORM_CPUONLY_GPU=none declares a Platform without GPUs" in text
    assert 'partition="auto"' in text  # the inventory placement needs is named too


def test_gpus_for_environment_builds_refuse_startup():
    text = _problems(NEST_PLATFORM_CPUONLY_ENV_BUILD_GPUS="1")
    assert "NEST_PLATFORM_CPUONLY_ENV_BUILD_GPUS is 1" in text
    assert _platform(NEST_PLATFORM_CPUONLY_ENV_BUILD_GPUS="0").cpu_only


def test_the_legacy_settings_read_it_too():
    profile = load_controller_config(
        {
            "NEST_EXECUTOR": "slurm",
            "NEST_SLURM_HOST": "login",
            "NEST_SLURM_ACCOUNT": "lab",
            "NEST_SLURM_WORKDIR": "/work/nest",
            "NEST_SLURM_PARTITION": "compute",
            "NEST_SLURM_GPU": "none",
            "NEST_SLURM_MEMORY_PER_CPU": "1G",
        }
    ).platform
    assert profile is not None and profile.cpu_only and profile.shape.no_gpus


def test_the_field_is_read_from_nest_toml_too(tmp_path):
    # Not an env-only switch: `gpu` is a key of a `[[platforms]]` entry, read through
    # the same profile path (and startup validation) as every other Platform field.
    path = tmp_path / "nest.toml"
    entry = (
        '[[platforms]]\nid = "cpuonly"\nlogin_nodes = "login.example.edu"\n'
        'account = "lab"\nworkdir = "/work/nest"\npartition = "compute"\ngpu = "none"\n'
    )
    base = {"NEST_EXECUTOR": "slurm", "NEST_DEFAULT_PLATFORM": "cpuonly"}
    path.write_text(entry + 'memory_per_cpu = "2G"\n')
    resolution = config_file.resolve({config_file.CONFIG_FILE_ENV: str(path), **base})
    profile = load_controller_config(resolution.environ).platform
    assert profile is not None and profile.gpu == "none" and profile.shape.no_gpus
    path.write_text(entry + 'memory_per_gpu = "200G"\n')
    resolution = config_file.resolve({config_file.CONFIG_FILE_ENV: str(path), **base})
    with pytest.raises(ConfigError, match="MEMORY_PER_GPU"):
        load_controller_config(resolution.environ)


def _exclusive(gpus: int) -> str:
    return json.dumps(
        {
            "default": "whole",
            "profiles": [
                {
                    "id": "whole",
                    "version": 1,
                    "overridable": ["sbatch.exclusive"],
                    "exclusive_nodes": {"compute": {"cpus": 64, "gpus": gpus}},
                }
            ],
        }
    )


def test_an_exclusive_node_with_gpus_refuses_startup(tmp_path):
    text = _problems(NEST_PLATFORM_CPUONLY_SLURM_PROFILES=_exclusive(2))
    assert "profile 'whole' exclusive_nodes.compute.gpus=2" in text
    # From a file, and through nest.toml, too.
    profiles = tmp_path / "profiles.json"
    profiles.write_text(_exclusive(1))
    text = _problems(NEST_PLATFORM_CPUONLY_SLURM_PROFILES_FILE=str(profiles))
    assert "profile 'whole' exclusive_nodes.compute.gpus=1" in text
    path = tmp_path / "nest.toml"
    path.write_text(
        '[[platforms]]\nid = "cpuonly"\nlogin_nodes = "login.example.edu"\n'
        'account = "lab"\nworkdir = "/work/nest"\npartition = "compute"\ngpu = "none"\n'
        f'memory_per_cpu = "2G"\nslurm_profiles_file = "{profiles}"\n'
    )
    base = {"NEST_EXECUTOR": "slurm", "NEST_DEFAULT_PLATFORM": "cpuonly"}
    resolution = config_file.resolve({config_file.CONFIG_FILE_ENV: str(path), **base})
    with pytest.raises(ConfigError, match="exclusive_nodes.compute.gpus=1"):
        load_controller_config(resolution.environ)


def test_an_exclusive_node_without_gpus_keeps_cpu_and_memory_limits():
    profile = _platform(NEST_PLATFORM_CPUONLY_SLURM_PROFILES=_exclusive(0))
    [whole] = profile.slurm_profiles.profiles[-1:]
    assert dict(whole.exclusive_nodes)["compute"] == NodeSize(cpus=64, gpus=0)
    assert profile.shape.no_gpus and profile.shape.memory_per_cpu_mb == 2048
    # A GPU Platform keeps declaring the GPUs of its exclusive nodes.
    gpu_platform = _platform(
        NEST_PLATFORM_CPUONLY_GPU=None,
        NEST_PLATFORM_CPUONLY_SLURM_PROFILES=_exclusive(2),
    )
    [whole] = gpu_platform.slurm_profiles.profiles[-1:]
    assert dict(whole.exclusive_nodes)["compute"].gpus == 2


def test_startup_has_no_gpu_warnings_for_a_cpu_only_platform(caplog):
    with caplog.at_level(logging.WARNING, logger="nest"):
        _warn_cpu_only_defaults(_platform())
    assert caplog.text == ""


# Job shape ---------------------------------------------------------------------------


def test_a_job_holds_no_gpu_and_is_sized_per_cpu():
    shape = worker_shape(0, 4, 0, CPU_SHAPE)
    assert shape == WorkerShape(
        nodes=1,
        tasks_per_node=1,
        gpus_per_node=0,
        cpus_per_task=4,
        memory_mb=4096,
        distributed=False,
    )
    check_worker_shape(shape, CPU_SHAPE)


def test_a_distributed_job_holds_no_gpu_on_any_node():
    shape = worker_shape(0, 8, 3, CPU_SHAPE)
    assert (shape.nodes, shape.gpus_per_node, shape.gpus, shape.memory_mb) == (3, 0, 0, 8192)
    assert shape.distributed
    check_worker_shape(shape, CPU_SHAPE)


def test_a_job_with_gpus_is_never_shaped():
    with pytest.raises(ValueError, match="without GPUs"):
        worker_shape(1, 1, 0, CPU_SHAPE)


def test_memory_above_what_the_cpus_hold_is_refused_not_clamped():
    fits = worker_shape(0, 4, 2, CPU_SHAPE, memory_mb=4096)
    check_worker_shape(fits, CPU_SHAPE)
    for shape in (
        worker_shape(0, 4, 0, CPU_SHAPE, memory_mb=4097),
        worker_shape(0, 4, 2, CPU_SHAPE, memory_mb=8192),
    ):
        with pytest.raises(InvalidShapeError) as caught:
            check_worker_shape(shape, CPU_SHAPE)
        assert caught.value.reason == "shape_memory_per_cpu"
        assert "1024M per CPU, so 4 CPU(s) per node hold at most 4096M" in str(caught.value)
    # A GPU Platform's MEMORY_PER_CPU is a default, never a ceiling.
    gpu = dataclasses.replace(CPU_SHAPE, no_gpus=False, gpu_free=False)
    check_worker_shape(worker_shape(1, 4, 0, gpu, memory_mb=65536), gpu)


# The worker script -------------------------------------------------------------------

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_GPU_DIRECTIVE = re.compile(r"^#SBATCH\s(.*\s)?(--gpu|--gres|-G)", re.MULTILINE)


def _strip(text: str) -> str:
    return subprocess.run(
        ["sed", "-E", _STRIP_GPU_DIRECTIVES],
        input=text,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_the_gpu_free_copy_drops_only_gpu_directives():
    original = (SCRIPTS / "worker.sbatch").read_text()
    assert _GPU_DIRECTIVE.search(original)  # the default a GPU-less job must not inherit
    copy = _strip(original)
    assert not _GPU_DIRECTIVE.search(copy)
    dropped = [line for line in original.splitlines() if line not in copy.splitlines()]
    assert dropped and all(line.startswith("#SBATCH") for line in dropped)
    for directive in ("#SBATCH --gpus=2", "#SBATCH --gres=gpu:1", "#SBATCH -G 1"):
        assert _strip(f"#!/bin/bash\n{directive}\n#SBATCH --mem=1G\n") == (
            "#!/bin/bash\n#SBATCH --mem=1G\n"
        )


GPU_DIRECTIVES = (
    "--gpus-per-node=1",
    "--gpus-per-node 1",
    "--gpus=2",
    "--gpus 2",
    "-G 1",
    "-G1",
    "--gres=gpu:1",
    "--gres gpu:a100:1",
    "--gpus-per-task=1",
    "--gpus-per-task 1",
    "--gpus-per-socket=1",
    "--gpu-bind=closest",
    "--gpu-bind closest",
    "--gpu-freq=high",
    "--mem-per-gpu=10G",
    "--mem-per-gpu 10G",
    "--cpus-per-gpu=4",
    "--ntasks=1 --gpus=1",
    "--gres=shard:1",
    "--gres shard:1",
    "--gres=gpu:0,shard:1",
    "--gres=mps:50",
    "--tres-per-task=gres/shard:1",
    "--tres-per-task=gres/mps:25",
    "--tres-per-task=gres/gpu=1",
    "--tres-per-task gres/shard=1",
)


def _still_names_a_gpu(text: str) -> bool:
    found = subprocess.run(
        ["grep", "-Eiq", _GPU_DIRECTIVE_CHECK], input=text, text=True, check=False
    )
    return found.returncode == 0


@pytest.mark.parametrize("directive", GPU_DIRECTIVES)
def test_every_gpu_directive_form_is_stripped(directive):
    script = f"#!/bin/bash\n#SBATCH {directive}\n#SBATCH --mem=1G\n#SBATCH -J job\necho hi\n"
    assert _still_names_a_gpu(script)
    copy = _strip(script)
    assert copy == "#!/bin/bash\n#SBATCH --mem=1G\n#SBATCH -J job\necho hi\n"
    assert not _still_names_a_gpu(copy)
    # The deprecated `#SLURM` form sbatch still parses is dropped and checked too.
    legacy = script.replace(f"#SBATCH {directive}", f"#SLURM {directive}")
    assert _still_names_a_gpu(legacy)
    assert _strip(legacy) == copy


def test_the_real_worker_script_passes_the_check_once_stripped():
    original = (SCRIPTS / "worker.sbatch").read_text()
    assert _still_names_a_gpu(original)
    assert not _still_names_a_gpu(_strip(original))


def test_a_copy_that_still_names_a_gpu_is_refused_before_sbatch():
    # Not a directive the strip knows (leading blanks), so the check must catch it.
    assert _still_names_a_gpu(_strip("#!/bin/bash\n  #SBATCH --gpus=1\n"))
    slurm = _backend(shape=CPU_SHAPE)
    copy = "/nest/jobs/abc/attempts/1/worker.sbatch"
    with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
        slurm.submit("/nest", "scripts/worker.sbatch", gpu=0, gpu_free_script=copy)
    command = run.call_args.args[0]
    check = command.index("grep -Eiq")
    assert check < command.index("echo nest-sbatch-started") < command.rindex(" sbatch ")
    # Run the real prelude on a script the strip can't clean: grep refuses it.
    with tempfile.TemporaryDirectory() as tmp:
        script, target = Path(tmp, "worker.sbatch"), Path(tmp, "copy", "worker.sbatch")
        target.parent.mkdir()
        script.write_text("#!/bin/bash\n  #SBATCH --gpus=1\n")
        # The copy's own steps, up to the scrub of Slurm variables (tested below).
        prelude = command[command.index("sed -E") : command.index('{ { command [ "$nest_unmasked"')]
        prelude = prelude.replace("scripts/worker.sbatch", str(script)).replace(copy, str(target))
        result = subprocess.run(
            ["bash", "-c", prelude + "echo submitted"], capture_output=True, check=False
        )
        assert result.returncode != 0 and b"submitted" not in result.stdout
        assert b"still names a GPU, or could not be checked" in result.stderr
        script.write_text("#!/bin/bash\n#SBATCH --gpus=1\n#SBATCH --mem=1G\n")
        result = subprocess.run(
            ["bash", "-c", prelude + "echo submitted"], capture_output=True, check=False
        )
        assert result.stdout == b"submitted\n"
        assert target.read_text() == "#!/bin/bash\n#SBATCH --mem=1G\n"
        # A check that cannot run (grep fails or is missing) refuses too.
        tool = Path(tmp, "tool")
        tool.mkdir()
        for broken in ("exit 2", "exit 127"):
            (tool / "grep").write_text(f"#!/bin/sh\n{broken}\n")
            (tool / "grep").chmod(0o755)
            result = subprocess.run(
                ["bash", "-c", prelude + "echo submitted"],
                capture_output=True,
                check=False,
                env={**os.environ, "PATH": f"{tool}:{os.environ['PATH']}"},
            )
            assert result.returncode != 0 and b"submitted" not in result.stdout
            assert b"could not be checked; nothing was submitted" in result.stderr


@pytest.mark.parametrize(
    "directive",
    [
        "--gres=gpu:2",
        "--gres gpu:1",
        "--gres=tmp:1,gpu:1",
        "--gres=gpu",
        "--gre=gpu:1",
        "--tres-per-task=gres/gpu:1",
        "--gres=shard:1",
        "--gres shard:1",
        "--gres=gpu:0,shard:1",
        "--gres=mps:50",
        "--gres mps:25",
        "--gres=tmp:1,mps:10",
        "--tres-per-task=gres/shard:1",
        "--tres-per-task=gres/gpu=1",
        "--tres-per-task=cpu=2,gres/shard=1",
        "--tres-per-task gres/gpu=1",
        "--tres-per-task=gres/mps=1",
        "--tres-per-task=gres/gpu:a100=1",
        "--ntasks-per-tres=1",
        "--gpus=1",
        "--gpus-per-node=1",
        "--gpus-per-task=1",
        "--mem-per-gpu=10G",
        "-G 1",
        "-G1",
        "-vG1",
        "--GPUS=1",
        "--mem=1G --gres='gpu:1'",
    ],
)
def test_every_gpu_request_of_a_batch_script_is_found(directive):
    text = f"#!/bin/bash\n# a comment\n\n#SBATCH --job-name=x\n#SBATCH {directive}\necho hi\n"
    assert batch_script_gpu_requests(text)
    # sbatch still parses the deprecated `#SLURM` form, so it is read too.
    assert batch_script_gpu_requests(text.replace("#SBATCH", "#SLURM"))


@pytest.mark.parametrize(
    "text",
    [
        "#!/bin/bash\n#SBATCH --gres=tmp\n#SBATCH --gres=tmp:10G -N 1\t-c 4\necho hi\n",
        "#!/bin/bash\n#SBATCH --job-name=gpu-test --comment=gpu\n",
        "#!/bin/bash\n#SBATCH --job-name=sharded-x --comment=mps\n#SBATCH --gres=tmp\n",
        "#!/bin/bash\n#SBATCH -J G\n",  # -J's value, not -G
        "#!/bin/bash\n# SBATCH --gpus=1\n#sbatch --gres=gpu:1\n",  # not directives
        "#!/bin/bash\n",
    ],
)
def test_a_batch_script_without_gpu_requests_passes(text):
    assert batch_script_gpu_requests(text) == ()


TRANSLATED_SCRIPTS = (
    "#!/bin/bash\n#PBS -l nodes=1:gpus=2\necho hi\n",
    "#!/bin/bash\n#PBS -l naccelerators=1\necho hi\n",
    "#!/bin/bash\n#PBS -l accelerator=true\necho hi\n",
    "#!/bin/bash\n#SBATCH --mem=1G\necho hi\n#PBS -l nodes=1:gpus=1\n",  # after a command
    "#!/bin/bash\n#BSUB -gpu num=1\necho hi\n",
)


# Each with the escaped character and line Nest names. A lone \r, \v or \f inside a
# directive is a blank to sbatch, so `--gpus=1` would be one of its arguments.
UNSUPPORTED_CHARACTERS = (
    ("#!/bin/bash\n#SBATCH --mem=1G\r--gpus=1\necho hi\n", "\\r", 2),
    ("#!/bin/bash\n#SBATCH --mem=1G\x0b--gpus=1\necho hi\n", "\\x0b", 2),
    ("#!/bin/bash\n#SBATCH --mem=1G\x0c--gpus=1\necho hi\n", "\\x0c", 2),
    ("#!/bin/bash\n#SBATCH --mem=1G\necho hi\x00\n", "\\x00", 3),
    ("#!/bin/bash\r\n#SBATCH --mem=1G\r\necho hi\r\n", "\\r", 1),  # CRLF
    ("#!/bin/bash\n#SBATCH --mem=1G\rhi\n#SBATCH --gpus=1\n", "\\r", 2),
)


@pytest.mark.parametrize(("text", "character", "line"), UNSUPPORTED_CHARACTERS)
def test_characters_sbatch_reads_differently_are_found(text, character, line):
    assert batch_script_unsupported_character(text) == (character, line)


def test_lines_are_split_on_newlines_only():
    # Unicode line breaks Python's splitlines() honours are not breaks to sbatch: the
    # directive line keeps them, and the strict grammar refuses them.
    text = "#!/bin/bash\n#SBATCH --mem=1G\x1c--gpus=1 --gres=gpu:1\necho hi\n"
    assert batch_script_unsupported_character(text) is None
    assert batch_script_unsupported_directive(text) == (2, "the character '\\\\x1c'")
    assert batch_script_gpu_requests(text) == ("--mem=1G\x1c--gpus=1 --gres=gpu:1",)
    assert batch_script_gpu_requests("#!/bin/bash\n#SBATCH -c 1\u2028echo\n#SBATCH -G 1\n")


def test_directive_lines_count_anywhere():
    # Every directive line is checked, even after the first command (which sbatch
    # ignores): never fewer than sbatch reads.
    assert batch_script_gpu_requests("#!/bin/bash\necho hi\n#SBATCH --gpus=1\n") == ("--gpus=1",)
    assert batch_script_unsupported_directive("#!/bin/bash\necho\n#SBATCH -J 'x'\n") == (
        3,
        'the character "\'"',
    )


# Each a directive line outside the strict grammar, with what Nest names.
UNGRAMMATICAL_DIRECTIVES = (
    ('#SBATCH "--g\\pus=1"', "the character '\"'"),
    ("#SBATCH --gres='g\\pu:1'", 'the character "\'"'),
    ("#SBATCH '-\\G' 1", 'the character "\'"'),
    ('#SBATCH --job-name="my job"', "the character '\"'"),
    ("#SBATCH --comment=$VAR", "the character '$'"),
    ("#SBATCH --comment=`id`", "the character '`'"),
    ("#SBATCH --mem=1G # trailing comment", "the character '#'"),
    ("#SBATCH -G1", "the token '-G1'"),
    ("#SLURM --mem 1G 2G", "the token '2G'"),
)


# Each a directive line the option allowlist refuses, with the option and why.
DISALLOWED_OPTIONS = (
    ("#SBATCH -p cpu", "-p", "is not allowed"),
    ("#SBATCH -A acct", "-A", "is not allowed"),
    ("#SBATCH --partition=cpu", "--partition", "is not allowed"),
    ("#SBATCH --account acct", "--account", "is not allowed"),
    ("#SBATCH --exclusive", "--exclusive", "is not allowed"),
    ("#SBATCH -w n1", "-w", "is not allowed"),
    ("#SBATCH --reservation=r", "--reservation", "is not allowed"),
    ("#SBATCH --gres=tmp:1", "--gres", "is not allowed"),
    ("#SBATCH --no-such-option=1", "--no-such-option", "is not allowed"),
    ("#SBATCH --job=x", "--job", "is not allowed"),  # an abbreviation of --job-name
    ("#SBATCH --gre=tmp", "--gre", "is not allowed"),  # and of --gres
    ("#SLURM --requeue now", "--requeue now", "takes no value"),
    ("#SBATCH -J", "-J", "needs a value"),
    # Only the job's own environment, whose sbatch/srun would read them.
    ("#SBATCH --export=SBATCH_GRES=gpu:1", "--export", "names the Slurm variable SBATCH_GRES"),
    ("#SBATCH --export=ALL,SBATCH_GPUS=1", "--export", "names the Slurm variable SBATCH_GPUS"),
    ("#SBATCH --export ALL,SRUN_GPUS=1", "--export", "names the Slurm variable SRUN_GPUS"),
    ("#SBATCH --export=SLURM_CONF", "--export", "names the Slurm variable SLURM_CONF"),
)
# Each a directive asking for GPUs, with its option: refused as a GPU request
# (platform_has_no_gpu), before the allowlist, which would refuse it too.
GPU_OPTIONS = (
    ("#SBATCH --gres=gpu:2", "--gres"),
    ("#SBATCH --gres gpu:1", "--gres"),
    ("#SBATCH --gres=tmp:1,gpu:1", "--gres"),
    ("#SBATCH --gres=gpu:0,shard:1", "--gres"),
    ("#SBATCH --gres=mps:50", "--gres"),
    ("#SBATCH --gpus-per-node=2", "--gpus-per-node"),
    ("#SBATCH --mem-per-gpu=8G", "--mem-per-gpu"),
    ("#SBATCH -G 1", "-G"),
    ("#SLURM --gres=gpu:1", "--gres"),
    ("#SLURM -G 1", "-G"),
    ("#SBATCH --tres-per-task=gres/gpu=1", "--tres-per-task"),
    ("#SBATCH --tres-per-task gres/shard=1", "--tres-per-task"),
    ("#SBATCH --tres-per-task=cpu=2,gres/shard=1", "--tres-per-task"),
    ("#SBATCH --tres-per-task=cpu=2,gres/mps=1", "--tres-per-task"),
    ("#SBATCH --ntasks-per-tres=1", "--ntasks-per-tres"),
    ("#SBATCH --tres-bind=gres/gpu:closest", "--tres-bind"),
)
ALLOWED_SCRIPT = (
    "#!/bin/bash\n#SBATCH -J etl -N 1 -n 4 --ntasks-per-node 4 -c 2 --mem=8G\n"
    "#SBATCH --mem-per-cpu=2G -t 01:00:00 -o out-%j.log -e err-%j.log -a 0-3%2\n"
    "#SBATCH -d afterok:123 --open-mode=append --mail-type=END,FAIL\n"
    "#SBATCH --mail-user=someone@example.org --comment=nightly --signal=B:USR1@60\n"
    "#SBATCH --requeue --no-requeue -D /work/run --export=ALL,STAGE=1\nsrun ./run\n"
)


@pytest.mark.parametrize(("directive", "option", "why"), DISALLOWED_OPTIONS)
def test_options_outside_the_allowlist_are_refused(directive, option, why):
    text = f"#!/bin/bash\n#SBATCH -c 1\n{directive}\necho hi\n"
    assert batch_script_unsupported_directive(text) is None
    assert batch_script_unsupported_option(text) == (3, option, why)


@pytest.mark.parametrize(("directive", "option"), GPU_OPTIONS)
def test_gpu_options_are_refused_by_both_checks(directive, option):
    text = f"#!/bin/bash\n{directive}\n"
    assert batch_script_unsupported_option(text) == (2, option, "is not allowed")
    assert batch_script_gpu_requests(text)  # the second layer, should the list grow


def test_a_gpu_option_gets_the_gpu_refusal_and_any_other_the_allowlist_one():
    backend = mock.Mock()
    for text, reason in (
        ("#!/bin/bash\n#SBATCH -J a --gres=gpu:1\n", "platform_has_no_gpu"),
        ("#!/bin/bash\n#SBATCH -p cpu --gres=gpu:1\n", "platform_has_no_gpu"),
        ("#!/bin/bash\n#SBATCH -p cpu\n", "unsupported_batch_option"),
    ):
        backend.read_batch_script.return_value = text.encode()
        with pytest.raises(AdmissionRefusedError) as caught:
            checked_batch_script(backend, "cpu-cluster", "/work", "job.sbatch")
        assert caught.value.reason == reason


def test_export_may_name_other_variables():
    for value in ("ALL,STAGE=1", "NONE", "MY_SBATCH_GRES=1", "STAGE=SBATCH_GRES"):
        assert batch_script_unsupported_option(f"#SBATCH --export={value}\n") is None


def test_a_script_of_allowed_options_passes():
    for check in (
        batch_script_unsupported_character,
        batch_script_unsupported_directive,
        batch_script_unsupported_option,
    ):
        assert check(ALLOWED_SCRIPT) is None
    assert batch_script_translated_directives(ALLOWED_SCRIPT) == ()
    assert batch_script_gpu_requests(ALLOWED_SCRIPT) == ()


@pytest.mark.parametrize(("directive", "why"), UNGRAMMATICAL_DIRECTIVES)
def test_directives_outside_the_strict_grammar_are_refused(directive, why):
    text = f"#!/bin/bash\n#SBATCH -c 1\n{directive}\necho hi\n"
    assert batch_script_unsupported_directive(text) == (3, why)
    assert batch_script_gpu_requests(text)  # and never read as asking for none


def test_the_strict_grammar_binds_bare_values_to_the_option_before():
    text = "#!/bin/bash\n#SBATCH -N 2 --ntasks-per-node 4\t--requeue -J cpu --mem=8G\n"
    assert batch_script_unsupported_directive(text) is None
    assert batch_script_gpu_requests(text) == ()
    assert batch_script_gpu_requests("#SBATCH --exclusive --gres gpu:1 -G 2\n") == (
        "--gres gpu:1",
        "-G 2",
    )


@pytest.mark.parametrize("text", TRANSLATED_SCRIPTS)
def test_directives_sbatch_would_translate_are_found_anywhere(text):
    assert batch_script_translated_directives(text) in (("#PBS",), ("#BSUB",))
    assert batch_script_gpu_requests(text) == ()  # which the #SBATCH check alone misses


def test_only_lines_sbatch_would_translate_count():
    # sbatch matches the prefix at the line's first column, in this case.
    text = "#!/bin/bash\n  #PBS -l gpus=1\n#pbs -l gpus=1\n# PBS\necho '#PBS'\n"
    assert batch_script_translated_directives(text) == ()


def test_a_gpu_less_platform_always_ignores_pbs():
    for shape, ignored in ((CPU_SHAPE, True), (JobShapePolicy(), False)):
        slurm = _backend(shape=shape)
        with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
            slurm.submit("/nest", "job.sbatch", gpu=0)
        sbatch = run.call_args.args[0].split("echo nest-sbatch-started && ", 1)[1]
        assert ("--ignore-pbs" in sbatch.split()) is ignored, sbatch


SCHEDULER_INPUT = {
    "SBATCH_GRES": "gpu:1",
    "SBATCH_GPUS": "2",
    "SLURM_GPUS_PER_NODE": "1",
    "SALLOC_GPUS": "1",
    "SRUN_GPUS": "1",
    "SLURM_CONF": "/placeholder/slurm.conf",  # which cluster: kept
}
"""Slurm input variables a submission environment could carry."""


SHELLS = ("dash", "bash", "zsh")
"""Login shells the submission command is run under (CI installs zsh)."""


def _shell(name):
    if shutil.which(name) is None:
        if os.environ.get("GITHUB_ACTIONS"):  # CI installs every one: never skipped
            pytest.fail(f"{name} is not installed")
        pytest.skip(f"{name} is not installed")
    return name


def _run_submission(tmp_path, shape, prologue="", shell="dash", tools=None, rc=None, **submit):
    """Runs `submit`'s remote command in a local shell against an `sbatch` that prints
    the Slurm variables it was given. `tools` maps a command (`env`, `sed`) to a shell
    script that stands in for it on the login node; `rc` is planted as the shell's rc
    file (zsh's `.zshenv`, bash's `BASH_ENV` with aliases on; for dash, which reads
    none for `-c`, a leading line); `prologue` is a leading line in any shell."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    path = f"{bin_dir}:/usr/bin:/bin"
    if tools:
        tool_dir = tmp_path / "tool"
        tool_dir.mkdir()
        for name, body in tools.items():
            (tool_dir / name).write_text(f"#!/bin/sh\n{body}\n")
            (tool_dir / name).chmod(0o755)
        path = f"{tool_dir}:{path}"
    (bin_dir / "sbatch").write_text(
        "#!/bin/sh\n/usr/bin/env | grep -E '^(SBATCH|SLURM|SALLOC|SRUN)_' | sort >&2\necho 42\n"
    )
    (bin_dir / "sbatch").chmod(0o755)
    env = {"PATH": path, "NOT_SLURM": "1", **SCHEDULER_INPUT}
    if rc is not None and shell == "zsh":
        (tmp_path / "zdot").mkdir()
        (tmp_path / "zdot" / ".zshenv").write_text(rc + "\n")
        env["ZDOTDIR"] = str(tmp_path / "zdot")
    elif rc is not None and shell == "bash":
        (tmp_path / "bashrc").write_text("shopt -s expand_aliases\n" + rc + "\n")
        env["BASH_ENV"] = str(tmp_path / "bashrc")
    elif rc is not None:
        prologue = rc + "\n" + prologue
    slurm = _backend(shape=shape)
    with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
        slurm.submit(str(tmp_path), submit.pop("script", "job.sbatch"), gpu=0, **submit)
    return subprocess.run(
        # The prologue is a line of its own, as a login shell's rc files are.
        [_shell(shell), "-c", prologue + "\n" + run.call_args.args[0]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_refused(done):
    assert done.returncode != 0
    assert "nest-sbatch-started" not in done.stdout and "42" not in done.stdout
    assert "could not be cleared" in done.stderr and "nothing was submitted" in done.stderr


@pytest.mark.parametrize("shell", SHELLS)
def test_a_gpu_less_platform_submits_without_slurm_input_variables(tmp_path, shell):
    done = _run_submission(tmp_path, CPU_SHAPE, shell=shell)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["nest-sbatch-started", "42"]
    assert done.stderr.splitlines() == ["SLURM_CONF=/placeholder/slurm.conf"]


@pytest.mark.parametrize("shell", SHELLS)
def test_a_slurm_input_variable_that_cannot_be_unset_stops_the_submission(tmp_path, shell):
    # dash and zsh stop at the failed `unset` itself; bash goes on to Nest's refusal.
    done = _run_submission(tmp_path, CPU_SHAPE, prologue="readonly SBATCH_GRES", shell=shell)
    assert done.returncode != 0
    assert "nest-sbatch-started" not in done.stdout and "42" not in done.stdout
    assert "SBATCH_GRES" in done.stderr
    if shell == "bash":
        assert "could not be cleared" in done.stderr and "nothing was submitted" in done.stderr


@pytest.mark.parametrize(
    "tools",
    [
        {"env": "exit 1"},  # the listing fails
        {"env": "exit 0"},  # or prints nothing
        {"env": "kill -9 $$"},
        {"sed": "exit 2"},  # the names cannot be read from it
        {"sed": "exit 1"},
        # The final check fails, with any status, or reports nothing: never "none left".
        {"awk": "exit 1"},
        {"awk": "exit 2"},
        {"awk": "exit 0"},
        {"awk": "echo clear; exit 1"},
        # The first listing works, the final one fails: the check never passes on it.
        {"env": 'f="$0.seen"; [ -e "$f" ] && exit 1; : > "$f"; exec /usr/bin/env "$@"'},
    ],
)
@pytest.mark.parametrize("shell", SHELLS)
def test_an_environment_that_cannot_be_listed_stops_the_submission(tmp_path, shell, tools):
    # SBATCH_GRES=gpu:1 is set (SCHEDULER_INPUT): never read as "no variables".
    assert SCHEDULER_INPUT["SBATCH_GRES"] == "gpu:1"
    _assert_refused(_run_submission(tmp_path, CPU_SHAPE, shell=shell, tools=tools))


@pytest.mark.parametrize("shell", SHELLS)
def test_a_variable_still_set_after_the_unset_stops_the_submission(tmp_path, shell):
    # An `env` that always lists SBATCH_GRES: the final check refuses.
    tools = {"env": '/usr/bin/env "$@"; echo SBATCH_GRES=gpu:1'}
    _assert_refused(_run_submission(tmp_path, CPU_SHAPE, shell=shell, tools=tools))


def _masks(shell):
    """Ordinary masking a login shell's rc files could define: functions named
    `printf`, `[` (which dash cannot define), `env` and `sbatch` (which adds a GPU
    request), and aliases of the same names."""
    functions = (
        "printf() { :; }\nenv() { echo SBATCH_GRES=gpu:1; }\n"
        'sbatch() { SBATCH_GPUS=1; export SBATCH_GPUS; command sbatch "$@"; }'
    )
    if shell != "dash":
        functions += "\n[() { return 0; }"
    return functions + "\nalias printf=true env=true sed=true sbatch='SBATCH_GPUS=1 sbatch'"


@pytest.mark.parametrize("shell", SHELLS)
def test_masking_functions_and_aliases_are_removed_before_the_scrub(tmp_path, shell):
    done = _run_submission(tmp_path, CPU_SHAPE, rc=_masks(shell), shell=shell)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["nest-sbatch-started", "42"]
    # Neither the sbatch function nor its alias added SBATCH_GPUS.
    assert done.stderr.splitlines() == ["SLURM_CONF=/placeholder/slurm.conf"]


@pytest.mark.parametrize("shell", SHELLS)
def test_masking_cannot_hide_a_leftover_slurm_variable(tmp_path, shell):
    # An `env` that always lists SBATCH_GRES=gpu:1, under the masking above.
    tools = {"env": '/usr/bin/env "$@"; echo SBATCH_GRES=gpu:1'}
    done = _run_submission(tmp_path, CPU_SHAPE, rc=_masks(shell), shell=shell, tools=tools)
    _assert_refused(done)


@pytest.mark.parametrize("shell", SHELLS)
def test_masking_cannot_keep_a_gpu_line_in_the_worker_copy(tmp_path, shell):
    # A `sed` that copies the script unchanged and a `grep` that finds nothing,
    # as functions and as aliases: the copy is still stripped and checked.
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "worker.sbatch").write_text(
        "#!/bin/bash\n#SBATCH --gres=gpu:1\n#SBATCH --mem=1G\necho hi\n"
    )
    (tmp_path / "attempt").mkdir()
    copy = tmp_path / "attempt" / "worker.sbatch"
    # Functions first: zsh would expand an alias of the same name in a definition.
    rc = (
        'sed() { /bin/cat "$4"; }\ngrep() { return 1; }\n' + _masks(shell) + "\n"
        "alias sed='nest_s() { /bin/cat \"$4\"; }; nest_s' grep=false"
    )
    done = _run_submission(
        tmp_path,
        CPU_SHAPE,
        rc=rc,
        shell=shell,
        script="scripts/worker.sbatch",
        gpu_free_script=str(copy),
    )
    assert done.returncode == 0, done.stderr
    assert copy.read_text() == "#!/bin/bash\n#SBATCH --mem=1G\necho hi\n"
    assert done.stderr.splitlines() == ["SLURM_CONF=/placeholder/slurm.conf"]


def test_a_masking_function_that_cannot_be_removed_stops_the_submission(tmp_path):
    # bash can make a function read-only, so `unset -f` fails: nothing is submitted.
    done = _run_submission(
        tmp_path, CPU_SHAPE, prologue="printf() { :; }; readonly -f printf", shell="bash"
    )
    assert done.returncode != 0
    assert "nest-sbatch-started" not in done.stdout and "42" not in done.stdout
    assert "nothing was submitted" in done.stderr


@pytest.mark.parametrize("shell", SHELLS)
def test_a_gpu_platform_submits_with_its_environment_as_before(tmp_path, shell):
    done = _run_submission(tmp_path, JobShapePolicy(), shell=shell)
    assert done.returncode == 0, done.stderr
    assert done.stderr.splitlines() == sorted(f"{k}={v}" for k, v in SCHEDULER_INPUT.items())


def test_the_checked_bytes_are_what_sbatch_gets():
    slurm = _backend(shape=CPU_SHAPE)
    checked = b"#!/bin/bash\n#SBATCH --mem=1G\necho checked\n"
    with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
        slurm.submit("/nest", "jobs/run.sbatch", gpu=0, script_args=("a b",), script_bytes=checked)
    command = run.call_args.args[0]
    assert run.call_args.args[1] == checked  # sent on standard input
    with tempfile.TemporaryDirectory() as tmp:
        # The file on disk changed after the check: sbatch still gets the checked bytes.
        Path(tmp, "jobs").mkdir()
        Path(tmp, "jobs", "run.sbatch").write_text("#!/bin/bash\n#SBATCH --gpus=8\n")
        # An sbatch on the login node that prints the script's name, the argument
        # after it and its body, and records its path.
        Path(tmp, "bin").mkdir()
        fake = Path(tmp, "bin", "sbatch")
        fake.write_text(
            '#!/bin/bash\ns=${@:$#-1:1}; printf "%s|%s|" "$(basename -- "$s")" "${@:$#:1}"; '
            'cat -- "$s"; echo "$s" > seen\n'
        )
        fake.chmod(0o755)
        local = command.replace("cd /nest", f"cd {shlex.quote(tmp)}", 1)
        result = subprocess.run(
            ["bash", "-c", local],
            input=checked,
            capture_output=True,
            check=True,
            env={**os.environ, "PATH": f"{tmp}/bin:{os.environ['PATH']}"},
        )
        name, arg, body = result.stdout.decode().split("nest-sbatch-started\n", 1)[1].split("|")
        assert (name, arg, body) == ("run.sbatch", "a b", checked.decode())
        assert not Path(Path(tmp, "seen").read_text().strip()).exists()


def test_the_checked_bytes_and_a_gpu_free_copy_are_exclusive():
    with pytest.raises(ValueError, match="either"):
        _backend(shape=CPU_SHAPE).submit(
            "/nest", "a.sbatch", gpu=0, script_bytes=b"x", gpu_free_script="/n/worker.sbatch"
        )


def test_the_environment_build_script_carries_no_gpu_directive():
    assert not _GPU_DIRECTIVE.search((SCRIPTS / "environment-smoke.sbatch").read_text())


def _backend(**config):
    return SlurmBackend(
        SlurmConfig(
            ssh_host="login.example.edu",
            account="acct",
            partition="compute",
            time="00:05:00",
            work_root="/nest/jobs",
            worker_workdir="/nest",
            **config,
        )
    )


def _completed(returncode=0, stdout=b"42\n", stderr=b""):
    return subprocess.CompletedProcess(["ssh"], returncode, stdout=stdout, stderr=stderr)


def test_submit_refuses_gpus_on_a_platform_without_gpus():
    slurm = _backend(shape=CPU_SHAPE)
    typed = GpuTypeCapability(gres_type="h200", max_gpus_per_node=8)
    for kwargs in (
        {},
        {"gpu": 1},
        {"gpu": 2},
        {"gpu": 0, "gpu_enforcement": typed},
        {"gpu": 1, "gpu_enforcement": typed},
    ):
        with (
            mock.patch.object(slurm.transport, "_process") as run,
            pytest.raises(ValueError, match="without GPUs"),
        ):
            slurm.submit("/nest", "scripts/worker.sbatch", **kwargs)
        run.assert_not_called()


def test_submit_with_gpus_on_a_gpu_platform_is_unchanged():
    slurm = _backend(shape=JobShapePolicy())
    typed = GpuTypeCapability(gres_type="h200", max_gpus_per_node=8)
    with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
        slurm.submit("/nest", "job.sbatch", gpu=2)
        slurm.submit("/nest", "job.sbatch", gpu=2, gpu_enforcement=typed)
    untyped, constrained = (call.args[0] for call in run.call_args_list)
    assert "--gpus-per-node=2" in untyped
    assert "--gpus-per-node=h200:2" in constrained


def test_submit_sends_a_gpu_free_copy_and_no_gpu_flag():
    slurm = _backend(shape=CPU_SHAPE)
    copy = "/nest/jobs/abc/attempts/1/worker.sbatch"
    with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
        slurm.submit("/nest", "scripts/worker.sbatch", gpu=0, cpu=2, gpu_free_script=copy)
    command = run.call_args.args[0]
    sbatch = command.split("echo nest-sbatch-started && ", 1)[1]
    assert "--gpu" not in sbatch and "--gres" not in sbatch
    assert f"-- scripts/worker.sbatch > {copy} && {{ command grep -Eiq" in command
    assert command.endswith(f"--cpus-per-task=2 --time=00:05:00 {copy}")
    for bad in (
        {"gpu": 1},
        {"gpu": 0, "no_gpu": True},
    ):
        with (
            mock.patch.object(slurm.transport, "_process") as run,
            pytest.raises(ValueError),
        ):
            slurm.submit("/nest", "scripts/worker.sbatch", gpu_free_script=copy, **bad)
        run.assert_not_called()
    for path in ("relative/worker.sbatch", "/nest/jobs/../x/worker.sbatch", "/nest/other.sh"):
        with pytest.raises(ValueError, match="GPU-free script"):
            slurm.submit("/nest", "scripts/worker.sbatch", gpu=0, gpu_free_script=path)


# Slurm's refusal ---------------------------------------------------------------------

CANARY_STDERR = """\
Welcome to login7.canary-site.example.org, last login from 192.0.2.77
sbatch: warning: canary-warning-only
sbatch: error: QOSMaxCpuPerJobLimit
sbatch: error: Batch job submission failed: Job violates accounting/QOS policy (job submit limit, user's size and/or time limits)
sbatch: error: invalid partition canary-part for account canary-acct uid=4242 at /home/canary-user/x on 198.51.100.9:6817 via n17.canary-site.example.org
"""


def test_the_refusal_keeps_only_slurms_reason():
    reason = submission_refusal(CANARY_STDERR, names=("canary-acct", "canary-part"))
    assert reason.startswith("QOSMaxCpuPerJobLimit; Batch job submission failed: Job violates")
    assert "accounting/QOS policy" in reason
    for canary in ("canary", "192.0.2", "198.51.100", "4242", "/home", "login7", "Welcome"):
        assert canary not in reason, canary
    assert submission_refusal("ssh: banner only\n") == "Slurm gave no reason"


def test_a_gpu_less_platform_reports_slurms_sanitized_refusal():
    slurm = _backend(shape=CPU_SHAPE, platform_id="cpuonly")
    refused = _completed(1, b"nest-sbatch-started\n", CANARY_STDERR.encode())
    with (
        mock.patch.object(slurm.transport, "_process", return_value=refused),
        pytest.raises(SlurmSubmissionRefusedError) as caught,
    ):
        slurm.submit("/nest", "job.sbatch", gpu=0, account="canary-acct", partition="canary-part")
    error = caught.value
    assert isinstance(error, RemoteCommandError) and error.returncode == 1
    assert (error.kind, error.status) == (
        "slurm_submission_refused",
        grpc.StatusCode.FAILED_PRECONDITION,
    )
    assert INFRASTRUCTURE_ERRORS["slurm_submission_refused"] is SlurmSubmissionRefusedError
    assert str(error).startswith("Slurm refused the job: QOSMaxCpuPerJobLimit; ")
    assert str(error).endswith("Nothing was submitted")
    assert "canary" not in str(error)


def test_a_gpu_platform_keeps_its_refusal_message():
    slurm = _backend(shape=JobShapePolicy())
    refused = _completed(1, b"nest-sbatch-started\n", CANARY_STDERR.encode())
    with (
        mock.patch.object(slurm.transport, "_process", return_value=refused),
        pytest.raises(RemoteCommandError) as caught,
    ):
        slurm.submit("/nest", "job.sbatch", gpu=1)
    assert type(caught.value) is RemoteCommandError
    assert "canary-acct" in str(caught.value)  # unchanged: the raw output, as before


def test_a_failure_before_sbatch_is_not_reported_as_slurms_refusal():
    slurm = _backend(shape=CPU_SHAPE)
    with (
        mock.patch.object(slurm.transport, "_process", return_value=_completed(1, b"", b"x")),
        pytest.raises(RemoteCommandError) as caught,
    ):
        slurm.submit("/nest", "job.sbatch", gpu=0)
    assert type(caught.value) is RemoteCommandError


# Controller without the registry, end to end --------------------------------------------


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


def _raw_backend(hpc, shape):
    return SlurmBackend(
        SlurmConfig(
            ssh_host=hpc.host,
            account="test-account",
            partition="compute",
            time="00:05:00",
            work_root=str(hpc.base / "jobs"),
            worker_workdir=str(hpc.base),
            shape=shape,
        )
    )


def test_a_backend_against_fake_hpc_refuses_gpus_before_any_remote_command(
    hpc, monkeypatch, tmp_path
):
    for key, value in hpc.controller_settings().items():
        if not key.startswith("NEST_"):
            monkeypatch.setenv(key, value)
    slurm = _raw_backend(hpc, CPU_SHAPE)
    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (project / "uv.lock").write_text("version = 1\n")
    typed = GpuTypeCapability(gres_type="h200", max_gpus_per_node=8)
    for call in (
        lambda: slurm.submit(str(hpc.base), "job.sbatch", gpu=1),
        lambda: slurm.submit(str(hpc.base), "job.sbatch", gpu=0, gpu_enforcement=typed),
        lambda: slurm.prepare_environment(str(project), gpu=1),
        lambda: slurm.build_environment(f"{hpc.base}/environments/{'a' * 64}", gpu=1),
    ):
        with pytest.raises(ValueError, match="without GPUs"):
            call()
    assert hpc.calls("ssh") == []
    assert hpc.calls("sbatch") == []


@pytest.fixture
def start(monkeypatch, hpc):
    with ExitStack() as stack:

        def run(**settings):
            _, stub, address = stack.enter_context(
                controller_at_free_port(
                    **{
                        **hpc.controller_settings(),
                        "NEST_SLURM_PARTITION": "compute",
                        "NEST_SLURM_GPU": "none",
                        "NEST_SLURM_MEMORY_PER_CPU": "1G",
                        **settings,
                    }
                )
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


def _workers(hpc):
    return [c for c in hpc.calls("sbatch") if c["script"].endswith("/worker.sbatch")]


def _visible():
    """Runs remotely: the GPUs the function sees."""
    import os

    return os.environ.get("CUDA_VISIBLE_DEVICES")


def test_no_worker_job_carries_a_gpu_directive(start, hpc):
    start()

    @nest.remote(cpu=2)
    def single():
        return _visible()

    @nest.remote(cpu=2, nodes=2)
    def spread():
        import os

        return os.environ["WORLD_SIZE"]

    assert not single.remote()
    assert spread.remote() == "2"
    first, second = _workers(hpc)
    for job in (first, second):
        assert "--partition=compute" in job["flags"]
        assert "--account=test-account" in job["flags"]
        assert "--time=00:05:00" in job["flags"]
        assert not any(f.startswith(("--gpu", "--gres", "-G")) for f in job["flags"])
        assert "--mem=2048M" in job["flags"]
        # The job ran the attempt's own copy of the script, without its GPU default.
        assert "/scripts/" not in job["script"]
        assert not _GPU_DIRECTIVE.search(Path(job["script"]).read_text())
    assert "--nodes=2" in second["flags"]


def test_oversized_memory_is_refused_before_anything_is_submitted(start, hpc):
    start()

    @nest.remote(cpu=2, memory="3G")
    def greedy():
        return 1

    with pytest.raises(ControllerRefusalError) as caught:
        greedy.remote()
    assert (caught.value.status, caught.value.reason) == (
        "INVALID_ARGUMENT",
        "shape_memory_per_cpu",
    )
    assert hpc.calls("sbatch") == []


def test_a_batch_script_asking_for_gpus_is_refused(start, hpc):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        stub.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=str(hpc.base), script="job.sbatch", gpu=1),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "platform_has_no_gpu"
    assert hpc.calls("sbatch") == []


def _submit_job(stub, hpc, text, gpu=0):
    (hpc.base / "job.sbatch").write_text(text)
    return stub.SubmitJob(
        execution_pb2.SubmitJobRequest(
            workdir=str(hpc.base), script="job.sbatch", gpu=gpu, script_args=["a b"]
        ),
        timeout=30,
    )


@pytest.mark.parametrize(("directive", "option"), GPU_OPTIONS)
def test_a_batch_script_whose_directives_ask_for_gpus_is_refused(start, hpc, directive, option):
    # gpu=0 on the RPC: the script's own directives ask for the GPUs.
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        _submit_job(stub, hpc, f"#!/bin/bash\n{directive}\necho hi\n")
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "platform_has_no_gpu"
    assert "#SBATCH directives" in (error.details() or "")
    assert option in (error.details() or "")
    assert hpc.calls("sbatch") == []


@pytest.mark.parametrize(("directive", "option", "why"), DISALLOWED_OPTIONS)
def test_a_batch_script_with_a_disallowed_option_is_refused(start, hpc, directive, option, why):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        _submit_job(stub, hpc, f"#!/bin/bash\n{directive}\necho hi\n")
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "unsupported_batch_option"
    assert f"on line 2, {option} {why}" in (error.details() or "")
    assert hpc.calls("sbatch") == []


def test_a_batch_script_of_allowed_options_is_submitted(start, hpc):
    stub = start()
    job_id = _submit_job(stub, hpc, ALLOWED_SCRIPT).job_id
    [job] = hpc.calls("sbatch")
    assert "--ignore-pbs" in job["flags"]
    assert (hpc.state / f"job-{job_id}.sbatch").read_text() == ALLOWED_SCRIPT


@pytest.mark.parametrize(("directive", "why"), UNGRAMMATICAL_DIRECTIVES)
def test_a_batch_script_outside_the_strict_grammar_is_refused(start, hpc, directive, why):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        _submit_job(stub, hpc, f"#!/bin/bash\n{directive}\necho hi\n")
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    kind = dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA]
    assert kind == "unsupported_batch_directive"
    assert f"line 2 has {why}" in (error.details() or "")
    assert hpc.calls("sbatch") == []


@pytest.mark.parametrize("text", TRANSLATED_SCRIPTS)
def test_a_batch_script_sbatch_would_translate_is_refused(start, hpc, text):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        _submit_job(stub, hpc, text)
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    kind = dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA]
    assert kind == "unsupported_batch_directive"
    assert hpc.calls("sbatch") == []


@pytest.mark.parametrize(("text", "character", "line"), UNSUPPORTED_CHARACTERS)
def test_a_batch_script_with_unsupported_characters_is_refused(start, hpc, text, character, line):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        _submit_job(stub, hpc, text)
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    kind = dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA]
    assert kind == "unsupported_batch_characters"
    assert f"the character {character} on line {line}" in (error.details() or "")
    assert hpc.calls("sbatch") == []


def test_a_gpu_platform_still_submits_a_crlf_batch_script_as_before(start, hpc):
    # Not checked there: sbatch's own handling applies, as before.
    stub = start(NEST_SLURM_GPU="available")
    (hpc.base / "dos.sbatch").write_text("#!/bin/bash\r\necho hi\r\n")
    stub.SubmitJob(
        execution_pb2.SubmitJobRequest(workdir=str(hpc.base), script="dos.sbatch"), timeout=30
    )
    [job] = hpc.calls("sbatch")
    assert job["script"].endswith("dos.sbatch") and "--ignore-pbs" not in job["flags"]


def test_a_gpu_free_batch_script_is_submitted_as_checked(start, hpc):
    stub = start()
    text = "#!/bin/bash\n#SBATCH --mem=1G -J run\necho hi\n#SBATCH --comment=late\n"
    job_id = _submit_job(stub, hpc, text).job_id
    [job] = hpc.calls("sbatch")
    # Slurm got the checked bytes, under the script's own name, with its arguments.
    assert Path(job["script"]).name == "job.sbatch" and job["args"] == ["a b"]
    assert "--ignore-pbs" in job["flags"]
    assert job["cwd"] == str(hpc.base)
    assert (hpc.state / f"job-{job_id}.sbatch").read_text() == text
    assert not Path(job["script"]).exists()  # the private copy is gone


def test_slurm_input_variables_never_reach_a_gpu_less_sbatch(start, hpc, monkeypatch):
    for name, value in SCHEDULER_INPUT.items():
        monkeypatch.setenv(name, value)
    stub = start()
    _submit_job(stub, hpc, ALLOWED_SCRIPT)

    @nest.remote(cpu=1)
    def single():
        return 42

    assert single.remote() == 42
    jobs = hpc.calls("sbatch")
    assert len(jobs) >= 2 and _workers(hpc)
    assert all(job["scheduler_env"] == ["SLURM_CONF"] for job in jobs)


FAILING_TOOLS = {
    # An `env` whose listing (no arguments) fails.
    "env": '#!/bin/sh\n[ "$#" -eq 0 ] && exit 1\nexec /usr/bin/env "$@"\n',
    # An `awk` that fails with status 1 on the scrub's final check.
    "awk": '#!/bin/sh\ncase "$*" in *SBATCH*) exit 1;; esac\nexec /usr/bin/awk "$@"\n',
}
"""Tools on the fake login node that fail where the scrub uses them."""


def _break(hpc, tool):
    (hpc.bin / tool).write_text(FAILING_TOOLS[tool])
    (hpc.bin / tool).chmod(0o755)


@pytest.mark.parametrize("tool", sorted(FAILING_TOOLS))
def test_an_unlistable_environment_stops_a_gpu_less_sbatch(start, hpc, monkeypatch, tool):
    monkeypatch.setenv("SBATCH_GRES", "gpu:1")
    stub = start()
    _break(hpc, tool)
    with pytest.raises(grpc.RpcError) as caught:
        _submit_job(stub, hpc, ALLOWED_SCRIPT)
    error = cast(grpc.Call, caught.value)
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "remote_command_error"
    assert hpc.calls("sbatch") == []


def test_a_gpu_platform_still_passes_its_environment_to_sbatch(start, hpc, monkeypatch):
    monkeypatch.setenv("SBATCH_COMMENT", "kept")
    stub = start(NEST_SLURM_GPU="available")
    (hpc.base / "plain.sbatch").write_text("#!/bin/bash\necho hi\n")
    stub.SubmitJob(
        execution_pb2.SubmitJobRequest(workdir=str(hpc.base), script="plain.sbatch"), timeout=30
    )
    [job] = hpc.calls("sbatch")
    assert "SBATCH_COMMENT" in job["scheduler_env"]


def test_a_missing_batch_script_is_refused_before_anything_is_recorded(start, hpc):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        stub.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=str(hpc.base), script="absent.sbatch"),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "[batch_script_unreadable]" in (error.details() or "")
    assert hpc.calls("sbatch") == []


def test_a_gpu_platform_still_submits_batch_scripts(start, hpc):
    stub = start(NEST_SLURM_GPU="available")
    (hpc.base / "gpus.sbatch").write_text(
        "#!/bin/bash\n#SBATCH --gpus=1\n#SBATCH --gres=shard:1\necho hi\n"
    )
    stub.SubmitJob(
        execution_pb2.SubmitJobRequest(workdir=str(hpc.base), script="gpus.sbatch"), timeout=30
    )
    [job] = hpc.calls("sbatch")
    assert job["script"].endswith("gpus.sbatch")
    assert "--ignore-pbs" not in job["flags"]


@pytest.mark.parametrize("cpu_partition", [False, True])
def test_gpu_platforms_submit_exactly_as_before(start, hpc, cpu_partition):
    # Every worker submission shape on a GPU Platform: the bundle's own script, and
    # the GPU flags it always had.
    start(
        NEST_SLURM_GPU="available",
        **({"NEST_SLURM_CPU_PARTITION": "compute"} if cpu_partition else {}),
    )

    @nest.remote(cpu=1)
    def held():
        return 1

    @nest.remote(gpu=2)
    def single():
        return 1

    @nest.remote(gpu=1, nodes=2, memory="1G")
    def spread():
        return 1

    @nest.remote(cpu=1, nodes=2, memory="1G")
    def spread_cpu():
        return 1

    for function in (held, single, spread, spread_cpu):
        assert function.remote() == 1
    jobs = _workers(hpc)
    assert all(job["script"].endswith("/scripts/worker.sbatch") for job in jobs)
    gpu_flags = [[f for f in job["flags"] if f.startswith("--gpus")] for job in jobs]
    if cpu_partition:
        # CPU_PARTITION is the default: CPU-only work overrides the default GPU, as before.
        assert gpu_flags == [
            ["--gpus-per-node=0"],
            ["--gpus-per-node=2"],
            ["--gpus-per-node=1"],
            ["--gpus-per-node=0"],
        ]
    else:
        # The script's own default GPU holds for single-process CPU-only work.
        assert gpu_flags == [
            [],
            ["--gpus-per-node=2"],
            ["--gpus-per-node=1"],
            ["--gpus-per-node=1"],
        ]


def test_a_call_with_gpus_is_refused_before_anything_is_submitted(start, hpc):
    stub = start()
    for nodes in (0, 2):
        # A distributed call goes through its own RPC.
        rpc = stub.ExecuteDistributed if nodes else stub.Execute
        with pytest.raises(grpc.RpcError) as caught:
            rpc(
                execution_pb2.ExecuteRequest(
                    payload=cloudpickle.dumps((lambda: 1, (), {})), gpu=2, nodes=nodes
                ),
                timeout=30,
            )
        error = cast(grpc.Call, caught.value)
        assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
        assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "platform_has_no_gpu"
        details = error.details() or ""
        assert "Platform 'default' is CPU only" in details
        assert "gpu=2" in details and details.endswith("[platform_has_no_gpu]")
    assert hpc.calls("sbatch") == []


def test_the_sdk_error_names_the_cause(start, hpc):
    start()

    @nest.remote(gpu=1)
    def train():
        return 1

    with pytest.raises(ControllerRefusalError) as caught:
        train.remote()
    assert caught.value.reason == "platform_has_no_gpu"
    assert caught.value.status == "FAILED_PRECONDITION"
    assert "is CPU only: it has no GPUs" in caught.value.message
    assert "Leave gpu unset (or 0)" in caught.value.message
    assert hpc.calls("sbatch") == []


# Registry-backed Controller -----------------------------------------------------------


class CpuOnlyPlatformTests(_CpuBase):
    """Platform `nano` made CPU only: default partition `dev` and listed `cpu`."""

    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_partitions(
            (PartitionPolicy("cpu", dataclasses.replace(CPU_SHAPE, cpus_per_node=32)),),
            CPU_SHAPE,
        )
        self.profile = dataclasses.replace(self.profile, gpu="none")
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def workers(self):
        # A GPU-less job runs the attempt's copy of the script, not the bundle's own.
        return [c for c in self.sbatch_calls() if c["script"].endswith("/worker.sbatch")]

    def test_a_cpu_only_call_holds_no_gpu(self):
        self.assertEqual(self.call(cpu=4), 42)
        [worker] = self.workers()
        self.assertIn("--partition=dev", worker["flags"])
        self.assertFalse(any(f.startswith(("--gpu", "--gres")) for f in worker["flags"]))
        self.assertNotIn("/scripts/", worker["script"])
        self.assertIn("--mem=4096M", worker["flags"])
        self.assertEqual(
            self.recorded().options["cpu_only"],
            ResolvedOption.defaulted(
                {"rule": "no_gpu_platform", "partition": "dev", "gpus_held": 0}, "platform"
            ),
        )
        [reservation] = self.sql("SELECT gpu, cpu FROM execution_reservations")
        self.assertEqual((reservation["gpu"], reservation["cpu"]), (0, 4))

    def test_a_listed_partition_still_needs_its_entitlement(self):
        error = self.refused(lambda: self.call(partition="cpu", cpu=1))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[partition_not_permitted]", error.details())
        self.entitle("proj", "cpu")
        self.assertEqual(self.call(partition="cpu", cpu=1), 42)
        worker = self.workers()[-1]
        self.assertIn("--partition=cpu", worker["flags"])
        self.assertFalse(any(f.startswith(("--gpu", "--gres")) for f in worker["flags"]))

    def test_a_call_with_gpus_is_refused_before_limits(self):
        # Above PARTITION_LIMITS' gpu_per_request (16): the Platform is named, not a limit.
        for request in ({"gpu": 32}, {"gpu": 1, "partition": "cpu"}):
            error = self.refused(lambda request=request: self.call(**request))
            self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertIn("[platform_has_no_gpu]", error.details())
            self.assertIn("is CPU only", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])

    def test_admission_refuses_gpus_before_registering(self):
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        for request in (
            SubmissionRequest("execution", gpu=32),
            SubmissionRequest("execution", gpu=2, nodes=2),
            SubmissionRequest("execution", gpu=1, gpu_type="h100"),
        ):
            with self.assertRaises(AdmissionRefusedError) as caught:
                self.admission.admit(user, self.project, request, execution_id=uuid.uuid4().hex)
            self.assertEqual(caught.exception.reason, "platform_has_no_gpu")
            self.assertEqual(caught.exception.code, grpc.StatusCode.FAILED_PRECONDITION)
            self.assertIn("'nano'", str(caught.exception))
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])
        [denied] = self.denials()[-1:]
        self.assertEqual(denied.reason, "platform_has_no_gpu")
        self.assertEqual(denied.details["platform"], "nano")

    def submit_script(self, text):
        return self.stub.SubmitJob(
            execution_pb2.SubmitJobRequest(workdir=self._script_dir(text), script="hello.sbatch"),
            timeout=60,
            metadata=self.metadata(),
        )

    def test_a_batch_script_asking_for_gpus_is_refused_before_registering(self):
        # gpu=0 on the RPC, GPU directives in the script.
        for directive, option in GPU_OPTIONS:
            error = self.refused(
                lambda directive=directive: self.submit_script(
                    f"#!/bin/bash\n{directive}\necho hello\n"
                )
            )
            self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertIn("[platform_has_no_gpu]", error.details())
            self.assertIn(option, error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])
        # Admission refuses it on its own, too, after authorizing and before registering.
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        workdir = self._script_dir("#!/bin/bash\n#SBATCH -G 1\necho hello\n")
        with self.assertRaises(AdmissionRefusedError) as caught:
            self.admission.admit(
                user,
                self.project,
                SubmissionRequest("batch", workdir=workdir, script="hello.sbatch"),
                execution_id=uuid.uuid4().hex,
            )
        self.assertEqual(caught.exception.reason, "platform_has_no_gpu")
        self.assertEqual(caught.exception.details["gpu_directives"], ["-G 1"])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])

    def test_a_batch_script_sbatch_would_translate_is_refused_before_registering(self):
        for text in TRANSLATED_SCRIPTS:
            error = self.refused(lambda text=text: self.submit_script(text))
            self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertIn("[unsupported_batch_directive]", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])

    def test_a_batch_script_with_a_disallowed_option_is_refused_before_registering(self):
        for directive, option, why in DISALLOWED_OPTIONS:
            error = self.refused(
                lambda directive=directive: self.submit_script(
                    f"#!/bin/bash\n{directive}\necho hello\n"
                )
            )
            self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertIn("[unsupported_batch_option]", error.details())
            self.assertIn(f"on line 2, {option} {why}", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])

    def test_a_batch_script_of_allowed_options_is_submitted(self):
        self.submit_script(ALLOWED_SCRIPT)
        [job] = self.sbatch_calls()
        self.assertIn("--ignore-pbs", job["flags"])
        spool = self.hpc.state / f"job-{job['job_id']}.sbatch"
        self.assertEqual(spool.read_text(), ALLOWED_SCRIPT)

    def test_an_unlistable_environment_stops_sbatch(self):
        for tool in sorted(FAILING_TOOLS):
            with self.subTest(tool=tool):
                _break(self.hpc, tool)
                with mock.patch.dict("os.environ", {"SBATCH_GRES": "gpu:1"}):
                    self.refused(lambda: self.submit_script(ALLOWED_SCRIPT))
                (self.hpc.bin / tool).unlink()
        self.assertEqual(self.sbatch_calls(), [])

    def test_slurm_input_variables_never_reach_sbatch(self):
        with mock.patch.dict("os.environ", SCHEDULER_INPUT):
            self.submit_script(ALLOWED_SCRIPT)
        [job] = self.sbatch_calls()
        self.assertEqual(job["scheduler_env"], ["SLURM_CONF"])

    def test_a_batch_script_outside_the_strict_grammar_is_refused_before_registering(self):
        for directive, why in UNGRAMMATICAL_DIRECTIVES:
            error = self.refused(
                lambda directive=directive: self.submit_script(
                    f"#!/bin/bash\n{directive}\necho hello\n"
                )
            )
            self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertIn("[unsupported_batch_directive]", error.details())
            self.assertIn(f"line 2 has {why}", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])

    def test_a_batch_script_with_unsupported_characters_is_refused_before_registering(self):
        for text, character, line in UNSUPPORTED_CHARACTERS:
            error = self.refused(lambda text=text: self.submit_script(text))
            self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
            self.assertIn("[unsupported_batch_characters]", error.details())
            self.assertIn(f"the character {character} on line {line}", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])

    def test_a_gpu_free_batch_script_is_submitted_as_checked(self):
        self.batch()
        [job] = self.sbatch_calls()
        self.assertIn("--ignore-pbs", job["flags"])
        self.assertEqual(Path(job["script"]).name, "hello.sbatch")
        self.assertFalse(any(f.startswith(("--gpu", "--gres")) for f in job["flags"]))
        spool = self.hpc.state / f"job-{job['job_id']}.sbatch"
        self.assertEqual(spool.read_text(), "#!/bin/bash\necho hello > hello.out\n")
        [reservation] = self.sql("SELECT gpu FROM execution_reservations")
        self.assertEqual(reservation["gpu"], 0)

    def _script_dir(self, text):
        workdir = self.hpc.base.parent / "gpu-batch"
        workdir.mkdir(exist_ok=True)
        (workdir / "hello.sbatch").write_text(text)
        return str(workdir)

    def test_a_zero_gpu_exclusive_node_reserves_cpus_and_keeps_cpu_and_memory_limits(self):
        document = _slurm_profile_document()
        document["profiles"][0]["exclusive_nodes"] = {"dev": {"cpus": 64, "gpus": 0}}
        self.profile = dataclasses.replace(self.profile, slurm_profiles=parse_profiles(document))
        self.accounts.allow_slurm_grant(
            self.project, self.platform_id, "proj", "exclusive", "true", **OPS
        )
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        exclusive = SlurmOptions.parse({"sbatch": {"exclusive": True}})

        def admit(limits, **request):
            admission = self.limited_admission(limits=limits)
            return admission.admit(
                user,
                self.project,
                SubmissionRequest("execution", slurm=exclusive, **request),
                execution_id=uuid.uuid4().hex,
            )

        admit(PARTITION_LIMITS, cpu=2)
        [reservation] = self.sql("SELECT gpu, cpu FROM execution_reservations")
        self.assertEqual((reservation["gpu"], reservation["cpu"]), (0, 64))
        for limits, request in (
            # Two whole nodes hold 128 CPUs, above the 100 a request may reserve.
            (dataclasses.replace(PARTITION_LIMITS, cpu_per_request=100), {"cpu": 2, "nodes": 2}),
            # 2 CPUs × 1 GiB per CPU, above the 1 GiB a node may hold.
            (dataclasses.replace(PARTITION_LIMITS, memory_per_node_mb=1024), {"cpu": 2}),
        ):
            with self.assertRaises(AdmissionRefusedError) as caught:
                admit(limits, **request)
            self.assertTrue(caught.exception.reason.startswith("limit_"), caught.exception.reason)
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 1}])

    def test_a_distributed_cpu_only_call_holds_no_gpu(self):
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        admitted = self.admission.admit(
            user,
            self.project,
            SubmissionRequest("execution", cpu=4, nodes=2),
            execution_id=uuid.uuid4().hex,
        )
        self.assertEqual(admitted.partition, "dev")
        [reservation] = self.sql("SELECT gpu, cpu FROM execution_reservations")
        self.assertEqual((reservation["gpu"], reservation["cpu"]), (0, 8))
