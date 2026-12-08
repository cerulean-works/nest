"""Automatic partition placement: discovery parsing and candidate eligibility (E09, #193)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nest.errors import ResultTooLargeError, SSHTimeoutError
from nest.partition_placement import (
    DISCOVERY_OUTPUT_LIMIT,
    DiscoveryError,
    DiscoverySnapshot,
    GpuBinding,
    Gres,
    PartitionCapability,
    PlacementEntitlement,
    PlacementPolicy,
    PlacementRefused,
    PlacementRequest,
    discover,
    parse_gres,
    parse_sinfo,
    place,
    sinfo_command,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
X86 = "sha256:" + "a" * 64
ARM = "sha256:" + "b" * 64

# A synthetic heterogeneous site: x86_64 H200 partitions with typed GRES, a mixed
# H100/H200 partition, an aarch64 GB200 partition whose type is enforced by a node
# feature, a CPU partition, and a partition the operator never listed.
SINFO_LINES = (
    "h200_a|up|2-00:00:00|4|112|2000000|gpu:h200:8(S:0-1)|h200,ib|idle",
    "h200_a|up|2-00:00:00|2|112|2000000|gpu:h200:8(S:0-1)|h200,ib|mixed",
    "h200_a|up|2-00:00:00|1|112|2000000|gpu:h200:8(S:0-1)|h200,ib|drained",
    "h200_b|up|2-00:00:00|3|112|2000000|gpu:h200:8(S:0,1)|h200|allocated",
    "mixed|up|1-00:00:00|2|96|1000000|gpu:h100:8|h100|idle",
    "mixed|up|1-00:00:00|1|96|1000000|gpu:h200:8|h200|idle",
    "gb200|up|2-00:00:00|4|144|850000|gpu:4|gb200,grace|idle",
    "cpu|up|7-00:00:00|10|64|256000|(null)|(null)|idle",
    "secret|up|infinite|99|256|4000000|gpu:h200:8|h200|idle",
)
SINFO = "\n".join(SINFO_LINES)


def capability(name: str, **overrides) -> PartitionCapability:
    defaults: dict[str, Any] = {
        "partition": name,
        "architecture": "x86_64",
        "runtime_digests": frozenset({X86}),
        "cache_scope": "x86-shared",
        "accounts": frozenset({"proj"}),
        "max_nodes": 8,
        "max_gpus_per_node": 8,
        "max_time_seconds": 2 * 86400,
        "gpu_types": {"h200": GpuBinding(gres_type="h200")},
        "cuda_version": "12.8",
        "cpu_only": False,
    }
    defaults.update(overrides)
    return PartitionCapability(**defaults)


CAPABILITIES = (
    capability("h200_a"),
    capability("h200_b", priority=1),
    capability(
        "mixed",
        gpu_types={
            "h200": GpuBinding(gres_type="h200"),
            "h100": GpuBinding(gres_type="h100"),
        },
        max_time_seconds=86400,
    ),
    capability(
        "gb200",
        architecture="aarch64",
        runtime_digests=frozenset({ARM}),
        cache_scope="arm-shared",
        max_gpus_per_node=4,
        gpu_types={"gb200": GpuBinding(constraint="gb200")},
    ),
    capability("cpu", gpu_types={}, cpu_only=True, max_time_seconds=7 * 86400),
)
NAMES = ("h200_a", "h200_b", "mixed", "gb200", "cpu")


def policy(**overrides) -> PlacementPolicy:
    values: dict[str, Any] = {
        "platform": "site-a",
        "version": "2026-12-08.1",
        "capabilities": CAPABILITIES,
        "enabled": True,
        "native_multi_partition": True,
    }
    values.update(overrides)
    return PlacementPolicy(**values)


def snapshot(text: str = SINFO, observed_at: datetime = NOW) -> DiscoverySnapshot:
    return DiscoverySnapshot("sinfo@login1", observed_at, "sinfo", parse_sinfo(text, NAMES))


ENTITLED = PlacementEntitlement("proj", frozenset(NAMES), frozenset({"normal"}))


def request(**overrides) -> PlacementRequest:
    values: dict[str, Any] = {
        "gpus_per_node": 8,
        "nodes": 2,
        "cpus_per_node": 64,
        "memory_mb_per_node": 500000,
        "time_seconds": 7200,
        "architecture": "x86_64",
        "runtime_digest": X86,
        "gpu_type": "h200",
    }
    values.update(overrides)
    return PlacementRequest(**values)


def decide(req=None, pol=None, ent=ENTITLED, snap=None, **kwargs):
    return place(req or request(), pol or policy(), ent, snap or snapshot(), NOW, **kwargs)


def refusal(**kwargs) -> PlacementRefused:
    with pytest.raises(PlacementRefused) as info:
        decide(**kwargs)
    return info.value


def codes(result) -> dict[str, str]:
    return {e.partition: e.code for e in result.exclusions}


# --- Parsing ---------------------------------------------------------------------------


def test_parse_gres_types_counts_and_socket_lists():
    assert parse_gres("gpu:h200:8(S:0,1),nvme:2") == (Gres("gpu", "h200", 8), Gres("nvme", None, 2))
    assert parse_gres("gpu:4") == (Gres("gpu", None, 4),)
    assert parse_gres("(null)") == ()


@pytest.mark.parametrize("value", ["gpu", "gpu:h200:", "gpu:h200:8;rm -rf", "gpu:h200:x"])
def test_parse_gres_refuses_malformed_items(value):
    with pytest.raises(DiscoveryError):
        parse_gres(value)


def test_parse_sinfo_groups_nodes_and_ignores_unrequested_partitions():
    observations = parse_sinfo(SINFO, NAMES)
    assert "secret" not in observations
    h200 = observations["h200_a"]
    assert h200.available and h200.max_time_seconds == 2 * 86400
    assert [(g.count, g.state, g.schedulable) for g in h200.nodes] == [
        (4, "idle", True),
        (2, "mixed", True),
        (1, "drained", False),
    ]
    assert observations["mixed"].mixed_gpu_types()
    assert not h200.mixed_gpu_types()
    assert observations["cpu"].nodes[0].gres == ()


@pytest.mark.parametrize(
    "line",
    [
        "h200_a|up|2-00:00:00|4|112|2000000|gpu:h200:8|h200",  # missing field
        "h200_a|up|2-00:00:00|4+|112|2000000|gpu:h200:8|h200|idle",  # inexact count
        "h200_a|up|2-00:00:00|4|112+|2000000|gpu:h200:8|h200|idle",
        "h200_a|up|forever|4|112|2000000|gpu:h200:8|h200|idle",
        "h200_a|up|2-00:00:00|4|112|2000000|gpu:h200:8|bad feature|idle",
    ],
)
def test_parse_sinfo_refuses_malformed_rows(line):
    with pytest.raises(DiscoveryError):
        parse_sinfo(line, NAMES)


def test_parse_sinfo_refuses_conflicting_partition_limits():
    text = "cpu|up|1:00:00|1|8|1000|(null)|(null)|idle\ncpu|up|2:00:00|1|8|1000|(null)|(null)|idle"
    with pytest.raises(DiscoveryError, match="conflicting"):
        parse_sinfo(text, NAMES)


def test_compound_and_unknown_node_states_are_unusable():
    text = "\n".join(
        f"cpu|up|1:00:00|1|8|1000|(null)|(null)|{state}"
        for state in ("idle+drain", "mixed*", "future", "idle~")
    )
    groups = parse_sinfo(text, NAMES)["cpu"].nodes
    assert [g.schedulable for g in groups] == [False, True, False, True]


def test_sinfo_command_is_fixed_and_quoted():
    assert sinfo_command(["b", "a", "a"]) == (
        "sinfo --noheader --exact --partition=a,b --format='%R|%a|%l|%D|%c|%m|%G|%b|%T'"
    )
    for bad in (["a;id"], ["$(id)"], [], [f"p{i}" for i in range(65)]):
        with pytest.raises(ValueError):
            sinfo_command(bad)


# --- Discovery -------------------------------------------------------------------------


class FakeTransport:
    def __init__(self, output: bytes = b"", error: Exception | None = None):
        self.output = output
        self.error = error
        self.calls: list[tuple[str, int]] = []

    def run_bounded(self, command: str, limit: int) -> bytes:
        self.calls.append((command, limit))
        if self.error is not None:
            raise self.error
        return self.output


def test_discover_runs_one_bounded_read_only_query_and_stamps_the_time():
    transport = FakeTransport(SINFO.encode())
    snap = discover(transport, NAMES, "sinfo@login1", clock=lambda: NOW)
    assert transport.calls == [(sinfo_command(NAMES), DISCOVERY_OUTPUT_LIMIT)]
    assert transport.calls[0][0].startswith("sinfo ")
    assert snap.observed_at == NOW and snap.source == "sinfo@login1"
    assert set(snap.partitions) == set(NAMES)


@pytest.mark.parametrize(
    "error",
    [SSHTimeoutError("timed out"), ResultTooLargeError("too large"), OSError("broken pipe")],
)
def test_discover_fails_closed_when_the_query_fails(error):
    with pytest.raises(DiscoveryError) as info:
        discover(FakeTransport(error=error), NAMES, "sinfo@login1")
    assert info.value.code == "discovery_unavailable"
    assert info.value.__cause__ is error


def test_discover_refuses_unparseable_output():
    with pytest.raises(DiscoveryError):
        discover(FakeTransport(b"garbage"), NAMES, "sinfo@login1")
    with pytest.raises(DiscoveryError):
        discover(FakeTransport(b"\xff\xfe"), NAMES, "sinfo@login1")


# --- Eligibility -----------------------------------------------------------------------


def test_identical_contract_candidates_share_one_native_multi_partition_job():
    decision = decide()
    assert decision.mode == "native_multi"
    # `mixed` has typed GRES that enforce H200, but only one H200 node; GB200 and CPU
    # partitions are never H200 candidates.
    assert decision.partitions == ("h200_a", "h200_b")
    assert decision.sbatch_args() == ("--partition=h200_a,h200_b", "--gres=gpu:h200:8")
    excluded = {e.partition: e.code for e in decision.exclusions}
    assert excluded == {
        "mixed": "insufficient_nodes",
        "gb200": "architecture_mismatch",
        "cpu": "gpu_type_unsupported",
    }


def test_native_multi_requires_site_support_and_falls_back_deterministically():
    decision = decide(pol=policy(native_multi_partition=False))
    assert decision.mode == "single"
    assert decision.partitions == ("h200_a",)
    assert decision.candidates == ("h200_a", "h200_b")
    # Same inputs, same choice.
    assert decide(pol=policy(native_multi_partition=False)).partitions == ("h200_a",)


def test_different_submission_contracts_never_share_one_job():
    caps = (capability("h200_a"), capability("h200_b", cache_scope="other", priority=1))
    decision = decide(pol=policy(capabilities=caps))
    assert decision.mode == "single" and decision.partitions == ("h200_a",)

    aliased = (
        capability("h200_a", priority=5),
        capability("h200_b", gpu_types={"h200": GpuBinding(constraint="h200")}),
    )
    decision = decide(pol=policy(capabilities=aliased))
    assert decision.mode == "single" and decision.partitions == ("h200_b",)
    assert decision.gpu_args == ("--gres=gpu:8", "--constraint=h200")


def test_gpu_type_is_never_substituted():
    # GB200 runs aarch64; even with an aarch64 runtime, H200 is never placed there.
    error = refusal(req=request(architecture="aarch64", runtime_digest=ARM))
    assert error.code == "no_eligible_partition"
    assert codes(error)["gb200"] == "gpu_type_unsupported"

    gb200 = decide(
        req=request(gpu_type="gb200", gpus_per_node=4, architecture="aarch64", runtime_digest=ARM)
    )
    assert gb200.partitions == ("gb200",)
    assert gb200.sbatch_args() == ("--partition=gb200", "--gres=gpu:4", "--constraint=gb200")
    assert gb200.gpu_type == "gb200" and gb200.gpu_type_origin == "request"


def test_gb200_with_an_x86_runtime_is_refused():
    error = refusal(req=request(gpu_type="gb200", gpus_per_node=4))
    assert codes(error)["gb200"] == "architecture_mismatch"


def test_mixed_partition_uses_typed_gres_and_counts_only_matching_nodes():
    h100 = decide(req=request(gpu_type="h100"))
    assert h100.partitions == ("mixed",)
    assert h100.gpu_args == ("--gres=gpu:h100:8",)
    assert codes(refusal(req=request(gpu_type="h100", nodes=3)))["mixed"] == "insufficient_nodes"


def test_untyped_gres_cannot_prove_a_gpu_type():
    caps = (capability("gb200", gpu_types={"gb200": GpuBinding(gres_type="gb200")}),)
    error = refusal(req=request(gpu_type="gb200", gpus_per_node=4), pol=policy(capabilities=caps))
    assert codes(error) == {"gb200": "gpu_type_unverified"}


def test_constraint_binding_needs_the_feature_on_observed_nodes():
    text = SINFO.replace("gb200,grace", "grace")
    error = refusal(
        req=request(gpu_type="gb200", gpus_per_node=4, architecture="aarch64", runtime_digest=ARM),
        snap=snapshot(text),
    )
    assert codes(error)["gb200"] == "gpu_type_unverified"


def test_omitted_gpu_type_follows_the_validated_default_or_refuses():
    assert refusal(req=request(gpu_type=None)).code == "invalid_request"
    decision = decide(req=request(gpu_type=None), pol=policy(default_gpu_type="h200"))
    assert decision.gpu_type == "h200" and decision.gpu_type_origin == "policy_default"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"gpus_per_node": 0}, "needs at least one GPU"),
        ({"nodes": 0}, "nodes must be positive"),
        ({"gpus_per_node": -1}, "must not be negative"),
        ({"architecture": "riscv64"}, "unknown architecture"),
        ({"min_cuda_version": "twelve"}, "invalid CUDA version"),
    ],
)
def test_invalid_requests_are_refused(overrides, message):
    error = refusal(req=request(**overrides))
    assert error.code == "invalid_request" and message in str(error)


def test_cpu_only_calls_use_only_partitions_open_to_them():
    decision = decide(
        req=request(
            gpu_type=None,
            gpus_per_node=0,
            nodes=4,
            memory_mb_per_node=128000,
            time_seconds=3 * 86400,
        )
    )
    assert decision.partitions == ("cpu",)
    assert decision.sbatch_args() == ("--partition=cpu",)
    assert decision.gpu_type is None


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"nodes": 9}, "node_limit"),
        ({"nodes": 7}, "insufficient_nodes"),  # 6 schedulable; the drained node doesn't count
        ({"time_seconds": 3 * 86400}, "time_limit"),
        ({"cpus_per_node": 113}, "insufficient_nodes"),
        ({"memory_mb_per_node": 2_000_001}, "insufficient_nodes"),
        ({"gpus_per_node": 9}, "gpu_limit"),
        ({"min_cuda_version": "13.0"}, "driver_incompatible"),
        ({"runtime_digest": "sha256:" + "c" * 64}, "runtime_unverified"),
    ],
)
def test_resource_limits_exclude_partitions(overrides, code):
    assert codes(refusal(req=request(**overrides)))["h200_a"] == code


def test_partition_limits_reported_by_slurm_are_enforced():
    text = SINFO.replace("h200_a|up|2-00:00:00", "h200_a|up|1:00:00")
    decision = decide(snap=snapshot(text))
    assert decision.partitions == ("h200_b",)
    assert codes(decision)["h200_a"] == "time_limit"


def test_down_and_unobserved_partitions_are_excluded():
    text = SINFO.replace("h200_a|up", "h200_a|down")
    text = "\n".join(line for line in text.splitlines() if not line.startswith("h200_b"))
    error = refusal(snap=snapshot(text))
    assert codes(error)["h200_a"] == "unavailable"
    assert codes(error)["h200_b"] == "not_observed"


def test_idle_nodes_never_grant_entitlement_or_approval():
    revoked = replace(ENTITLED, partitions=frozenset({"h200_b"}))
    decision = decide(ent=revoked)
    assert decision.partitions == ("h200_b",)
    assert codes(decision)["h200_a"] == "not_entitled"

    unapproved = (capability("h200_a", auto=False), capability("h200_b", priority=1))
    decision = decide(pol=policy(capabilities=unapproved))
    assert decision.partitions == ("h200_b",)
    assert codes(decision)["h200_a"] == "not_auto_eligible"
    assert policy(capabilities=unapproved).discoverable() == ("h200_b",)


def test_entitlement_revocation_between_checks_refuses():
    assert decide().partitions == ("h200_a", "h200_b")
    revoked = replace(ENTITLED, partitions=frozenset())
    error = refusal(ent=revoked)
    assert error.code == "no_eligible_partition"
    assert set(codes(error).values()) == {"not_entitled"}


def test_account_and_qos_are_never_changed():
    other = replace(ENTITLED, account="other")
    assert set(codes(refusal(ent=other)).values()) == {"account_not_accepted"}

    caps = (capability("h200_a", qos=frozenset({"normal"})), capability("h200_b"))
    decision = decide(req=request(qos="normal"), pol=policy(capabilities=caps))
    assert decision.partitions == ("h200_a",)
    assert codes(decision)["h200_b"] == "qos_not_permitted"
    assert codes(refusal(req=request(qos="high"), pol=policy(capabilities=caps)))["h200_a"] == (
        "qos_not_permitted"
    )


def test_admission_refusal_excludes_a_candidate():
    decision = decide(admission=lambda cap: "quota" if cap.partition == "h200_a" else None)
    assert decision.partitions == ("h200_b",)
    exclusion = next(e for e in decision.exclusions if e.partition == "h200_a")
    assert (exclusion.code, exclusion.detail) == ("admission", "quota")
    assert refusal(admission=lambda cap: "Project GPU limit").code == "no_eligible_partition"


def test_disabled_policy_refuses_before_looking_at_partitions():
    error = refusal(pol=policy(enabled=False))
    assert error.code == "not_enabled" and error.exclusions == ()


@pytest.mark.parametrize("age", [timedelta(minutes=3), timedelta(seconds=-30)])
def test_stale_or_future_observations_are_refused(age):
    error = refusal(snap=snapshot(observed_at=NOW - age))
    assert error.code == "discovery_stale"


def test_no_candidates_refusal_lists_every_reason():
    error = refusal(req=request(nodes=8))
    assert error.code == "no_eligible_partition"
    assert set(codes(error)) == set(NAMES)
    assert "nothing was submitted" in str(error)
    assert "h200_a: 6 usable node(s)" in str(error)


def test_record_separates_candidates_from_actual_placement():
    record = decide().record()
    assert record["submitted_partitions"] == ["h200_a", "h200_b"]
    assert record["candidates"] == ["h200_a", "h200_b"]
    assert record["actual_partition"] is None and record["actual_gpu_type"] is None
    assert record["policy_version"] == "2026-12-08.1"
    assert record["observation"] == {
        "source": "sinfo@login1",
        "observed_at": NOW.isoformat(),
        "age_seconds": 0.0,
    }
    assert record["requested"]["gpu_type"] == "h200"
    assert {e["partition"] for e in record["exclusions"]} == {"mixed", "gb200", "cpu"}


def test_operator_records_reject_unsafe_names():
    with pytest.raises(ValueError):
        capability("bad;name")
    with pytest.raises(ValueError):
        GpuBinding(gres_type="h200", constraint="h200")
    with pytest.raises(ValueError):
        GpuBinding(constraint="a&b")
    with pytest.raises(ValueError):
        capability("p", architecture="sparc")
    with pytest.raises(ValueError):
        policy(capabilities=(capability("p"), capability("p")))
