"""Per-call Slurm partition: `@nest.remote(partition=...)` and `ExecuteRequest.partition`.

The SDK validates the name at decoration and sends it with `.remote()` and
`.submit()` only to a Controller that lists `partition` in `GetCapabilities`. The
Controller refuses a malformed one (`invalid_partition`) before anything is
authorized. It admits only the Platform's default partition or one the operator
lists in `<prefix>PARTITIONS` (optionally limited to some Slurm accounts), sizes and
reserves the job with that partition's own values and passes it as the worker's
`--partition`. Unset, the Platform default applies and the request digest is
unchanged (#191).

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node, reusing the admission-limit, detached and service fixtures.
"""

import dataclasses
from typing import cast
from unittest import mock

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from test_admission_limits import _LimitsBase
from test_controller import controller_at_free_port
from test_detached import _Limited, payload
from test_registry_admission import _Base
from test_service_execution import _ServiceBase

import nest
from nest import execution as execution_module
from nest.admission import AdmissionRefusedError, RegistryAdmission, SubmissionRequest, digest
from nest.backends.slurm import SlurmBackend
from nest.client import ControllerFeatures, required_features
from nest.config import (
    PARTITION_MAX_LENGTH,
    AdmissionLimits,
    JobShapePolicy,
    LoginNode,
    PartitionProfile,
    PlatformProfile,
    check_call_partition,
    load_controller_config,
    partition_key,
)
from nest.controller import ExecutionService
from nest.db.executions import ResolvedOption, request_digest
from nest.errors import ERROR_KIND_METADATA, REQUEST_FEATURES, UnsupportedFeatureError
from nest.proto import execution_pb2
from nest.remote import Resources

WORKER_SCRIPT = "project/scripts/worker.sbatch"

INVALID = [
    "",
    "a,b",  # Slurm's multi-partition list: one partition only
    "gpu q",
    " gpu",
    "gpu\n",
    "-p",
    "--partition=gpu",
    "gpu;rm -rf /",
    "gpu$(id)",
    "gpu`id`",
    "gpu'",
    "gpu/../x",
    "gpü",
    "x" * (PARTITION_MAX_LENGTH + 1),
]


# SDK ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["16gpus", "h200_256gpu", "gpu-16.long", "x" * 64])
def test_partition_is_accepted_at_decoration(name):
    @nest.remote(gpu=8, partition=name)
    def fn():
        return 1

    assert fn.resources == Resources(gpu=8, partition=name)
    assert fn() == 1  # still local, no network


@pytest.mark.parametrize("name", INVALID)
def test_invalid_partition_is_refused_at_decoration(name):
    with pytest.raises(ValueError, match="partition"):
        nest.remote(partition=name)
    with pytest.raises(ValueError, match="partition"):
        check_call_partition(name)


@pytest.mark.parametrize("name", [16, b"gpu", ["gpu"], True])
def test_partition_of_another_type_is_refused(name):
    with pytest.raises(TypeError, match="partition"):
        nest.remote(partition=cast(str, name))
    with pytest.raises(TypeError, match="partition"):
        Resources(partition=cast(str, name))


def test_unset_partition_keeps_the_platform_default():
    @nest.remote(gpu=1)
    def fn():
        return 1

    assert fn.resources.partition is None


def _captured_submission(monkeypatch, remote_function, key=None):
    sent = []
    monkeypatch.setattr(
        execution_module,
        "_send_submission",
        lambda config, request, key, *a, **k: sent.append((request, key)),
    )
    monkeypatch.setattr(execution_module, "load_client_config", lambda: mock.Mock(address="x"))
    if key is None:
        remote_function.submit()
    else:
        remote_function.submit_with_key(key)
    [(request, used_key)] = sent
    return request, used_key


def test_submit_and_submit_with_key_carry_the_partition(monkeypatch):
    @nest.remote(gpu=8, nodes=2, partition="16gpus")
    def train():
        return 1

    request, _ = _captured_submission(monkeypatch, train)
    assert (request.gpu, request.nodes, request.partition) == (8, 2, "16gpus")
    request, key = _captured_submission(monkeypatch, train, key="train-1")
    assert (request.partition, key) == ("16gpus", "train-1")

    @nest.remote(gpu=1)
    def plain():
        return 1

    request, _ = _captured_submission(monkeypatch, plain)
    assert request.partition == ""


def test_the_partition_needs_the_partition_feature():
    assert "partition" in REQUEST_FEATURES
    assert required_features(execution_pb2.ExecuteRequest(partition="16gpus")) == ("partition",)
    assert required_features(execution_pb2.ExecuteRequest()) == ()


def test_a_controller_without_the_feature_refuses_before_anything_is_sent():
    stub = mock.Mock()
    stub.GetCapabilities.return_value = execution_pb2.Capabilities(
        features=["distributed", "walltime", "source"]
    )
    with pytest.raises(UnsupportedFeatureError) as caught:
        ControllerFeatures("ctl:443").require(stub, ("partition",), metadata=())
    assert caught.value.features == ("partition",)
    assert "partition=" in str(caught.value)
    assert "Nothing was submitted" in str(caught.value)


def test_the_controller_lists_the_feature():
    service = ExecutionService(mock.Mock(), executor="slurm")
    context = mock.Mock()
    context.invocation_metadata.return_value = ()
    with mock.patch.object(ExecutionService, "_authenticate", return_value=None):
        reply = service.GetCapabilities(execution_pb2.CapabilitiesRequest(), context)
    assert "partition" in reply.features


# Configuration ------------------------------------------------------------------

LEGACY = {
    "NEST_EXECUTOR": "slurm",
    "NEST_SLURM_HOST": "login.example",
    "NEST_SLURM_ACCOUNT": "proj",
    "NEST_SLURM_WORKDIR": "/work/nest",
    "NEST_SLURM_PARTITION": "dev",
    "NEST_SLURM_CPUS_PER_NODE": "32",
    "NEST_SLURM_MEMORY_PER_GPU": "100G",
    "NEST_SLURM_MAX_GPUS": "8",
    "NEST_SLURM_DISTRIBUTED_CPUS": "4",
}


def _profile(environ) -> PlatformProfile:
    config = load_controller_config(environ)
    assert config.default_platform is not None
    return config.platforms[config.default_platform]


def test_partitions_are_unset_by_default():
    profile = _profile(LEGACY)
    assert profile.partitions == ()
    assert profile.selectable_partition("dev") == PartitionProfile("dev", profile.shape)
    assert profile.selectable_partition("16gpus") is None


def test_listed_partitions_have_their_own_shape_and_accounts():
    profile = _profile(
        {
            **LEGACY,
            "NEST_SLURM_PARTITIONS": "16gpus, gpu-16.long",
            "NEST_SLURM_PARTITION_16GPUS_CPUS_PER_NODE": "104",
            "NEST_SLURM_PARTITION_16GPUS_MEMORY_PER_GPU": "200G",
            "NEST_SLURM_PARTITION_16GPUS_MAX_GPUS": "16",
            "NEST_SLURM_PARTITION_16GPUS_MAX_NODES": "2",
            "NEST_SLURM_PARTITION_16GPUS_ACCOUNTS": "proj,proj, other",
        }
    )
    big, long = profile.partitions
    assert big == PartitionProfile(
        "16gpus",
        dataclasses.replace(
            profile.shape, cpus_per_node=104, memory_per_gpu_mb=204800, max_gpus=16, max_nodes=2
        ),
        ("proj", "other"),
    )
    # Nothing is inherited from the default partition's hardware ...
    assert (long.shape.cpus_per_node, long.shape.memory_per_gpu_mb, long.shape.max_gpus) == (
        None,
        None,
        None,
    )
    # ... but the Platform-wide values are kept.
    assert long.shape.distributed_cpus == 4
    assert long.accounts == () and long.permits_account("anything")
    assert big.permits_account("proj") and not big.permits_account("spare")
    assert profile.selectable_partition("gpu-16.long") is long
    config = load_controller_config({**LEGACY, "NEST_SLURM_PARTITIONS": "16gpus"})
    summary = cast(dict, config.summary()["platforms"])["default"]["partitions"]
    assert summary["16gpus"]["accounts"] == []


def test_partition_key():
    assert partition_key("gpu-16.long") == "GPU_16_LONG"
    assert partition_key("16gpus") == "16GPUS"


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"NEST_SLURM_PARTITIONS": " , "}, "must list partition names"),
        ({"NEST_SLURM_PARTITIONS": "gpu q"}, "unsupported partition name"),
        ({"NEST_SLURM_PARTITIONS": "-x"}, "unsupported partition name"),
        ({"NEST_SLURM_PARTITIONS": "dev"}, "already NEST_SLURM_PARTITION"),
        ({"NEST_SLURM_PARTITIONS": "gpu-a,gpu.a"}, "would share"),
        ({"NEST_SLURM_PARTITIONS": "big,big"}, "would share"),
        (
            {"NEST_SLURM_PARTITIONS": "big", "NEST_SLURM_PARTITION_BIG_MEMORY_PER_GPU": "lots"},
            "Slurm memory size",
        ),
        (
            {"NEST_SLURM_PARTITIONS": "big", "NEST_SLURM_PARTITION_BIG_MAX_GPUS": "0"},
            "NEST_SLURM_PARTITION_BIG_MAX_GPUS",
        ),
        (
            {"NEST_SLURM_PARTITIONS": "big", "NEST_SLURM_PARTITION_BIG_ACCOUNTS": "a b"},
            "ACCOUNTS",
        ),
        (
            {"NEST_SLURM_PARTITIONS": "big", "NEST_SLURM_PARTITION_BIG_CPUS_PER_NODE": "2"},
            "DISTRIBUTED_CPUS",
        ),
        (
            {
                "NEST_SLURM_PARTITIONS": "big",
                "NEST_SLURM_DISTRIBUTED_CPUS": "1",
                "NEST_SLURM_PARTITION_BIG_CPUS_PER_NODE": "2",
            },
            "ENV_BUILD_CPUS",
        ),
        (
            {
                "NEST_SLURM_PARTITIONS": "big",
                "NEST_SLURM_ENV_BUILD_GPUS": "1",
                "NEST_SLURM_PARTITION_BIG_MAX_GPUS": "1",
                "NEST_SLURM_MAX_GPUS": "8",
            },
            None,  # 1 build GPU fits a 1-GPU cap
        ),
        (
            {
                "NEST_SLURM_PARTITIONS": "cpu",
                "NEST_SLURM_ENV_BUILD_GPUS": "1",
                "NEST_SLURM_PARTITION_CPU_MAX_GPUS": "1",
                "NEST_SLURM_PARTITION_CPU_CPUS_PER_NODE": "4",
            },
            None,
        ),
    ],
)
def test_invalid_partition_settings_fail_at_startup(settings, message):
    environ = {**LEGACY, **settings}
    if message is None:
        _profile(environ)
        return
    with pytest.raises(Exception, match=message):
        load_controller_config(environ)


def test_the_build_partition_lifts_the_build_checks():
    profile = _profile(
        {
            **LEGACY,
            "NEST_SLURM_DISTRIBUTED_CPUS": "1",
            "NEST_SLURM_ENV_BUILD_PARTITION": "cpu",
            "NEST_SLURM_PARTITIONS": "tiny",
            "NEST_SLURM_PARTITION_TINY_CPUS_PER_NODE": "2",
        }
    )
    [tiny] = profile.partitions
    assert tiny.shape.env_build_partition == "cpu"


PLATFORMS = {
    "NEST_EXECUTOR": "slurm",
    "NEST_PLATFORMS": "nano,lab",
    "NEST_PLATFORM_NANO_LOGIN_NODES": "login.nano",
    "NEST_PLATFORM_NANO_ACCOUNT": "proj",
    "NEST_PLATFORM_NANO_WORKDIR": "/work/nest",
    "NEST_PLATFORM_NANO_PARTITION": "h200_256gpu",
    "NEST_PLATFORM_NANO_PARTITIONS": "16gpus",
    "NEST_PLATFORM_NANO_PARTITION_16GPUS_MAX_GPUS": "16",
    "NEST_PLATFORM_LAB_LOGIN_NODES": "login.lab",
    "NEST_PLATFORM_LAB_ACCOUNT": "lab",
    "NEST_PLATFORM_LAB_WORKDIR": "/home/nest",
    "NEST_PLATFORM_LAB_PARTITION": "gpu",
}


def test_two_contrasting_platform_profiles():
    config = load_controller_config(PLATFORMS)
    nano, lab = config.platforms["nano"], config.platforms["lab"]
    selected = nano.selectable_partition("16gpus")
    assert selected is not None and selected.shape.max_gpus == 16
    assert lab.selectable_partition("16gpus") is None
    assert lab.selectable_partition("gpu") == PartitionProfile("gpu", lab.shape)
    assert nano.selectable_partition("gpu") is None


@pytest.mark.parametrize(
    "name",
    [
        "NEST_PLATFORM_LAB_PARTITION_16GPUS_MAX_GPUS",  # not listed for lab
        "NEST_PLATFORM_NANO_PARTITION_OTHER_MAX_GPUS",  # not a listed partition
        "NEST_PLATFORM_NANO_PARTITION_16GPUS_QOS",  # not a partition field
    ],
)
def test_strict_names_accept_partition_settings_only_for_listed_partitions(name):
    with pytest.raises(Exception, match=name):
        load_controller_config({**PLATFORMS, name: "4"})


# Admission resolution, without a database -----------------------------------------


def _admission(profile: PlatformProfile) -> RegistryAdmission:
    admission = object.__new__(RegistryAdmission)
    admission.profile = profile
    return admission


NANO = PlatformProfile(
    "nano",
    "A",
    (LoginNode("login.nano"),),
    "proj",
    partition="h200_256gpu",
    shape=JobShapePolicy(max_gpus=8),
    partitions=(
        PartitionProfile("16gpus", JobShapePolicy(max_gpus=16), ("proj",)),
        PartitionProfile("cpu", JobShapePolicy(cpus_per_node=8)),
    ),
)
LAB = PlatformProfile("lab", "A", (LoginNode("login.lab"),), "lab", partition="gpu")


@pytest.mark.parametrize(
    ("profile", "requested", "account", "expected"),
    [
        (NANO, None, "proj", ("h200_256gpu", 8)),
        (NANO, "h200_256gpu", "spare", ("h200_256gpu", 8)),
        (NANO, "16gpus", "proj", ("16gpus", 16)),
        (NANO, "cpu", "spare", ("cpu", None)),
        (LAB, None, "lab", ("gpu", None)),
        (LAB, "gpu", "lab", ("gpu", None)),
    ],
)
def test_resolution_on_two_profiles(profile, requested, account, expected):
    request = SubmissionRequest("execution", partition=requested)
    selected = _admission(profile)._partition(request, None, account)
    assert (selected.name, selected.shape.max_gpus) == expected


@pytest.mark.parametrize(
    ("profile", "requested", "account"),
    [
        (NANO, "16gpus", "spare"),  # limited to proj
        (NANO, "gpu", "proj"),  # LAB's, not NANO's
        (LAB, "16gpus", "lab"),  # NANO's, not LAB's
        (LAB, "h200_256gpu", "lab"),
        (NANO, "16GPUS", "proj"),  # names are exact
    ],
)
def test_unpermitted_partitions_are_refused(profile, requested, account):
    request = SubmissionRequest("execution", partition=requested)
    with pytest.raises(AdmissionRefusedError) as caught:
        _admission(profile)._partition(request, None, account)
    assert caught.value.reason == "partition_not_permitted"
    assert caught.value.code == grpc.StatusCode.PERMISSION_DENIED
    assert "nothing was submitted" in str(caught.value)
    assert "other partition" in str(caught.value)


def test_a_service_principal_keeps_the_default_partition():
    admission = _admission(NANO)
    service = mock.Mock()
    with pytest.raises(AdmissionRefusedError) as caught:
        admission._partition(SubmissionRequest("execution", partition="cpu"), service, "proj")
    assert caught.value.reason == "service_partition_not_permitted"
    assert caught.value.code == grpc.StatusCode.PERMISSION_DENIED
    for requested in (None, "h200_256gpu"):
        selected = admission._partition(
            SubmissionRequest("execution", partition=requested), service, "proj"
        )
        assert selected.name == "h200_256gpu"


# Controller without the registry (legacy Slurm path), end to end ------------------


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def start(monkeypatch, hpc):
    from contextlib import ExitStack

    with ExitStack() as stack:

        def run(**settings):
            _, stub, address = stack.enter_context(
                controller_at_free_port(**{**hpc.controller_settings(), **settings})
            )
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


def _call(partition: str) -> execution_pb2.ExecuteRequest:
    return execution_pb2.ExecuteRequest(
        payload=cloudpickle.dumps((lambda: 1, (), {})), partition=partition
    )


def test_the_legacy_path_refuses_a_partition_and_keeps_its_default(start, hpc):
    stub = start(NEST_SLURM_PARTITION="dev")
    with pytest.raises(grpc.RpcError) as caught:
        stub.Execute(_call("dev"), timeout=30)
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "partition_unavailable"
    assert hpc.calls("sbatch") == []

    @nest.remote()
    def quick():
        return "quick"

    assert quick.remote() == "quick"
    [worker] = [c for c in hpc.calls("sbatch") if c["script"] == WORKER_SCRIPT]
    assert "--partition=dev" in worker["flags"]


@pytest.mark.parametrize("partition", ["a,b", "-p", "gpu q", "--partition=x", "x;id"])
def test_controller_refuses_an_invalid_partition_before_anything_is_sent(start, hpc, partition):
    stub = start()
    with pytest.raises(grpc.RpcError) as caught:
        stub.Execute(_call(partition), timeout=30)
    error = cast(grpc.Call, caught.value)
    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "invalid_partition"
    assert "nothing was submitted" in (error.details() or "")
    assert hpc.calls("sbatch") == []


# Request digest and compatibility ---------------------------------------------------


def _submission(request: execution_pb2.ExecuteRequest, *, detached=False) -> SubmissionRequest:
    service = ExecutionService(mock.Mock(), executor="slurm")
    context = mock.Mock()
    context.invocation_metadata.return_value = ()
    return service._execution_submission(request, context, detached=detached)


def test_digest_of_a_call_without_partition_is_unchanged():
    request = execution_pb2.ExecuteRequest(payload=b"payload", gpu=1, cpu=2)
    options = _submission(request).requested_options()
    assert options == {"gpu": 1, "cpu": 2, "source_digest": digest(b"payload")}
    # The digest pinned before ExecuteRequest.time and .partition existed.
    assert (
        request_digest("execution", options).hex()
        == "583ce3d887fcc9765651665a1c0335d9f66b60f9ce4e488fa68883457d309c2f"
    )


def test_partition_is_part_of_the_digest_only_when_set():
    for detached in (False, True):
        chosen = _submission(
            execution_pb2.ExecuteRequest(payload=b"p", partition="16gpus"), detached=detached
        )
        default = _submission(execution_pb2.ExecuteRequest(payload=b"p"), detached=detached)
        assert chosen.partition == "16gpus" and default.partition is None
        assert chosen.requested_options()["partition"] == "16gpus"
        assert "partition" not in default.requested_options()
        assert request_digest("execution", chosen.requested_options()) != request_digest(
            "execution", default.requested_options()
        )


def test_an_older_controller_would_ignore_the_field():
    """Why the SDK asks GetCapabilities first: a Controller compiled before field 8
    parses the request and drops the partition."""
    proto = descriptor_pb2.FileDescriptorProto()  # ty: ignore[missing-attribute]
    execution_pb2.DESCRIPTOR.CopyToProto(proto)
    old = next(m for m in proto.message_type if m.name == "ExecuteRequest")
    kept = [f for f in old.field if f.number != 8]
    del old.field[:]
    old.field.extend(kept)
    pool = descriptor_pool.DescriptorPool()  # ty: ignore[possibly-missing-implicit-call]
    pool.Add(proto)
    cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("nest.ExecuteRequest"))
    sent = execution_pb2.ExecuteRequest(payload=b"p", gpu=8, partition="16gpus")
    parsed = cls.FromString(sent.SerializeToString())
    assert (parsed.payload, parsed.gpu) == (b"p", 8)
    assert not hasattr(parsed, "partition")


# Registry-backed Controller ---------------------------------------------------------

BIG = PartitionProfile(
    "16gpus", JobShapePolicy(max_gpus=16, memory_per_gpu_mb=2048, cpus_per_node=64), ("proj",)
)
SMALL = PartitionProfile("cpu-short", JobShapePolicy(cpus_per_node=4, max_gpus=1))
SPARE_ONLY = PartitionProfile("spare-only", JobShapePolicy(), ("spare",))
DEFAULT_SHAPE = JobShapePolicy(max_gpus=8, memory_per_gpu_mb=1024)


class _Partitioned(_Base):
    """Platform `nano` with default partition `dev` (8 GPUs at most) and three
    selectable partitions: `16gpus` (for account `proj`), `cpu-short` (any
    account) and `spare-only` (account `spare`, which `alpha` does not default to)."""

    partitions = (BIG, SMALL, SPARE_ONLY)
    platform_shape = DEFAULT_SHAPE
    limits: AdmissionLimits

    def setUp(self):
        super().setUp()
        self.profile = dataclasses.replace(
            self.profile, shape=self.platform_shape, partitions=self.partitions
        )
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, shape=self.platform_shape)
        )
        self.stub = self.serve(self.limited_admission())

    def limited_admission(self, db=None, limits=None) -> RegistryAdmission:
        return RegistryAdmission(
            db or self.db,
            self.backend,
            self.profile,
            self.platform_id,
            audit=self.audit,
            limits=limits or self.limits,
        )


class RegistryPartitionTests(_Partitioned, _LimitsBase):
    limits = AdmissionLimits(active_per_user=10, environment_builds=2)

    def call(self, partition="", func=lambda: 42, rpc="Execute", **fields):
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((func, (), {})), partition=partition, **fields
        )
        response = getattr(self.stub, rpc)(request, timeout=60, metadata=self.metadata())
        return cloudpickle.loads(response.result)

    def workers(self):
        return [c for c in self.sbatch_calls() if c["script"] == WORKER_SCRIPT]

    def latest(self):
        [attempt] = self.attempts()[-1:]
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded, self.registry.reservation(attempt["id"])

    def admitted(self):
        return [e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"]

    def test_unset_partition_uses_the_platform_default(self):
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertIn("--partition=dev", worker["flags"])
        self.assertIn("--mem=1024M", worker["flags"])
        recorded, _ = self.latest()
        self.assertEqual(recorded.options["partition"], ResolvedOption.defaulted("dev", "platform"))
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("partition", execution["requested_options"])
        [event] = self.admitted()
        self.assertEqual(
            (event.details["partition"], event.details["partition_origin"]), ("dev", "platform")
        )

    def test_a_permitted_partition_is_recorded_reserved_and_passed_to_sbatch(self):
        self.assertEqual(self.call("16gpus", gpu=12), 42)
        [worker] = self.workers()
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertNotIn("--partition=dev", worker["flags"])
        # The selected partition's memory per GPU, not the default's.
        self.assertIn(f"--mem={12 * 2048}M", worker["flags"])
        recorded, reservation = self.latest()
        assert reservation is not None
        self.assertEqual(reservation["gpu"], 12)
        self.assertEqual(
            recorded.options["partition"],
            ResolvedOption.requested("16gpus", default="dev", default_source="platform"),
        )
        # Nothing else changed: same account and Platform.
        self.assertEqual(recorded.slurm_account, "proj")
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertEqual(execution["requested_options"]["partition"], "16gpus")
        [event] = self.admitted()
        self.assertEqual(
            (event.details["partition"], event.details["partition_origin"]),
            ("16gpus", "explicit"),
        )
        self.assertEqual(event.details["account"], "proj")

    def test_naming_the_default_partition_is_permitted(self):
        self.assertEqual(self.call("dev"), 42)
        self.assertIn("--partition=dev", self.workers()[0]["flags"])

    def assert_refused(self, error, code, kind):
        self.assertEqual(error.code(), code)
        self.assertIn(kind, error.details() or "")
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])

    def test_unknown_and_unentitled_partitions_are_refused_with_nothing_sent(self):
        for partition in ("gpu", "h200_256gpu", "16GPUS", "spare-only"):
            with self.subTest(partition):
                error = self.refused(lambda partition=partition: self.call(partition))
                self.assert_refused(
                    error, grpc.StatusCode.PERMISSION_DENIED, "partition_not_permitted"
                )
        denied = [e for e in self.audit.events(event="execution.admit") if e.outcome == "denied"]
        self.assertEqual({e.reason for e in denied}, {"partition_not_permitted"})
        [entitlement] = [e for e in denied if e.details["partition"] == "spare-only"]
        self.assertEqual(entitlement.details["account"], "proj")

    def test_the_selected_partitions_shape_is_checked(self):
        # 12 GPUs exceed the default partition's 8 but fit 16gpus.
        error = self.refused(lambda: self.call(gpu=12))
        self.assert_refused(error, grpc.StatusCode.INVALID_ARGUMENT, "shape_gpus")
        error = self.refused(lambda: self.call("cpu-short", gpu=2))
        self.assert_refused(error, grpc.StatusCode.INVALID_ARGUMENT, "shape_gpus")
        error = self.refused(lambda: self.call("cpu-short", cpu=8))
        self.assert_refused(error, grpc.StatusCode.INVALID_ARGUMENT, "shape_cpus_per_node")
        error = self.refused(lambda: self.call("16gpus", gpu=17))
        self.assert_refused(error, grpc.StatusCode.INVALID_ARGUMENT, "shape_gpus")

    def test_a_partition_without_memory_per_gpu_refuses_distributed_calls(self):
        error = self.refused(
            lambda: self.call("cpu-short", gpu=1, nodes=2, rpc="ExecuteDistributed")
        )
        self.assert_refused(error, grpc.StatusCode.FAILED_PRECONDITION, "shape_memory_unset")

    def test_a_distributed_call_runs_on_the_selected_partition(self):
        def ranks():
            import os

            return os.environ["WORLD_SIZE"]

        self.assertEqual(
            self.call("16gpus", func=ranks, gpu=2, nodes=2, rpc="ExecuteDistributed"), "4"
        )
        [worker] = self.workers()
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertIn("--nodes=2", worker["flags"])
        self.assertIn(f"--mem={2 * 2048}M", worker["flags"])

    def test_admission_limits_still_apply(self):
        self.stub = self.serve(self.limited_admission(limits=AdmissionLimits(gpu_per_request=4)))
        error = self.refused(lambda: self.call("16gpus", gpu=12))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("limit_gpu_per_request", error.details() or "")
        self.assert_nothing_sent()

    def test_environment_build_override_is_kept(self):
        self.profile = dataclasses.replace(
            self.profile,
            shape=dataclasses.replace(DEFAULT_SHAPE, env_build_partition="cpu"),
            partitions=tuple(
                dataclasses.replace(
                    p, shape=dataclasses.replace(p.shape, env_build_partition="cpu")
                )
                for p in self.partitions
            ),
        )
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, shape=self.profile.shape)
        )
        self.stub = self.serve(self.limited_admission())
        for partition, build_partition in (("16gpus", "cpu"), ("", "cpu")):
            with self.subTest(partition or "default"):
                self.hpc_reset()
                request = self._environment_call(partition)
                response = self.stub.Execute(request, timeout=60, metadata=self.metadata())
                self.assertEqual(cloudpickle.loads(response.result), 42)
                [build] = [c for c in self.sbatch_calls() if c["script"] != WORKER_SCRIPT][-1:]
                self.assertIn(f"--partition={build_partition}", build["flags"])
                [worker] = self.workers()[-1:]
                self.assertIn(f"--partition={partition or 'dev'}", worker["flags"])

    def test_environment_build_runs_on_the_selected_partition_without_override(self):
        response = self.stub.Execute(
            self._environment_call("16gpus"), timeout=60, metadata=self.metadata()
        )
        self.assertEqual(cloudpickle.loads(response.result), 42)
        build, worker = self.sbatch_calls()
        self.assertIn("--partition=16gpus", build["flags"])
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertIn("--account=proj", build["flags"])

    def hpc_reset(self):
        pass  # sbatch calls accumulate; each subtest reads the last ones

    @staticmethod
    def _environment_call(partition):
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})), partition=partition
        )
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(
                pyproject_toml=b'[project]\nname = "demo"\nversion = "0"\n'
                b'requires-python = ">=3.10"\n',
                uv_lock=b"version = 1\n",
            )
        )
        return request


class UnconfiguredPartitionTests(_LimitsBase):
    """The same Controller without `<prefix>PARTITIONS`: only the default partition."""

    def test_only_the_default_partition_is_permitted(self):
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})), partition="16gpus"
        )
        error = self.refused(
            lambda: self.stub.Execute(request, timeout=60, metadata=self.metadata())
        )
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("partition_not_permitted", error.details() or "")
        self.assert_nothing_sent()
        request.partition = "dev"
        response = self.stub.Execute(request, timeout=60, metadata=self.metadata())
        self.assertEqual(cloudpickle.loads(response.result), 42)


class DetachedPartitionTests(_Partitioned, _Limited):
    def submit_call(self, key, partition="16gpus", gpu=2):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(lambda: 42), partition=partition, gpu=gpu),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key),
        )

    def test_detached_submission_runs_on_its_partition(self):
        status = self.submit_call("train-16")
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")
        # The record a restarted Controller reads back: requested and resolved.
        [attempt] = self.attempts()
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        self.assertEqual(
            recorded.options["partition"],
            ResolvedOption.requested("16gpus", default="dev", default_source="platform"),
        )

    def test_the_same_key_with_another_partition_is_a_conflict(self):
        first = self.submit_call("train")
        self.idle()
        self.assertEqual(self.submit_call("train").execution_id, first.execution_id)
        conflict = self.refused(lambda: self.submit_call("train", partition="cpu-short", gpu=1))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        conflict = self.refused(lambda: self.submit_call("train", partition=""))
        self.assertIn("idempotency_conflict", conflict.details())
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_an_unpermitted_partition_is_refused_before_acceptance(self):
        refused = self.refused(lambda: self.submit_call("nope", partition="spare-only"))
        self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("partition_not_permitted", refused.details())
        self.assertEqual(self.attempts(), [])
        self.assertEqual(self.sbatch_calls(), [])


class ServicePartitionTests(_Partitioned, _ServiceBase):
    def test_a_service_principal_cannot_select_another_partition(self):
        for partition in ("16gpus", "cpu-short"):
            with self.subTest(partition):
                error = self.refused(lambda partition=partition: self.run_ci(partition=partition))
                self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
                self.assertIn("service_partition_not_permitted", error.details() or "")
                self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        [row, *_] = [r for r in self.audit_rows("execution.admit") if r["outcome"] == "denied"]
        self.assertEqual(row["reason"], "service_partition_not_permitted")
        self.assert_service_actor(row)

    def test_a_service_principal_runs_on_the_default_partition(self):
        self.assertEqual(self.run_ci(), 42)
        self.assertEqual(self.run_ci(partition="dev"), 42)
        for worker in self.sbatch_calls():
            self.assertIn("--partition=dev", worker["flags"])

    def run_ci(self, func=lambda: 42, token=None, project=None, partition="", **extra):
        response = self.stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((func, (), {})), partition=partition
            ),
            timeout=60,
            metadata=self.metadata(token or self.svc, project, **extra),
        )
        return cloudpickle.loads(response.result)
