"""Explicit GPU types enforced by the Controller (#192, E04).

The operator describes the Platform's GPU types in `<prefix>GPU_TYPES` (or
`_FILE`), and grants a Project's Slurm account each `(partition, gpu_type)` pair
(migration 0033, `nest-db account allow-gpu-type`). Only then does the Controller
list `gpu_type/v1` and admit a call that requires a type, lowering it to a typed GRES
or an enforced `--constraint`, recording its provenance, and re-checking the grant
with the attempt. Everything else is refused before `sbatch`, and nothing is
substituted.

The registry tests run against a real PostgreSQL (`NEST_TEST_DATABASE_URL`) and the
`FakeHpc` login node. No real Slurm job runs.
"""

import dataclasses
import hashlib
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from unittest import mock

import cloudpickle
import grpc
import psycopg
import pytest
from postgres_fixture import connect
from test_admission_limits import _LimitsBase
from test_call_partition import PARTITION_LIMITS, PLATFORM_SHAPE, _PartitionMixin
from test_detached import _Limited, payload
from test_service_execution import _ServiceBase

from nest.admission import (
    GPU_TYPE_REFUSALS,
    AdmissionRefusedError,
    RegistryAdmission,
    SubmissionRequest,
    digest,
)
from nest.authz import Principal
from nest.backends.slurm import SlurmBackend, SlurmConfig
from nest.config import ConfigError, load_controller_config
from nest.controller import ExecutionService, build_admission
from nest.db.executions import ResolvedOption, request_digest
from nest.gpu_types import (
    PROTOCOL_CAPABILITY,
    GpuTypeCapability,
    GpuTypeLimit,
    PlatformCapabilities,
    attributed_gpu_type,
    gpu_flags,
    parse_inventory,
)
from nest.proto import execution_pb2
from nest.slurm_options import SlurmOptions

FAKE_IMAGE = "sha256:" + hashlib.sha256(b"fake apptainer image").hexdigest()
OTHER_IMAGE = "sha256:" + "0" * 64


def _document(**overrides):
    """An inventory: default partition `dev` with typed `h100`, `16gpus` with typed
    `h200` and an enforced `a100` feature, and an unattested `l40` feature."""
    document = {
        "version": 7,
        "verified_at": datetime.now(UTC).isoformat(),
        "source": "change-42",
        "partitions": {
            "dev": {
                "architecture": "x86_64",
                "runtimes": [FAKE_IMAGE],
                "gpu_types": {"h100": {"gres_type": "nvidia_h100", "max_gpus_per_node": 8}},
            },
            "16gpus": {
                "architecture": "x86_64",
                "runtimes": [FAKE_IMAGE],
                "workdir": "shared",
                "gpu_types": {
                    "h200": {"gres_type": "nvidia_h200", "max_gpus_per_node": 16},
                    "a100": {
                        "constraint": "a100",
                        "scheduler_enforced": True,
                        "max_gpus_per_node": 4,
                    },
                    "l40": {"constraint": "l40", "max_gpus_per_node": 4},
                },
            },
        },
    }
    document.update(overrides)
    return document


# Inventory document --------------------------------------------------------------


def test_the_inventory_document_is_parsed_exactly():
    inventory = parse_inventory(_document(max_age_days=7), "nano")
    assert (inventory.platform_id, inventory.version, inventory.source) == ("nano", 7, "change-42")
    assert inventory.max_age == timedelta(days=7)
    sixteen = inventory.partition("16gpus")
    assert sixteen is not None
    assert sixteen.capability("h200") == GpuTypeCapability(
        gres_type="nvidia_h200", max_gpus_per_node=16
    )
    a100 = sixteen.capability("a100")
    assert a100 is not None and a100.enforced
    l40 = sixteen.capability("l40")
    assert l40 is not None and not l40.enforced  # A feature is never trusted by default.
    assert [r.image_digest for r in sixteen.compatible_runtimes()] == [FAKE_IMAGE]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"extra": 1}, "unknown key(s) extra"),
        ({"version": None}, "Inventory version"),
        ({"verified_at": "yesterday"}, "ISO 8601"),
        ({"verified_at": "2026-12-01T00:00:00"}, "time zone"),
        ({"max_age_days": 0}, "max_age_days"),
        ({"max_age_days": 400}, "max_age_days"),
        ({"partitions": {}}, "non-empty"),
        ({"partitions": {"dev": {"architecture": "arm"}}}, "architecture"),
        ({"partitions": {"dev": {"architecture": "x86_64", "gpus": {}}}}, "unknown key(s) gpus"),
        (
            {"partitions": {"dev": {"architecture": "x86_64", "runtimes": ["latest"]}}},
            "image digest",
        ),
        (
            {
                "partitions": {
                    "dev": {"architecture": "x86_64", "gpu_types": {"h200": {"gres_type": "x"}}}
                }
            },
            "max_gpus_per_node",
        ),
        (
            {
                "partitions": {
                    "dev": {
                        "architecture": "x86_64",
                        "gpu_types": {
                            "h200": {"gres_type": "x", "constraint": "y", "max_gpus_per_node": 1}
                        },
                    }
                }
            },
            "exactly one",
        ),
        (
            {
                "partitions": {
                    "dev": {
                        "architecture": "x86_64",
                        "gpu_types": {"H200": {"gres_type": "x", "max_gpus_per_node": 1}},
                    }
                }
            },
            "GPU type",
        ),
        (
            {
                "partitions": {
                    "dev": {
                        "architecture": "x86_64",
                        "gpu_types": {"h200": {"gres_type": "x;rm", "max_gpus_per_node": 1}},
                    }
                }
            },
            "GRES type",
        ),
    ],
)
def test_an_invalid_inventory_is_refused(change, message):
    document = _document()
    document.update(change)
    if document.get("version") is None:
        document.pop("version")
        message = "needs 'version'"
    with pytest.raises(ValueError, match=message.replace("(", r"\(").replace(")", r"\)")):
        parse_inventory(document, "nano")


def test_gpu_flags_lower_only_validated_names():
    assert gpu_flags(2, None) == ("--gpus-per-node=2",)
    assert gpu_flags(2, GpuTypeCapability(gres_type="nvidia_h200", max_gpus_per_node=8)) == (
        "--gpus-per-node=nvidia_h200:2",
    )
    feature = GpuTypeCapability(constraint="a100", scheduler_enforced=True, max_gpus_per_node=4)
    assert gpu_flags(4, feature) == ("--gpus-per-node=4", "--constraint=a100")


# Configuration -------------------------------------------------------------------


LIMITS = {"h200": {"max_gpus_per_project": 16, "max_gpus": 24}, "h100": {"max_gpus_per_project": 4}}


def test_per_type_limits_are_parsed():
    inventory = parse_inventory(_document(gpu_type_limits=LIMITS), "nano")
    assert inventory.limit("h200") == GpuTypeLimit(max_gpus_per_project=16, max_gpus=24)
    assert inventory.limit("h100") == GpuTypeLimit(max_gpus_per_project=4)
    assert inventory.limit("a100") is None
    assert parse_inventory(_document(), "nano").limits == ()


@pytest.mark.parametrize(
    ("limits", "message"),
    [
        ({"b200": {"max_gpus": 8}}, "no partition offers"),
        ({"h200": {}}, "Set max_gpus_per_project, max_gpus or both"),
        ({"h200": {"max_gpus": 0}}, "from 1 to 100000"),
        ({"h200": {"max_gpus": True}}, "from 1 to 100000"),
        ({"h200": {"max_gpus_per_project": 9, "max_gpus": 8}}, "cannot be above max_gpus"),
        ({"h200": {"max_gpus": 8, "max_time": "1:00:00"}}, "unknown key(s) max_time"),
        ([], "JSON object keyed by GPU type"),
    ],
)
def test_an_invalid_per_type_limit_is_refused(limits, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_inventory(_document(gpu_type_limits=limits), "nano")


def test_gpus_are_attributed_to_a_type_only_when_it_is_known():
    inventory = parse_inventory(_document(), "nano")
    assert attributed_gpu_type(inventory, "16gpus", "h200") == "h200"
    # `dev` offers only h100, so an untyped call there runs on h100.
    assert attributed_gpu_type(inventory, "dev", None) == "h100"
    # `16gpus` mixes types: Slurm may place an untyped call on any of them.
    assert attributed_gpu_type(inventory, "16gpus", None) is None
    assert attributed_gpu_type(inventory, "elsewhere", None) is None
    assert attributed_gpu_type(None, "dev", None) is None


def test_observed_gpu_type_is_field_25():
    descriptor = execution_pb2.DESCRIPTOR.message_types_by_name["ExecutionStatus"]
    assert descriptor.fields_by_name["observed_gpu_type"].number == 25


def _settings(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_PLATFORMS": "big, small",
        "NEST_PLATFORM_BIG_LOGIN_NODES": "big-login",
        "NEST_PLATFORM_BIG_ACCOUNT": "lab",
        "NEST_PLATFORM_BIG_WORKDIR": "/work/nest",
        "NEST_PLATFORM_BIG_PARTITION": "dev",
        "NEST_PLATFORM_BIG_PARTITIONS": "16gpus",
        "NEST_PLATFORM_SMALL_LOGIN_NODES": "small-login",
        "NEST_PLATFORM_SMALL_ACCOUNT": "lab",
        "NEST_PLATFORM_SMALL_WORKDIR": "/home/nest",
        "NEST_PLATFORM_SMALL_PARTITION": "gpu",
        **extra,
    }


# Per-type caps are counted only by registry-backed admission.
REGISTRY = {
    "NEST_EXECUTION_REGISTRY": "required",
    "NEST_CONTROLLER_AUTH": "session",
    "NEST_DATABASE_URL": "postgresql://nest@db.example.internal/nest",
    "NEST_PLATFORM_BIG_SSH_USER": "nest",
    "NEST_PLATFORM_SMALL_SSH_USER": "nest",
}


def _problems(settings) -> str:
    with pytest.raises(ConfigError) as caught:
        load_controller_config(settings)
    return str(caught.value)


def test_an_inline_inventory_belongs_to_its_platform_only():
    config = load_controller_config(_settings(NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(_document())))
    big, small = config.platforms["big"], config.platforms["small"]
    assert big.gpu_types is not None and big.gpu_types.platform_id == "big"
    assert [p.name for p in big.gpu_types.partitions] == ["dev", "16gpus"]
    assert small.gpu_types is None


def test_an_inventory_file_is_read(tmp_path):
    path = tmp_path / "gpu-types.json"
    path.write_text(json.dumps(_document()))
    config = load_controller_config(_settings(NEST_PLATFORM_BIG_GPU_TYPES_FILE=str(path)))
    assert config.platforms["big"].gpu_types is not None


def test_legacy_settings_take_an_inventory_too():
    document = _document()
    document["partitions"].pop("16gpus")
    config = load_controller_config(
        {
            "NEST_EXECUTOR": "slurm",
            "NEST_SLURM_HOST": "login",
            "NEST_SLURM_ACCOUNT": "lab",
            "NEST_SLURM_WORKDIR": "/work/nest",
            "NEST_SLURM_PARTITION": "dev",
            "NEST_SLURM_GPU_TYPES": json.dumps(document),
        }
    )
    [profile] = config.platforms.values()
    assert profile.gpu_types is not None


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            {"NEST_PLATFORM_BIG_GPU_TYPES": "{}", "NEST_PLATFORM_BIG_GPU_TYPES_FILE": "/x"},
            "Set only one of NEST_PLATFORM_BIG_GPU_TYPES and NEST_PLATFORM_BIG_GPU_TYPES_FILE",
        ),
        ({"NEST_PLATFORM_BIG_GPU_TYPES": "{"}, "NEST_PLATFORM_BIG_GPU_TYPES is not valid JSON"),
        ({"NEST_PLATFORM_BIG_GPU_TYPES": "[]"}, "must be a JSON object"),
        ({"NEST_PLATFORM_BIG_GPU_TYPES_FILE": "/nonexistent/gpu.json"}, "cannot be read"),
        (
            {"NEST_PLATFORM_BIG_GPU_TYPES": json.dumps(_document(extra=True))},
            "unknown key(s) extra",
        ),
    ],
)
def test_an_invalid_inventory_fails_at_startup(extra, message):
    assert message in _problems(_settings(**extra))


def test_an_inventory_partition_calls_cannot_run_on_fails_at_startup():
    document = _document()
    document["partitions"]["elsewhere"] = document["partitions"]["dev"]
    problems = _problems(_settings(NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(document)))
    assert "describes partition(s) elsewhere" in problems


def test_limits_need_every_selectable_partition_described():
    # The document describes `dev` and `16gpus`, not `cpu`.
    partitions = {"NEST_PLATFORM_BIG_PARTITIONS": "16gpus,cpu"}
    document = json.dumps(_document(gpu_type_limits=LIMITS))
    problems = _problems(_settings(**REGISTRY, **partitions, NEST_PLATFORM_BIG_GPU_TYPES=document))
    assert "doesn't describe partition(s) cpu" in problems
    # Without limits, an undescribed partition is fine: it just takes no type.
    load_controller_config(
        _settings(**partitions, NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(_document()))
    )
    covered = _document(gpu_type_limits=LIMITS)
    covered["partitions"]["cpu"] = {"architecture": "x86_64", "gpu_types": {}}
    config = load_controller_config(
        _settings(**REGISTRY, **partitions, NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(covered))
    )
    inventory = config.platforms["big"].gpu_types
    assert inventory is not None and inventory.limit("h200") is not None


def test_the_inventory_names_the_platform_architecture():
    assert parse_inventory(_document(), "nano").architecture == "x86_64"
    document = _document()
    for partition in document["partitions"].values():
        partition["architecture"] = "aarch64"
    assert parse_inventory(document, "nano").architecture == "aarch64"
    # No partitions, no architecture: the backend falls back to the login node's.
    empty = PlatformCapabilities("nano", 1, datetime.now(UTC))
    assert empty.architecture is None


def test_limits_need_the_execution_registry():
    capped = json.dumps(_document(gpu_type_limits=LIMITS))
    # The legacy path would run untyped calls and batch scripts past every cap.
    for registry in ({}, {"NEST_EXECUTION_REGISTRY": "legacy"}):
        problems = _problems(_settings(**registry, NEST_PLATFORM_BIG_GPU_TYPES=capped))
        assert "gpu_type_limits in the GPU type inventory of big need" in problems
        assert "NEST_EXECUTION_REGISTRY=required" in problems
    # Legacy without caps is unchanged.
    config = load_controller_config(_settings(NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(_document())))
    assert config.execution_registry == "legacy"
    config = load_controller_config(_settings(**REGISTRY, NEST_PLATFORM_BIG_GPU_TYPES=capped))
    assert config.execution_registry == "required"


def test_a_legacy_controller_never_serves_past_caps():
    # Even with a configuration built without load_controller_config's check.
    config = load_controller_config(_settings(NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(_document())))
    assert config.platform is not None
    capped = dataclasses.replace(
        config.platform, gpu_types=parse_inventory(_document(gpu_type_limits=LIMITS), "big")
    )
    config = dataclasses.replace(config, platforms={**config.platforms, capped.id: capped})
    with pytest.raises(ValueError, match="gpu_type_limits need NEST_EXECUTION_REGISTRY=required"):
        build_admission(config, mock.Mock(), mock.Mock(), mock.Mock())


def test_an_inventory_mixing_architectures_fails_at_startup():
    document = _document()
    document["partitions"]["16gpus"]["architecture"] = "aarch64"
    problems = _problems(_settings(NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(document)))
    assert "mixes CPU architectures (aarch64, x86_64)" in problems


def _with_build_partition(**partition):
    document = _document()
    document["partitions"]["cpu_build"] = {
        "architecture": "x86_64",
        "runtimes": [FAKE_IMAGE],
        "workdir": "shared",
        **partition,
    }
    return document


def test_the_build_partition_may_be_described_without_becoming_selectable():
    config = load_controller_config(
        _settings(
            NEST_PLATFORM_BIG_ENV_BUILD_PARTITION="cpu_build",
            NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(_with_build_partition()),
        )
    )
    big = config.platforms["big"]
    assert big.gpu_types is not None and big.gpu_types.partition("cpu_build") is not None
    assert big.partition_policy("cpu_build") is None  # Still not selectable by calls.


def test_a_build_partition_is_described_only_when_it_is_the_build_partition():
    problems = _problems(_settings(NEST_PLATFORM_BIG_GPU_TYPES=json.dumps(_with_build_partition())))
    assert "describes partition(s) cpu_build" in problems


# Request and digest --------------------------------------------------------------


def _submission(request: execution_pb2.ExecuteRequest) -> SubmissionRequest:
    service = ExecutionService(mock.Mock(), executor="slurm")
    context = mock.Mock()
    context.invocation_metadata.return_value = ()
    return service._execution_submission(request, context)


def test_digest_of_a_call_without_gpu_type_is_unchanged():
    request = execution_pb2.ExecuteRequest(payload=b"payload", gpu=1, cpu=2)
    options = _submission(request).requested_options()
    assert options == {"gpu": 1, "cpu": 2, "source_digest": digest(b"payload")}
    assert (
        request_digest("execution", options).hex()
        == "583ce3d887fcc9765651665a1c0335d9f66b60f9ce4e488fa68883457d309c2f"
    )


def test_gpu_type_is_part_of_the_digest_only_when_set():
    typed = _submission(execution_pb2.ExecuteRequest(payload=b"p", gpu=1, gpu_type="h200"))
    other = _submission(execution_pb2.ExecuteRequest(payload=b"p", gpu=1, gpu_type="a100"))
    untyped = _submission(execution_pb2.ExecuteRequest(payload=b"p", gpu=1))
    assert typed.gpu_type == "h200" and untyped.gpu_type is None
    assert typed.requested_options()["gpu_type"] == "h200"
    assert "gpu_type" not in untyped.requested_options()
    digests = {request_digest("execution", s.requested_options()) for s in (typed, other, untyped)}
    assert len(digests) == 3


def test_every_resolver_code_has_a_refusal():
    codes = {
        "invalid",
        "no_gpus",
        "unsupported",
        "stale",
        "not_entitled",
        "unknown_partition",
        "unknown_type",
        "mismatch",
        "unenforced",
        "limit",
        "incompatible_runtime",
        "incompatible_build",
    }
    assert set(GPU_TYPE_REFUSALS) == codes
    assert GPU_TYPE_REFUSALS["not_entitled"][1] == grpc.StatusCode.PERMISSION_DENIED


# sbatch command line ---------------------------------------------------------------


def _worker_args(**kwargs) -> list[str]:
    backend = SlurmBackend(
        SlurmConfig(ssh_host="hpc", account="acct", partition="dev", time="00:05:00")
    )
    result = mock.Mock(returncode=0, stdout=b"12345\n", stderr=b"")
    with (
        mock.patch.object(backend, "_require_session"),
        mock.patch.object(backend.transport, "run", return_value=result) as run,
    ):
        assert backend.submit(workdir="/work", script="worker.sbatch", **kwargs) == 12345
    [call] = run.call_args_list
    return call.args[0].split(" && ")[-1].split()


def test_submit_lowers_the_enforcement_in_place_of_untyped_gpus():
    typed = _worker_args(gpu=2, gpu_enforcement=GpuTypeCapability("nvidia_h200", None, False, 8))
    assert [a for a in typed if a.startswith(("--gpus", "--constraint"))] == [
        "--gpus-per-node=nvidia_h200:2"
    ]
    feature = GpuTypeCapability(constraint="a100", scheduler_enforced=True, max_gpus_per_node=4)
    constrained = _worker_args(gpu=4, gpu_enforcement=feature)
    assert [a for a in constrained if a.startswith(("--gpus", "--constraint"))] == [
        "--gpus-per-node=4",
        "--constraint=a100",
    ]
    untyped = _worker_args(gpu=2)
    assert [a for a in untyped if a.startswith(("--gpus", "--constraint"))] == ["--gpus-per-node=2"]


@pytest.mark.parametrize(
    ("gpu", "capability"),
    [
        (0, GpuTypeCapability(gres_type="nvidia_h200", max_gpus_per_node=8)),
        (1, GpuTypeCapability(constraint="l40", max_gpus_per_node=4)),  # unattested
    ],
)
def test_submit_refuses_an_unenforceable_type_before_ssh(gpu, capability):
    backend = SlurmBackend(SlurmConfig(ssh_host="hpc", account="acct"))
    with (
        mock.patch.object(backend.transport, "run") as run,
        pytest.raises(ValueError, match="scheduler-enforced"),
    ):
        backend.submit(workdir="/work", gpu=gpu, gpu_enforcement=capability)
    run.assert_not_called()


# Registry admission (PostgreSQL and FakeHpc) -------------------------------------------


class _GpuTypeMixin(_PartitionMixin):
    """`_PartitionMixin`'s Platform `nano` with `_document()` as its inventory. Project
    `alpha`'s default account `proj` is granted `h200` on `16gpus` and `h100` on
    `dev`; its account `spare` nothing."""

    def use_gpu_types(self, document=None, **profile):
        self.use_partitions()
        inventory = parse_inventory(document or _document(), "nano")
        self.profile = dataclasses.replace(self.profile, gpu_types=inventory, **profile)

    def grant_gpu_type(self, account, partition, gpu_type, project=None):
        return self.accounts.allow_gpu_type(
            project or self.project,
            self.platform_id,
            account,
            partition,
            gpu_type,
            operator="ops-test",
            reason="gpu type tests",
        )


class RegistryGpuTypeTests(_GpuTypeMixin, _LimitsBase):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_gpu_types()
        self.entitle("proj", "16gpus")
        self.grant_gpu_type("proj", "16gpus", "h200")
        self.grant_gpu_type("proj", "16gpus", "a100")
        self.grant_gpu_type("proj", "16gpus", "l40")
        self.grant_gpu_type("proj", "dev", "h100")
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def call(self, gpu_type="", gpu=1, partition="", **extra):
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})),
            gpu=gpu,
            partition=partition,
            gpu_type=gpu_type,
        )
        response = self.stub.Execute(request, timeout=60, metadata=self.metadata(**extra))
        return cloudpickle.loads(response.result)

    def workers(self):
        return [c for c in self.sbatch_calls() if c["script"].endswith("scripts/worker.sbatch")]

    def gpu_flags(self, worker):
        return [f for f in worker["flags"] if f.startswith(("--gpus", "--constraint"))]

    def recorded(self):
        [attempt] = self.attempts()[-1:]
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded

    def assert_refused_before_registration(self, call, code, kind):
        error = self.refused(call)
        self.assertEqual(error.code(), code)
        self.assertIn(f"[{kind}]", error.details())
        self.assertIn("othing was submitted", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])
        return error

    def architecture_passed(self, partition):
        """The architecture the Controller checks a call's environment cache under."""
        with mock.patch.object(
            self.backend, "prepare_environment_bytes", side_effect=RuntimeError("stop")
        ) as prepare:
            self.refused(
                lambda: self.stub.Execute(
                    execution_pb2.ExecuteRequest(
                        payload=cloudpickle.dumps((lambda: 42, (), {})),
                        gpu=1,
                        partition=partition,
                        environment=execution_pb2.EnvironmentFiles(
                            pyproject_toml=b"[project]\nname='x'\n", uv_lock=b"version = 1\n"
                        ),
                    ),
                    timeout=30,
                    metadata=self.metadata(),
                )
            )
        prepare.assert_called_once()
        return prepare.call_args.kwargs["architecture"]

    def with_build_partition(self, build_partition):
        self.profile = dataclasses.replace(
            self.profile,
            shape=dataclasses.replace(self.profile.shape, env_build_partition=build_partition),
        )
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def test_the_environment_is_named_after_the_inventory_architecture(self):
        # The build and the worker name the runtime on a compute node, so the
        # Controller checks the cache with that architecture, not its login node's.
        self.assertEqual(self.admission.cache_architecture("16gpus"), "x86_64")
        self.assertEqual(self.architecture_passed("16gpus"), "x86_64")

    def test_an_undescribed_partition_keeps_the_login_node_architecture(self):
        # A partial inventory without limits: `cpu` is selectable but not described,
        # so no other partition's architecture names its cache.
        self.entitle("proj", "cpu")
        self.assertIsNone(self.admission.cache_architecture("cpu"))
        self.assertIsNone(self.architecture_passed("cpu"))

    def test_an_undescribed_build_partition_keeps_the_login_node_architecture(self):
        self.with_build_partition("cpu_build")  # not in the inventory
        self.assertIsNone(self.admission.cache_architecture("16gpus"))
        self.assertIsNone(self.architecture_passed("16gpus"))
        # A described build partition of the same architecture verifies the route.
        self.with_build_partition("dev")
        self.assertEqual(self.admission.cache_architecture("16gpus"), "x86_64")

    def test_a_route_across_architectures_is_never_given_a_cache_key(self):
        # Configuration refuses such an inventory; the admission refuses it too.
        document = _document()
        document["partitions"]["dev"]["architecture"] = "aarch64"
        self.use_gpu_types(document)
        self.with_build_partition("dev")
        with self.assertRaisesRegex(ValueError, "different CPU architectures"):
            self.admission.cache_architecture("16gpus")
        self.assertEqual(self.admission.cache_architecture("dev"), "aarch64")

    def test_the_controller_lists_the_capability_with_an_inventory(self):
        reply = self.stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=30, metadata=self.metadata()
        )
        self.assertIn(PROTOCOL_CAPABILITY, reply.features)
        self.assertIn("partition", reply.features)

    def test_a_granted_typed_gres_is_passed_exactly_and_recorded(self):
        self.assertEqual(self.call("h200", gpu=8, partition="16gpus"), 42)
        [worker] = self.workers()
        self.assertEqual(self.gpu_flags(worker), ["--gpus-per-node=nvidia_h200:8"])
        self.assertIn("--partition=16gpus", worker["flags"])
        self.assertIn("--account=proj", worker["flags"])
        recorded = self.recorded()
        self.assertEqual(recorded.options["gpu_type"], ResolvedOption.requested("h200"))
        resolution = recorded.options["gpu_type_resolution"].value
        self.assertEqual(
            resolution,
            {
                "requested": "h200",
                "resolved": "h200",
                "observed": None,
                "origin": "request",
                "partition": "16gpus",
                "gpus_per_node": 8,
                "enforcement": {"gres_type": "nvidia_h200"},
                "architecture": "x86_64",
                "runtime_digest": FAKE_IMAGE,
                "inventory": {"platform_id": "nano", "version": 7},
            },
        )
        [execution] = self.sql("SELECT requested_options FROM executions")
        self.assertEqual(execution["requested_options"]["gpu_type"], "h200")
        [admitted] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertEqual(
            (admitted.details["gpu_type"], admitted.details["gpu_type_inventory_version"]),
            ("h200", 7),
        )

    def test_an_enforced_feature_adds_its_constraint(self):
        self.assertEqual(self.call("a100", gpu=4, partition="16gpus"), 42)
        [worker] = self.workers()
        self.assertEqual(self.gpu_flags(worker), ["--gpus-per-node=4", "--constraint=a100"])

    def test_the_default_partition_needs_its_own_grant(self):
        self.assertEqual(self.call("h100", gpu=2), 42)
        [worker] = self.workers()
        self.assertEqual(self.gpu_flags(worker), ["--gpus-per-node=nvidia_h100:2"])
        self.assertIn("--partition=dev", worker["flags"])

    def test_an_untyped_call_is_unchanged(self):
        self.assertEqual(self.call(gpu=2, partition="16gpus"), 42)
        [worker] = self.workers()
        self.assertEqual(self.gpu_flags(worker), ["--gpus-per-node=2"])
        recorded = self.recorded()
        self.assertNotIn("gpu_type", recorded.options)
        self.assertNotIn("gpu_type_resolution", recorded.options)

    def test_refusals_never_reach_sbatch(self):
        cases = [
            # Granted on 16gpus only, so never the default partition.
            (
                {"gpu_type": "h200", "gpu": 1},
                grpc.StatusCode.PERMISSION_DENIED,
                "gpu_type_not_permitted",
            ),
            (
                {"gpu_type": "h200", "gpu": 0, "partition": "16gpus"},
                grpc.StatusCode.INVALID_ARGUMENT,
                "gpu_type_no_gpus",
            ),
            (
                {"gpu_type": "a100", "gpu": 8, "partition": "16gpus"},
                grpc.StatusCode.INVALID_ARGUMENT,
                "gpu_type_limit",
            ),
            (
                {"gpu_type": "l40", "gpu": 1, "partition": "16gpus"},
                grpc.StatusCode.FAILED_PRECONDITION,
                "gpu_type_unenforced",
            ),
        ]
        for extra, code, kind in cases:
            with self.subTest(kind):
                self.assert_refused_before_registration(lambda e=extra: self.call(**e), code, kind)

    def test_an_ungranted_type_reveals_nothing_about_the_inventory(self):
        # Neither a type nobody offers nor one the partition lacks: only the grant.
        for gpu_type in ("gb200", "h100"):
            with self.subTest(gpu_type):
                error = self.assert_refused_before_registration(
                    lambda t=gpu_type: self.call(t, partition="16gpus"),
                    grpc.StatusCode.PERMISSION_DENIED,
                    "gpu_type_not_permitted",
                )
                self.assertNotIn("offered", error.details())

    def test_a_granted_type_the_partition_lacks_is_a_mismatch_never_substituted(self):
        self.grant_gpu_type("proj", "dev", "h200")
        self.grant_gpu_type("proj", "dev", "gb200")
        self.assert_refused_before_registration(
            lambda: self.call("h200"), grpc.StatusCode.INVALID_ARGUMENT, "gpu_type_mismatch"
        )
        self.assert_refused_before_registration(
            lambda: self.call("gb200"), grpc.StatusCode.INVALID_ARGUMENT, "gpu_type_unknown"
        )

    def test_a_malformed_type_is_refused_before_authorization(self):
        for gpu_type in ("H200", "h200;rm", "a" * 33):
            with self.subTest(gpu_type):
                error = self.refused(lambda t=gpu_type: self.call(t))
                self.assertEqual(
                    self.code_and_kind(error),
                    (grpc.StatusCode.INVALID_ARGUMENT, "invalid_gpu_type"),
                )
        self.assert_nothing_sent()
        self.assertEqual(self.audit.events(event="execution.admit"), [])

    def test_a_stale_inventory_refuses_types_but_not_untyped_calls(self):
        old = (datetime.now(UTC) - timedelta(days=31)).isoformat()
        self.use_gpu_types(_document(verified_at=old))
        self.stub = self.serve(self.limited_admission())
        self.assert_refused_before_registration(
            lambda: self.call("h200", partition="16gpus"),
            grpc.StatusCode.FAILED_PRECONDITION,
            "gpu_type_stale",
        )
        self.assertEqual(self.call(gpu=1, partition="16gpus"), 42)

    def test_a_deployed_runtime_other_than_the_verified_one_is_refused_before_sbatch(self):
        document = _document()
        document["partitions"]["16gpus"]["runtimes"] = [OTHER_IMAGE]
        self.use_gpu_types(document)
        self.stub = self.serve(self.limited_admission())
        error = self.refused(lambda: self.call("h200", partition="16gpus"))
        self.assertEqual(
            self.code_and_kind(error),
            (grpc.StatusCode.FAILED_PRECONDITION, "gpu_type_incompatible_runtime"),
        )
        self.assertEqual(self.workers(), [])
        [attempt] = self.attempts()
        self.assertEqual(attempt["status"], "failed")

    def test_a_platform_without_an_inventory_refuses_types_and_lists_no_capability(self):
        self.use_partitions()
        self.profile = dataclasses.replace(self.profile, gpu_types=None)
        self.stub = self.serve(self.limited_admission())
        reply = self.stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=30, metadata=self.metadata()
        )
        self.assertNotIn(PROTOCOL_CAPABILITY, reply.features)
        error = self.refused(lambda: self.call("h200", partition="16gpus"))
        self.assertEqual(
            self.code_and_kind(error),
            (grpc.StatusCode.FAILED_PRECONDITION, "gpu_type_unsupported"),
        )
        self.assert_nothing_sent()
        self.assertEqual(self.audit.events(event="execution.admit"), [])

    def test_revoking_the_grant_refuses_the_next_call(self):
        self.assertEqual(self.call("h200", partition="16gpus"), 42)
        self.accounts.forbid_gpu_type(
            self.project, self.platform_id, "proj", "16gpus", "h200", operator="o", reason="r"
        )
        error = self.refused(lambda: self.call("h200", partition="16gpus"))
        self.assertIn("[gpu_type_not_permitted]", error.details())
        self.assertEqual(len(self.workers()), 1)

    def test_the_database_rechecks_the_grant_with_the_attempt(self):
        original = self.admission._gpu_type

        def revoke_then_resolve(*args, **kwargs):
            resolved = original(*args, **kwargs)
            self.accounts.forbid_gpu_type(
                self.project, self.platform_id, "proj", "16gpus", "h200", operator="o", reason="r"
            )
            return resolved

        with mock.patch.object(self.admission, "_gpu_type", side_effect=revoke_then_resolve):
            error = self.refused(lambda: self.call("h200", partition="16gpus"))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[gpu_type_not_permitted]", error.details())
        self.assert_nothing_sent()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_attempts"), [{"n": 0}])

    def test_another_projects_grant_does_not_apply(self):
        _, session_id = self.session(self.outsider)
        outsider = Principal(self.outsider, "cli", frozenset({"jobs:run"}), session_id)
        with self.assertRaises(AdmissionRefusedError) as caught:
            self.admission.admit(
                outsider,
                self.other,
                SubmissionRequest("execution", gpu=1, gpu_type="h100"),
                execution_id=uuid.uuid4().hex,
            )
        self.assertEqual(caught.exception.reason, "gpu_type_not_permitted")

    def test_a_separate_build_partition_must_match_the_inventory(self):
        shape = dataclasses.replace(PLATFORM_SHAPE, env_build_partition="16gpus")
        self.use_partitions(shape=shape)
        self.profile = dataclasses.replace(
            self.profile, gpu_types=parse_inventory(_document(), "nano")
        )
        admission = self.limited_admission()
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        # dev's work directory is unverified, so it shares no build with 16gpus.
        with self.assertRaises(AdmissionRefusedError) as caught:
            admission.admit(
                user,
                self.project,
                SubmissionRequest("execution", gpu=1, gpu_type="h100"),
                execution_id=uuid.uuid4().hex,
            )
        self.assertEqual(caught.exception.reason, "gpu_type_incompatible_build")

    def use_build_partition(self, document):
        shape = dataclasses.replace(PLATFORM_SHAPE, env_build_partition="cpu_build")
        self.use_partitions(shape=shape)
        self.profile = dataclasses.replace(
            self.profile, gpu_types=parse_inventory(document, "nano")
        )
        admission = self.limited_admission()
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        return admission, user

    def test_a_described_build_partition_outside_partitions_admits_a_typed_call(self):
        admission, user = self.use_build_partition(_with_build_partition())
        admitted = admission.admit(
            user,
            self.project,
            SubmissionRequest(
                "execution",
                gpu=2,
                partition="16gpus",
                gpu_type="h200",
                environment_digest="sha256:" + "a" * 64,
            ),
            execution_id=uuid.uuid4().hex,
        )
        assert admitted.gpu is not None
        self.assertEqual(admitted.gpu.sbatch_args(), ("--gpus-per-node=nvidia_h200:2",))
        # Describing it never makes the build partition selectable for calls.
        with self.assertRaises(AdmissionRefusedError) as caught:
            admission.admit(
                user,
                self.project,
                SubmissionRequest("execution", gpu=1, partition="cpu_build"),
                execution_id=uuid.uuid4().hex,
            )
        self.assertEqual(caught.exception.reason, "partition_unknown")

    def test_a_build_partition_with_another_workdir_is_refused(self):
        admission, user = self.use_build_partition(_with_build_partition(workdir="elsewhere"))
        with self.assertRaises(AdmissionRefusedError) as caught:
            admission.admit(
                user,
                self.project,
                SubmissionRequest("execution", gpu=1, partition="16gpus", gpu_type="h200"),
                execution_id=uuid.uuid4().hex,
            )
        self.assertEqual(caught.exception.reason, "gpu_type_incompatible_build")

    def test_distributed_calls_keep_gpus_per_node(self):
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        admitted = self.admission.admit(
            user,
            self.project,
            SubmissionRequest("execution", gpu=8, nodes=2, partition="16gpus", gpu_type="h200"),
            execution_id=uuid.uuid4().hex,
        )
        assert admitted.gpu is not None
        self.assertEqual(admitted.gpu.sbatch_args(), ("--gpus-per-node=nvidia_h200:8",))
        self.assertEqual(admitted.gpu.gpus_per_node, 8)

    def test_a_typed_call_keeps_its_srun_step_options(self):
        _, session_id = self.session(self.member)
        user = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        admitted = self.admission.admit(
            user,
            self.project,
            SubmissionRequest(
                "execution",
                gpu=8,
                nodes=2,
                partition="16gpus",
                gpu_type="h200",
                slurm=SlurmOptions.parse({"srun": {"cpu_bind": "cores"}}),
            ),
            execution_id=uuid.uuid4().hex,
        )
        assert admitted.gpu is not None and admitted.slurm is not None
        self.assertEqual(admitted.gpu.sbatch_args(), ("--gpus-per-node=nvidia_h200:8",))
        self.assertEqual(admitted.slurm.srun_args(), ("--cpu-bind=cores",))
        self.assertEqual(admitted.attempt.options["gpu_type"].value, "h200")
        self.assertIn("slurm.profile", admitted.attempt.options)
        requested = admitted.execution.requested_options
        self.assertEqual(requested["gpu_type"], "h200")
        self.assertEqual(requested["slurm"], {"srun": {"cpu_bind": "cores"}})


class DetachedGpuTypeTests(_GpuTypeMixin, _Limited):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_gpu_types()
        self.entitle("proj", "16gpus")
        self.grant_gpu_type("proj", "16gpus", "h200")
        self.stub = self.serve(None)

    def submit_typed(self, key, gpu_type="h200", gpu=2):
        return self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(
                payload=payload(), partition="16gpus", gpu=gpu, gpu_type=gpu_type
            ),
            timeout=30,
            metadata=self.metadata(x_nest_idempotency_key=key),
        )

    def test_detached_submission_carries_the_type(self):
        status = self.submit_typed("train-h200")
        self.idle()
        [worker] = self.sbatch_calls()
        self.assertIn("--gpus-per-node=nvidia_h200:2", worker["flags"])
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")

    def test_detached_refuses_alike_and_one_key_never_names_two_types(self):
        refused = self.refused(lambda: self.submit_typed(uuid.uuid4().hex, gpu_type="a100"))
        self.assertIn("[gpu_type_not_permitted]", refused.details())
        self.assertEqual(self.sbatch_calls(), [])
        first = self.submit_typed("train")
        self.idle()
        conflict = self.refused(lambda: self.submit_typed("train", gpu_type=""))
        self.assertIn("idempotency_conflict", conflict.details())
        self.assertEqual(self.submit_typed("train").execution_id, first.execution_id)
        self.assertEqual(len(self.sbatch_calls()), 1)


class ServiceGpuTypeTests(_GpuTypeMixin, _ServiceBase):
    def setUp(self):
        super().setUp()
        self.use_gpu_types()
        self.grant_gpu_type("proj", "dev", "h100")
        self.stub = self.serve(None)

    def test_a_service_principal_cannot_require_a_gpu_type(self):
        error = self.refused(
            lambda: self.stub.Execute(
                execution_pb2.ExecuteRequest(payload=payload(), gpu=1, gpu_type="h100"),
                timeout=60,
                metadata=self.metadata(self.svc),
            )
        )
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[gpu_type_not_permitted]", error.details())
        self.assertEqual(self.sbatch_calls(), [])

    def test_a_service_principal_cannot_list_gpu_types(self):
        error = self.refused(
            lambda: self.stub.ListGpuTypes(
                execution_pb2.ListGpuTypesRequest(), timeout=30, metadata=self.metadata(self.svc)
            )
        )
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(self.kind(error), "noninteractive_auth_unavailable")


class GpuTypeCLITests(_GpuTypeMixin, _LimitsBase):
    def cli(self, *args):
        return self.nest_db("account", *args)

    def audit_events(self):
        rows = self.sql(
            "SELECT event FROM security_audit_events "
            "WHERE event LIKE 'slurm_account.gpu_type.%%' ORDER BY id"
        )
        return [row["event"] for row in rows]

    def test_allow_show_forbid_and_audit(self):
        project = ["--project-id", str(self.project)]
        code, out, _ = self.cli("allow-gpu-type", "nano", "proj", "16gpus", "h200", *project)
        self.assertEqual(code, 0, out)
        self.assertIn("may now require GPU type h200 on partition 16gpus", out)
        code, _, err = self.cli("allow-gpu-type", "nano", "proj", "16gpus", "h200", *project)
        self.assertEqual(code, 1)
        self.assertIn("already", err)
        [link] = [
            link
            for link in self.accounts.mapping(self.project, self.platform_id).links
            if link.account.account_name == "proj"
        ]
        self.assertEqual(link.gpu_types, (("16gpus", "h200"),))
        code, out, _ = self.cli("forbid-gpu-type", "nano", "proj", "16gpus", "h200", *project)
        self.assertEqual(code, 0, out)
        self.assertEqual(
            self.audit_events(), ["slurm_account.gpu_type.added", "slurm_account.gpu_type.removed"]
        )

    def test_an_unlinked_account_or_bad_name_is_refused(self):
        project = ["--project-id", str(self.other)]
        code, _, err = self.cli("allow-gpu-type", "nano", "spare", "dev", "h200", *project)
        self.assertEqual(code, 1)
        self.assertIn("not linked", err)
        project = ["--project-id", str(self.project)]
        code, _, _ = self.cli("allow-gpu-type", "nano", "proj", "dev", "H200", *project)
        self.assertEqual(code, 2)

    def test_unlinking_the_account_removes_its_gpu_types(self):
        self.grant_gpu_type("proj", "dev", "h100")
        self.accounts.unlink_project(
            self.project, self.platform_id, "proj", operator="o", reason="r"
        )
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM project_platform_account_gpu_types"), [{"n": 0}]
        )

    def test_rows_are_operator_managed(self):
        self.grant_gpu_type("proj", "dev", "h100")
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), connect(self.url) as conn:
            conn.execute(
                "INSERT INTO project_platform_account_gpu_types "
                "(project_id, platform_id, slurm_account_id, partition, gpu_type) "
                "SELECT project_id, platform_id, slurm_account_id, 'dev', 'a100' "
                "FROM project_platform_accounts LIMIT 1"
            )
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), connect(self.url) as conn:
            conn.execute("DELETE FROM project_platform_account_gpu_types")
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM project_platform_account_gpu_types"), [{"n": 1}]
        )


class GpuTypeLimitTests(_GpuTypeMixin, _LimitsBase):
    """`h200` is capped at 16 GPUs per Project and 24 in total, `h100` at 4 per Project.
    Both Projects' default account `proj` may require `h200` on `16gpus`, and
    Project `alpha`'s uncapped `a100` there too."""

    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_gpu_types(_document(gpu_type_limits=LIMITS))
        for project in (self.project, self.other):
            self.entitle("proj", "16gpus", project=project)
            self.grant_gpu_type("proj", "16gpus", "h200", project=project)
        self.grant_gpu_type("proj", "16gpus", "a100")
        self.admission = self.limited_admission()

    def admit(self, user=None, project=None, kind="execution", **request):
        _, session_id = self.session(user or self.member)
        principal = Principal(user or self.member, "cli", frozenset({"jobs:run"}), session_id)
        return self.admission.admit(
            principal,
            project or self.project,
            SubmissionRequest(kind, **request),
            execution_id=uuid.uuid4().hex,
        )

    def reservation_of_latest(self) -> dict:
        [attempt] = self.attempts()[-1:]
        reservation = self.registry.reservation(attempt["id"])
        assert reservation is not None
        return reservation

    def refusal(self, **request):
        with self.assertRaises(AdmissionRefusedError) as caught:
            self.admit(**request)
        return caught.exception

    def test_a_projects_live_gpus_of_a_type_are_capped(self):
        self.admit(gpu=8, partition="16gpus", gpu_type="h200")
        self.admit(gpu=8, partition="16gpus", gpu_type="h200")
        attempts = len(self.attempts())
        refused = self.refusal(gpu=1, partition="16gpus", gpu_type="h200")
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")
        self.assertEqual(refused.code, grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertEqual(refused.details["limit_source"], "gpu_type_inventory")
        self.assertEqual((refused.details["current"], refused.details["limit"]), (16, 16))
        self.assertIn("'h200' GPUs reserved by the Project", str(refused))
        self.assertEqual(len(self.attempts()), attempts)  # nothing recorded
        reservation = self.reservation_of_latest()
        self.assertEqual((reservation["gpu"], reservation["gpu_type"]), (8, "h200"))
        self.assertEqual(
            reservation["limits"]["gpu_type"],
            {"gpu_type": "h200", "max_gpus_per_project": 16, "max_gpus": 24},
        )
        # Another type is not counted against it.
        self.admit(gpu=2, partition="16gpus", gpu_type="a100")

    def test_every_projects_live_gpus_of_a_type_are_capped_together(self):
        self.admit(gpu=16, partition="16gpus", gpu_type="h200")
        self.admit(
            user=self.outsider, project=self.other, gpu=8, partition="16gpus", gpu_type="h200"
        )
        refused = self.refusal(
            user=self.outsider, project=self.other, gpu=1, partition="16gpus", gpu_type="h200"
        )
        self.assertEqual(refused.reason, "limit_gpu_type_per_platform")
        self.assertEqual((refused.details["current"], refused.details["limit"]), (24, 24))

    def test_an_untyped_call_on_a_single_type_partition_counts_against_its_type(self):
        self.admit(gpu=4)  # dev offers only h100
        self.assertEqual(self.reservation_of_latest()["gpu_type"], "h100")
        refused = self.refusal(gpu=1)
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")

    def test_an_untyped_call_that_could_get_a_capped_type_is_refused(self):
        # 16gpus offers capped h200 among other types: leaving the type out must not
        # bypass the cap, even once it is saturated.
        self.admit(gpu=16, partition="16gpus", gpu_type="h200")
        attempts = len(self.attempts())
        for gpu in (16, 1, 0):  # even a CPU-only call holds the worker's default GPU
            with self.subTest(gpu=gpu):
                refused = self.refusal(gpu=gpu, partition="16gpus")
                self.assertEqual(refused.reason, "gpu_type_required")
                self.assertEqual(refused.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(len(self.attempts()), attempts)
        # Another, uncapped type on the same partition is still admitted.
        self.admit(gpu=4, partition="16gpus", gpu_type="a100")

    def test_an_untyped_call_where_no_cap_applies_is_unchanged(self):
        # Only h100 is capped now, and 16gpus offers no h100.
        limits = {"h100": {"max_gpus_per_project": 4}}
        self.use_gpu_types(_document(gpu_type_limits=limits))
        self.admission = self.limited_admission()
        self.admit(gpu=16, partition="16gpus")
        self.assertIsNone(self.reservation_of_latest()["gpu_type"])

    def test_an_undescribed_partition_is_refused_while_caps_apply(self):
        # `cpu` is selectable but not in the inventory: it could allocate a capped type.
        self.entitle("proj", "cpu")
        refused = self.refusal(gpu=1, partition="cpu")
        self.assertEqual(refused.reason, "gpu_type_required")

    def test_a_batch_script_on_a_capped_partition_is_refused(self):
        # Its own #SBATCH directives can allocate capped GPUs, even without `gpu`.
        for gpu in (1, 0):
            with self.subTest(gpu=gpu):
                refused = self.refusal(
                    kind="batch", workdir=self.batch_dir(), script="hello.sbatch", gpu=gpu
                )
                self.assertEqual(refused.reason, "gpu_type_limit_unbounded")
                self.assertEqual(refused.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(self.attempts(), [])

    def test_live_reservations_without_a_type_count_conservatively(self):
        # As across the 0034 upgrade, or before the operator set the limits: live
        # GPUs on 16gpus attributed to no type may be h200, so they count.
        self.use_gpu_types(_document())
        self.admission = self.limited_admission()
        self.admit(gpu=12, partition="16gpus")
        self.assertIsNone(self.reservation_of_latest()["gpu_type"])
        self.use_gpu_types(_document(gpu_type_limits=LIMITS))
        self.admission = self.limited_admission()
        self.admit(gpu=4, partition="16gpus", gpu_type="h200")
        refused = self.refusal(gpu=1, partition="16gpus", gpu_type="h200")
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")
        self.assertEqual(refused.details["current"], 16)
        # GPUs on dev, which offers no h200, never count against it.
        self.admit(gpu=2)

    def batch_on(self, partition):
        return self.admit(
            kind="batch", workdir=self.batch_dir(), script="hello.sbatch", partition=partition
        )

    def test_a_live_batch_script_from_before_the_caps_blocks_its_types(self):
        # Admitted before the operator set the limits, with no GPUs declared: its own
        # directives may hold any number of h200 GPUs, so h200 can't be counted.
        self.use_gpu_types(_document())
        self.admission = self.limited_admission()
        batch = self.batch_on("16gpus")
        self.use_gpu_types(_document(gpu_type_limits=LIMITS))
        self.admission = self.limited_admission()
        attempts = len(self.attempts())
        refused = self.refusal(gpu=1, partition="16gpus", gpu_type="h200")
        self.assertEqual(refused.reason, "limit_gpu_type_unbounded")
        self.assertEqual(refused.code, grpc.StatusCode.RESOURCE_EXHAUSTED)
        self.assertEqual(refused.details["limit_source"], "gpu_type_inventory")
        self.assertEqual(len(self.attempts()), attempts)
        # dev offers no h200: h100 is blocked only by a batch script there.
        self.admit(gpu=1)
        self.registry.finish_attempt(batch.attempt.id, "failed")
        self.admit(gpu=1, partition="16gpus", gpu_type="h200")

    def test_a_gpu_environment_build_must_be_countable(self):
        self.profile = dataclasses.replace(
            self.profile, shape=dataclasses.replace(self.profile.shape, env_build_gpus=1)
        )
        self.admission = self.limited_admission()
        digest = "sha256:" + "a" * 64
        # 16gpus offers capped h200 among other types: the build's untyped GPU may
        # land on h200 whatever the worker's type.
        attempts = len(self.attempts())
        for gpu_type in ("h200", "a100"):
            with self.subTest(gpu_type=gpu_type):
                refused = self.refusal(
                    gpu=1, partition="16gpus", gpu_type=gpu_type, environment_digest=digest
                )
                self.assertEqual(refused.reason, "gpu_type_limit_unbounded")
                self.assertIn("environment build", str(refused))
        self.assertEqual(len(self.attempts()), attempts)
        # dev offers only h100, which the reservation is attributed to.
        self.admit(gpu=1, environment_digest=digest)
        self.assertEqual(self.reservation_of_latest()["gpu_type"], "h100")
        # Without an environment no build runs.
        self.admit(gpu=1, partition="16gpus", gpu_type="a100")

    def build_elsewhere(self, gpus=1):
        """Builds on `16gpus` (which offers h200) for calls whose worker runs on dev."""
        self.profile = dataclasses.replace(
            self.profile,
            shape=dataclasses.replace(
                self.profile.shape, env_build_gpus=gpus, env_build_partition="16gpus"
            ),
        )

    def test_a_live_build_from_before_the_cap_counts_where_it_was_built(self):
        # Before h200 is capped, a call runs its worker on dev (h100) and builds on
        # 16gpus, where its build's GPU may be an h200. Its reservation counts
        # against h100, so only the recorded build partition shows it may hold h200.
        self.use_gpu_types(_document())
        self.build_elsewhere()
        self.admission = self.limited_admission()
        digest = "sha256:" + "a" * 64
        building = self.admit(gpu=1, environment_digest=digest)
        reservation = self.reservation_of_latest()
        self.assertEqual(reservation["gpu_type"], "h100")
        self.assertEqual(reservation["limits"]["build"], {"partition": "16gpus", "gpus": 1})
        self.use_gpu_types(_document(gpu_type_limits={"h200": {"max_gpus_per_project": 16}}))
        self.build_elsewhere()
        self.admission = self.limited_admission()
        refused = self.refusal(gpu=16, partition="16gpus", gpu_type="h200")
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")
        self.assertEqual(refused.details["current"], 1)
        # A running build still counts; once it is final, only the worker does.
        self.registry.record_build_submitting(building.attempt.id, "e" * 64)
        self.assertEqual(
            self.refusal(gpu=16, partition="16gpus", gpu_type="h200").reason,
            "limit_gpu_type_per_project",
        )
        self.registry.record_build_finished(building.attempt.id, succeeded=True)
        self.admit(gpu=16, partition="16gpus", gpu_type="h200")

    def test_a_live_build_without_recorded_provenance_counts_against_every_cap(self):
        # As for an attempt admitted before builds were recorded with reservations.
        self.use_gpu_types(_document())
        self.build_elsewhere()
        self.admission = self.limited_admission()
        reserve = self.admission._reservation
        with mock.patch.object(
            self.admission,
            "_reservation",
            lambda *a, **k: dataclasses.replace(
                reserve(*a, **k), build_partition=None, build_gpus=None
            ),
        ):
            self.admit(gpu=1, environment_digest="sha256:" + "a" * 64)
        self.assertNotIn("build", self.reservation_of_latest()["limits"])
        self.use_gpu_types(_document(gpu_type_limits={"h200": {"max_gpus_per_project": 16}}))
        self.build_elsewhere()
        self.admission = self.limited_admission()
        refused = self.refusal(gpu=16, partition="16gpus", gpu_type="h200")
        self.assertEqual(refused.details["current"], 1)

    def test_a_live_cpu_only_build_elsewhere_does_not_count(self):
        self.use_gpu_types(_document())
        self.build_elsewhere(gpus=0)
        self.admission = self.limited_admission()
        self.admit(gpu=1, environment_digest="sha256:" + "a" * 64)
        self.assertEqual(
            self.reservation_of_latest()["limits"]["build"], {"partition": "16gpus", "gpus": 0}
        )
        self.use_gpu_types(_document(gpu_type_limits={"h200": {"max_gpus_per_project": 16}}))
        self.build_elsewhere(gpus=0)
        self.admission = self.limited_admission()
        self.admit(gpu=16, partition="16gpus", gpu_type="h200")

    def test_a_cpu_only_environment_build_is_unchanged(self):
        self.assertEqual(self.profile.shape.env_build_gpus, 0)
        digest = "sha256:" + "a" * 64
        self.admit(gpu=1, partition="16gpus", gpu_type="a100", environment_digest=digest)

    def test_the_counted_occupancy_includes_unattributed_gpus(self):
        self.use_gpu_types(_document())
        self.admission = self.limited_admission()
        self.admit(gpu=12, partition="16gpus")
        self.use_gpu_types(_document(gpu_type_limits=LIMITS))
        self.admission = self.limited_admission()
        self.admit(gpu=2, partition="16gpus", gpu_type="h200")
        cap = self.admission.gpu_type_cap("h200")
        assert cap is not None
        caps = {"h200": cap}
        self.assertEqual(self.registry.gpu_type_usage(self.project, self.platform_id), {"h200": 2})
        self.assertEqual(
            self.registry.gpu_type_occupancy(self.project, self.platform_id, caps), {"h200": 14}
        )
        self.assertIsNone(self.admission.gpu_type_cap("a100"))

    def test_caps_apply_under_the_slurm_admission_policy_too(self):
        self.admission = self.limited_admission(
            limits=dataclasses.replace(PARTITION_LIMITS, policy="slurm")
        )
        self.admit(gpu=16, partition="16gpus", gpu_type="h200")
        refused = self.refusal(gpu=1, partition="16gpus", gpu_type="h200")
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")
        refused = self.refusal(gpu=1, partition="16gpus")
        self.assertEqual(refused.reason, "gpu_type_required")

    def test_finished_attempts_release_their_gpus(self):
        first = self.admit(gpu=16, partition="16gpus", gpu_type="h200")
        self.registry.finish_attempt(first.attempt.id, "failed")
        self.admit(gpu=16, partition="16gpus", gpu_type="h200")

    def test_a_controller_without_admission_limits_refuses_a_limited_type(self):
        admission = RegistryAdmission(
            self.db, self.backend, self.profile, self.platform_id, audit=self.audit
        )
        _, session_id = self.session(self.member)
        principal = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        with self.assertRaises(AdmissionRefusedError) as caught:
            admission.admit(
                principal,
                self.project,
                SubmissionRequest("execution", gpu=1, partition="16gpus", gpu_type="h200"),
                execution_id=uuid.uuid4().hex,
            )
        self.assertEqual(caught.exception.reason, "gpu_type_limit_unenforced")
        self.assertEqual(self.attempts(), [])


class ListGpuTypesTests(_GpuTypeMixin, _LimitsBase):
    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        self.use_gpu_types(_document(gpu_type_limits=LIMITS))
        self.entitle("proj", "16gpus")
        self.grant_gpu_type("proj", "16gpus", "h200")
        self.grant_gpu_type("proj", "16gpus", "a100")
        self.grant_gpu_type("proj", "dev", "h100")
        self.admission = self.limited_admission()
        self.stub = self.serve(self.admission)

    def listed(self, **metadata):
        return self.stub.ListGpuTypes(
            execution_pb2.ListGpuTypesRequest(), timeout=30, metadata=self.metadata(**metadata)
        )

    def test_only_granted_pairs_are_listed_with_their_limits_and_use(self):
        _, session_id = self.session(self.member)
        principal = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        self.admission.admit(
            principal,
            self.project,
            SubmissionRequest("execution", gpu=8, partition="16gpus", gpu_type="h200"),
            execution_id=uuid.uuid4().hex,
        )
        reply = self.listed()
        self.assertEqual((reply.platform, reply.inventory_version), (self.profile.id, 7))
        self.assertFalse(reply.inventory_stale)
        listed = {(g.partition, g.gpu_type): g for g in reply.gpu_types}
        # l40 is offered on 16gpus but not granted: never listed.
        self.assertEqual(sorted(listed), [("16gpus", "a100"), ("16gpus", "h200"), ("dev", "h100")])
        h200 = listed[("16gpus", "h200")]
        self.assertEqual(
            (h200.architecture, h200.max_gpus_per_node, h200.default_partition),
            ("x86_64", 16, False),
        )
        self.assertEqual((h200.max_gpus_per_project, h200.max_gpus), (16, 24))
        self.assertEqual((h200.project_gpus_in_use, h200.project_gpus_counted), (8, 8))
        self.assertTrue(listed[("dev", "h100")].default_partition)
        self.assertEqual(listed[("16gpus", "a100")].max_gpus_per_project, 0)  # no limit

    def test_another_project_sees_only_its_own_grants(self):
        token = self.token(self.outsider)
        self.assertEqual(list(self.listed(token=token, project=self.other).gpu_types), [])

    def test_a_revoked_grant_is_no_longer_listed(self):
        self.accounts.forbid_gpu_type(
            self.project, self.platform_id, "proj", "16gpus", "a100", operator="o", reason="r"
        )
        pairs = {(g.partition, g.gpu_type) for g in self.listed().gpu_types}
        self.assertNotIn(("16gpus", "a100"), pairs)

    def test_a_stale_inventory_says_so(self):
        stale = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        self.use_gpu_types(_document(verified_at=stale))
        self.stub = self.serve(self.limited_admission())
        self.assertTrue(self.listed().inventory_stale)

    def test_without_an_inventory_it_is_unsupported(self):
        self.profile = dataclasses.replace(self.profile, gpu_types=None)
        self.stub = self.serve(self.limited_admission())
        error = self.refused(self.listed)
        self.assertEqual(
            self.code_and_kind(error),
            (grpc.StatusCode.FAILED_PRECONDITION, "gpu_type_unsupported"),
        )

    def test_a_non_member_is_refused(self):
        token = self.token(self.outsider)
        error = self.refused(lambda: self.listed(token=token))
        self.assertIn(error.code(), (grpc.StatusCode.NOT_FOUND, grpc.StatusCode.PERMISSION_DENIED))
