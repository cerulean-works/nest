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
import logging
import re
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

import nest
from nest import config_file
from nest.admission import AdmissionRefusedError, SubmissionRequest
from nest.authz import Principal
from nest.backends.slurm import (
    _GPU_DIRECTIVE_CHECK,
    _STRIP_GPU_DIRECTIVES,
    InvalidShapeError,
    SlurmBackend,
    SlurmConfig,
    WorkerShape,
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
from nest.proto import execution_pb2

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
    check = command.index("! grep -Eiq")
    assert check < command.index("echo nest-sbatch-started") < command.index(" sbatch ")
    # Run the real prelude on a script the strip can't clean: grep refuses it.
    with tempfile.TemporaryDirectory() as tmp:
        script, target = Path(tmp, "worker.sbatch"), Path(tmp, "copy", "worker.sbatch")
        target.parent.mkdir()
        script.write_text("#!/bin/bash\n  #SBATCH --gpus=1\n")
        prelude = command[command.index("sed -E") : command.index("echo nest-sbatch-started")]
        prelude = prelude.replace("scripts/worker.sbatch", str(script)).replace(copy, str(target))
        result = subprocess.run(
            ["bash", "-c", prelude + "echo submitted"], capture_output=True, check=False
        )
        assert result.returncode != 0 and b"submitted" not in result.stdout
        assert b"still names a GPU; nothing was submitted" in result.stderr
        script.write_text("#!/bin/bash\n#SBATCH --gpus=1\n#SBATCH --mem=1G\n")
        result = subprocess.run(
            ["bash", "-c", prelude + "echo submitted"], capture_output=True, check=False
        )
        assert result.stdout == b"submitted\n"
        assert target.read_text() == "#!/bin/bash\n#SBATCH --mem=1G\n"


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


def test_submit_sends_a_gpu_free_copy_and_no_gpu_flag():
    slurm = _backend(shape=CPU_SHAPE)
    copy = "/nest/jobs/abc/attempts/1/worker.sbatch"
    with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
        slurm.submit("/nest", "scripts/worker.sbatch", gpu=0, cpu=2, gpu_free_script=copy)
    command = run.call_args.args[0]
    sbatch = command.split("echo nest-sbatch-started && ", 1)[1]
    assert "--gpu" not in sbatch and "--gres" not in sbatch
    assert f"-- scripts/worker.sbatch > {copy} && {{ ! grep -Eiq" in command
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
