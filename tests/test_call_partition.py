"""Per-call Slurm partition selection: `@nest.remote(partition=...)` (#191, E04/D08).

The SDK checks the name's syntax at decoration and sends it as
`ExecuteRequest.partition` only to a Controller that lists the `partition`
capability. The Controller refuses a malformed name (`invalid_partition`) before
anything is authorized, refuses any partition without the Execution Registry
(`partition_unavailable`), and admits one only when it is the Platform's default or a
partition listed in `<prefix>PARTITIONS` that the Project's resolved Slurm account is
entitled to (migration 0028), with a call shape and time limit that fit it. Unset, the
Platform default applies and the request digest is unchanged.

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node. No real Slurm job runs.
"""

import dataclasses
import uuid
from contextlib import ExitStack
from typing import cast
from unittest import mock

import cloudpickle
import grpc
import psycopg
import pytest
from fake_hpc import FakeHpc
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from postgres_fixture import connect
from test_admission_limits import _LimitsBase
from test_controller import controller_at_free_port
from test_detached import _Limited, payload
from test_service_execution import _ServiceBase

import nest
from nest import execution as execution_module
from nest.admission import AdmissionRefusedError, SubmissionRequest, digest
from nest.authz import AdminService, Principal
from nest.backends.slurm import SlurmBackend
from nest.client import ControllerFeatures, build_request, required_features
from nest.config import (
    AdmissionLimits,
    ConfigError,
    JobShapePolicy,
    PartitionPolicy,
    PlatformProfile,
    check_call_partition,
    load_controller_config,
    partition_setting_key,
)
from nest.controller import ExecutionService
from nest.db import ExecutionRegistry, SlurmAccountStore
from nest.db.executions import ResolvedOption, request_digest
from nest.errors import ERROR_KIND_METADATA, REQUEST_FEATURES, UnsupportedFeatureError
from nest.proto import execution_pb2
from nest.remote import Resources

WORKER_SCRIPT = "project/scripts/worker.sbatch"
BUILD_SCRIPT = "project/scripts/environment-smoke.sbatch"

INVALID_NAMES = [
    "",
    " 16gpus",
    "16gpus ",
    "-x",
    "--partition=x",
    "a,b",
    "a b",
    "a;b",
    "dev --account=other",
    "$(id)",
    "a\nb",
    "ｇｐｕ",  # full-width letters: not ASCII
    "x" * 65,
]


# SDK ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["16gpus", "gpu", "h200_256gpu", "cpu-long", "a.b", "x" * 64])
def test_partition_is_accepted_at_decoration(name):
    @nest.remote(gpu=8, partition=name)
    def train():
        return 1

    assert train.resources == Resources(gpu=8, partition=name)
    assert train() == 1  # still local: nothing is sent at decoration or local call


@pytest.mark.parametrize("name", INVALID_NAMES)
def test_invalid_partition_is_refused_at_decoration(name):
    with pytest.raises(ValueError, match="partition"):
        nest.remote(partition=name)
    with pytest.raises(ValueError, match="partition"):
        check_call_partition(name)


@pytest.mark.parametrize("given", [16, b"gpu", ["gpu"], True])
def test_partition_of_another_type_is_refused(given):
    with pytest.raises(TypeError, match="partition"):
        nest.remote(partition=cast(str, given))


def test_unset_partition_sends_nothing_new():
    @nest.remote(gpu=1)
    def fn():
        return 1

    assert fn.resources.partition is None
    request = build_request(fn.func, fn.resources, None, (), {})
    assert request.partition == ""
    assert "partition" not in required_features(request)


def test_request_carries_the_partition_and_needs_the_capability():
    @nest.remote(gpu=8, partition="16gpus")
    def train():
        return 1

    request = build_request(train.func, train.resources, None, (), {})
    assert request.partition == "16gpus"
    assert required_features(request) == ("partition",)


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
    @nest.remote(gpu=8, partition="16gpus")
    def train():
        return 1

    request, _ = _captured_submission(monkeypatch, train)
    assert (request.gpu, request.partition) == (8, "16gpus")
    request, key = _captured_submission(monkeypatch, train, key="train-2026-12-08")
    assert (request.partition, key) == ("16gpus", "train-2026-12-08")


def test_an_older_controller_without_the_capability_is_refused_before_sending():
    stub = mock.Mock()
    stub.GetCapabilities.return_value = execution_pb2.Capabilities(
        features=["distributed", "walltime", "source"]
    )
    with pytest.raises(UnsupportedFeatureError) as caught:
        ControllerFeatures("old:443").require(stub, ("partition",), metadata=())
    assert caught.value.features == ("partition",)
    assert "partition=" in str(caught.value)
    assert "Nothing was submitted" in str(caught.value)
    stub.Execute.assert_not_called()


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
    # The digest recorded before ExecuteRequest.time and .partition existed.
    assert (
        request_digest("execution", options).hex()
        == "583ce3d887fcc9765651665a1c0335d9f66b60f9ce4e488fa68883457d309c2f"
    )


def test_partition_is_part_of_the_digest_only_when_set():
    chosen = _submission(execution_pb2.ExecuteRequest(payload=b"p", partition="16gpus"))
    unset = _submission(execution_pb2.ExecuteRequest(payload=b"p"))
    assert chosen.partition == "16gpus" and unset.partition is None
    assert chosen.requested_options()["partition"] == "16gpus"
    assert "partition" not in unset.requested_options()
    other = _submission(execution_pb2.ExecuteRequest(payload=b"p", partition="dev"))
    digests = {request_digest("execution", s.requested_options()) for s in (chosen, unset, other)}
    assert len(digests) == 3


def _old_execute_request_class():
    """`ExecuteRequest` as a Controller before field 9 compiled it."""
    proto = descriptor_pb2.FileDescriptorProto()  # ty: ignore[missing-attribute]
    execution_pb2.DESCRIPTOR.CopyToProto(proto)
    old = next(m for m in proto.message_type if m.name == "ExecuteRequest")
    kept = [f for f in old.field if f.number != 9]
    del old.field[:]
    old.field.extend(kept)
    pool = descriptor_pool.DescriptorPool()  # ty: ignore[possibly-missing-implicit-call]
    pool.Add(proto)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("nest.ExecuteRequest"))


def test_an_older_controller_would_drop_the_field_so_the_sdk_gates_it():
    """Why the capability exists: a Controller older than field 9 parses the request
    and drops the partition, which would run the job on its default partition."""
    sent = execution_pb2.ExecuteRequest(payload=b"p", gpu=8, partition="16gpus")
    old = _old_execute_request_class().FromString(sent.SerializeToString())
    assert (old.payload, old.gpu) == (b"p", 8)
    assert not hasattr(old, "partition")
    assert required_features(sent) == ("partition",)


# Configuration ------------------------------------------------------------------------


def _two_platforms(**extra):
    """Two contrasting Platforms: `big` lists two partitions with their own shapes,
    `small` lists none."""
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_PLATFORMS": "big, small",
        "NEST_PLATFORM_BIG_LOGIN_NODES": "big-login",
        "NEST_PLATFORM_BIG_ACCOUNT": "lab",
        "NEST_PLATFORM_BIG_WORKDIR": "/work/nest",
        "NEST_PLATFORM_BIG_PARTITION": "8gpus",
        "NEST_PLATFORM_BIG_MAX_GPUS": "8",
        "NEST_PLATFORM_BIG_CPUS_PER_NODE": "112",
        "NEST_PLATFORM_BIG_PARTITIONS": "16gpus, cpu-long",
        "NEST_PLATFORM_BIG_PARTITION_16GPUS_MAX_GPUS": "16",
        "NEST_PLATFORM_BIG_PARTITION_16GPUS_MEMORY_PER_GPU": "200G",
        "NEST_PLATFORM_BIG_PARTITION_CPU_LONG_MAX_TIME": "7-00:00:00",
        "NEST_PLATFORM_BIG_PARTITION_CPU_LONG_CPUS_PER_NODE": "64",
        "NEST_PLATFORM_SMALL_LOGIN_NODES": "small-login",
        "NEST_PLATFORM_SMALL_ACCOUNT": "lab",
        "NEST_PLATFORM_SMALL_WORKDIR": "/home/nest",
        "NEST_PLATFORM_SMALL_PARTITION": "gpu",
        **extra,
    }


def _problems(settings) -> str:
    with pytest.raises(ConfigError) as caught:
        load_controller_config(settings)
    return str(caught.value)


def test_two_contrasting_platforms():
    config = load_controller_config(_two_platforms())
    big, small = config.platforms["big"], config.platforms["small"]
    assert [p.name for p in big.partitions] == ["16gpus", "cpu-long"]
    sixteen = big.partition_policy("16gpus")
    long = big.partition_policy("cpu-long")
    assert sixteen is not None and long is not None
    assert (sixteen.shape.max_gpus, sixteen.shape.memory_per_gpu_mb) == (16, 200 * 1024)
    assert sixteen.shape.cpus_per_node == 112  # inherited from the Platform
    assert sixteen.max_time is None
    assert (long.shape.max_gpus, long.shape.cpus_per_node) == (8, 64)
    assert (long.max_time, long.max_time_seconds) == ("7-00:00:00", 7 * 86_400)
    # The default partition is always selectable, with the Platform's own shape.
    assert big.partition_policy("8gpus") == PartitionPolicy("8gpus", big.shape)
    assert big.partition_policy("gpu") is None
    # The other Platform lists none: only its own default is selectable.
    assert small.partitions == ()
    assert small.partition_policy("gpu") == PartitionPolicy("gpu", small.shape)
    assert small.partition_policy("16gpus") is None
    platforms = cast(dict, config.summary()["platforms"])
    summary = platforms["big"]["partitions"]
    assert [p["name"] for p in summary] == ["16gpus", "cpu-long"]


def test_legacy_settings_list_partitions_too():
    config = load_controller_config(
        {
            "NEST_EXECUTOR": "slurm",
            "NEST_SLURM_HOST": "hpc",
            "NEST_SLURM_ACCOUNT": "acct",
            "NEST_SLURM_WORKDIR": "/work/nest",
            "NEST_SLURM_PARTITION": "dev",
            "NEST_SLURM_PARTITIONS": "16gpus",
            "NEST_SLURM_PARTITION_16GPUS_MAX_NODES": "4",
        }
    )
    assert config.provider is not None
    [policy] = config.provider.partitions
    assert (policy.name, policy.shape.max_nodes) == ("16gpus", 4)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"NEST_PLATFORM_BIG_PARTITIONS": "8gpus"}, "lists the default partition"),
        ({"NEST_PLATFORM_BIG_PARTITIONS": "gpu, auto"}, "reserves for automatic placement"),
        ({"NEST_PLATFORM_BIG_PARTITIONS": "a-b, a.b"}, "would both be"),
        ({"NEST_PLATFORM_BIG_PARTITIONS": "gpu, gpu"}, "lists 'gpu' twice"),
        ({"NEST_PLATFORM_BIG_PARTITIONS": "a;b"}, "must list Slurm partition names"),
        ({"NEST_PLATFORM_BIG_PARTITIONS": "-x"}, "must list Slurm partition names"),
        ({"NEST_PLATFORM_BIG_PARTITION_16GPU_MAX_GPUS": "16"}, "match no partition"),
        ({"NEST_PLATFORM_BIG_PARTITION_16GPUS_MAX_CPUS": "16"}, "match no partition"),
        ({"NEST_PLATFORM_BIG_PARTITION_CPU_LONG_MAX_TIME": "UNLIMITED"}, "MAX_TIME must"),
        ({"NEST_PLATFORM_BIG_PARTITION_16GPUS_MEMORY_PER_GPU": "lots"}, "MEMORY_PER_GPU must"),
        ({"NEST_PLATFORM_BIG_PARTITION_16GPUS_MAX_GPUS": "0"}, "MAX_GPUS"),
        (
            {
                "NEST_PLATFORM_BIG_PARTITION_CPU_LONG_CPUS_PER_NODE": "2",
                "NEST_PLATFORM_BIG_ENV_BUILD_CPUS": "4",
            },
            "CPUS_PER_NODE (2) is below the build's ENV_BUILD_CPUS (4)",
        ),
        (
            {
                "NEST_PLATFORM_BIG_PARTITION_CPU_LONG_CPUS_PER_NODE": "8",
                "NEST_PLATFORM_BIG_DISTRIBUTED_CPUS": "12",
            },
            "DISTRIBUTED_CPUS (12) exceeds CPUS_PER_NODE (8)",
        ),
    ],
)
def test_invalid_partition_settings_fail_at_startup(extra, message):
    assert message in _problems(_two_platforms(**extra))


def test_a_max_time_shorter_than_the_environment_build_fails_at_startup():
    # Review of #198 (P2): a cold-cache build runs on the call's partition with its
    # own 10-minute limit, so a shorter MAX_TIME would submit an incompatible build.
    text = _problems(_two_platforms(NEST_PLATFORM_BIG_PARTITION_16GPUS_MAX_TIME="00:05:00"))
    assert "MAX_TIME (00:05:00) is shorter than the build's time limit (00:10:00)" in text
    # Exactly the build's limit fits, and an ENV_BUILD_PARTITION without a policy
    # here (the operator's own verified target) moves the build away.
    for extra in (
        {"NEST_PLATFORM_BIG_PARTITION_16GPUS_MAX_TIME": "00:10:00"},
        {
            "NEST_PLATFORM_BIG_PARTITION_16GPUS_MAX_TIME": "00:05:00",
            "NEST_PLATFORM_BIG_ENV_BUILD_PARTITION": "build",
        },
    ):
        policy = (
            load_controller_config(_two_platforms(**extra))
            .platforms["big"]
            .partition_policy("16gpus")
        )
        assert policy is not None and policy.max_time is not None


@pytest.mark.parametrize(
    "build_partition",
    [
        "16gpus",  # the override is the short selected partition itself
        "cpu-long",  # a different listed partition with a known short MAX_TIME
    ],
)
def test_the_effective_build_partition_is_checked_when_it_has_a_policy(build_partition):
    # Second review of #198 (P2): the build runs on `ENV_BUILD_PARTITION or the
    # call's partition`; whatever that is, its known policy must fit the build.
    text = _problems(
        _two_platforms(
            NEST_PLATFORM_BIG_PARTITION_16GPUS_MAX_TIME="00:05:00",
            NEST_PLATFORM_BIG_PARTITION_CPU_LONG_MAX_TIME="00:05:00",
            NEST_PLATFORM_BIG_ENV_BUILD_PARTITION=build_partition,
        )
    )
    assert f"runs on partition {build_partition!r} (ENV_BUILD_PARTITION)" in text
    assert "MAX_TIME (00:05:00) is shorter than the build's time limit (00:10:00)" in text


def test_a_build_partition_override_must_fit_the_known_targets_cpus():
    text = _problems(
        _two_platforms(
            NEST_PLATFORM_BIG_PARTITION_CPU_LONG_CPUS_PER_NODE="2",
            NEST_PLATFORM_BIG_ENV_BUILD_CPUS="4",
            NEST_PLATFORM_BIG_ENV_BUILD_PARTITION="cpu-long",
        )
    )
    assert "runs on partition 'cpu-long' (ENV_BUILD_PARTITION)" in text


def test_a_compatible_listed_build_partition_is_accepted():
    # A short 16gpus with builds moved to a listed partition that fits them.
    config = load_controller_config(
        _two_platforms(
            NEST_PLATFORM_BIG_PARTITION_16GPUS_MAX_TIME="00:05:00",
            NEST_PLATFORM_BIG_ENV_BUILD_PARTITION="cpu-long",
        )
    )
    policy = config.platforms["big"].partition_policy("16gpus")
    assert policy is not None and policy.shape.env_build_partition == "cpu-long"


def test_a_build_partition_override_lifts_the_build_fit_check():
    # With ENV_BUILD_PARTITION the build never runs on the selected partition.
    config = load_controller_config(
        _two_platforms(
            NEST_PLATFORM_BIG_PARTITION_CPU_LONG_CPUS_PER_NODE="2",
            NEST_PLATFORM_BIG_ENV_BUILD_CPUS="4",
            NEST_PLATFORM_BIG_ENV_BUILD_PARTITION="build",
        )
    )
    policy = config.platforms["big"].partition_policy("cpu-long")
    assert policy is not None and policy.shape.env_build_partition == "build"


def test_setting_keys():
    assert partition_setting_key("gpu-h100.long") == "GPU_H100_LONG"
    assert partition_setting_key("16gpus") == "16GPUS"


# Controller without the registry, end to end ------------------------------------------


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


def _refused(call) -> grpc.Call:
    with pytest.raises(grpc.RpcError) as caught:
        call()
    return cast(grpc.Call, caught.value)


def test_legacy_controller_refuses_a_partition_and_runs_nothing(start, hpc):
    stub = start()
    error = _refused(
        lambda: stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 1, (), {})), partition="16gpus"
            ),
            timeout=30,
        )
    )
    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "partition_unavailable"
    assert hpc.calls("sbatch") == []


def test_legacy_controller_runs_a_call_without_partition_as_before(start, hpc):
    start(NEST_SLURM_PARTITION="dev")

    @nest.remote()
    def quick():
        return "quick"

    assert quick.remote() == "quick"
    [worker] = [c for c in hpc.calls("sbatch") if c["script"].endswith("scripts/worker.sbatch")]
    assert "--partition=dev" in worker["flags"]


@pytest.mark.parametrize("name", ["a;b", "dev --account=x", "-x", "a,b", "x" * 65])
def test_controller_refuses_a_malformed_partition_before_anything(start, hpc, name):
    stub = start()
    error = _refused(
        lambda: stub.Execute(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 1, (), {})), partition=name
            ),
            timeout=30,
        )
    )
    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert dict(error.trailing_metadata() or ())[ERROR_KIND_METADATA] == "invalid_partition"
    assert "nothing was submitted" in (error.details() or "")
    assert hpc.calls("sbatch") == []


# Registry-backed Controller -----------------------------------------------------------

PLATFORM_SHAPE = JobShapePolicy(max_gpus=8, cpus_per_node=64, memory_per_gpu_mb=1024)
PARTITIONS = (
    PartitionPolicy(
        "16gpus",
        dataclasses.replace(PLATFORM_SHAPE, max_gpus=16, max_nodes=2),
        max_time="2:00:00",
    ),
    PartitionPolicy("cpu", dataclasses.replace(PLATFORM_SHAPE, max_gpus=1)),
)
PARTITION_LIMITS = AdmissionLimits(
    active_per_user=5,
    gpu_per_request=16,
    walltime_seconds=86_400,
    environment_builds=2,
)


class _PartitionMixin:
    """Platform `nano` (default partition `dev`, at most 8 GPUs) lists `16gpus` (16
    GPUs, at most two hours) and `cpu`. Project `alpha`'s default account `proj` is
    entitled to `16gpus`; its second account `spare` to `cpu` only."""

    accounts: SlurmAccountStore
    project: uuid.UUID
    platform_id: uuid.UUID
    profile: PlatformProfile
    backend: SlurmBackend

    def use_partitions(self, partitions=PARTITIONS, shape=PLATFORM_SHAPE):
        self.profile = dataclasses.replace(self.profile, shape=shape, partitions=partitions)
        self.backend = SlurmBackend(dataclasses.replace(self.backend.config, shape=shape))

    def entitle(self, account, partition, project=None):
        return self.accounts.allow_partition(
            project or self.project,
            self.platform_id,
            account,
            partition,
            operator="ops-test",
            reason="partition tests",
        )

    def code_and_kind(self, error: grpc.Call):
        return error.code(), dict(error.trailing_metadata() or ()).get(ERROR_KIND_METADATA)


class RegistryPartitionTests(_PartitionMixin, _LimitsBase):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_partitions()
        self.entitle("proj", "16gpus")
        self.entitle("spare", "cpu")
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def call(self, partition="", gpu=0, time="", environment=False, **extra):
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})),
            gpu=gpu,
            partition=partition,
            time=time,
        )
        if environment:
            request.environment.CopyFrom(
                execution_pb2.EnvironmentFiles(
                    pyproject_toml=b'[project]\nname = "demo"\nversion = "0"\n'
                    b'requires-python = ">=3.10"\n',
                    uv_lock=b"version = 1\n",
                )
            )
        response = self.stub.Execute(request, timeout=60, metadata=self.metadata(**extra))
        return cloudpickle.loads(response.result)

    def workers(self):
        return [c for c in self.sbatch_calls() if c["script"].endswith("scripts/worker.sbatch")]

    def recorded(self):
        [attempt] = self.attempts()[-1:]
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded

    def assert_refused_before_registration(self, call, code, kind):
        error = self.refused(call)
        self.assertEqual(self.code_and_kind(error)[0], code)
        self.assertIn(f"[{kind}]", error.details())
        self.assertIn("othing was submitted", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])
        [denied] = self.denials()[-1:]
        self.assertEqual(denied.reason, kind)
        return error, denied

    def test_unset_partition_keeps_the_platform_default(self):
        self.assertEqual(self.call(), 42)
        [worker] = self.workers()
        self.assertIn("--partition=dev", worker["flags"])
        self.assertEqual(
            self.recorded().options["partition"], ResolvedOption.defaulted("dev", "platform")
        )
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertNotIn("partition", execution["requested_options"])
        [admitted] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertEqual(
            (admitted.details["partition"], admitted.details["partition_origin"]),
            ("dev", "platform"),
        )

    def test_an_entitled_partition_is_reserved_recorded_and_passed_exactly(self):
        # 16 GPUs exceed the default partition's 8 but fit 16gpus.
        self.assertEqual(self.call(partition="16gpus", gpu=16), 42)
        [worker] = self.workers()
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertNotIn("--partition=dev", worker["flags"])
        self.assertEqual([f for f in worker["flags"] if "partition" in f], ["--partition=16gpus"])
        self.assertIn("--account=proj", worker["flags"])
        self.assertIn("--gpus-per-node=16", worker["flags"])
        # The partition's own MEMORY_PER_GPU (inherited here) sizes --mem.
        self.assertIn("--mem=16384M", worker["flags"])
        recorded = self.recorded()
        self.assertEqual(
            recorded.options["partition"],
            ResolvedOption.requested("16gpus", default="dev", default_source="platform"),
        )
        self.assertEqual(recorded.slurm_account, "proj")  # unchanged as a side effect
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertEqual(execution["requested_options"]["partition"], "16gpus")
        [reservation] = self.sql("SELECT gpu FROM execution_reservations")
        self.assertEqual(reservation["gpu"], 16)
        [admitted] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertEqual(
            (admitted.details["partition"], admitted.details["partition_origin"]),
            ("16gpus", "explicit"),
        )

    def test_naming_the_default_partition_needs_no_entitlement(self):
        self.assertEqual(self.call(partition="dev"), 42)
        [worker] = self.workers()
        self.assertIn("--partition=dev", worker["flags"])
        self.assertEqual(
            self.recorded().options["partition"],
            ResolvedOption.requested("dev", default="dev", default_source="platform"),
        )

    def test_a_partition_the_platform_does_not_list_is_refused(self):
        # Even a partition with an entitlement row is refused once it is unlisted.
        self.entitle("proj", "gpu-a100")
        _, denied = self.assert_refused_before_registration(
            lambda: self.call(partition="gpu-a100"),
            grpc.StatusCode.INVALID_ARGUMENT,
            "partition_unknown",
        )
        self.assertEqual(denied.details["partition"], "gpu-a100")

    def test_a_listed_partition_the_account_is_not_entitled_to_is_refused(self):
        # `cpu` is entitled to `spare`, not to the default account `proj` this call charges.
        error, denied = self.assert_refused_before_registration(
            lambda: self.call(partition="cpu"),
            grpc.StatusCode.PERMISSION_DENIED,
            "partition_not_permitted",
        )
        self.assertIn("'proj'", error.details())
        self.assertEqual(denied.details["account"], "proj")

    def test_another_project_is_not_entitled_by_alphas_rows(self):
        token = self.token(self.outsider)
        self.assert_refused_before_registration(
            lambda: self.stub.Execute(
                execution_pb2.ExecuteRequest(
                    payload=cloudpickle.dumps((lambda: 42, (), {})), partition="16gpus"
                ),
                timeout=60,
                metadata=self.metadata(token, self.other),
            ),
            grpc.StatusCode.PERMISSION_DENIED,
            "partition_not_permitted",
        )

    def test_revoking_the_entitlement_refuses_the_next_call(self):
        self.assertEqual(self.call(partition="16gpus"), 42)
        self.assertTrue(
            self.accounts.forbid_partition(
                self.project, self.platform_id, "proj", "16gpus", operator="o", reason="r"
            )
        )
        error = self.refused(lambda: self.call(partition="16gpus"))
        self.assertIn("[partition_not_permitted]", error.details())
        self.assertEqual(len(self.workers()), 1)

    def test_the_call_shape_must_fit_the_partition(self):
        for partition, gpu in (("", 16), ("dev", 16), ("16gpus", 32), ("cpu", 2)):
            with self.subTest(partition=partition, gpu=gpu):
                if partition == "cpu":
                    self.entitle("proj", "cpu")
                error = self.refused(lambda p=partition, g=gpu: self.call(partition=p, gpu=g))
                self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
                self.assertIn("shape_gpus", error.details())
        self.assert_nothing_sent()

    def test_a_time_above_the_partitions_maximum_is_refused_never_shortened(self):
        self.assert_refused_before_registration(
            lambda: self.call(partition="16gpus", time="3:00:00"),
            grpc.StatusCode.INVALID_ARGUMENT,
            "partition_walltime",
        )
        self.assertEqual(self.call(partition="16gpus", time="2:00:00"), 42)
        [worker] = self.workers()
        self.assertIn("--time=2:00:00", worker["flags"])

    def test_deployment_quotas_still_bound_a_selected_partition(self):
        limited = self.limited_admission(
            limits=dataclasses.replace(PARTITION_LIMITS, gpu_per_request=8)
        )
        self.stub = self.serve(limited)
        error = self.refused(lambda: self.call(partition="16gpus", gpu=16))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("limit_gpu_per_request", error.details())
        self.assert_nothing_sent()

    def test_environment_build_runs_on_the_selected_partition(self):
        self.assertEqual(self.call(partition="16gpus", environment=True), 42)
        build, worker = self.sbatch_calls()
        self.assertEqual(build["script"], BUILD_SCRIPT)
        self.assertIn("--partition=16gpus", build["flags"])
        self.assertIn("--partition=16gpus", worker["flags"])
        # The build keeps its own allocation policy: no GPU for the build.
        self.assertFalse(any(f.startswith("--gpus") for f in build["flags"]))

    def test_environment_build_partition_override_is_respected(self):
        shape = dataclasses.replace(PLATFORM_SHAPE, env_build_partition="build")
        partitions = tuple(
            dataclasses.replace(p, shape=dataclasses.replace(p.shape, env_build_partition="build"))
            for p in PARTITIONS
        )
        self.use_partitions(partitions, shape)
        self.stub = self.serve(self.limited_admission())
        self.assertEqual(self.call(partition="16gpus", environment=True), 42)
        build, worker = self.sbatch_calls()
        self.assertIn("--partition=build", build["flags"])
        self.assertIn("--account=proj", build["flags"])
        self.assertIn("--partition=16gpus", worker["flags"])

    def test_a_partition_too_short_for_the_build_is_refused_with_an_environment(self):
        # A profile built without the startup check (which refuses it) is still safe.
        short = (
            dataclasses.replace(PARTITIONS[0], max_time="00:05:00"),
            *PARTITIONS[1:],
        )
        self.use_partitions(short)
        self.stub = self.serve(self.limited_admission())
        error = self.refused(
            lambda: self.call(partition="16gpus", time="00:02:00", environment=True)
        )
        self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertIn("[partition_build_incompatible]", error.details())
        self.assertIn("environment build", error.details())
        self.assert_nothing_sent()
        # Without dependencies there is no build: the short job is admitted.
        self.assertEqual(self.call(partition="16gpus", time="00:02:00"), 42)
        [worker] = self.workers()
        self.assertIn("--time=00:02:00", worker["flags"])

    def test_admission_checks_the_effective_build_partition_too(self):
        # A profile (not from settings) whose ENV_BUILD_PARTITION is the short
        # selected partition itself: refused with dependencies, whatever the cache.
        shape = dataclasses.replace(PLATFORM_SHAPE, env_build_partition="16gpus")
        short = tuple(
            dataclasses.replace(
                p,
                shape=dataclasses.replace(p.shape, env_build_partition="16gpus"),
                max_time="00:05:00" if p.name == "16gpus" else p.max_time,
            )
            for p in PARTITIONS
        )
        self.use_partitions(short, shape)
        self.stub = self.serve(self.limited_admission())
        for partition in ("16gpus", "cpu"):
            with self.subTest(partition=partition):
                if partition == "cpu":
                    self.entitle("proj", "cpu")
                error = self.refused(
                    lambda p=partition: self.call(partition=p, time="00:02:00", environment=True)
                )
                self.assertIn("[partition_build_incompatible]", error.details())
                self.assertIn("'16gpus' (ENV_BUILD_PARTITION)", error.details())
        self.assert_nothing_sent()

    def test_a_build_partition_lets_a_short_partition_run_a_call_with_dependencies(self):
        shape = dataclasses.replace(PLATFORM_SHAPE, env_build_partition="build")
        short = tuple(
            dataclasses.replace(
                p,
                shape=dataclasses.replace(p.shape, env_build_partition="build"),
                max_time="00:05:00" if p.name == "16gpus" else p.max_time,
            )
            for p in PARTITIONS
        )
        self.use_partitions(short, shape)
        self.stub = self.serve(self.limited_admission())
        self.assertEqual(self.call(partition="16gpus", time="00:02:00", environment=True), 42)
        build, worker = self.sbatch_calls()
        self.assertIn("--partition=build", build["flags"])
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertIn("--time=00:02:00", worker["flags"])

    def test_a_platform_profile_without_partitions_refuses_them(self):
        # The contrasting Platform: the same entitlement rows, but nothing listed.
        self.use_partitions(partitions=())
        self.stub = self.serve(self.limited_admission())
        error = self.refused(lambda: self.call(partition="16gpus"))
        self.assertIn("[partition_unknown]", error.details())
        self.assertEqual(self.call(partition="dev"), 42)

    def test_the_controller_lists_the_capability(self):
        reply = self.stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=30, metadata=self.metadata()
        )
        self.assertIn("partition", reply.features)
        self.assertIn("partition", REQUEST_FEATURES)

    def test_a_malformed_partition_is_refused_before_authorization(self):
        for name in ("a;b", "dev --account=other", "-x"):
            with self.subTest(name):
                error = self.refused(lambda n=name: self.call(partition=n))
                self.assertEqual(
                    self.code_and_kind(error),
                    (grpc.StatusCode.INVALID_ARGUMENT, "invalid_partition"),
                )
        self.assert_nothing_sent()
        self.assertEqual(self.audit.events(event="execution.admit"), [])

    def test_provenance_survives_a_restart(self):
        self.assertEqual(self.call(partition="16gpus"), 42)
        [attempt] = self.attempts()
        fresh = ExecutionRegistry(self.open_database())
        recorded = fresh.get_attempt(attempt["id"])
        assert recorded is not None
        self.assertEqual(recorded.options["partition"].value, "16gpus")
        self.assertEqual(recorded.options["partition"].origin, "request")

    def test_the_database_rechecks_the_entitlement_with_the_attempt(self):
        # A revocation that commits between admission's check and the attempt.
        original = self.admission._partition

        def revoke_then_check(*args, **kwargs):
            policy = original(*args, **kwargs)
            self.accounts.forbid_partition(
                self.project, self.platform_id, "proj", "16gpus", operator="o", reason="r"
            )
            return policy

        with mock.patch.object(self.admission, "_partition", side_effect=revoke_then_check):
            error = self.refused(lambda: self.call(partition="16gpus"))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[partition_not_permitted]", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_attempts"), [{"n": 0}])

    def test_distributed_calls_use_the_partitions_shape(self):
        # Admission is driven directly: no distributed worker protocol is needed.
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        admitted = self.admission.admit(
            user,
            self.project,
            SubmissionRequest("execution", gpu=8, nodes=2, partition="16gpus"),
            execution_id=uuid.uuid4().hex,
        )
        self.assertEqual(admitted.partition, "16gpus")
        self.assertEqual(admitted.shape, PARTITIONS[0].shape)
        [reservation] = self.sql("SELECT gpu FROM execution_reservations")
        # 16 GPUs fit the partition's 16 (the default partition allows only 8).
        self.assertEqual(reservation["gpu"], 16)
        self.assertEqual(admitted.details["nodes"], 2)
        with self.assertRaises(AdmissionRefusedError) as caught:
            self.admission.admit(
                user,
                self.project,
                SubmissionRequest("execution", gpu=4, nodes=3, partition="16gpus"),
                execution_id=uuid.uuid4().hex,
            )
        self.assertEqual(caught.exception.reason, "shape_nodes")


class DetachedPartitionTests(_PartitionMixin, _Limited):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_partitions()
        self.entitle("proj", "16gpus")
        self.stub = self.serve(None)

    def submit_partition(self, key, partition="16gpus", gpu=0):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=payload(), partition=partition, gpu=gpu),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key),
        )

    def test_detached_submission_runs_on_its_partition(self):
        status = self.submit_partition("train-16", gpu=16)
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertIn("--gpus-per-node=16", worker["flags"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")

    def test_blocking_and_detached_refuse_alike(self):
        refused = self.refused(lambda: self.submit_partition(uuid.uuid4().hex, partition="cpu"))
        self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[partition_not_permitted]", refused.details())
        unknown = self.refused(lambda: self.submit_partition(uuid.uuid4().hex, partition="nope"))
        self.assertIn("[partition_unknown]", unknown.details())
        self.assertEqual(self.attempts(), [])
        self.assertEqual(self.sbatch_calls(), [])

    def test_the_same_key_with_another_partition_is_a_conflict(self):
        first = self.submit_partition("train")
        self.idle()
        again = self.submit_partition("train")
        self.assertEqual(again.execution_id, first.execution_id)
        conflict = self.refused(lambda: self.submit_partition("train", partition="dev"))
        self.assertEqual(conflict.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("idempotency_conflict", conflict.details())
        self.assertEqual(len(self.sbatch_calls()), 1)


class ServicePartitionTests(_PartitionMixin, _ServiceBase):
    def setUp(self):
        super().setUp()
        self.use_partitions()
        self.entitle("proj", "16gpus")
        self.stub = self.serve(None)

    def test_a_service_principal_cannot_select_a_partition(self):
        for partition in ("16gpus", "dev"):
            with self.subTest(partition):
                error = self.refused(
                    lambda p=partition: self.stub.Execute(
                        execution_pb2.ExecuteRequest(payload=payload(), partition=p),
                        timeout=60,
                        metadata=self.metadata(self.svc),
                    )
                )
                self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
                self.assertIn("[partition_not_permitted]", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        # Without one it runs as before, on the default partition and mapped account.
        self.assertEqual(self.run_ci(), 42)
        [worker] = self.sbatch_calls()
        self.assertIn("--partition=dev", worker["flags"])
        self.assertIn("--account=proj", worker["flags"])


class PartitionCLITests(_PartitionMixin, _LimitsBase):
    def cli(self, *args):
        return self.nest_db("account", *args)

    def test_allow_show_forbid_and_audit(self):
        project = ["--project-id", str(self.project)]
        code, out, _ = self.cli("allow-partition", "nano", "proj", "16gpus", *project)
        self.assertEqual(code, 0, out)
        self.assertIn("may now select partition 16gpus", out)
        code, _, err = self.cli("allow-partition", "nano", "proj", "16gpus", *project)
        self.assertEqual(code, 1)
        self.assertIn("already", err)
        mapping = self.accounts.mapping(self.project, self.platform_id)
        link = mapping.link("proj")
        assert link is not None
        self.assertEqual(link.partitions, ("16gpus",))
        code, out, _ = self.cli("forbid-partition", "nano", "proj", "16gpus", *project)
        self.assertEqual(code, 0, out)
        events = [
            r["event"]
            for r in self.sql(
                "SELECT event FROM security_audit_events "
                "WHERE event LIKE 'slurm_account.partition.%%' ORDER BY id"
            )
        ]
        self.assertEqual(
            events, ["slurm_account.partition.added", "slurm_account.partition.removed"]
        )

    def test_an_unlinked_account_or_bad_name_is_refused(self):
        project = ["--project-id", str(self.other)]
        code, _, err = self.cli("allow-partition", "nano", "spare", "16gpus", *project)
        self.assertEqual(code, 1)
        self.assertIn("not linked", err)
        project = ["--project-id", str(self.project)]
        code, _, err = self.cli("allow-partition", "nano", "proj", "a;b", *project)
        self.assertEqual(code, 2)
        self.assertIn("partition must be", err)

    def test_unlinking_the_account_removes_its_partitions(self):
        self.entitle("spare", "cpu")
        self.accounts.unlink_project(
            self.project, self.platform_id, "spare", operator="o", reason="r"
        )
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM project_platform_account_partitions"), [{"n": 0}]
        )

    def admin(self):
        admin = self.identities.create_user(display_name="platform admin").id
        self.identities.grant_platform_role(admin, operator="ops-test", reason="partition tests")
        return AdminService(self.db), Principal(admin, "browser")

    def partition_audit(self):
        return [
            r["event"]
            for r in self.sql(
                "SELECT event FROM security_audit_events "
                "WHERE event LIKE 'slurm_account.partition.%%' ORDER BY id"
            )
        ]

    def test_a_platform_admin_unlink_removes_the_entitlement(self):
        # Review of #198 (P1): the cascade must not block the admin API's unlink.
        self.entitle("spare", "cpu")
        service, admin = self.admin()
        service.unlink_account(admin, self.project, self.platform_id, "spare", reason="offboard")
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM project_platform_account_partitions"), [{"n": 0}]
        )
        self.assertEqual(
            self.partition_audit(),
            ["slurm_account.partition.added", "slurm_account.partition.removed"],
        )

    def test_a_platform_admin_grant_revocation_removes_the_entitlement(self):
        self.entitle("proj", "16gpus")
        service, admin = self.admin()
        self.assertTrue(
            service.revoke_platform(admin, self.project, self.platform_id, reason="offboard")
        )
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM project_platform_account_partitions"), [{"n": 0}]
        )
        self.assertEqual(self.partition_audit()[-1], "slurm_account.partition.removed")

    def test_a_platform_admin_still_cannot_write_entitlements_directly(self):
        self.entitle("proj", "16gpus")
        _, admin = self.admin()
        for statement in (
            (
                "INSERT INTO project_platform_account_partitions "
                "(project_id, platform_id, slurm_account_id, partition) "
                "SELECT project_id, platform_id, slurm_account_id, 'x' "
                "FROM project_platform_accounts LIMIT 1"
            ),
            "UPDATE project_platform_account_partitions SET partition = 'y'",
        ):
            with self.subTest(statement[:6]), connect(self.url) as conn:
                conn.execute(
                    "SELECT set_config('nest.audit_actor_user_id', %s, true)",
                    (str(admin.user_id),),
                )
                with self.assertRaises(psycopg.Error):
                    conn.execute(statement)
        # A direct delete is allowed only to an active platform_admin or operator;
        # an ordinary User's session is refused.
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), connect(self.url) as conn:
            conn.execute(
                "SELECT set_config('nest.audit_actor_user_id', %s, true)", (str(self.member),)
            )
            conn.execute("DELETE FROM project_platform_account_partitions")
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM project_platform_account_partitions"), [{"n": 1}]
        )

    def test_rows_are_operator_managed(self):
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), connect(self.url) as conn:
            conn.execute(
                "INSERT INTO project_platform_account_partitions "
                "(project_id, platform_id, slurm_account_id, partition) "
                "SELECT project_id, platform_id, slurm_account_id, 'x' "
                "FROM project_platform_accounts LIMIT 1"
            )
