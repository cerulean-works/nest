"""CPU-only calls (`gpu=0`): the Platform's CPU partition, memory per CPU and the
policy for CPU-only work on a GPU partition (#315).

`worker.sbatch` holds one GPU by default (`#SBATCH --gpus-per-node=1`), so a CPU-only
call used to hold a GPU and `MEMORY_PER_GPU` of memory on the default partition. A
Platform's `CPU_PARTITION` now takes CPU-only calls that name no partition, submitted
with `--gpus-per-node=0`; `MEMORY_PER_CPU` sizes their memory by CPU count; and
`CPU_ONLY_ON_GPU_PARTITION` decides what a CPU-only call gets elsewhere: `hold_gpu`
(default, the earlier behavior, recorded with the attempt) or `refuse`
(`cpu_only_on_gpu_partition`).

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node. No real Slurm job runs.
"""

import dataclasses
import logging
import subprocess
import sys
import uuid
from contextlib import ExitStack
from typing import cast
from unittest import mock

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from test_admission_limits import _LimitsBase
from test_call_partition import PARTITION_LIMITS, _PartitionMixin
from test_controller import controller_at_free_port
from test_detached import _Limited, payload
from test_service_execution import _ServiceBase

import nest
from nest.admission import SubmissionRequest
from nest.authz import Principal
from nest.backends.slurm import (
    WORKER_DEFAULT_GPUS,
    ShapeMemoryUnsetError,
    SlurmBackend,
    SlurmConfig,
    check_worker_shape,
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
from nest.errors import ERROR_KIND_METADATA
from nest.proto import execution_pb2

# Module-level helpers run remotely, where this test module cannot be imported.
cloudpickle.register_pickle_by_value(sys.modules[__name__])

GPU_SHAPE = JobShapePolicy(max_gpus=8, cpus_per_node=64, memory_per_gpu_mb=4096)


def cpu_platform(policy="hold_gpu", shape=GPU_SHAPE):
    """Default partition `dev` (GPUs), listed `16gpus` and the CPU partition `cpu`
    (32 CPUs per node, 1 GiB per CPU), as `_cpu_partition` marks them."""
    platform = dataclasses.replace(shape, cpu_partition="cpu", cpu_only_on_gpu_partition=policy)
    return platform, (
        PartitionPolicy("16gpus", dataclasses.replace(platform, max_gpus=16)),
        PartitionPolicy(
            "cpu",
            dataclasses.replace(platform, cpus_per_node=32, memory_per_cpu_mb=1024, gpu_free=True),
        ),
    )


# Configuration -------------------------------------------------------------------------


def _settings(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login",
        "NEST_SLURM_ACCOUNT": "lab",
        "NEST_SLURM_WORKDIR": "/work/nest",
        "NEST_SLURM_PARTITION": "gpu",
        "NEST_SLURM_MEMORY_PER_GPU": "200G",
        **extra,
    }


def _platform(**extra) -> PlatformProfile:
    profile = load_controller_config(_settings(**extra)).platform
    assert profile is not None
    return profile


def _problems(settings) -> str:
    with pytest.raises(ConfigError) as caught:
        load_controller_config(settings)
    return str(caught.value)


def test_unset_settings_keep_the_earlier_behavior():
    shape = _platform().shape
    assert (shape.cpu_partition, shape.memory_per_cpu_mb, shape.gpu_free) == (None, None, False)
    assert shape.cpu_only_on_gpu_partition == "hold_gpu"
    # A CPU-only call still holds the worker's GPU and its MEMORY_PER_GPU.
    held = worker_shape(0, 1, 0, shape)
    assert (held.gpus, held.memory_mb) == (WORKER_DEFAULT_GPUS, 200 * 1024)


def test_a_listed_cpu_partition_is_marked_and_sized_on_its_own():
    profile = _platform(
        NEST_SLURM_PARTITIONS="cpu, 16gpus",
        NEST_SLURM_CPU_PARTITION="cpu",
        NEST_SLURM_MEMORY_PER_CPU="2G",
        NEST_SLURM_PARTITION_CPU_MEMORY_PER_CPU="4096M",
        NEST_SLURM_PARTITION_CPU_CPUS_PER_NODE="32",
        NEST_SLURM_CPU_ONLY_ON_GPU_PARTITION="REFUSE",
    )
    cpu, sixteen = profile.partition_policy("cpu"), profile.partition_policy("16gpus")
    assert cpu is not None and sixteen is not None
    assert (profile.shape.gpu_free, cpu.shape.gpu_free, sixteen.shape.gpu_free) == (
        False,
        True,
        False,
    )
    assert {profile.shape.cpu_partition, cpu.shape.cpu_partition} == {"cpu"}
    assert (profile.shape.memory_per_cpu_mb, cpu.shape.memory_per_cpu_mb) == (2048, 4096)
    assert sixteen.shape.memory_per_cpu_mb == 2048  # inherited
    assert profile.shape.cpu_only_on_gpu_partition == "refuse"
    assert cpu.shape.cpus_per_node == 32
    assert profile.shape.summary()["cpu_partition"] == "cpu"


def test_the_default_partition_can_be_the_cpu_partition():
    profile = _platform(NEST_SLURM_PARTITION="cpu", NEST_SLURM_CPU_PARTITION="cpu")
    assert profile.shape.gpu_free
    assert worker_shape(0, 2, 0, profile.shape).gpus == 0
    # A GPU call there keeps its GPUs and MEMORY_PER_GPU.
    assert worker_shape(1, 0, 0, profile.shape).gpus == 1


def test_platform_fields_read_the_cpu_settings():
    profile = load_controller_config(
        {
            "NEST_EXECUTOR": "slurm",
            "NEST_PLATFORMS": "big",
            "NEST_PLATFORM_BIG_LOGIN_NODES": "login",
            "NEST_PLATFORM_BIG_ACCOUNT": "lab",
            "NEST_PLATFORM_BIG_WORKDIR": "/work/nest",
            "NEST_PLATFORM_BIG_PARTITION": "gpu",
            "NEST_PLATFORM_BIG_PARTITIONS": "cpu",
            "NEST_PLATFORM_BIG_CPU_PARTITION": "cpu",
            "NEST_PLATFORM_BIG_MEMORY_PER_CPU": "3G",
            "NEST_PLATFORM_BIG_CPU_ONLY_ON_GPU_PARTITION": "refuse",
        }
    ).platforms["big"]
    assert profile.shape.cpu_partition == "cpu"
    assert profile.shape.memory_per_cpu_mb == 3072
    assert profile.shape.cpu_only_on_gpu_partition == "refuse"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"NEST_SLURM_CPU_PARTITION": "cpu"}, "CPU_PARTITION is 'cpu', which is neither"),
        ({"NEST_SLURM_CPU_ONLY_ON_GPU_PARTITION": "allow"}, "must be one of refuse, hold_gpu"),
        ({"NEST_SLURM_MEMORY_PER_CPU": "lots"}, "MEMORY_PER_CPU must be a Slurm memory size"),
        ({"NEST_SLURM_MEMORY_PER_CPU": "0G"}, "MEMORY_PER_CPU must be a Slurm memory size"),
        (
            {"NEST_SLURM_PARTITIONS": "cpu", "NEST_SLURM_PARTITION_CPU_MEMORY_PER_CPU": "x"},
            "PARTITION_CPU_MEMORY_PER_CPU must be a Slurm memory size",
        ),
        (
            {"NEST_SLURM_PARTITION_CPU_MEMORY_PER_CPU": "1G"},
            "NEST_SLURM_PARTITION_CPU_MEMORY_PER_CPU match no partition",
        ),
    ],
)
def test_invalid_cpu_settings_fail_at_startup(extra, message):
    assert message in _problems(_settings(**extra))


def test_the_policy_must_be_a_known_value():
    with pytest.raises(ValueError, match="cpu_only_on_gpu_partition"):
        JobShapePolicy(cpu_only_on_gpu_partition="allow")


# Job shape and submission -----------------------------------------------------------------


def test_a_cpu_only_job_on_the_cpu_partition_holds_no_gpu_and_memory_per_cpu():
    _, (_, cpu) = cpu_platform()
    for cpus, memory in ((0, 1024), (1, 1024), (8, 8192)):
        shape = worker_shape(0, cpus, 0, cpu.shape)
        assert (shape.gpus, shape.cpus, shape.memory_mb) == (0, max(cpus, 1), memory)
    # The call's own memory= still wins.
    assert worker_shape(0, 8, 0, cpu.shape, 512).memory_mb == 512
    # A distributed CPU-only call: one rank per node, each node's CPUs times it.
    distributed = worker_shape(0, 4, 2, cpu.shape)
    assert (distributed.gpus, distributed.memory_mb, distributed.tasks) == (0, 4096, 2)


def test_memory_per_cpu_applies_off_the_cpu_partition_too():
    holding = dataclasses.replace(GPU_SHAPE, memory_per_cpu_mb=2048)
    shape = worker_shape(0, 3, 0, holding)
    assert (shape.gpus, shape.memory_mb) == (1, 6144)
    # A GPU call keeps MEMORY_PER_GPU.
    assert worker_shape(2, 3, 0, holding).memory_mb == 8192


def test_without_memory_per_cpu_the_earlier_memory_is_kept():
    gpu_free = dataclasses.replace(GPU_SHAPE, gpu_free=True)
    shape = worker_shape(0, 8, 0, gpu_free)
    assert (shape.gpus, shape.memory_mb) == (0, 4096)
    # With neither, a distributed CPU-only call is still refused.
    bare = JobShapePolicy(gpu_free=True)
    with pytest.raises(ShapeMemoryUnsetError, match="MEMORY_PER_CPU"):
        check_worker_shape(worker_shape(0, 1, 2, bare), bare)
    assert worker_shape(0, 1, 0, bare).memory_mb is None


def _completed(stdout=b"42\n"):
    return subprocess.CompletedProcess(["ssh"], 0, stdout=stdout, stderr=b"")


def _backend():
    return SlurmBackend(
        SlurmConfig(
            ssh_host="hpc",
            account="acct",
            time="00:05:00",
            work_root="/nest/jobs",
            worker_workdir="/nest",
        )
    )


def test_submit_overrides_the_scripts_gpu_only_when_asked():
    slurm = _backend()
    with mock.patch.object(slurm.transport, "_process", return_value=_completed()) as run:
        slurm.submit("/work", "job.sbatch", gpu=0, cpu=2, no_gpu=True)
        slurm.submit("/work", "job.sbatch", gpu=0, cpu=2)
    without, default = (call.args[0] for call in run.call_args_list)
    assert "--gpus-per-node=0 --cpus-per-task=2" in without
    assert "--gpus" not in default
    with (
        mock.patch.object(slurm.transport, "_process") as run,
        pytest.raises(ValueError, match="without GPUs"),
    ):
        slurm.submit("/work", "job.sbatch", gpu=1, no_gpu=True)
    run.assert_not_called()


def test_startup_warns_about_the_compatible_defaults(caplog):
    profile = _platform()
    with caplog.at_level(logging.WARNING, logger="nest"):
        _warn_cpu_only_defaults(profile)
    assert "has no CPU_PARTITION" in caplog.text
    assert "sets no MEMORY_PER_CPU" in caplog.text
    configured = _platform(
        NEST_SLURM_PARTITIONS="cpu",
        NEST_SLURM_CPU_PARTITION="cpu",
        NEST_SLURM_PARTITION_CPU_MEMORY_PER_CPU="2G",
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="nest"):
        _warn_cpu_only_defaults(configured)
    assert caplog.text == ""


# Controller without the registry, end to end --------------------------------------------


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def start(monkeypatch, hpc):
    with ExitStack() as stack:

        def run(**settings):
            _, stub, address = stack.enter_context(
                controller_at_free_port(**{**hpc.controller_settings(), **settings})
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


def _visible():
    """Runs remotely: the GPUs the function and its job see."""
    import os

    return os.environ.get("CUDA_VISIBLE_DEVICES"), os.environ.get("SLURM_GPUS_ON_NODE")


def _worker(hpc):
    [job] = [c for c in hpc.calls("sbatch") if c["script"].endswith("scripts/worker.sbatch")]
    return job


def test_a_cpu_default_partition_runs_cpu_only_calls_without_a_gpu(start, hpc):
    start(
        NEST_SLURM_PARTITION="cpu",
        NEST_SLURM_CPU_PARTITION="cpu",
        NEST_SLURM_MEMORY_PER_CPU="2G",
    )

    @nest.remote(cpu=2)
    def view():
        return _visible()

    visible, _ = view.remote()
    assert visible == ""
    job = _worker(hpc)
    assert "--partition=cpu" in job["flags"]
    assert "--gpus-per-node=0" in job["flags"]
    assert "--mem=4096M" in job["flags"]
    output = hpc.job_output(job["job_id"])
    assert "GPU mode: disabled (gpu=0)" in output
    assert "CPU-only request: the" not in output


def test_the_legacy_path_keeps_holding_the_gpu_by_default(start, hpc):
    start(NEST_SLURM_MEMORY_PER_GPU="1G")

    @nest.remote(cpu=1)
    def view():
        return _visible()

    assert view.remote()[0] == ""
    job = _worker(hpc)
    assert not any(flag.startswith("--gpus") for flag in job["flags"])
    assert "--mem=1024M" in job["flags"]
    assert "CPU-only request: the 1 GPU(s) this job holds" in hpc.job_output(job["job_id"])


def test_the_legacy_path_refuses_when_the_platform_says_so(start, hpc):
    stub = start(NEST_SLURM_CPU_ONLY_ON_GPU_PARTITION="refuse")
    with pytest.raises(grpc.RpcError) as caught:
        stub.Execute(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 1, (), {})), cpu=1),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == (
        "cpu_only_on_gpu_partition"
    )
    assert "Nothing was submitted" in (error.details() or "")
    assert hpc.calls("sbatch") == []

    @nest.remote(gpu=1)
    def gpu():
        return "gpu"

    assert gpu.remote() == "gpu"


def test_the_legacy_path_checks_the_default_shape_despite_a_cpu_partition(start, hpc):
    # The legacy path never routes to a non-default CPU partition, so a CPU-only
    # call is checked against the default partition's shape like any other.
    start(
        NEST_SLURM_PARTITIONS="cpu",
        NEST_SLURM_CPU_PARTITION="cpu",
        NEST_SLURM_CPUS_PER_NODE="8",
    )

    @nest.remote(cpu=16)
    def wide():
        return 1

    @nest.remote(nodes=2)
    def spread():
        return 1

    for function, kind in ((wide, "shape_cpus_per_node"), (spread, "shape_memory_unset")):
        with pytest.raises(grpc.RpcError) as caught:
            function.remote()
        error = cast(grpc.Call, caught.value)
        assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == kind
    assert hpc.calls("sbatch") == []


# Registry-backed Controller -----------------------------------------------------------


class _CpuBase(_PartitionMixin, _LimitsBase):
    """`_PartitionMixin`'s Platform `nano`, with `cpu` as its CPU partition. The
    default account `proj` is entitled to `16gpus` only; `spare` to `cpu`."""

    def call(self, partition="", gpu=0, cpu=0, **extra):
        response = self.stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 42, (), {})),
                gpu=gpu,
                cpu=cpu,
                partition=partition,
            ),
            timeout=60,
            metadata=self.metadata(**extra),
        )
        return cloudpickle.loads(response.result)

    def workers(self):
        return [c for c in self.sbatch_calls() if c["script"].endswith("scripts/worker.sbatch")]

    def recorded(self):
        [attempt] = self.attempts()[-1:]
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded

    def admitted(self):
        return [e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"][
            -1
        ]


class CpuPartitionTests(_CpuBase):
    limits = PARTITION_LIMITS
    policy = "hold_gpu"

    def setUp(self):
        super().setUp()
        self.use_partitions(*reversed(cpu_platform(self.policy)))
        self.entitle("proj", "16gpus")
        self.entitle("spare", "cpu")
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def test_a_cpu_only_call_runs_on_the_cpu_partition_without_a_gpu(self):
        # `proj` isn't entitled to `cpu`: the CPU partition is open to CPU-only calls.
        self.assertEqual(self.call(cpu=4), 42)
        [worker] = self.workers()
        self.assertIn("--partition=cpu", worker["flags"])
        self.assertIn("--account=proj", worker["flags"])
        self.assertIn("--gpus-per-node=0", worker["flags"])
        self.assertIn("--cpus-per-task=4", worker["flags"])
        self.assertIn("--mem=4096M", worker["flags"])
        recorded = self.recorded()
        self.assertEqual(
            recorded.options["partition"], ResolvedOption.defaulted("cpu", "cpu_partition")
        )
        self.assertEqual(
            recorded.options["cpu_only"],
            ResolvedOption.defaulted(
                {"rule": "cpu_partition", "partition": "cpu", "gpus_held": 0}, "platform"
            ),
        )
        [reservation] = self.sql("SELECT gpu, cpu FROM execution_reservations")
        self.assertEqual((reservation["gpu"], reservation["cpu"]), (0, 4))
        details = self.admitted().details
        self.assertEqual(
            (
                details["partition"],
                details["partition_origin"],
                details["cpu_only"],
                details["gpu"],
            ),
            ("cpu", "cpu_partition", "cpu_partition", 0),
        )
        # The request itself named no partition: its digest is unchanged.
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("partition", execution["requested_options"])

    def test_memory_follows_the_cpu_count(self):
        for cpu, memory in ((1, "--mem=1024M"), (8, "--mem=8192M")):
            with self.subTest(cpu=cpu):
                self.assertEqual(self.call(cpu=cpu), 42)
                self.assertIn(memory, self.workers()[-1]["flags"])

    def test_a_gpu_call_is_unchanged(self):
        self.assertEqual(self.call(gpu=1), 42)
        [worker] = self.workers()
        self.assertIn("--partition=dev", worker["flags"])
        self.assertIn("--gpus-per-node=1", worker["flags"])
        self.assertIn("--mem=4096M", worker["flags"])
        self.assertNotIn("cpu_only", self.recorded().options)
        self.assertEqual(self.admitted().details["partition_origin"], "platform")

    def test_naming_the_cpu_partition_needs_no_entitlement_for_cpu_only_work(self):
        self.assertEqual(self.call(partition="cpu", cpu=2), 42)
        [worker] = self.workers()
        self.assertIn("--gpus-per-node=0", worker["flags"])
        self.assertEqual(
            self.recorded().options["partition"],
            ResolvedOption.requested("cpu", default="dev", default_source="platform"),
        )

    def test_a_gpu_call_on_the_cpu_partition_still_needs_the_entitlement(self):
        error = self.refused(lambda: self.call(partition="cpu", gpu=1))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[partition_not_permitted]", error.details())
        self.assert_nothing_sent()

    def test_hold_gpu_on_a_named_gpu_partition_is_recorded(self):
        self.assertEqual(self.call(partition="dev", cpu=2), 42)
        [worker] = self.workers()
        # The script's own GPU applies, with the earlier MEMORY_PER_GPU memory.
        self.assertFalse(any(f.startswith("--gpus") for f in worker["flags"]))
        self.assertIn("--mem=4096M", worker["flags"])
        self.assertEqual(
            self.recorded().options["cpu_only"],
            ResolvedOption.defaulted(
                {"rule": "hold_gpu", "partition": "dev", "gpus_held": 1}, "platform"
            ),
        )
        [reservation] = self.sql("SELECT gpu FROM execution_reservations")
        self.assertEqual(reservation["gpu"], 1)
        self.assertEqual(self.admitted().details["cpu_only"], "hold_gpu")

    def test_a_distributed_cpu_only_call_uses_the_cpu_partition(self):
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        admitted = self.admission.admit(
            user,
            self.project,
            SubmissionRequest("execution", cpu=4, nodes=2),
            execution_id=uuid.uuid4().hex,
        )
        self.assertEqual(admitted.partition, "cpu")
        cpu = self.profile.partition_policy("cpu")
        assert cpu is not None
        self.assertEqual(admitted.shape, cpu.shape)
        [reservation] = self.sql("SELECT gpu, cpu FROM execution_reservations")
        self.assertEqual((reservation["gpu"], reservation["cpu"]), (0, 8))


class RefuseCpuOnlyTests(CpuPartitionTests):
    policy = "refuse"

    def test_hold_gpu_on_a_named_gpu_partition_is_recorded(self):
        error = self.refused(lambda: self.call(partition="dev", cpu=2))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("[cpu_only_on_gpu_partition]", error.details())
        self.assertIn("name 'cpu'", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        [denied] = self.denials()[-1:]
        self.assertEqual(denied.reason, "cpu_only_on_gpu_partition")
        self.assertEqual(
            (denied.details["partition"], denied.details["cpu_partition"]), ("dev", "cpu")
        )
        # Unset, the call still runs on the CPU partition.
        self.assertEqual(self.call(cpu=2), 42)
        self.assertIn("--partition=cpu", self.workers()[-1]["flags"])


class NoCpuPartitionTests(_CpuBase):
    """No CPU partition: the default partition `dev` holds a GPU for every call."""

    limits = PARTITION_LIMITS

    def serve_with(self, **shape):
        self.use_partitions((), dataclasses.replace(GPU_SHAPE, **shape))
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def test_by_default_a_cpu_only_call_holds_the_gpu_as_before(self):
        self.serve_with(memory_per_cpu_mb=2048)
        self.assertEqual(self.call(cpu=3), 42)
        [worker] = self.workers()
        self.assertIn("--partition=dev", worker["flags"])
        self.assertFalse(any(f.startswith("--gpus") for f in worker["flags"]))
        # MEMORY_PER_CPU sizes it even where it holds the GPU.
        self.assertIn("--mem=6144M", worker["flags"])
        self.assertEqual(
            self.recorded().options["cpu_only"],
            ResolvedOption.defaulted(
                {"rule": "hold_gpu", "partition": "dev", "gpus_held": 1}, "platform"
            ),
        )

    def test_refuse_names_no_cpu_partition(self):
        self.serve_with(cpu_only_on_gpu_partition="refuse")
        error = self.refused(lambda: self.call(cpu=1))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("[cpu_only_on_gpu_partition]", error.details())
        self.assertIn("no CPU partition", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.call(gpu=1), 42)

    def test_a_cpu_default_partition_holds_no_gpu(self):
        self.serve_with(cpu_partition="dev", gpu_free=True, memory_per_cpu_mb=1024)
        self.assertEqual(self.call(cpu=2), 42)
        [worker] = self.workers()
        self.assertIn("--partition=dev", worker["flags"])
        self.assertIn("--gpus-per-node=0", worker["flags"])
        self.assertIn("--mem=2048M", worker["flags"])
        self.assertEqual(
            self.recorded().options["partition"], ResolvedOption.defaulted("dev", "platform")
        )
        self.assertEqual(self.recorded().options["cpu_only"].value["rule"], "cpu_partition")


class DetachedCpuOnlyTests(_PartitionMixin, _Limited):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_partitions(*reversed(cpu_platform("refuse")))
        self.stub = self.serve(None)

    def test_detached_cpu_only_work_runs_on_the_cpu_partition(self):
        status = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(), cpu=2),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key="cpu-only"),
        )
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--partition=cpu", worker["flags"])
        self.assertIn("--gpus-per-node=0", worker["flags"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")

    def test_detached_refusal_matches_the_blocking_one(self):
        refused = self.refused(
            lambda: self.stub.SubmitExecution(
                execution_pb2.ExecuteRequest(payload=payload(), partition="dev"),
                timeout=30,
                metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
            )
        )
        self.assertEqual(refused.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("[cpu_only_on_gpu_partition]", refused.details())
        self.assertEqual(self.sbatch_calls(), [])


class ServiceCpuOnlyTests(_PartitionMixin, _ServiceBase):
    def setUp(self):
        super().setUp()
        self.use_partitions(*reversed(cpu_platform()))
        self.stub = self.serve(None)

    def test_a_service_principal_is_routed_but_still_cannot_select(self):
        self.assertEqual(self.run_ci(), 42)
        [worker] = self.sbatch_calls()
        self.assertIn("--partition=cpu", worker["flags"])
        self.assertIn("--account=proj", worker["flags"])
        self.assertIn("--gpus-per-node=0", worker["flags"])
        error = self.refused(
            lambda: self.stub.Execute(
                execution_pb2.ExecuteRequest(payload=payload(), partition="cpu"),
                timeout=60,
                metadata=self.metadata(self.svc),
            )
        )
        self.assertIn("[partition_not_permitted]", error.details())
