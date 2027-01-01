"""Distributed (multi-node) calls: `@nest.remote(nodes=N)`.

End-to-end tests drive the SDK through a real Controller and `FakeHpc`, so
`scripts/worker.sbatch` runs unchanged: `sbatch` exports the task layout, the fake
`srun` starts every rank locally, and the worker merges the ranks' outcomes.
"""

import json
import os
import time
from pathlib import Path
from typing import cast

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from test_controller import controller_at_free_port

import nest
from nest import outcome
from nest.authz.execution import SERVICE_RPC_ACTIONS
from nest.backends.slurm import (
    WORKER_DEFAULT_GPUS,
    InvalidShapeError,
    ShapeMemoryUnsetError,
    check_worker_shape,
    worker_shape,
)
from nest.config import (
    MAX_LIMIT,
    AdmissionLimits,
    ConfigError,
    JobShapePolicy,
    load_controller_config,
)
from nest.controller import DISTRIBUTED_RPCS
from nest.db.executions import AdmissionLimitError, Reservation, check_request_limits
from nest.errors import (
    ERROR_KIND_METADATA,
    REQUEST_FEATURES,
    DistributedUnsupportedError,
    RemoteExecutionError,
    SlurmJobError,
    UnsupportedFeatureError,
    WorkerProtocolError,
)
from nest.proto import execution_pb2
from nest.worker import RankLostError, merge_ranks

WORKER_SCRIPT = "project/scripts/worker.sbatch"

NANO4_H200 = JobShapePolicy(
    cpus_per_node=104,
    memory_per_gpu_mb=200 * 1024,
    distributed_cpus=12,
    max_gpus=256,
    max_nodes=151,
)


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def start(monkeypatch, hpc):
    from contextlib import ExitStack

    with ExitStack() as stack:

        def run(**settings):
            # Distributed calls need the Platform's memory per GPU; `None` leaves a
            # setting unset.
            merged = {"NEST_SLURM_MEMORY_PER_GPU": "1G", **hpc.controller_settings(), **settings}
            _, stub, address = stack.enter_context(
                controller_at_free_port(
                    **{name: value for name, value in merged.items() if value is not None}
                )
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


def _workers(hpc):
    return [
        call for call in hpc.calls("sbatch") if call["script"].endswith("scripts/worker.sbatch")
    ]


def _call(error: BaseException) -> grpc.Call:
    return cast(grpc.Call, error)


def _job_dir(hpc, job) -> Path:
    return hpc.base / "jobs" / job["args"][0]


# Shapes


def test_single_process_shape_is_unchanged():
    shape = worker_shape(0, 0, 0, NANO4_H200)
    assert (shape.nodes, shape.tasks_per_node, shape.gpus_per_node, shape.cpus_per_task) == (
        1,
        1,
        WORKER_DEFAULT_GPUS,
        1,
    )
    assert not shape.distributed


def test_distributed_shape_runs_one_rank_per_gpu_with_the_platform_defaults():
    shape = worker_shape(8, 0, 2, NANO4_H200)
    assert shape.distributed
    assert (shape.nodes, shape.tasks_per_node, shape.gpus_per_node, shape.cpus_per_task) == (
        2,
        8,
        8,
        12,
    )
    assert (shape.gpus, shape.cpus, shape.tasks) == (16, 192, 16)
    assert shape.memory_mb == 8 * 200 * 1024
    # A CPU-only distributed call runs one rank per node.
    assert worker_shape(0, 4, 3, NANO4_H200).tasks_per_node == 1


@pytest.mark.parametrize(
    ("gpu", "cpu", "nodes", "reason"),
    [
        (8, 12, 33, "shape_gpus"),  # 264 GPUs: pends forever under the 256 account cap
        (8, 14, 1, "shape_cpus_per_node"),  # 8 x 14 = 112 > 104
        (1, 1, 152, "shape_nodes"),
    ],
)
def test_shapes_slurm_could_never_start_are_refused(gpu, cpu, nodes, reason):
    with pytest.raises(InvalidShapeError) as caught:
        check_worker_shape(worker_shape(gpu, cpu, nodes, NANO4_H200), NANO4_H200)
    assert caught.value.reason == reason


def test_largest_valid_shapes_pass():
    check_worker_shape(worker_shape(8, 13, 32, NANO4_H200), NANO4_H200)  # 256 GPUs, 104 CPUs
    check_worker_shape(worker_shape(1, 1, 151, NANO4_H200), NANO4_H200)


def test_unset_site_values_check_nothing():
    memory_only = JobShapePolicy(memory_per_gpu_mb=1024)
    check_worker_shape(worker_shape(8, 64, 1000, memory_only), memory_only)
    check_worker_shape(worker_shape(8, 64, 0, JobShapePolicy()), JobShapePolicy())
    assert worker_shape(8, 0, 2, JobShapePolicy()).memory_mb is None


def test_a_distributed_shape_without_memory_per_gpu_is_refused():
    # Unset, every node would get the worker script's `#SBATCH --mem=1G`.
    with pytest.raises(ShapeMemoryUnsetError) as caught:
        check_worker_shape(worker_shape(8, 0, 2, JobShapePolicy()), JobShapePolicy())
    assert caught.value.reason == "shape_memory_unset"
    assert "NEST_SLURM_MEMORY_PER_GPU" in str(caught.value)
    # A single-process call keeps the script's memory.
    check_worker_shape(worker_shape(1, 1, 0, JobShapePolicy()), JobShapePolicy())


# Configuration


def _profile_settings(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "hpc",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/nest",
        **extra,
    }


def test_platform_shape_settings_are_operator_values():
    config = load_controller_config(
        _profile_settings(
            NEST_SLURM_CPUS_PER_NODE="104",
            NEST_SLURM_MEMORY_PER_GPU="200G",
            NEST_SLURM_DISTRIBUTED_CPUS="12",
            NEST_SLURM_MAX_GPUS="256",
            NEST_SLURM_MAX_NODES="151",
        )
    )
    assert config.provider is not None
    assert config.provider.shape == NANO4_H200


def test_platform_shape_defaults_are_unset():
    config = load_controller_config(_profile_settings())
    assert config.provider is not None
    assert config.provider.shape == JobShapePolicy()


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"NEST_SLURM_MEMORY_PER_GPU": "lots"}, "MEMORY_PER_GPU must be a Slurm memory size"),
        ({"NEST_SLURM_CPUS_PER_NODE": "0"}, "CPUS_PER_NODE must be a whole number"),
        (
            {"NEST_SLURM_CPUS_PER_NODE": "8", "NEST_SLURM_DISTRIBUTED_CPUS": "12"},
            "DISTRIBUTED_CPUS (12) exceeds",
        ),
    ],
)
def test_invalid_platform_shape_settings_are_refused(settings, message):
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_profile_settings(**settings))
    assert message in str(caught.value)


def test_size_limits_default_to_no_cap_below_slurm():
    limits = AdmissionLimits()
    assert (
        limits.cpu_per_request,
        limits.gpu_per_request,
        limits.nodes_per_request,
        limits.cpu_per_project,
        limits.gpu_per_project,
    ) == (MAX_LIMIT,) * 5
    check_request_limits(limits, Reservation(cpu=192, gpu=256, walltime_seconds=60, nodes=32))


def test_nodes_limit_is_an_operator_option():
    limits = AdmissionLimits(nodes_per_request=2)
    with pytest.raises(AdmissionLimitError) as caught:
        check_request_limits(limits, Reservation(cpu=3, gpu=3, walltime_seconds=60, nodes=3))
    assert (caught.value.reason, caught.value.limit) == ("nodes_per_request", 2)
    # Slurm admission policy leaves it to Slurm, like every compute quota.
    check_request_limits(
        AdmissionLimits(nodes_per_request=2, policy="slurm"),
        Reservation(cpu=3, gpu=3, walltime_seconds=60, nodes=3),
    )


# Merging the ranks' outcomes


def _rank(job_dir: Path, rank: int, status: str | None, value=None, error_type=None):
    directory = job_dir / "ranks" / str(rank)
    directory.mkdir(parents=True)
    if status is None:
        return
    with outcome.publish(directory / "output.pkl") as f:
        cloudpickle.dump(value, f)
    outcome.write(directory, status, error_type)


def test_merge_publishes_rank_zeros_value(tmp_path):
    _rank(tmp_path, 0, outcome.RETURNED, "from rank 0")
    _rank(tmp_path, 1, outcome.RETURNED, None)
    merge_ranks(tmp_path, 2)
    assert cloudpickle.loads((tmp_path / "output.pkl").read_bytes()) == "from rank 0"
    assert json.loads((tmp_path / "outcome.json").read_text())["status"] == "returned"


def test_merge_reports_the_lowest_failing_rank(tmp_path):
    _rank(tmp_path, 0, None)  # killed because rank 2 failed
    _rank(tmp_path, 1, outcome.RETURNED, None)
    _rank(tmp_path, 2, outcome.RAISED, {"error": 2}, "builtins.ValueError")
    _rank(tmp_path, 3, outcome.RAISED, {"error": 3}, "builtins.KeyError")
    merge_ranks(tmp_path, 4)
    assert cloudpickle.loads((tmp_path / "output.pkl").read_bytes()) == {"error": 2}
    record = json.loads((tmp_path / "outcome.json").read_text())
    assert (record["status"], record["error_type"]) == ("raised", "builtins.ValueError")


def test_merge_never_reports_success_with_a_lost_rank(tmp_path):
    _rank(tmp_path, 0, outcome.RETURNED, "ok")
    _rank(tmp_path, 1, None)
    with pytest.raises(RankLostError, match="Rank\\(s\\) 1 of 2"):
        merge_ranks(tmp_path, 2)
    assert not (tmp_path / "output.pkl").exists()
    assert not (tmp_path / "outcome.json").exists()


def test_merge_ignores_an_invalid_rank_record(tmp_path):
    _rank(tmp_path, 0, outcome.RETURNED, "ok")
    (tmp_path / "ranks" / "1").mkdir(parents=True)
    (tmp_path / "ranks" / "1" / outcome.OUTCOME_FILE).write_text('{"nest_outcome": 9}')
    with pytest.raises(RankLostError):
        merge_ranks(tmp_path, 2)


# End to end through the Controller and worker script


def test_distributed_call_runs_every_rank_and_returns_rank_zero(start, hpc, tmp_path):
    start()
    marks = tmp_path / "marks"
    marks.mkdir()

    @nest.remote(gpu=2, nodes=2)
    def train():
        names = (
            "RANK",
            "LOCAL_RANK",
            "NODE_RANK",
            "WORLD_SIZE",
            "LOCAL_WORLD_SIZE",
            "NNODES",
            "MASTER_ADDR",
            "MASTER_PORT",
            "CUDA_VISIBLE_DEVICES",
        )
        env = {name: os.environ[name] for name in names}
        (marks / f"rank-{env['RANK']}").write_text(json.dumps(env))
        return env

    result = train.remote()
    [job] = _workers(hpc)
    assert result["RANK"] == "0"
    assert (result["WORLD_SIZE"], result["LOCAL_WORLD_SIZE"], result["NNODES"]) == ("4", "2", "2")
    assert result["MASTER_ADDR"] == "fake-node1"
    assert result["MASTER_PORT"] == str(20000 + job["job_id"] % 10000)
    assert 20000 <= int(result["MASTER_PORT"]) < 30000  # below the ephemeral range
    # Every rank ran, and sees all of its node's GPUs, not one per task.
    ranks = {p.name: json.loads(p.read_text()) for p in marks.iterdir()}
    assert sorted(ranks) == [f"rank-{r}" for r in range(4)]
    assert {(e["NODE_RANK"], e["LOCAL_RANK"]) for e in ranks.values()} == {
        ("0", "0"),
        ("0", "1"),
        ("1", "0"),
        ("1", "1"),
    }
    assert {e["CUDA_VISIBLE_DEVICES"] for e in ranks.values()} == {"0,1"}

    flags = job["flags"]
    for flag in (
        "--nodes=2",
        "--ntasks-per-node=2",
        "--gpus-per-node=2",
        "--cpus-per-task=1",
        "--mem=2048M",  # 2 GPUs x NEST_SLURM_MEMORY_PER_GPU=1G, per node
    ):
        assert flag in flags
    assert not any(f.startswith(("--gpus-per-task", "--ntasks=")) for f in flags)
    assert job["args"][7:] == ["distributed", "warn", "60", "default", hpc.bundle_id]
    # The interconnect preflight's step (one task per node), then the ranks'.
    probe, srun = hpc.calls("srun")
    assert "--ntasks-per-node=1" in probe["flags"]
    assert "--kill-on-bad-exit=1" in srun["flags"]
    assert "--ntasks-per-node=2" in srun["flags"]
    # Only rank 0's value is kept; the others record whether they raised.
    job_dir = _job_dir(hpc, job)
    assert cloudpickle.loads((job_dir / "ranks" / "1" / "output.pkl").read_bytes()) is None
    # Every rank runs the staged worker bundle, which needs no sync: nothing runs uv.
    assert hpc.calls("uv") == []
    ranks = [
        c
        for c in hpc.calls("python")
        if c["argv"][:2] == ["-m", "nest.worker"] and not c["argv"][2].startswith("--")
    ]
    assert len(ranks) == 4
    site = f"{hpc.base}/releases/{hpc.bundle_id}/site"
    assert all(c["env"]["PYTHONPATH"] == site for c in ranks)


def test_a_failing_rank_is_reported_with_its_rank(start, hpc):
    start()

    @nest.remote(nodes=2)
    def train():
        if os.environ["RANK"] == "1":
            raise ValueError("bad shard")
        return "ok"

    with pytest.raises(RemoteExecutionError) as caught:
        train.remote()
    assert caught.value.remote_type == "builtins.ValueError"
    assert caught.value.remote_message == "rank 1 of 2: bad shard"
    # An application error: the job itself completed.
    [job] = _workers(hpc)
    assert "Worker finished successfully" in hpc.job_output(job["job_id"])


def test_a_raising_rank_stops_the_ranks_blocked_waiting_for_it(start, hpc, tmp_path):
    """Rank 0 waits for rank 1 as in a collective; rank 1 raises instead of arriving."""
    start()
    never = tmp_path / "never-written"
    blocked = 120  # seconds rank 0 waits before giving up on its own

    @nest.remote(nodes=2)
    def train():
        import time
        from pathlib import Path

        if os.environ["RANK"] == "1":
            raise ValueError("bad shard")
        deadline = time.monotonic() + blocked
        while not Path(never).exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        return "rank 0 was never stopped"

    started = time.monotonic()
    with pytest.raises(RemoteExecutionError) as caught:
        train.remote()
    elapsed = time.monotonic() - started
    assert caught.value.remote_type == "builtins.ValueError"
    assert caught.value.remote_message == "rank 1 of 2: bad shard"
    assert elapsed < blocked / 2, f"the call took {elapsed:.0f}s: rank 0 was not stopped"
    # srun killed rank 0 when rank 1 exited non-zero; rank 0 reported nothing.
    [exited] = hpc.calls("srun-exit")
    assert exited["codes"][1] == outcome.RANK_RAISED_EXIT
    assert exited["killed"] == [0]
    assert exited["codes"][0] < 0
    [job] = _workers(hpc)
    assert not (_job_dir(hpc, job) / "ranks" / "0" / outcome.OUTCOME_FILE).exists()
    # Still an application error: the job completed with the merged error.
    output = hpc.job_output(job["job_id"])
    assert f"srun_status={outcome.RANK_RAISED_EXIT}" in output
    assert "Worker finished successfully" in output


def test_a_lost_rank_fails_the_job_instead_of_returning(start, hpc):
    start()
    hpc.kill_rank(1)

    @nest.remote(nodes=2)
    def train():
        return "ok"

    with pytest.raises(SlurmJobError):
        train.remote()
    [job] = _workers(hpc)
    output = hpc.job_output(job["job_id"])
    assert "Rank(s) 1 of 2 ended without reporting an outcome" in output
    assert not (_job_dir(hpc, job) / "output.pkl").exists()


def test_cpu_only_distributed_call_runs_one_rank_per_node(start, hpc):
    start()

    @nest.remote(nodes=3, cpu=2)
    def where():
        return (
            os.environ["WORLD_SIZE"],
            os.environ.get("CUDA_VISIBLE_DEVICES"),
            os.environ["MASTER_ADDR"],
        )

    # `scontrol show hostnames` lists three hosts: the first is read without a
    # SIGPIPE-prone pipe, which would fail the job under pipefail.
    assert where.remote() == ("3", "", "fake-node1")
    [job] = _workers(hpc)
    [hostnames] = [c for c in hpc.calls("scontrol") if c["argv"][:2] == ["show", "hostnames"]]
    assert hostnames["argv"][2] == "fake-node[1-3]"
    for flag in ("--nodes=3", "--ntasks-per-node=1", f"--gpus-per-node={WORKER_DEFAULT_GPUS}"):
        assert flag in job["flags"]


def test_platform_site_values_shape_the_job(start, hpc):
    start(
        NEST_SLURM_CPUS_PER_NODE="8",
        NEST_SLURM_MEMORY_PER_GPU="1G",
        NEST_SLURM_DISTRIBUTED_CPUS="3",
        NEST_SLURM_MAX_GPUS="8",
        NEST_SLURM_MAX_NODES="4",
    )

    @nest.remote(gpu=2, nodes=2)
    def ok():
        return "ok"

    assert ok.remote() == "ok"
    [job] = _workers(hpc)
    assert "--cpus-per-task=3" in job["flags"]
    assert "--mem=2048M" in job["flags"]


@pytest.mark.parametrize(
    ("gpu", "cpu", "nodes", "reason"),
    [
        (4, 3, 1, "shape_cpus_per_node"),
        (4, 1, 3, "shape_gpus"),
        (1, 1, 5, "shape_nodes"),
    ],
)
def test_impossible_shapes_are_refused_before_anything_is_sent(start, hpc, gpu, cpu, nodes, reason):
    start(
        NEST_SLURM_CPUS_PER_NODE="8",
        NEST_SLURM_MAX_GPUS="8",
        NEST_SLURM_MAX_NODES="4",
    )

    @nest.remote(gpu=gpu, cpu=cpu, nodes=nodes)
    def never():
        return None

    with pytest.raises(grpc.RpcError) as caught:
        never.remote()
    assert _call(caught.value).code() == grpc.StatusCode.INVALID_ARGUMENT
    assert dict(_call(caught.value).trailing_metadata() or ())[ERROR_KIND_METADATA] == reason
    assert hpc.calls("sbatch") == []


def test_a_platform_without_memory_per_gpu_refuses_distributed_calls(start, hpc):
    start(NEST_SLURM_MEMORY_PER_GPU=None)

    @nest.remote(gpu=2, nodes=2)
    def train():
        return "ok"

    with pytest.raises(grpc.RpcError) as caught:
        train.remote()
    assert _call(caught.value).code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(_call(caught.value).trailing_metadata() or ())[ERROR_KIND_METADATA] == (
        "shape_memory_unset"
    )
    assert "NEST_SLURM_MEMORY_PER_GPU" in (_call(caught.value).details() or "")
    assert hpc.calls("sbatch") == []
    assert list((hpc.base / "jobs").iterdir()) == []

    # A single-process call keeps the worker script's memory and still runs.
    @nest.remote()
    def single():
        return "ok"

    assert single.remote() == "ok"
    [job] = _workers(hpc)
    assert not any(flag.startswith("--mem") for flag in job["flags"])


def test_a_worker_script_without_distributed_ranks_is_refused_before_staging(start, hpc):
    hpc.use_legacy_checkout()
    script = hpc.base / "project" / "scripts" / "worker.sbatch"
    script.write_text(
        script.read_text().replace(
            f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}", "# nest-worker-protocol: 2"
        )
    )
    start()

    @nest.remote(nodes=2)
    def train():
        return "ok"

    with pytest.raises(WorkerProtocolError) as caught:
        train.remote()
    assert _call(caught.value).code() == grpc.StatusCode.FAILED_PRECONDITION
    assert hpc.calls("sbatch") == []
    assert list((hpc.base / "jobs").iterdir()) == []

    # A single-process call still runs on that script.
    @nest.remote()
    def single():
        return "ok"

    assert single.remote() == "ok"


def test_the_local_executor_refuses_distributed_calls(monkeypatch):
    with (
        controller_at_free_port() as (_, stub, _address),
        pytest.raises(grpc.RpcError) as caught,
    ):
        stub.ExecuteDistributed(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 1, (), {})), nodes=2),
            timeout=30,
        )
    assert _call(caught.value).code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(_call(caught.value).trailing_metadata() or ())[ERROR_KIND_METADATA] == (
        "distributed_unavailable"
    )


@pytest.mark.parametrize("rpc", ["Execute", "ExecuteDistributed"])
def test_negative_nodes_are_invalid(start, hpc, rpc):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        getattr(stub, rpc)(execution_pb2.ExecuteRequest(payload=b"x", nodes=-1), timeout=30)
    assert _call(caught.value).code() == grpc.StatusCode.INVALID_ARGUMENT
    assert hpc.calls("sbatch") == []


# Only the distributed RPCs carry `nodes` (#165 review)


def test_every_rpc_is_authorized_and_the_distributed_ones_as_submissions():
    service = execution_pb2.DESCRIPTOR.services_by_name["ExecutionService"]
    # An RPC missing here would be audited as `run.read` for a service principal.
    assert {method.name for method in service.methods} == set(SERVICE_RPC_ACTIONS)
    assert set(DISTRIBUTED_RPCS) == {"ExecuteDistributed", "SubmitDistributed"}
    for distributed, single in DISTRIBUTED_RPCS.items():
        assert SERVICE_RPC_ACTIONS[distributed] == SERVICE_RPC_ACTIONS[single] == "run.submit"
        method, base = service.methods_by_name[distributed], service.methods_by_name[single]
        assert (method.input_type, method.output_type) == (base.input_type, base.output_type)


@pytest.mark.parametrize(
    ("rpc", "distributed"),
    [("Execute", "ExecuteDistributed"), ("SubmitExecution", "SubmitDistributed")],
)
def test_the_single_process_rpcs_refuse_nodes(start, hpc, rpc, distributed):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        getattr(stub, rpc)(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 1, (), {})), nodes=2),
            timeout=30,
            metadata=(("x-nest-idempotency-key", "k"),),
        )
    error = _call(caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "distributed_rpc_required"
    assert distributed in (error.details() or "")
    assert "Upgrade the Nest SDK" in (error.details() or "")
    assert hpc.calls("sbatch") == []
    assert list((hpc.base / "jobs").iterdir()) == []


@pytest.mark.parametrize(
    ("rpc", "single"),
    [("ExecuteDistributed", "Execute"), ("SubmitDistributed", "SubmitExecution")],
)
def test_the_distributed_rpcs_need_nodes(start, hpc, rpc, single):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        getattr(stub, rpc)(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 1, (), {})), gpu=1),
            timeout=30,
            metadata=(("x-nest-idempotency-key", "k"),),
        )
    assert _call(caught.value).code() == grpc.StatusCode.INVALID_ARGUMENT
    assert single in (_call(caught.value).details() or "")
    assert hpc.calls("sbatch") == []


def test_a_distributed_call_carries_its_walltime(start, hpc):
    start()

    @nest.remote(gpu=2, nodes=2, time="00:30:00")
    def train():
        return os.environ["WORLD_SIZE"]

    assert train.remote() == "4"
    [job] = _workers(hpc)
    assert "--time=00:30:00" in job["flags"]
    assert "--nodes=2" in job["flags"] and job["args"][7] == "distributed"


def test_single_process_calls_still_use_execute(start, hpc):
    start()

    @nest.remote(gpu=1)
    def single():
        return os.environ.get("NEST_DISTRIBUTED"), os.environ.get("WORLD_SIZE")

    assert single.remote() == (None, None)
    [job] = _workers(hpc)
    assert "distributed" not in job["args"]


_EXECUTION_ID = "0" * 32
_SEND = {"blocking": lambda f: f.remote(), "detached": lambda f: f.submit()}


class _StubController:
    """
    A scripted Controller that records each call.

    With `features=None` it is a Controller from before `GetCapabilities` and the
    distributed RPCs: gRPC answers those `UNIMPLEMENTED`, while `Execute` and
    `SubmitExecution` parse the request, drop the fields they do not know (`nodes`,
    `time`) and run it, which is exactly what must never happen. Otherwise it lists
    `features` and serves every RPC.
    """

    def __init__(self, features: tuple[str, ...] | None = None):
        self.features = features
        self.calls: list[tuple[str, int, str]] = []
        self.sources: list[str] = []  # the digest each submission carried, or ""

    def _run(self, rpc):
        def handle(request, context):
            self.calls.append((rpc, request.nodes, request.time))
            self.sources.append(request.source.digest)
            if rpc.startswith("Execute"):
                return execution_pb2.ExecuteResponse(result=cloudpickle.dumps("ran"))
            return execution_pb2.ExecutionStatus(
                execution_id=_EXECUTION_ID, state="PREPARING", acknowledgement="ACCEPTED"
            )

        return handle

    def _capabilities(self, request, context):
        self.calls.append(("GetCapabilities", 0, ""))
        return execution_pb2.Capabilities(features=self.features)

    def handler(self) -> grpc.GenericRpcHandler:
        def method(handle, response):
            return grpc.unary_unary_rpc_method_handler(
                handle,
                request_deserializer=execution_pb2.ExecuteRequest.FromString,
                response_serializer=response.SerializeToString,
            )

        methods = {
            "Execute": method(self._run("Execute"), execution_pb2.ExecuteResponse),
            "SubmitExecution": method(self._run("SubmitExecution"), execution_pb2.ExecutionStatus),
        }
        if self.features is not None:
            methods["ExecuteDistributed"] = method(
                self._run("ExecuteDistributed"), execution_pb2.ExecuteResponse
            )
            methods["SubmitDistributed"] = method(
                self._run("SubmitDistributed"), execution_pb2.ExecutionStatus
            )
            methods["GetCapabilities"] = grpc.unary_unary_rpc_method_handler(
                self._capabilities,
                request_deserializer=execution_pb2.CapabilitiesRequest.FromString,
                response_serializer=execution_pb2.Capabilities.SerializeToString,
            )
        return grpc.method_handlers_generic_handler("nest.ExecutionService", methods)


@pytest.fixture
def stub_controller(monkeypatch):
    from concurrent import futures
    from contextlib import ExitStack

    with ExitStack() as stack:

        def serve(features: tuple[str, ...] | None = None) -> _StubController:
            controller = _StubController(features)
            server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
            server.add_generic_rpc_handlers((controller.handler(),))
            port = server.add_insecure_port("127.0.0.1:0")
            server.start()
            stack.callback(server.stop, None)
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", f"127.0.0.1:{port}")
            return controller

        for name in [n for n in os.environ if n.startswith("NEST_")]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("NEST_PROJECT_ID", "00000000-0000-4000-8000-000000000001")
        monkeypatch.setattr("nest.execution.time.sleep", lambda _seconds: None)
        yield serve


@pytest.mark.parametrize("path", ["blocking", "detached"])
@pytest.mark.parametrize(
    ("resources", "features"),
    [
        ({"gpu": 8, "nodes": 2}, ("distributed",)),
        ({"gpu": 1, "time": "00:30:00"}, ("walltime",)),
        ({"gpu": 8, "nodes": 2, "time": "00:30:00"}, ("distributed", "walltime")),
    ],
    ids=["nodes", "time", "both"],
)
def test_an_old_controller_fails_closed_before_any_submission(
    stub_controller, path, resources, features
):
    old = stub_controller(None)

    @nest.remote(**resources)
    def train():
        return os.environ.get("WORLD_SIZE")

    expected = DistributedUnsupportedError if "nodes" in resources else UnsupportedFeatureError
    with pytest.raises(expected) as caught:
        _SEND[path](train)
    assert caught.value.features == features
    message = str(caught.value)
    assert "GetCapabilities with UNIMPLEMENTED" in message
    assert "v0.1.0a5 or later" in message and "Nothing was submitted" in message
    assert ("nodes=" in message) == ("nodes" in resources)
    assert ("time=" in message) == ("time" in resources)
    assert ("worker protocol 3" in message) == ("nodes" in resources)
    # Never sent without the argument through an RPC the old Controller would run.
    assert old.calls == []


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_a_controller_without_walltime_refuses_time_before_any_submission(stub_controller, path):
    controller = stub_controller(("distributed",))

    @nest.remote(gpu=1, time="00:30:00")
    def timed():
        return 1

    with pytest.raises(UnsupportedFeatureError) as caught:
        _SEND[path](timed)
    assert not isinstance(caught.value, DistributedUnsupportedError)
    assert caught.value.features == ("walltime",)
    assert "does not list walltime" in str(caught.value)
    assert controller.calls == [("GetCapabilities", 0, "")]


@pytest.mark.parametrize(
    ("path", "resources", "sent"),
    [
        ("blocking", {"gpu": 1, "time": "00:30:00"}, ("Execute", 0, "00:30:00")),
        ("blocking", {"gpu": 2, "nodes": 2}, ("ExecuteDistributed", 2, "")),
        ("detached", {"gpu": 1, "time": "00:30:00"}, ("SubmitExecution", 0, "00:30:00")),
        (
            "detached",
            {"gpu": 2, "nodes": 2, "time": "1:00:00"},
            ("SubmitDistributed", 2, "1:00:00"),
        ),
    ],
)
def test_a_current_controller_is_asked_once_then_sent_the_call(
    stub_controller, path, resources, sent
):
    controller = stub_controller(("distributed", "walltime"))

    @nest.remote(**resources)
    def call():
        return 1

    _SEND[path](call)
    assert controller.calls == [("GetCapabilities", 0, ""), sent]


@pytest.mark.parametrize("features", [None, ("distributed", "walltime")], ids=["old", "current"])
def test_calls_with_default_values_make_no_extra_rpc(stub_controller, features):
    controller = stub_controller(features)

    @nest.remote(gpu=1)
    def single():
        return 1

    assert single.remote() == "ran"
    assert single.submit().id == _EXECUTION_ID
    assert controller.calls == [("Execute", 0, ""), ("SubmitExecution", 0, "")]


def test_the_controller_lists_the_features_it_honors(start):
    stub = start()
    reply = stub.GetCapabilities(execution_pb2.CapabilitiesRequest(), timeout=30)
    assert (
        list(reply.features)
        == [
            "distributed",
            "execution_search",
            "execution_search_gpu_environment",
            "job_name",
            "memory",
            "partition",
            "slurm",
            "slurm_profile",
            "source",
            "walltime",
        ]
        == sorted([*REQUEST_FEATURES, "execution_search_gpu_environment"])
    )


def test_rank_zero_is_never_confused_with_a_single_process(start, hpc):
    """A one-node distributed call still runs as ranks, so code tested on one node scales."""
    start()

    @nest.remote(gpu=2, nodes=1)
    def ranks():
        return os.environ.get("WORLD_SIZE")

    assert ranks.remote() == "2"
    [job] = _workers(hpc)
    assert "--nodes=1" in job["flags"] and "--ntasks-per-node=2" in job["flags"]
