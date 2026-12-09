"""Per-call memory: `@nest.remote(memory=...)` and `ExecuteRequest.memory` (field 11).

The SDK validates the size at decoration and sends it with `.remote()` and
`.submit()` only to a Controller that lists the `memory` capability. The Controller
refuses an invalid one (`invalid_memory`) before anything is authorized, bounds it by
`NEST_LIMIT_MEMORY_PER_NODE` under bounded admission before anything is registered,
records it with the attempt and passes it as the worker's `sbatch --mem` per node, in
place of the Platform's `MEMORY_PER_GPU`. Unset, nothing changes: the same `--mem`
(or none) and the same request digest.

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node, reusing the admission-limit and detached fixtures.
"""

import dataclasses
import os
import uuid
from pathlib import Path
from typing import cast

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from test_admission_limits import LIMITS, _LimitsBase
from test_call_partition import PARTITION_LIMITS, PLATFORM_SHAPE, _PartitionMixin
from test_call_walltime import _captured_submission, _submission
from test_controller import controller_at_free_port
from test_detached import _Limited, payload
from test_multinode import _SEND, stub_controller  # noqa: F401 (fixture)

import nest
from nest.admission import AdmissionRefusedError, SubmissionRequest
from nest.authz import Principal
from nest.backends.slurm import (
    WORKER_DEFAULT_MEMORY_MB,
    JobShapePolicy,
    ShapeMemoryUnsetError,
    SlurmBackend,
    check_worker_shape,
    worker_shape,
)
from nest.config import (
    COMPUTE_QUOTA_SETTINGS,
    MAX_CALL_MEMORY_MB,
    AdmissionLimits,
    ConfigError,
    PartitionPolicy,
    call_memory_mb,
    check_call_memory,
    load_controller_config,
)
from nest.db.executions import (
    AdmissionLimitError,
    Reservation,
    ResolvedOption,
    check_request_limits,
    request_digest,
)
from nest.errors import ERROR_KIND_METADATA, REQUEST_FEATURES, UnsupportedFeatureError
from nest.proto import execution_pb2
from nest.remote import Resources

WORKER_SCRIPT = "project/scripts/worker.sbatch"


# Parsing and SDK validation --------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "mib"),
    [
        ("4096M", 4096),
        ("4096", 4096),  # no suffix: MiB, as in sbatch --mem
        ("32G", 32 * 1024),
        ("32g", 32 * 1024),
        ("1T", 1024 * 1024),
        ("1m", 1),
        (f"{MAX_CALL_MEMORY_MB}M", MAX_CALL_MEMORY_MB),
    ],
)
def test_memory_is_accepted_at_decoration(given, mib):
    @nest.remote(gpu=1, memory=given)
    def fn():
        return 1

    assert fn.resources == Resources(gpu=1, memory=given)
    assert call_memory_mb(given) == mib
    assert check_call_memory(given) == given
    assert fn() == 1  # still local


@pytest.mark.parametrize(
    "given",
    [
        "0",
        "0G",
        "",
        "G",
        "32GB",
        "32 G",
        " 32G",
        "32G\n",
        "1.5G",
        "-1G",
        "512K",  # not a whole MiB in general; refused rather than rounded
        "32P",
        "１６G",  # full-width digits
        "1" * 17,
        f"{MAX_CALL_MEMORY_MB + 1}M",
        "100000T",
    ],
)
def test_invalid_memory_is_refused_at_decoration(given):
    with pytest.raises(ValueError, match="memory"):
        nest.remote(memory=given)
    with pytest.raises(ValueError, match="memory"):
        Resources(memory=given)


@pytest.mark.parametrize("given", [32, 4096.0, True, b"32G"])
def test_memory_of_another_type_is_refused(given):
    # An int is refused rather than guessed as MiB or bytes.
    with pytest.raises(TypeError, match="memory"):
        nest.remote(memory=cast(str, given))
    with pytest.raises(TypeError, match="memory"):
        Resources(memory=cast(str, given))


def test_unset_memory_sends_nothing(monkeypatch):
    @nest.remote(gpu=1)
    def fn():
        return 1

    assert fn.resources.memory is None
    request, _ = _captured_submission(monkeypatch, fn)
    assert request.memory == ""


def test_submit_and_submit_with_key_carry_the_memory(monkeypatch):
    @nest.remote(gpu=1, memory="64G")
    def evaluate():
        return 1

    request, _ = _captured_submission(monkeypatch, evaluate)
    assert (request.gpu, request.memory) == (1, "64G")
    request, key = _captured_submission(monkeypatch, evaluate, key="eval-memory")
    assert (request.memory, key) == ("64G", "eval-memory")


def test_field_eleven_carries_the_memory():
    descriptor = execution_pb2.DESCRIPTOR.message_types_by_name["ExecuteRequest"]
    assert descriptor.fields_by_name["memory"].number == 11
    # 9 is partition (#191) and 10 gpu_type (#192); 8 (#166 structured options) stays free.
    assert descriptor.fields_by_name["partition"].number == 9
    assert descriptor.fields_by_name["gpu_type"].number == 10
    numbers = {f.number for f in descriptor.fields}
    assert 8 not in numbers


# Shape: precedence and the distributed precondition ----------------------------------


def test_explicit_memory_overrides_memory_per_gpu():
    policy = JobShapePolicy(memory_per_gpu_mb=1024)
    assert worker_shape(4, 0, 0, policy).memory_mb == 4096  # derived, as before
    assert worker_shape(4, 0, 0, policy, 512).memory_mb == 512  # explicit wins, even lower
    assert worker_shape(4, 0, 2, policy, 65536).memory_mb == 65536  # per node
    # Without MEMORY_PER_GPU: unset keeps the worker script's default (no --mem).
    assert worker_shape(0, 0, 0, JobShapePolicy()).memory_mb is None
    assert worker_shape(0, 0, 0, JobShapePolicy(), 2048).memory_mb == 2048
    with pytest.raises(ValueError, match="Memory"):
        worker_shape(1, 0, 0, policy, 0)


def test_explicit_memory_satisfies_the_distributed_precondition():
    policy = JobShapePolicy()
    with pytest.raises(ShapeMemoryUnsetError) as caught:
        check_worker_shape(worker_shape(2, 0, 2, policy), policy)
    assert "memory=" in str(caught.value)
    check_worker_shape(worker_shape(2, 0, 2, policy, 8192), policy)


# Admission limit -------------------------------------------------------------------


def test_the_memory_limit_bounds_the_reserved_memory_per_node():
    limits = AdmissionLimits(memory_per_node_mb=65536)
    check_request_limits(limits, Reservation(cpu=1, gpu=1, walltime_seconds=60, memory_mb=65536))
    check_request_limits(limits, Reservation(cpu=1, gpu=1, walltime_seconds=60))  # no --mem
    with pytest.raises(AdmissionLimitError) as caught:
        check_request_limits(
            limits, Reservation(cpu=1, gpu=1, walltime_seconds=60, memory_mb=65537)
        )
    assert (caught.value.reason, caught.value.limit, caught.value.requested) == (
        "memory_per_node",
        65536,
        65537,
    )
    # Under the slurm policy Nest leaves memory to Slurm, like the other compute quotas.
    check_request_limits(
        AdmissionLimits(policy="slurm"),
        Reservation(cpu=1, gpu=1, walltime_seconds=60, memory_mb=MAX_CALL_MEMORY_MB),
    )


def test_the_memory_limit_setting_is_read_and_validated():
    assert load_controller_config({}).limits.memory_per_node_mb == MAX_CALL_MEMORY_MB
    config = load_controller_config({"NEST_LIMIT_MEMORY_PER_NODE": "512G"})
    assert config.limits.memory_per_node_mb == 512 * 1024
    assert config.limits.summary()["memory_per_node_mb"] == 512 * 1024
    for bad in ("0", "lots", "1.5T", "512K"):
        with pytest.raises(ConfigError, match="NEST_LIMIT_MEMORY_PER_NODE"):
            load_controller_config({"NEST_LIMIT_MEMORY_PER_NODE": bad})
    # Compose passes an unset variable through as "": that is unset, not invalid.
    assert (
        load_controller_config({"NEST_LIMIT_MEMORY_PER_NODE": ""}).limits.memory_per_node_mb
        == MAX_CALL_MEMORY_MB
    )
    # A compute quota the slurm policy would not enforce is refused, not ignored.
    with pytest.raises(ConfigError, match="NEST_LIMIT_MEMORY_PER_NODE"):
        load_controller_config(
            {
                "NEST_ADMISSION_POLICY": "slurm",
                "NEST_EXECUTION_REGISTRY": "required",
                "NEST_LIMIT_MEMORY_PER_NODE": "512G",
            }
        )


@pytest.mark.parametrize(
    "compose",
    ["compose.yaml", "compose.dokploy.yaml", "compose.tailscale-shared.yaml", "compose-nop.yaml"],
)
def test_every_compose_controller_passes_every_compute_quota_through(compose):
    # The Controller reads only platforms.env from a file; an operator's NEST_LIMIT_*
    # reaches it only through `environment:`, or the limit silently keeps its default.
    text = (Path(__file__).resolve().parents[1] / compose).read_text()
    for name in COMPUTE_QUOTA_SETTINGS:
        assert f"{name}: ${{{name}:-}}" in text, f"{compose} does not pass {name} through"


def test_the_worker_default_memory_matches_the_worker_script():
    # Bounded admission passes this explicitly in place of the script's own default.
    script = (Path(__file__).resolve().parents[1] / "scripts" / "worker.sbatch").read_text()
    [directive] = [line for line in script.splitlines() if line.startswith("#SBATCH --mem=")]
    assert call_memory_mb(directive.removeprefix("#SBATCH --mem=")) == WORKER_DEFAULT_MEMORY_MB


# Request digest --------------------------------------------------------------------


def test_memory_is_part_of_the_digest_only_when_set():
    sized = _submission(execution_pb2.ExecuteRequest(payload=b"p", memory="32G"))
    unsized = _submission(execution_pb2.ExecuteRequest(payload=b"p"))
    assert sized.memory == "32G" and unsized.memory is None
    assert sized.requested_options()["memory"] == "32G"
    assert "memory" not in unsized.requested_options()
    assert request_digest("execution", sized.requested_options()) != request_digest(
        "execution", unsized.requested_options()
    )
    # Unchanged from before the field existed (pinned in test_call_walltime).
    assert (
        request_digest(
            "execution",
            _submission(
                execution_pb2.ExecuteRequest(payload=b"payload", gpu=1, cpu=2)
            ).requested_options(),
        ).hex()
        == "583ce3d887fcc9765651665a1c0335d9f66b60f9ce4e488fa68883457d309c2f"
    )


# Mixed versions --------------------------------------------------------------------


def test_the_capability_is_listed():
    assert "memory" in REQUEST_FEATURES
    assert REQUEST_FEATURES["memory"][0] == "memory="


@pytest.mark.parametrize("path", ["blocking", "detached"])
@pytest.mark.parametrize(
    "features", [None, ("distributed", "source", "walltime")], ids=["old", "partial"]
)
def test_a_controller_without_memory_refuses_it_before_any_submission(
    stub_controller,  # noqa: F811
    path,
    features,
):
    controller = stub_controller(features)

    @nest.remote(gpu=1, memory="64G")
    def sized():
        return 1

    with pytest.raises(UnsupportedFeatureError) as caught:
        _SEND[path](sized)
    assert caught.value.features == ("memory",)
    assert "memory=" in str(caught.value) and "Nothing was submitted" in str(caught.value)
    # Never sent without the memory through an RPC that would run it with less.
    assert [call for call in controller.calls if call[0] != "GetCapabilities"] == []


@pytest.mark.parametrize("path", ["blocking", "detached"])
def test_a_current_controller_is_sent_the_memory(stub_controller, path):  # noqa: F811
    controller = stub_controller(("distributed", "memory", "source", "walltime"))

    @nest.remote(gpu=1, memory="64G")
    def sized():
        return 1

    _SEND[path](sized)
    assert controller.calls[0] == ("GetCapabilities", 0, "")
    assert [call[0] for call in controller.calls[1:]] == [
        "Execute" if path == "blocking" else "SubmitExecution"
    ]


# Controller without the registry (legacy Slurm path), end to end ----------------------


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def start(monkeypatch, hpc):
    from contextlib import ExitStack

    with ExitStack() as stack:

        def run(**settings):
            merged = {**hpc.controller_settings(), **settings}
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


def _mem(flags):
    return [flag for flag in flags if flag.startswith("--mem")]


def test_remote_passes_the_memory_as_sbatch_mem(start, hpc):
    start()

    @nest.remote(memory="32G")
    def sized():
        return "sized"

    @nest.remote()
    def plain():
        return "plain"

    assert sized.remote() == "sized"
    assert plain.remote() == "plain"
    first, second = _workers(hpc)
    # A CPU-only call can now ask for memory; per node, in MiB.
    assert _mem(first["flags"]) == ["--mem=32768M"]
    # Unset on a Platform without MEMORY_PER_GPU: no --mem, the script default, as before.
    assert _mem(second["flags"]) == []


def test_memory_overrides_the_platforms_memory_per_gpu(start, hpc):
    start(NEST_SLURM_MEMORY_PER_GPU="10G")

    @nest.remote(gpu=2, memory="4G")
    def sized():
        return 1

    @nest.remote(gpu=2)
    def derived():
        return 1

    sized.remote()
    derived.remote()
    first, second = _workers(hpc)
    assert _mem(first["flags"]) == ["--mem=4096M"]
    assert _mem(second["flags"]) == ["--mem=20480M"]  # unchanged: 2 GPUs x 10G


def test_a_distributed_call_with_memory_runs_without_memory_per_gpu(start, hpc):
    start(NEST_SLURM_MEMORY_PER_GPU=None)

    @nest.remote(gpu=2, nodes=2, memory="64G")
    def train():
        return os.environ["WORLD_SIZE"]

    assert train.remote() == "4"
    [job] = _workers(hpc)
    assert _mem(job["flags"]) == ["--mem=65536M"]  # per node, not per rank
    assert "--nodes=2" in job["flags"]


def test_a_distributed_call_without_memory_is_still_refused(start, hpc):
    start(NEST_SLURM_MEMORY_PER_GPU=None)

    @nest.remote(gpu=2, nodes=2)
    def train():
        return 1

    with pytest.raises(grpc.RpcError) as caught:
        train.remote()
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "shape_memory_unset"
    assert hpc.calls("sbatch") == []


@pytest.mark.parametrize("memory", ["0", "32GB", "1.5G", "512K", "１６G", " 1G"])
def test_controller_refuses_an_invalid_memory_before_anything_is_sent(start, hpc, memory):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 1, (), {})), memory=memory
            ),
            timeout=30,
        )
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "invalid_memory"
    assert "nothing was submitted" in (error.details() or "")
    assert hpc.calls("sbatch") == []


def test_the_controller_lists_the_memory_capability(start):
    stub = start()
    reply = stub.GetCapabilities(execution_pb2.CapabilitiesRequest(), timeout=30)
    assert "memory" in reply.features


# Registry-backed Controller with admission limits ---------------------------------


class RegistryMemoryTests(_LimitsBase):
    """`NEST_LIMIT_MEMORY_PER_NODE` is 64G here."""

    limits = dataclasses.replace(LIMITS, memory_per_node_mb=64 * 1024)

    def call(self, memory="", gpu=0, **extra):
        response = self.stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 42, (), {})), memory=memory, gpu=gpu
            ),
            timeout=60,
            metadata=self.metadata(**extra),
        )
        return cloudpickle.loads(response.result)

    def with_memory_per_gpu(self, mib):
        shape = dataclasses.replace(self.profile.shape, memory_per_gpu_mb=mib)
        self.profile = dataclasses.replace(self.profile, shape=shape)
        self.backend = SlurmBackend(dataclasses.replace(self.backend.config, shape=shape))
        self.stub = self.serve(self.limited_admission(), self.backend)

    def test_memory_is_recorded_audited_and_passed_to_sbatch(self):
        self.assertEqual(self.call(memory="48G"), 42)
        [worker] = self.sbatch_calls()
        self.assertEqual(_mem(worker["flags"]), ["--mem=49152M"])
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertEqual(execution["requested_options"]["memory"], "48G")
        [attempt] = self.attempts()
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        # No MEMORY_PER_GPU here: the request overrode no Platform value.
        self.assertEqual(recorded.options["memory"], ResolvedOption.requested("48G"))
        [admitted] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertEqual(admitted.details["memory_mb"], 48 * 1024)

    def test_the_overridden_platform_memory_is_recorded(self):
        self.with_memory_per_gpu(10 * 1024)
        self.assertEqual(self.call(memory="8G", gpu=2), 42)
        [worker] = self.sbatch_calls()
        self.assertEqual(_mem(worker["flags"]), ["--mem=8192M"])
        [attempt] = self.attempts()
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        self.assertEqual(
            recorded.options["memory"],
            ResolvedOption.requested("8G", default="20480M", default_source="platform"),
        )

    def with_limit(self, mib):
        limits = dataclasses.replace(self.limits, memory_per_node_mb=mib)
        self.stub = self.serve(self.limited_admission(limits=limits), self.backend)

    def admitted_details(self):
        [admitted] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        return admitted.details

    def recorded_options(self):
        [attempt] = self.attempts()
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded.options

    def test_unset_memory_passes_the_worker_default_explicitly(self):
        # Without MEMORY_PER_GPU, bounded admission does not leave --mem to the deployed
        # script: it passes the script's 1G default, so the limit bounds what Slurm gets.
        self.assertEqual(self.call(), 42)
        [worker] = self.sbatch_calls()
        self.assertEqual(_mem(worker["flags"]), [f"--mem={WORKER_DEFAULT_MEMORY_MB}M"])
        # The request itself is unchanged (same digest); the attempt records the default.
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("memory", execution["requested_options"])
        self.assertEqual(
            self.recorded_options()["memory"],
            ResolvedOption.defaulted(f"{WORKER_DEFAULT_MEMORY_MB}M", "worker"),
        )
        self.assertEqual(self.admitted_details()["memory_mb"], WORKER_DEFAULT_MEMORY_MB)

    def test_unset_memory_is_refused_under_a_limit_below_the_worker_default(self):
        # 512M is a valid limit, but an ordinary call would get the script's 1G.
        self.with_limit(512)
        error = self.refused(self.call)
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("limit_memory_per_node", error.details())
        self.assertIn("1024M", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        [denied] = [e for e in self.audit.events(event="execution.admit") if e.outcome == "denied"]
        self.assertEqual(denied.reason, "limit_memory_per_node")
        self.assertEqual(denied.details["limit"], 512)

    def test_unset_memory_is_admitted_at_a_limit_of_exactly_the_worker_default(self):
        self.with_limit(WORKER_DEFAULT_MEMORY_MB)
        self.assertEqual(self.call(), 42)
        self.assertEqual(
            _mem(self.sbatch_calls()[0]["flags"]), [f"--mem={WORKER_DEFAULT_MEMORY_MB}M"]
        )

    def test_explicit_memory_within_a_sub_default_limit_is_admitted(self):
        self.with_limit(512)
        self.assertEqual(self.call(memory="512M"), 42)
        self.assertEqual(self.call(memory="256M"), 42)
        first, second = self.sbatch_calls()
        self.assertEqual(_mem(first["flags"]), ["--mem=512M"])
        self.assertEqual(_mem(second["flags"]), ["--mem=256M"])
        error = self.refused(lambda: self.call(memory="513M"))
        self.assertIn("limit_memory_per_node", error.details())
        self.assertEqual(len(self.sbatch_calls()), 2)

    def test_derived_memory_replaces_the_worker_default(self):
        # With MEMORY_PER_GPU the derived size is submitted and bounded; no worker
        # default is added or recorded, as before.
        self.with_memory_per_gpu(384)
        self.with_limit(512)
        self.assertEqual(self.call(), 42)  # the default 1 GPU x 384M
        self.assertEqual(_mem(self.sbatch_calls()[0]["flags"]), ["--mem=384M"])
        self.assertNotIn("memory", self.recorded_options())
        self.assertNotIn("memory_mb", self.admitted_details())
        error = self.refused(lambda: self.call(gpu=2))  # 2 x 384M = 768M > 512M
        self.assertIn("limit_memory_per_node", error.details())
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_the_slurm_policy_leaves_unset_memory_to_the_script(self):
        self.stub = self.serve(self.limited_admission(limits=AdmissionLimits(policy="slurm")))
        self.assertEqual(self.call(), 42)
        self.assertEqual(_mem(self.sbatch_calls()[0]["flags"]), [])
        self.assertNotIn("memory", self.recorded_options())
        self.assertNotIn("memory_mb", self.admitted_details())

    def test_memory_above_the_limit_is_refused_with_nothing_registered_or_sent(self):
        for memory in ("65537M", "65G", "1T"):
            with self.subTest(memory):
                error = self.refused(lambda memory=memory: self.call(memory=memory))
                self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
                self.assertIn("limit_memory_per_node", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        denied = [e for e in self.audit.events(event="execution.admit") if e.outcome == "denied"]
        self.assertEqual([e.reason for e in denied], ["limit_memory_per_node"] * 3)
        self.assertEqual({e.details["limit"] for e in denied}, {64 * 1024})

    def test_exactly_the_limit_is_admitted(self):
        self.assertEqual(self.call(memory="64G"), 42)
        self.assertEqual(_mem(self.sbatch_calls()[0]["flags"]), ["--mem=65536M"])

    def test_the_limit_also_bounds_the_platforms_derived_memory(self):
        # 2 GPUs x 40G = 80G per node, over 64G: an explicit lower memory= fits.
        self.with_memory_per_gpu(40 * 1024)
        error = self.refused(lambda: self.call(gpu=2))
        self.assertIn("limit_memory_per_node", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.call(gpu=2, memory="64G"), 42)

    def test_the_slurm_policy_leaves_memory_to_slurm(self):
        self.stub = self.serve(self.limited_admission(limits=AdmissionLimits(policy="slurm")))
        self.assertEqual(self.call(memory="1T"), 42)
        self.assertEqual(_mem(self.sbatch_calls()[0]["flags"]), ["--mem=1048576M"])

    def test_invalid_memory_is_refused_before_authorization(self):
        for memory in ("0", "lots", "512K"):
            with self.subTest(memory):
                error = self.refused(lambda memory=memory: self.call(memory=memory))
                self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertEqual(
                    dict(error.trailing_metadata())[ERROR_KIND_METADATA], "invalid_memory"
                )
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.audit.events(event="execution.admit"), [])


class DetachedMemoryTests(_Limited):
    """`.submit()` with memory: accepted, recorded and run with it."""

    def submit_sized(self, key, memory="16G"):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(lambda: 42), memory=memory),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key),
        )

    def test_detached_submission_runs_with_its_memory(self):
        status = self.submit_sized(uuid.uuid4().hex)
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertEqual(_mem(worker["flags"]), ["--mem=16384M"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")

    def test_detached_submission_without_memory_gets_the_bounded_worker_default(self):
        status = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(lambda: 42)),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=uuid.uuid4().hex),
        )
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertEqual(_mem(worker["flags"]), [f"--mem={WORKER_DEFAULT_MEMORY_MB}M"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")

    def test_the_same_key_with_another_memory_is_a_conflict(self):
        first = self.submit_sized("eval")
        self.idle()
        again = self.submit_sized("eval")
        self.assertEqual(again.execution_id, first.execution_id)
        conflict = self.refused(lambda: self.submit_sized("eval", memory="32G"))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        self.assertEqual(len(self.sbatch_calls()), 1)


# Memory with a selected partition (#198) -------------------------------------------

MEMORY_PARTITIONS = (
    # Its own memory per GPU, twice the Platform's 1024M.
    PartitionPolicy(
        "16gpus",
        dataclasses.replace(PLATFORM_SHAPE, max_gpus=16, max_nodes=2, memory_per_gpu_mb=2048),
        max_time="2:00:00",
    ),
    # No memory per GPU, though the Platform has one.
    PartitionPolicy("nomem", dataclasses.replace(PLATFORM_SHAPE, memory_per_gpu_mb=None)),
)


class PartitionMemoryTests(_PartitionMixin, _LimitsBase):
    """Memory per node follows the selected partition's shape, not the Platform's."""

    limits = dataclasses.replace(PARTITION_LIMITS, memory_per_node_mb=64 * 1024)

    def setUp(self):
        super().setUp()
        self.use_partitions(MEMORY_PARTITIONS)
        self.entitle("proj", "16gpus")
        self.entitle("proj", "nomem")
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def call(self, partition="", memory="", gpu=0):
        response = self.stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 42, (), {})),
                gpu=gpu,
                partition=partition,
                memory=memory,
            ),
            timeout=60,
            metadata=self.metadata(),
        )
        return cloudpickle.loads(response.result)

    def recorded_memory(self):
        [attempt] = self.attempts()[-1:]
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded.options.get("memory")

    def admit(self, request):
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        return self.admission.admit(user, self.project, request, execution_id=uuid.uuid4().hex)

    def test_the_selected_partitions_memory_per_gpu_is_derived_and_recorded(self):
        self.assertEqual(self.call(partition="16gpus", gpu=2), 42)
        self.assertEqual(_mem(self.sbatch_calls()[-1]["flags"]), ["--mem=4096M"])  # 2 x 2048M
        self.assertIsNone(self.recorded_memory())
        self.assertEqual(self.call(partition="16gpus", gpu=2, memory="8G"), 42)
        self.assertEqual(_mem(self.sbatch_calls()[-1]["flags"]), ["--mem=8192M"])
        self.assertEqual(
            self.recorded_memory(),
            ResolvedOption.requested("8G", default="4096M", default_source="partition"),
        )
        # The Platform's own default partition keeps the Platform's memory per GPU.
        self.assertEqual(self.call(gpu=2), 42)
        self.assertEqual(_mem(self.sbatch_calls()[-1]["flags"]), ["--mem=2048M"])

    def test_a_partition_without_memory_per_gpu_gets_the_bounded_worker_default(self):
        self.assertEqual(self.call(partition="nomem"), 42)
        self.assertEqual(
            _mem(self.sbatch_calls()[-1]["flags"]), [f"--mem={WORKER_DEFAULT_MEMORY_MB}M"]
        )
        self.assertEqual(
            self.recorded_memory(),
            ResolvedOption.defaulted(f"{WORKER_DEFAULT_MEMORY_MB}M", "worker"),
        )
        limits = dataclasses.replace(self.limits, memory_per_node_mb=512)
        self.stub = self.serve(self.limited_admission(limits=limits))
        error = self.refused(lambda: self.call(partition="nomem"))
        self.assertIn("limit_memory_per_node", error.details())
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_a_distributed_call_with_memory_fits_a_partition_without_memory_per_gpu(self):
        # Admission is driven directly: no distributed worker protocol is needed.
        admitted = self.admit(
            SubmissionRequest("execution", gpu=1, nodes=2, partition="nomem", memory="16G")
        )
        self.assertEqual(admitted.partition, "nomem")
        self.assertEqual(admitted.memory_mb, 16 * 1024)
        with self.assertRaises(AdmissionRefusedError) as caught:
            self.admit(SubmissionRequest("execution", gpu=1, nodes=2, partition="nomem"))
        self.assertEqual(caught.exception.reason, "shape_memory_unset")
