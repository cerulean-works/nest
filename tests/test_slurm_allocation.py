"""Slurm allocation options, Platform Slurm profiles, Project defaults, grants and
observed Slurm metadata (E04, #166).

A call may set validated `sbatch` options (`qos`, `account`, `exclusive`) and select a
Platform Slurm profile; each option must be permitted by the profile the operator
configures (`<prefix>SLURM_PROFILES`), and a QoS, exclusive nodes or a restricted
profile also needs a grant of the Project's resolved Slurm account. A Project default
sits between the request and the profile. Exclusive jobs are reserved as whole nodes
from the node size the profile declares, or refused. Each attempt records what Slurm
reported about its allocation, shown in `ExecutionStatus.observed_slurm` (field 26).
No live Slurm job is involved: FakeHpc and a disposable PostgreSQL only.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import UTC, datetime
from typing import Any, cast

import cloudpickle
import grpc
import pytest
from test_admission_limits import _LimitsBase
from test_call_gpu_type import LIMITS, _document, _GpuTypeMixin, _problems, _settings
from test_call_partition import PARTITION_LIMITS
from test_registry_admission import OPS

import nest
from nest.accounting import AccountingCollector
from nest.admission import AdmissionRefusedError, SubmissionRequest
from nest.authz import Principal
from nest.backends.slurm import SlurmBackend
from nest.client import build_request, required_features
from nest.config import JobShapePolicy, load_controller_config
from nest.db.accounting import AccountingQueue
from nest.db.executions import ResolvedOption, SlurmObservation, request_digest
from nest.detached import observed_slurm_message
from nest.proto import execution_pb2
from nest.remote import Resources
from nest.slurm_options import (
    DEFAULT_PROFILES,
    NATIVE_PROFILE,
    NodeSize,
    SlurmEntitlement,
    SlurmOptionError,
    SlurmOptions,
    is_allocation_flag,
    parse_profiles,
    requested_digest_options,
    resolve,
)

ALLOCATION = ["sbatch.qos", "sbatch.account", "sbatch.exclusive"]


def _profiles(**overrides):
    tuned = {
        "id": "tuned",
        "version": 3,
        "defaults": {"srun": {"cpu_bind": "cores"}},
        "overridable": ["srun.cpu_bind", "srun.mem_bind", *ALLOCATION],
        "exclusive_nodes": {"dev": {"cpus": 8, "gpus": 2}},
    }
    document = {
        "default": "tuned",
        "profiles": [
            tuned,
            {
                "id": "latency",
                "version": 1,
                "restricted": True,
                "defaults": {"srun": {"hint": "nomultithread"}, "sbatch": {"qos": "fast"}},
                "overridable": ["srun.hint"],
            },
        ],
    }
    document.update(overrides)
    return document


# The model ---------------------------------------------------------------------------


def test_without_configuration_only_the_native_profile_exists():
    assert DEFAULT_PROFILES.default == "native"
    assert DEFAULT_PROFILES.select(None, SlurmEntitlement()) is NATIVE_PROFILE
    # The native profile permits no allocation option.
    for option in ALLOCATION:
        assert option not in NATIVE_PROFILE.overridable


def test_a_configuration_defines_versioned_profiles_and_keeps_native():
    profiles = parse_profiles(_profiles())
    assert [p.id for p in profiles.profiles] == ["native", "tuned", "latency"]
    tuned = profiles.select(None, SlurmEntitlement())
    assert (tuned.id, tuned.version) == ("tuned", 3)
    assert tuned.node_size("dev") == NodeSize(8, 2)
    assert tuned.node_size("other") is None
    assert profiles.select("native", SlurmEntitlement()) is profiles.get("native")


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ([], "JSON object"),
        ({"profiles": []}, "non-empty list"),
        ({"profiles": [{"id": "a", "version": 1}], "extra": 1}, "Unknown Slurm profiles key"),
        ({"profiles": [{"id": "a", "version": 1, "colour": "red"}]}, "Unknown Slurm profile key"),
        ({"profiles": [{"id": "a b", "version": 1}]}, "Invalid Slurm profile ID"),
        ({"profiles": [{"id": "a", "version": "1"}]}, "integer"),
        ({"profiles": [{"id": "a", "version": 1}, {"id": "a", "version": 2}]}, "more than once"),
        ({"default": "missing", "profiles": [{"id": "a", "version": 1}]}, "not defined"),
        (
            {"default": "a", "profiles": [{"id": "a", "version": 1, "restricted": True}]},
            "cannot be restricted",
        ),
        (
            {"profiles": [{"id": "a", "version": 1, "overridable": ["sbatch.exclusive"]}]},
            "node size",
        ),
        (
            {"profiles": [{"id": "a", "version": 1, "defaults": {"sbatch": {"account": "x"}}}]},
            "account mapping",
        ),
        (
            {"profiles": [{"id": "a", "version": 1, "defaults": {"srun": {"cpu_bind": "x;id"}}}]},
            "does not accept",
        ),
        (
            {
                "profiles": [
                    {
                        "id": "a",
                        "version": 1,
                        "defaults": {"srun": {"cpu_bind": "cores", "hint": "compute_bound"}},
                    }
                ]
            },
            "cannot be combined",
        ),
        (
            {
                "profiles": [
                    {
                        "id": "a",
                        "version": 1,
                        "overridable": ["sbatch.exclusive"],
                        "exclusive_nodes": {"dev": {"cpus": 0, "gpus": 1}},
                    }
                ]
            },
            "at least one CPU",
        ),
    ],
)
def test_an_invalid_profile_configuration_is_refused(document, message):
    with pytest.raises(ValueError, match=message):
        parse_profiles(document)


def test_selecting_a_profile_never_grants_anything():
    profiles = parse_profiles(_profiles())
    with pytest.raises(SlurmOptionError) as caught:
        profiles.select("nope", SlurmEntitlement())
    assert caught.value.code == "unknown_profile"
    with pytest.raises(SlurmOptionError) as caught:
        profiles.select("latency", SlurmEntitlement())
    assert caught.value.code == "not_entitled"
    latency = profiles.select("latency", SlurmEntitlement(profiles=frozenset({"latency"})))
    # The restricted profile's QoS default still needs its own QoS grant.
    with pytest.raises(SlurmOptionError) as caught:
        resolve(None, distributed=True, profile=latency)
    assert (caught.value.code, caught.value.option) == ("not_entitled", "sbatch.qos")
    resolved = resolve(
        None,
        distributed=True,
        profile=latency,
        entitlement=SlurmEntitlement(qos=frozenset({"fast"})),
    )
    assert resolved.sbatch_args() == ("--qos=fast",)
    assert resolved.srun_args() == ("--hint=nomultithread",)


def test_two_contrasting_profiles_lower_the_same_call_differently():
    profiles = parse_profiles(_profiles())
    entitlement = SlurmEntitlement(qos=frozenset({"fast"}), profiles=frozenset({"latency"}))
    tuned = resolve(None, distributed=True, profile=profiles.select(None, entitlement))
    latency = resolve(
        {"profile": "latency"},
        distributed=True,
        profile=profiles.select("latency", entitlement),
        entitlement=entitlement,
    )
    assert (tuned.sbatch_args(), tuned.srun_args()) == ((), ("--cpu-bind=cores",))
    assert (latency.sbatch_args(), latency.srun_args()) == (
        ("--qos=fast",),
        ("--hint=nomultithread",),
    )
    assert (tuned.profile_id, tuned.profile_origin) == ("tuned", "platform")
    assert (latency.profile_id, latency.profile_origin) == ("latency", "request")
    # A single-process call gets no step defaults, only the allocation's.
    single = profiles.get("tuned")
    assert single is not None
    assert resolve(None, distributed=False, profile=single).options == ()


def test_each_layer_resolves_in_order_with_its_origin():
    tuned = parse_profiles(_profiles()).get("tuned")
    assert tuned is not None
    entitlement = SlurmEntitlement(qos=frozenset({"high", "low"}))
    resolved = resolve(
        {"sbatch": {"qos": "high"}},
        distributed=True,
        profile=tuned,
        project={"sbatch": {"qos": "low"}, "srun": {"mem_bind": "local"}},
        entitlement=entitlement,
    )
    assert [(o.section, o.name, o.value, o.origin) for o in resolved.options] == [
        ("sbatch", "qos", "high", "request"),
        ("srun", "cpu_bind", "cores", "profile"),
        ("srun", "mem_bind", "local", "project"),
    ]


def test_a_project_default_cannot_name_an_account_or_a_profile():
    tuned = parse_profiles(_profiles()).get("tuned")
    assert tuned is not None
    for project, option in (
        ({"sbatch": {"account": "x"}}, "sbatch.account"),
        ({"profile": "x"}, "profile"),
    ):
        with pytest.raises(SlurmOptionError) as caught:
            resolve(None, distributed=False, profile=tuned, project=project)
        assert (caught.value.code, caught.value.option) == ("not_permitted", option)


def test_an_explicit_account_needs_the_registrys_authorization():
    tuned = parse_profiles(_profiles()).get("tuned")
    assert tuned is not None
    with pytest.raises(SlurmOptionError) as caught:
        resolve({"sbatch": {"account": "chem"}}, distributed=False, profile=tuned)
    assert caught.value.code == "not_entitled"
    resolved = resolve(
        {"sbatch": {"account": "chem"}},
        distributed=False,
        profile=tuned,
        entitlement=SlurmEntitlement(accounts=frozenset({"chem"})),
    )
    # Recorded, but passed by the backend's own --account, never as a second flag.
    assert resolved.value("sbatch", "account") == "chem"
    assert resolved.sbatch_args() == ()


def test_exclusive_is_a_bare_flag_and_needs_a_grant():
    tuned = parse_profiles(_profiles()).get("tuned")
    assert tuned is not None
    assert SlurmOptions.parse({"sbatch": {"exclusive": True}}) == SlurmOptions.parse(
        {"sbatch": {"exclusive": "true"}}
    )
    with pytest.raises(SlurmOptionError) as caught:
        resolve({"sbatch": {"exclusive": True}}, distributed=False, profile=tuned)
    assert caught.value.code == "not_entitled"
    resolved = resolve(
        {"sbatch": {"exclusive": True}},
        distributed=False,
        profile=tuned,
        entitlement=SlurmEntitlement(exclusive=True),
    )
    assert resolved.exclusive and resolved.sbatch_args() == ("--exclusive",)
    for value in (False, "false", "user", "1"):
        with pytest.raises(SlurmOptionError):
            SlurmOptions.parse({"sbatch": {"exclusive": value}})


@pytest.mark.parametrize(
    ("flag", "accepted"),
    [
        ("--qos=high", True),
        ("--exclusive", True),
        ("--qos=high;id", False),
        ("--qos=$(id)", False),
        ("--qos", False),
        ("--exclusive=user", False),
        ("--account=chem", False),  # the backend's own --account, never an option flag
        ("--cpu-bind=cores", False),
        ("--wrap=id", False),
        (["--exclusive"], False),
    ],
)
def test_the_backend_accepts_only_lowered_allocation_flags(flag, accepted):
    assert is_allocation_flag(flag) is accepted


def test_the_digest_includes_a_profile_only_when_selected():
    assert requested_digest_options(SlurmOptions()) == {}
    assert requested_digest_options(SlurmOptions.parse({"profile": "latency"})) == {
        "slurm": {"profile": "latency"}
    }
    assert request_digest("execution", {"slurm": {"profile": "a"}}) != request_digest(
        "execution", {"slurm": {"profile": "b"}}
    )


# SDK ---------------------------------------------------------------------------------


def test_the_sdk_sends_allocation_options_and_needs_the_profile_capability():
    @nest.remote(gpu=1, slurm={"sbatch": {"qos": "high", "exclusive": True}, "profile": "latency"})
    def f():
        return 1

    request = build_request(lambda: 1, f.resources, None, (), {})
    assert dict(request.slurm.sbatch) == {"exclusive": "true", "qos": "high"}
    assert request.slurm.profile == "latency"
    assert {"slurm", "slurm_profile"} <= set(required_features(request))
    # Options without a profile don't need the profile capability.
    plain = Resources(gpu=1, slurm=SlurmOptions.parse({"sbatch": {"qos": "high"}}))
    assert "slurm_profile" not in required_features(build_request(lambda: 1, plain, None, (), {}))


# Configuration -----------------------------------------------------------------------


def test_a_platform_reads_its_slurm_profiles():
    config = load_controller_config(
        _settings(NEST_PLATFORM_BIG_SLURM_PROFILES=json.dumps(_profiles()))
    )
    big, small = config.platforms["big"], config.platforms["small"]
    assert big.slurm_profiles.default == "tuned"
    assert small.slurm_profiles is DEFAULT_PROFILES


def test_a_profiles_file_is_read(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(_profiles()))
    config = load_controller_config(_settings(NEST_PLATFORM_BIG_SLURM_PROFILES_FILE=str(path)))
    assert config.platforms["big"].slurm_profiles.get("latency") is not None


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            {
                "NEST_PLATFORM_BIG_SLURM_PROFILES": "{}",
                "NEST_PLATFORM_BIG_SLURM_PROFILES_FILE": "/x",
            },
            "Set only one of",
        ),
        ({"NEST_PLATFORM_BIG_SLURM_PROFILES": "{"}, "is not valid JSON"),
        ({"NEST_PLATFORM_BIG_SLURM_PROFILES": "[]"}, "JSON object"),
        (
            {
                "NEST_PLATFORM_BIG_SLURM_PROFILES": json.dumps(
                    _profiles(
                        profiles=[
                            {
                                "id": "t",
                                "version": 1,
                                "overridable": ["sbatch.exclusive"],
                                "exclusive_nodes": {"elsewhere": {"cpus": 8, "gpus": 0}},
                            }
                        ],
                        default="t",
                    )
                )
            },
            "neither NEST_PLATFORM_BIG_PARTITION nor listed",
        ),
    ],
)
def test_an_invalid_profiles_setting_fails_at_startup(extra, message):
    assert message in _problems(_settings(**extra))


def _sized(**nodes):
    """Profiles whose tuned and latency profiles declare `nodes` (per profile)."""
    document = _profiles()
    for profile, sizes in zip(document["profiles"], nodes.values(), strict=False):
        profile["exclusive_nodes"] = sizes
        profile["overridable"] = sorted({*profile.get("overridable", []), "sbatch.exclusive"})
    return json.dumps(document)


def test_exclusive_node_sizes_must_agree_with_the_gpu_inventory():
    inventory = {"NEST_PLATFORM_BIG_GPU_TYPES": json.dumps(_document())}
    # dev's h100 nodes hold 8 GPUs per the inventory; 16gpus' h200 nodes 16.
    good = _sized(tuned={"dev": {"cpus": 8, "gpus": 8}, "16gpus": {"cpus": 32, "gpus": 16}})
    load_controller_config(_settings(**inventory, NEST_PLATFORM_BIG_SLURM_PROFILES=good))
    undersized = _sized(tuned={"dev": {"cpus": 8, "gpus": 4}})
    problems = _problems(_settings(**inventory, NEST_PLATFORM_BIG_SLURM_PROFILES=undersized))
    assert "partition 'dev' declares fewer GPUs than the GPU type inventory's 8" in problems
    # 16gpus offers h200 (16 per node) among smaller types: the largest bounds it.
    mixed = _sized(tuned={"16gpus": {"cpus": 32, "gpus": 4}})
    problems = _problems(_settings(**inventory, NEST_PLATFORM_BIG_SLURM_PROFILES=mixed))
    assert "partition '16gpus' declares fewer GPUs than the GPU type inventory's 16" in problems
    # Without an inventory the node size is the operator's alone.
    load_controller_config(_settings(NEST_PLATFORM_BIG_SLURM_PROFILES=undersized))


def test_profiles_must_declare_one_node_size_per_partition():
    differing = _sized(
        tuned={"dev": {"cpus": 8, "gpus": 8}}, latency={"dev": {"cpus": 8, "gpus": 16}}
    )
    problems = _problems(_settings(NEST_PLATFORM_BIG_SLURM_PROFILES=differing))
    assert "profiles declare different exclusive node sizes for partition 'dev'" in problems
    same = _sized(tuned={"dev": {"cpus": 8, "gpus": 8}}, latency={"dev": {"cpus": 8, "gpus": 8}})
    load_controller_config(_settings(NEST_PLATFORM_BIG_SLURM_PROFILES=same))


# Observed metadata -------------------------------------------------------------------


def _attempt(options, account="proj") -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(id=7, options=options, slurm_account=account)


def test_an_observation_is_compared_but_never_names_the_account():
    observation = SlurmObservation(
        7, "sacct", datetime(2026, 12, 10, tzinfo=UTC), "dev", "high", "proj", "gn[01-02]"
    )
    attempt = _attempt(
        {
            "partition": ResolvedOption.requested("dev"),
            "sbatch.qos": ResolvedOption.requested("high"),
        }
    )
    message = observed_slurm_message(attempt, observation)
    assert (message.source, message.partition, message.qos, message.node_list) == (
        "sacct",
        "dev",
        "high",
        "gn[01-02]",
    )
    assert message.HasField("account_matches") and message.account_matches
    assert list(message.mismatches) == []
    assert "proj" not in str(message)

    moved = dataclasses.replace(observation, partition="other", qos="normal", account="spare")
    message = observed_slurm_message(attempt, moved)
    assert list(message.mismatches) == ["partition", "qos", "account"]
    assert not message.account_matches
    # Nothing reported is never a mismatch; no QoS asked for is never compared.
    sparse = SlurmObservation(7, "squeue", observation.observed_at)
    message = observed_slurm_message(_attempt({}), sparse)
    assert not message.HasField("account_matches") and list(message.mismatches) == []


def test_the_status_field_number_is_26():
    status = cast(Any, execution_pb2.ExecutionStatus.DESCRIPTOR)
    options = cast(Any, execution_pb2.SlurmOptions.DESCRIPTOR)
    assert status.fields_by_name["observed_slurm"].number == 26
    assert options.fields_by_name["profile"].number == 3


# Registry-backed Controller (PostgreSQL + FakeHpc) -------------------------------------


class RegistryAllocationTests(_LimitsBase):
    def setUp(self):
        super().setUp()
        self.backend = SlurmBackend(
            dataclasses.replace(self.backend.config, shape=JobShapePolicy(memory_per_gpu_mb=1024))
        )
        self.partition = self.profile.partition
        document = _profiles()
        document["profiles"][0]["exclusive_nodes"] = {self.partition: {"cpus": 8, "gpus": 2}}
        self.serve_with(document)

    def serve_with(self, document):
        self.profile = dataclasses.replace(self.profile, slurm_profiles=parse_profiles(document))
        self.stub = self.serve(self.limited_admission())

    def call(self, slurm=None, *, nodes=0, gpu=1):
        def where():
            import os

            return os.environ.get("SLURM_JOB_ID")

        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((where, (), {})), gpu=gpu, nodes=nodes
        )
        for section, options in (slurm or {}).items():
            if section == "profile":
                request.slurm.profile = options
            else:
                getattr(request.slurm, section).update(options)
        rpc = self.stub.ExecuteDistributed if nodes else self.stub.Execute
        response = rpc(request, timeout=60, metadata=self.metadata())
        return cloudpickle.loads(response.result)

    def grant(self, option, value="true", account="proj"):
        self.accounts.allow_slurm_grant(
            self.project, self.platform_id, account, option, value, **OPS
        )

    def worker_flags(self):
        [worker] = self.sbatch_calls()
        return worker["flags"]

    def options(self):
        [attempt] = self.attempts()
        recorded = self.registry.get_attempt(attempt["id"])
        assert recorded is not None
        return recorded.options

    def test_a_granted_qos_reaches_sbatch_and_is_observed(self):
        self.grant("qos", "high")
        self.call({"sbatch": {"qos": "high"}})
        self.assertIn("--qos=high", self.worker_flags())
        options = self.options()
        self.assertEqual(options["sbatch.qos"], ResolvedOption.requested("high"))
        self.assertEqual(
            options["slurm.profile"],
            ResolvedOption.defaulted({"id": "tuned", "version": 3}, "platform"),
        )
        # Slurm accounting's final record becomes the attempt's observation.
        collector = AccountingCollector(
            AccountingQueue(self.db),
            self.backend,
            self.platform_id,
            interval=0.01,
            batch=10,
            deadline=3600,
        )
        self.assertEqual(collector.collect(), 1)
        [execution] = self.sql("SELECT execution_id FROM executions")
        status = self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=execution["execution_id"]),
            timeout=30,
            metadata=self.metadata(),
        )
        observed = status.observed_slurm
        self.assertEqual(
            (observed.source, observed.partition, observed.qos), ("sacct", self.partition, "high")
        )
        self.assertTrue(observed.account_matches)
        self.assertEqual(list(observed.mismatches), [])

    def test_an_ungranted_or_unpermitted_option_never_reaches_sbatch(self):
        error = self.refused(lambda: self.call({"sbatch": {"qos": "high"}}))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("[slurm_option_not_permitted]", error.details())
        error = self.refused(lambda: self.call({"profile": "latency"}))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        error = self.refused(lambda: self.call({"profile": "nope"}))
        self.assertEqual(error.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertIn("[slurm_profile_unknown]", error.details())
        # The native profile permits no allocation option, even with a grant.
        self.grant("qos", "high")
        error = self.refused(lambda: self.call({"profile": "native", "sbatch": {"qos": "high"}}))
        self.assertIn("[slurm_option_not_permitted]", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])

    def test_an_explicit_account_is_authorized_by_the_account_registry(self):
        self.call({"sbatch": {"account": "spare"}})
        self.assertIn("--account=spare", self.worker_flags())
        self.assertEqual(self.options()["sbatch.account"], ResolvedOption.requested("spare"))
        [attempt] = self.attempts()
        self.assertEqual(attempt["slurm_account"], "spare")
        error = self.refused(lambda: self.call({"sbatch": {"account": "nope"}}))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(len(self.sbatch_calls()), 1)

    def test_an_exclusive_job_reserves_whole_nodes(self):
        self.grant("exclusive")
        self.call({"sbatch": {"exclusive": "true"}})
        self.assertIn("--exclusive", self.worker_flags())
        [audit] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertTrue(audit.details["exclusive"])
        # 8 CPUs and 2 GPUs per node, as the profile declares, not the call's 1 GPU.
        self.assertEqual((audit.details["cpu"], audit.details["gpu"]), (8, 2))

    def test_exclusive_beyond_the_admission_limits_is_refused(self):
        self.grant("exclusive")
        # Two whole nodes hold 4 GPUs, above the 2 a request may reserve.
        error = self.refused(lambda: self.call({"sbatch": {"exclusive": "true"}}, nodes=2))
        self.assertIn("limit", error.details())
        self.assertEqual(self.sbatch_calls(), [])

    def test_exclusive_on_an_undeclared_partition_is_refused(self):
        document = _profiles()  # declares only "dev"
        document["profiles"][0]["exclusive_nodes"] = {"elsewhere": {"cpus": 8, "gpus": 2}}
        self.serve_with(document)
        self.grant("exclusive")
        error = self.refused(lambda: self.call({"sbatch": {"exclusive": "true"}}))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("[slurm_exclusive_unaccounted]", error.details())
        self.assertEqual(self.sbatch_calls(), [])

    def test_project_defaults_and_the_default_profile_apply_without_slurm(self):
        self.accounts.set_slurm_defaults(
            self.project, self.platform_id, {"srun": {"mem_bind": "local"}}, **OPS
        )
        self.call(nodes=1)
        options = self.options()
        self.assertEqual(options["srun.cpu_bind"], ResolvedOption.defaulted("cores", "profile"))
        self.assertEqual(options["srun.mem_bind"], ResolvedOption.defaulted("local", "project"))
        [worker] = self.sbatch_calls()
        self.assertEqual(worker["args"][12:], ["--cpu-bind=cores --mem-bind=local"])

    def test_a_project_default_the_profile_no_longer_permits_is_refused(self):
        self.accounts.set_slurm_defaults(
            self.project, self.platform_id, {"srun": {"distribution": "block"}}, **OPS
        )
        error = self.refused(lambda: self.call(nodes=1))
        self.assertIn("[slurm_option_not_permitted]", error.details())
        self.assertEqual(self.sbatch_calls(), [])

    def test_a_restricted_profile_needs_its_grant(self):
        self.grant("profile", "latency")
        self.grant("qos", "fast")
        self.call({"profile": "latency"}, nodes=1)
        self.assertIn("--qos=fast", self.worker_flags())
        options = self.options()
        self.assertEqual(
            options["slurm.profile"], ResolvedOption.requested({"id": "latency", "version": 1})
        )
        self.assertEqual(options["sbatch.qos"], ResolvedOption.defaulted("fast", "profile"))

    def test_a_revoked_grant_is_refused_when_the_attempt_is_recorded(self):
        self.grant("qos", "high")
        original = self.admission_class_begin()

        def revoke_then_begin(registry, *args, **kwargs):
            self.accounts.forbid_slurm_grant(
                self.project, self.platform_id, "proj", "qos", "high", **OPS
            )
            return original(registry, *args, **kwargs)

        from unittest import mock

        from nest.db.executions import ExecutionRegistry

        with mock.patch.object(
            ExecutionRegistry, "begin_attempt", autospec=True, side_effect=revoke_then_begin
        ):
            error = self.refused(lambda: self.call({"sbatch": {"qos": "high"}}))
        self.assertEqual(error.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("no longer holds", error.details())
        self.assertEqual(self.sbatch_calls(), [])

    def admission_class_begin(self):
        from nest.db.executions import ExecutionRegistry

        return ExecutionRegistry.begin_attempt

    def test_the_cli_manages_grants_and_project_defaults_with_audit(self):
        platform, project = str(self.platform_id), str(self.project)
        code, out, _ = self.nest_db(
            "account", "allow-slurm-grant", platform, "proj", "qos", "high", "--project-id", project
        )
        self.assertEqual(code, 0, out)
        code, _, _ = self.nest_db(
            "account", "allow-slurm-grant", platform, "proj", "exclusive", "--project-id", project
        )
        self.assertEqual(code, 0)
        code, out, _ = self.nest_db(
            "account",
            "slurm-defaults",
            platform,
            "--project-id",
            project,
            "--set",
            '{"srun": {"mem_bind": "local"}}',
        )
        self.assertEqual(code, 0, out)
        mapping = self.accounts.mapping(self.project, self.platform_id)
        link = mapping.link("proj")
        assert link is not None
        self.assertEqual(link.slurm_grants, (("exclusive", "true"), ("qos", "high")))
        self.assertEqual(mapping.slurm_defaults, {"srun": {"mem_bind": "local"}})
        # A Project default can't set an account; invalid JSON and grants are refused.
        for args in (
            (
                "slurm-defaults",
                platform,
                "--project-id",
                project,
                "--set",
                '{"sbatch": {"account": "x"}}',
            ),
            ("slurm-defaults", platform, "--project-id", project, "--set", "{"),
            ("allow-slurm-grant", platform, "proj", "qos", "a;b", "--project-id", project),
        ):
            with self.subTest(args):
                code, _, err = self.nest_db("account", *args)
                self.assertEqual(code, 2, err)
        code, _, _ = self.nest_db(
            "account",
            "forbid-slurm-grant",
            platform,
            "proj",
            "qos",
            "high",
            "--project-id",
            project,
        )
        self.assertEqual(code, 0)
        code, _, _ = self.nest_db(
            "account", "slurm-defaults", platform, "--project-id", project, "--clear"
        )
        self.assertEqual(code, 0)
        events = [
            r["event"]
            for r in self.sql(
                "SELECT event FROM security_audit_events WHERE event LIKE 'slurm_account.slurm_grant.%%' "
                "OR event LIKE 'project.slurm_defaults.%%' ORDER BY id"
            )
        ]
        self.assertEqual(
            events,
            [
                "slurm_account.slurm_grant.added",
                "slurm_account.slurm_grant.added",
                "project.slurm_defaults.set",
                "slurm_account.slurm_grant.removed",
                "project.slurm_defaults.cleared",
            ],
        )
        # Unlinking the account removes its grants with it.
        self.accounts.allow_slurm_grant(self.project, self.platform_id, "spare", "qos", "x", **OPS)
        self.accounts.unlink_project(self.project, self.platform_id, "spare", **OPS)
        self.assertEqual(
            self.sql(
                "SELECT count(*) AS n FROM project_platform_account_slurm_grants WHERE value = 'x'"
            ),
            [{"n": 0}],
        )

    def test_the_database_refuses_grants_and_defaults_without_an_operator(self):
        import psycopg

        mapping = self.accounts.mapping(self.project, self.platform_id)
        link = mapping.link("proj")
        assert link is not None
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.sql(
                "INSERT INTO project_platform_account_slurm_grants (project_id, platform_id, "
                "slurm_account_id, option, value) VALUES (%s, %s, %s, 'qos', 'high')",
                self.project,
                self.platform_id,
                link.account.id,
            )
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.sql(
                "INSERT INTO project_platform_slurm_defaults (project_id, platform_id, options) "
                "VALUES (%s, %s, '{}')",
                self.project,
                self.platform_id,
            )


class ExclusiveGpuTypeTests(_GpuTypeMixin, _LimitsBase):
    """A profile's node size is an aggregate GPU count, not a per-type composition, so
    an exclusive call with an explicit GPU type is refused before `sbatch`."""

    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        document = _profiles()
        document["profiles"][0]["exclusive_nodes"] = {"16gpus": {"cpus": 32, "gpus": 16}}
        self.use_gpu_types(slurm_profiles=parse_profiles(document))
        self.entitle("proj", "16gpus")
        self.grant_gpu_type("proj", "16gpus", "h200")
        self.accounts.allow_slurm_grant(
            self.project, self.platform_id, "proj", "exclusive", "true", **OPS
        )
        self.stub = self.serve(self.limited_admission())

    def call(self, gpu_type=""):
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})),
            gpu=1,
            partition="16gpus",
            gpu_type=gpu_type,
        )
        request.slurm.sbatch.update({"exclusive": "true"})
        response = self.stub.Execute(request, timeout=60, metadata=self.metadata())
        return cloudpickle.loads(response.result)

    def test_exclusive_with_an_explicit_gpu_type_is_refused(self):
        error = self.refused(lambda: self.call("h200"))
        self.assertEqual(error.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn("[slurm_exclusive_gpu_type_unproven]", error.details())
        self.assertEqual(self.sbatch_calls(), [])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM executions"), [{"n": 0}])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM execution_reservations"), [{"n": 0}])

    def test_untyped_exclusive_still_reserves_whole_nodes(self):
        self.assertEqual(self.call(), 42)
        [worker] = [c for c in self.sbatch_calls() if c["script"].endswith("worker.sbatch")]
        self.assertIn("--exclusive", worker["flags"])
        [audit] = [
            e for e in self.audit.events(event="execution.admit") if e.outcome == "succeeded"
        ]
        self.assertEqual((audit.details["cpu"], audit.details["gpu"]), (32, 16))


CAPS = {**LIMITS, "h100": {"max_gpus_per_project": 8}}


class ExclusiveGpuTypeLimitTests(_GpuTypeMixin, _LimitsBase):
    """Per-type GPU caps (#192) with exclusive allocations: the inventory caps `h100`
    (the only type of `dev`, 8 per node) at 8 per Project and `h200` (one of
    `16gpus`' types). The tuned profile declares whole nodes of 8 GPUs on `dev` and
    16 on `16gpus`. Whole-node GPUs are attributed and counted under the admission
    lock."""

    limits = PARTITION_LIMITS

    def setUp(self):
        super().setUp()
        document = _profiles()
        document["profiles"][0]["exclusive_nodes"] = {
            "dev": {"cpus": 8, "gpus": 8},
            "16gpus": {"cpus": 32, "gpus": 16},
        }
        self.use_gpu_types(_document(gpu_type_limits=CAPS), slurm_profiles=parse_profiles(document))
        self.entitle("proj", "16gpus")
        self.grant_gpu_type("proj", "16gpus", "h200")
        self.grant_gpu_type("proj", "dev", "h100")
        self.accounts.allow_slurm_grant(
            self.project, self.platform_id, "proj", "exclusive", "true", **OPS
        )
        self.admission = self.limited_admission()

    def admit(self, exclusive=True, **request):
        _, session_id = self.session(self.member)
        principal = Principal(self.member, "cli", frozenset({"jobs:run"}), session_id)
        slurm = SlurmOptions.parse({"sbatch": {"exclusive": True}} if exclusive else None)
        return self.admission.admit(
            principal,
            self.project,
            SubmissionRequest("execution", slurm=slurm, **request),
            execution_id=uuid.uuid4().hex,
        )

    def refusal(self, **request):
        attempts = len(self.attempts())
        with self.assertRaises(AdmissionRefusedError) as caught:
            self.admit(**request)
        self.assertEqual(len(self.attempts()), attempts)  # nothing recorded
        return caught.exception

    def reservation_of_latest(self) -> dict:
        [attempt] = self.attempts()[-1:]
        reservation = self.registry.reservation(attempt["id"])
        assert reservation is not None
        return reservation

    def test_whole_node_gpus_count_against_the_partitions_only_type(self):
        self.admit(gpu=1)
        reservation = self.reservation_of_latest()
        self.assertEqual((reservation["gpu"], reservation["gpu_type"]), (8, "h100"))
        self.assertEqual(reservation["limits"]["gpu_type"]["gpu_type"], "h100")
        # The node's 8 h100s fill the Project's cap: one more h100 is refused.
        refused = self.refusal(gpu=1, exclusive=False)
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")
        self.assertEqual((refused.details["current"], refused.details["limit"]), (8, 8))

    def test_a_cpu_only_exclusive_call_still_counts_the_nodes_gpus(self):
        self.admit(gpu=0, cpu=1)
        reservation = self.reservation_of_latest()
        self.assertEqual((reservation["gpu"], reservation["gpu_type"]), (8, "h100"))
        refused = self.refusal(gpu=1, gpu_type="h100", exclusive=False)
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")

    def test_whole_nodes_above_the_cap_are_refused(self):
        self.admit(gpu=1, exclusive=False)
        refused = self.refusal(gpu=1)
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")
        self.assertEqual(refused.details["current"], 1)

    def test_untyped_exclusive_on_a_mixed_partition_is_refused(self):
        refused = self.refusal(gpu=1, partition="16gpus")
        self.assertEqual(refused.reason, "gpu_type_required")

    def test_typed_exclusive_is_refused_whatever_the_cap(self):
        for partition, gpu_type in (("16gpus", "h200"), ("dev", "h100")):
            with self.subTest(gpu_type=gpu_type):
                refused = self.refusal(gpu=1, partition=partition, gpu_type=gpu_type)
                self.assertEqual(refused.reason, "slurm_exclusive_gpu_type_unproven")
        self.assertEqual(self.sbatch_calls(), [])

    def test_a_project_default_exclusive_is_counted_the_same(self):
        self.accounts.set_slurm_defaults(
            self.project, self.platform_id, {"sbatch": {"exclusive": "true"}}, **OPS
        )
        self.admit(gpu=1, exclusive=False)
        reservation = self.reservation_of_latest()
        self.assertEqual((reservation["gpu"], reservation["gpu_type"]), (8, "h100"))
        refused = self.refusal(gpu=1, exclusive=False)
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")

    def test_an_exclusive_call_with_a_gpu_build_counts_whole_nodes(self):
        self.profile = dataclasses.replace(
            self.profile, shape=dataclasses.replace(self.profile.shape, env_build_gpus=1)
        )
        self.admission = self.limited_admission()
        self.admit(gpu=1, environment_digest="sha256:" + "a" * 64)
        reservation = self.reservation_of_latest()
        self.assertEqual((reservation["gpu"], reservation["gpu_type"]), (8, "h100"))
        self.assertEqual(reservation["limits"]["build"]["gpus"], 1)

    def test_an_undersized_profile_still_reserves_the_inventorys_gpus(self):
        # A profile built without startup validation that understates dev's 8 h100s
        # per node: admission reserves the inventory's 8 all the same.
        document = _profiles()
        document["profiles"][0]["exclusive_nodes"] = {"dev": {"cpus": 8, "gpus": 2}}
        self.profile = dataclasses.replace(self.profile, slurm_profiles=parse_profiles(document))
        self.admission = self.limited_admission()
        self.admit(gpu=0, cpu=1)
        reservation = self.reservation_of_latest()
        self.assertEqual((reservation["gpu"], reservation["gpu_type"]), (8, "h100"))
        refused = self.refusal(gpu=1, exclusive=False)
        self.assertEqual(refused.reason, "limit_gpu_type_per_project")
