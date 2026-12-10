from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nest.errors import SSHTimeoutError
from nest.gpu_types import (
    GpuTypeCapability,
    GpuTypeEntitlement,
    PartitionCapability,
    PlatformCapabilities,
    RuntimeArtifact,
)
from nest.partition_discovery import (
    SCONTROL_COMMAND,
    SINFO_COMMAND,
    DiscoveryUnavailableError,
    Exclusion,
    PartitionObservation,
    PlacementRefusedError,
    PlacementRequest,
    build_observation,
    confirm_placement,
    discover,
    parse_gres,
    select_placement,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
X86 = "sha256:" + "a" * 64
ARM = "sha256:" + "b" * 64

# A heterogeneous synthetic site: two H200 partitions, one Grace (aarch64) GB200
# partition, a mixed partition with typed GRES, one with untyped GRES whose type is
# enforced by a node feature, and a CPU partition.
SINFO_ROWS = (
    "h200_32gpu|up|4|128|2000000|2-00:00:00|gpu:h200:8(S:0-1)|h200,x86|idle",
    "h200_32gpu|up|2|128|2000000|2-00:00:00|gpu:h200:8(S:0-1)|h200,x86|drained*",
    "h200_long|up|8|128|2000000|7-00:00:00|gpu:h200:8|h200,x86|mixed",
    "gb200|up|8|144|850000|2-00:00:00|gpu:gb200:4(S:0)|gb200,grace|idle",
    "mixed|up|2|64|500000|1-00:00:00|gpu:h200:8,gpu:a100:4|x86|allocated",
    "mixed|up|6|64|500000|1-00:00:00|gpu:a100:8|x86|idle",
    "feature_h200|up|4|128|2000000|2-00:00:00|gpu:8|h200,x86|idle",
    "cpu|up|20|64|256000|infinite|(null)|x86|idle",
    "unlisted|up|20|128|2000000|infinite|gpu:h200:8|x86|idle",
)
SINFO = "\n".join(SINFO_ROWS)
SCONTROL = "\n".join(
    f"PartitionName={name} AllowAccounts={accounts} DenyAccounts= AllowQos=ALL MaxNodes={nodes} "
    f"MaxTime={time} State=UP"
    for name, accounts, nodes, time in [
        ("h200_32gpu", "ALL", "UNLIMITED", "2-00:00:00"),
        ("h200_long", "proj_a,proj_b", "4", "7-00:00:00"),
        ("gb200", "ALL", "UNLIMITED", "2-00:00:00"),
        ("mixed", "ALL", "UNLIMITED", "1-00:00:00"),
        ("feature_h200", "ALL", "UNLIMITED", "2-00:00:00"),
        ("cpu", "ALL", "UNLIMITED", "UNLIMITED"),
        ("unlisted", "ALL", "UNLIMITED", "UNLIMITED"),
    ]
)


def capability(name, arch="x86_64", digests=(X86,), gpu_types=(), **kwargs):
    return PartitionCapability(
        name=name,
        architecture=arch,
        gpu_types=tuple(gpu_types),
        runtimes=tuple(RuntimeArtifact(digest, arch) for digest in digests),
        **kwargs,
    )


def typed(gres_type, count=8):
    return GpuTypeCapability(gres_type=gres_type, max_gpus_per_node=count)


H200 = (("h200", typed("h200")),)
PARTITIONS = {
    "h200_32gpu": capability("h200_32gpu", gpu_types=H200, workdir="scratch", priority=10),
    "h200_long": capability("h200_long", gpu_types=H200, workdir="scratch", priority=20),
    "gb200": capability(
        "gb200", arch="aarch64", digests=(ARM,), gpu_types=(("gb200", typed("gb200", 4)),)
    ),
    "mixed": capability("mixed", gpu_types=(("h200", typed("h200")), ("a100", typed("a100")))),
    "feature_h200": capability(
        "feature_h200",
        gpu_types=(
            (
                "h200",
                GpuTypeCapability(constraint="h200", scheduler_enforced=True, max_gpus_per_node=8),
            ),
        ),
        workdir="scratch",
    ),
    "cpu": capability("cpu"),
}
VERIFIED_AT = NOW - timedelta(days=1)


def inventory(*names, partitions=None, native=True, **kwargs):
    chosen = partitions if partitions is not None else [PARTITIONS[n] for n in names or PARTITIONS]
    return PlatformCapabilities(
        platform_id="site",
        version=7,
        verified_at=VERIFIED_AT,
        partitions=tuple(chosen),
        native_multi_partition=native,
        **kwargs,
    )


INVENTORY = inventory()
ALL = frozenset(PARTITIONS)
GRANTS = GpuTypeEntitlement.of(
    (p.name, gpu_type) for p in PARTITIONS.values() for gpu_type, _ in p.gpu_types
)


def observation(sinfo=SINFO, scontrol=SCONTROL, at=NOW):
    return build_observation("site", sinfo, scontrol, at)


def request(**kwargs: Any) -> PlacementRequest:
    values: dict[str, Any] = {
        "nodes": 2,
        "gpus_per_node": 8,
        "gpu_type": "h200",
        "account": "proj_a",
        "runtime_digest": X86,
        "architecture": "x86_64",
        "time_seconds": 2 * 3600,
    }
    values.update(kwargs)
    return PlacementRequest(**values)


def place(
    req=None, obs=None, inventory=INVENTORY, entitled=ALL, enabled=True, now=NOW, grants=GRANTS
):
    return select_placement(
        req or request(),
        obs or observation(),
        inventory,
        enabled=enabled,
        entitled_partitions=entitled,
        gpu_entitlement=grants,
        now=now,
    )


def reasons(decision):
    return {e.partition: e.reason for e in decision.exclusions}


def test_parse_gres_handles_types_bindings_and_null():
    assert parse_gres("gpu:h200:8(S:0-1),gpu:4") == (("gpu", "h200", 8), ("gpu", None, 4))
    assert parse_gres("gpu:a100:4(IDX:0,2-3)") == (("gpu", "a100", 4),)
    assert parse_gres("(null)") == ()
    with pytest.raises(DiscoveryUnavailableError):
        parse_gres("gpu:h200:eight")


def test_observation_parses_heterogeneous_partitions():
    obs = observation()
    h200 = obs.partitions["h200_32gpu"]
    assert h200.available and h200.limits_known
    assert [g.count for g in h200.node_groups] == [4, 2]
    assert [g.usable for g in h200.node_groups] == [True, False]
    assert obs.partitions["cpu"].max_time_seconds is None
    assert obs.partitions["h200_long"].allow_accounts == {"proj_a", "proj_b"}
    assert obs.partitions["h200_long"].max_nodes == 4
    assert obs.source == "sinfo+scontrol" and len(obs.digest) == 64


def test_identical_contract_candidates_submit_one_native_multi_partition_job():
    decision = place()
    # feature_h200 enforces h200 by constraint, a different contract from typed GRES,
    # so native submission is off and exactly one candidate is chosen.
    assert [c.partition for c in decision.candidates] == [
        "h200_32gpu",
        "h200_long",
        "feature_h200",
        "mixed",
    ]
    assert decision.mode == "single"
    assert decision.sbatch_args() == ("--partition=h200_32gpu", "--gpus-per-node=h200:8")

    native = place(inventory=inventory("h200_32gpu", "h200_long"))
    assert native.mode == "native"
    assert native.sbatch_args() == (
        "--partition=h200_32gpu,h200_long",
        "--gpus-per-node=h200:8",
    )
    # One submission, never one per candidate.
    assert sum(a.startswith("--partition=") for a in native.sbatch_args()) == 1


def test_without_native_support_selection_is_deterministic():
    single = inventory("h200_long", "h200_32gpu", native=False)
    decisions = {place(inventory=single).partition_list for _ in range(5)}
    assert decisions == {"h200_32gpu"}


def test_explicit_gpu_type_is_never_substituted():
    decision = place(
        request(gpu_type="gb200", runtime_digest=ARM, architecture="aarch64", gpus_per_node=4)
    )
    assert [c.partition for c in decision.candidates] == ["gb200"]
    assert all(c.capability and c.capability.gres_type == "gb200" for c in decision.submitted)
    excluded = reasons(decision)
    # No Project holds a gb200 grant on an H200 partition; the grant check comes first,
    # so nothing about those partitions' capabilities is evaluated.
    assert excluded["h200_32gpu"] == "not_entitled"
    assert excluded["mixed"] == "not_entitled"


def test_architecture_and_runtime_mismatch_refuse():
    # An x86 runtime never lands on Grace, even though gb200 has free GPUs.
    with pytest.raises(PlacementRefusedError) as error:
        place(request(gpu_type="gb200", gpus_per_node=4))
    assert error.value.code == "no_candidates"
    assert reasons(error.value.decision)["gb200"] == "architecture"

    unverified = "sha256:" + "c" * 64
    with pytest.raises(PlacementRefusedError) as error:
        place(request(runtime_digest=unverified))
    assert set(reasons(error.value.decision).values()) >= {"runtime"}


def test_mixed_gres_counts_only_the_requested_type():
    # mixed has two nodes with 8 h200 GPUs (allocated, still usable) and six a100-only
    # nodes. Three h200 nodes cannot fit there.
    decision = place(request(nodes=3, time_seconds=3600))
    assert "mixed" not in [c.partition for c in decision.candidates]
    assert reasons(decision)["mixed"] == "nodes"
    a100 = place(request(gpu_type="a100", nodes=6, time_seconds=3600))
    assert [c.partition for c in a100.candidates] == ["mixed"]


def test_feature_enforced_type_requires_the_constraint():
    decision = place(inventory=inventory("feature_h200"))
    assert decision.sbatch_args() == (
        "--partition=feature_h200",
        "--gpus-per-node=8",
        "--constraint=h200",
    )


def test_mixed_partition_without_enforcement_is_refused():
    # GPUs reported untyped, and the operator verified no constraint: unknown type.
    typed_only = inventory(partitions=[capability("feature_h200", gpu_types=H200)])
    with pytest.raises(PlacementRefusedError) as error:
        place(inventory=typed_only)
    assert reasons(error.value.decision) == {
        "cpu": "not_allowlisted",
        "feature_h200": "nodes",
        "gb200": "not_allowlisted",
        "h200_32gpu": "not_allowlisted",
        "h200_long": "not_allowlisted",
        "mixed": "not_allowlisted",
        "unlisted": "not_allowlisted",
    }


@pytest.mark.parametrize(
    ("override", "partition", "reason"),
    [
        ({"nodes": 5}, "h200_32gpu", "nodes"),  # only 4 usable, 2 drained
        ({"nodes": 5}, "h200_long", "max_nodes"),
        ({"time_seconds": 3 * 86400}, "h200_32gpu", "time"),
        ({"account": "proj_c"}, "h200_long", "account"),
        ({"memory_mb": 3_000_000}, "h200_32gpu", "nodes"),
        ({"cpus": 256}, "h200_32gpu", "nodes"),
    ],
)
def test_insufficient_nodes_and_limits_exclude(override, partition, reason):
    try:
        decision = place(request(**override))
    except PlacementRefusedError as error:
        decision = error.decision
    assert reasons(decision)[partition] == reason


def test_unlisted_and_unentitled_partitions_never_become_candidates():
    decision = place()
    assert reasons(decision)["unlisted"] == "not_allowlisted"

    revoked = place(entitled=ALL - {"h200_32gpu"})
    assert reasons(revoked)["h200_32gpu"] == "not_entitled"
    assert "h200_32gpu" not in revoked.partition_list


def test_entitlement_revocation_leaves_no_candidates():
    with pytest.raises(PlacementRefusedError) as error:
        place(entitled=frozenset())
    assert error.value.code == "no_candidates"
    assert "nothing was submitted" in str(error.value)


def test_disabled_policy_refuses_before_evaluation():
    with pytest.raises(PlacementRefusedError) as error:
        place(enabled=False)
    assert error.value.code == "disabled" and error.value.decision is None


def test_stale_or_future_evidence_refuses():
    with pytest.raises(PlacementRefusedError) as error:
        place(now=NOW + timedelta(minutes=3))
    assert error.value.code == "stale"
    with pytest.raises(PlacementRefusedError):
        place(now=NOW - timedelta(minutes=1))


def test_observation_for_another_platform_refuses():
    obs = build_observation("other", SINFO, SCONTROL, NOW)
    with pytest.raises(PlacementRefusedError) as error:
        place(obs=obs)
    assert error.value.code == "invalid"


def test_partition_missing_from_scontrol_or_down_is_excluded():
    scontrol = "\n".join(
        line.replace("State=UP", "State=DOWN") if "h200_long" in line else line
        for line in SCONTROL.splitlines()
        if "PartitionName=h200_32gpu " not in line
    )
    decision = place(obs=observation(scontrol=scontrol))
    assert reasons(decision)["h200_32gpu"] == "limits_unknown"
    assert reasons(decision)["h200_long"] == "unavailable"


def test_omitted_gpu_type_follows_validated_default_only():
    with pytest.raises(PlacementRefusedError) as error:
        place(request(gpu_type=None))
    assert set(reasons(error.value.decision).values()) <= {
        "not_entitled",
        "not_allowlisted",
    }

    decision = place(request(gpu_type=None), inventory=inventory(default_gpu_type="h200"))
    assert decision.gpu_type == "h200"
    assert decision.record()["gpu_type_origin"] == "default"
    assert all(c.capability for c in decision.candidates)
    assert decision.sbatch_args()[1] == "--gpus-per-node=h200:8"


def test_cpu_only_request():
    decision = place(request(gpus_per_node=0, gpu_type=None, nodes=10, time_seconds=None))
    assert decision.partition_list == "cpu"


@pytest.mark.parametrize(
    "override",
    [
        {"gpus_per_node": 0},  # gpu_type without GPUs
        {"gpu_type": "h200;rm"},
        {"account": "--uid=0"},
        {"nodes": 0},
        {"time_seconds": 0},
    ],
)
def test_invalid_requests_refuse(override):
    with pytest.raises(PlacementRefusedError) as error:
        request(**override)
    assert error.value.code == "invalid"


def test_record_distinguishes_candidates_from_actual_placement():
    decision = place(
        inventory=inventory("h200_32gpu", "h200_long"), now=NOW + timedelta(seconds=30)
    )
    record = decision.record()
    assert record["requested"]["partition"] == "auto"
    assert record["requested"]["gpu_type"] == "h200"
    assert record["candidates"] == ["h200_32gpu", "h200_long"]
    assert record["submitted_partitions"] == ["h200_32gpu", "h200_long"]
    assert record["mode"] == "native"
    assert record["inventory"] == {
        "platform_id": "site",
        "version": 7,
        "source": "operator",
        "verified_at": VERIFIED_AT.isoformat(),
    }
    assert record["gpu_type_origin"] == "request"
    assert record["observation"]["age_seconds"] == 30.0
    assert {"partition": "unlisted", "reason": "not_allowlisted"}.items() <= next(
        e for e in record["exclusions"] if e["partition"] == "unlisted"
    ).items()
    assert "start" not in decision.record_json()  # no start-time claims

    actual = confirm_placement(decision, "h200_long", "gpu:h200:8(IDX:0-7)")
    assert actual == {
        "partition": "h200_long",
        "placed": True,
        "gres_type": "h200",
        "gpu_type": "h200",
        "consistent": True,
    }
    assert not confirm_placement(decision, "gb200", "gpu:gb200:4")["consistent"]
    assert not confirm_placement(decision, "h200_long", "gpu:gb200:8")["consistent"]


def test_discover_runs_only_fixed_read_only_commands():
    commands = []

    def run(command):
        commands.append(command)
        return SINFO if command == SINFO_COMMAND else SCONTROL

    obs = discover("site", run, clock=lambda: NOW)
    assert commands == [SINFO_COMMAND, SCONTROL_COMMAND]
    assert all(c.split()[0] in ("sinfo", "scontrol") for c in commands)
    assert "sbatch" not in " ".join(commands)
    assert obs.observed_at == NOW


@pytest.mark.parametrize(
    "failure",
    [SSHTimeoutError("timed out"), OSError("unreachable")],
)
def test_discovery_failure_is_unavailable(failure):
    def run(command):
        raise failure

    with pytest.raises(DiscoveryUnavailableError):
        discover("site", run, clock=lambda: NOW)


@pytest.mark.parametrize(
    "sinfo",
    [
        "h200|up|4|128",  # truncated row
        "h200|up|four|128|1|1:00:00|(null)|x|idle",
        "h200|up|4|128|1|soon|(null)|x|idle",
        "x|up|1|1|1|1:00|(null)|x|idle\n" * 5000,  # too many rows
        "x" * (1024 * 1024 + 1),  # oversized
    ],
)
def test_malformed_or_oversized_output_is_unavailable(sinfo):
    with pytest.raises(DiscoveryUnavailableError):
        observation(sinfo=sinfo)


def test_naive_timestamp_is_refused():
    with pytest.raises(DiscoveryUnavailableError):
        build_observation("site", SINFO, SCONTROL, datetime(2026, 12, 8))


SECRET = "SENTINEL-\x1b]0;TOKEN\x07"


@pytest.mark.parametrize(
    ("sinfo", "scontrol"),
    [
        (f"h200|up|4|128|{SECRET}", SCONTROL),  # malformed row
        (f"h200|up|{SECRET}|128|1|1:00:00|(null)|x|idle", SCONTROL),
        (f"h200|up|4|128|1|1:00:00|gpu:{SECRET}:8|x|idle", SCONTROL),
        (f"h200|up|4|128|1|{SECRET}|(null)|x|idle", SCONTROL),
        (f"h200|up|{'9' * 5000}|128|1|1:00:00|(null)|x|idle", SCONTROL),
        (f"h200|up|4|128|1|1:00:00|gpu:h200:{'9' * 5000}|x|idle", SCONTROL),
        (f"h200|up|4|128|1|{'9' * 5000}|(null)|x|idle", SCONTROL),
        (f"h200|up|4|128|{SECRET * 50000}", SCONTROL),
        (SINFO, f"Name={SECRET} State=UP"),
        (SINFO, f"PartitionName=cpu MaxNodes={SECRET} State=UP"),
        (SINFO, f"PartitionName=cpu MaxTime={SECRET} State=UP"),
    ],
)
def test_errors_never_carry_remote_output(sinfo, scontrol):
    with pytest.raises(DiscoveryUnavailableError) as error:
        discover("site", lambda c: sinfo if c == SINFO_COMMAND else scontrol, clock=lambda: NOW)
    text = str(error.value) + repr(error.value)
    assert "SENTINEL" not in text and "TOKEN" not in text and "99999" not in text
    assert len(text) < 300
    assert error.value.__cause__ is None


def test_site_gres_type_name_is_used_for_matching_and_argv():
    # The logical type `h200` maps to the site's `nvidia_h200` GRES in gres.conf.
    site = inventory(
        partitions=[capability("h200_32gpu", gpu_types=(("h200", typed("nvidia_h200")),))]
    )
    sinfo = "h200_32gpu|up|4|128|2000000|2-00:00:00|gpu:nvidia_h200:8|x86|idle"
    decision = place(obs=observation(sinfo=sinfo), inventory=site)
    assert decision.sbatch_args() == ("--partition=h200_32gpu", "--gpus-per-node=nvidia_h200:8")
    actual = confirm_placement(decision, "h200_32gpu", "gres/gpu=8,gres/gpu:nvidia_h200=8")
    assert actual["consistent"] and actual["gres_type"] == "nvidia_h200"
    assert actual["gpu_type"] == "h200"


def test_unattested_constraint_and_per_node_limit_exclude():
    unattested = capability(
        "feature_h200",
        gpu_types=(("h200", GpuTypeCapability(constraint="h200", max_gpus_per_node=8)),),
    )
    with pytest.raises(PlacementRefusedError) as error:
        place(inventory=inventory(partitions=[unattested]))
    assert reasons(error.value.decision)["feature_h200"] == "unenforced"

    with pytest.raises(PlacementRefusedError) as error:
        place(
            request(gpu_type="gb200", gpus_per_node=8, runtime_digest=ARM, architecture="aarch64")
        )
    assert reasons(error.value.decision)["gb200"] == "limit"


def test_gpu_type_grant_is_required_per_partition():
    revoked = GpuTypeEntitlement.of(
        pair for pair in GRANTS.grants if pair != ("h200_32gpu", "h200")
    )
    decision = place(grants=revoked)
    assert reasons(decision)["h200_32gpu"] == "not_entitled"
    assert "h200_32gpu" not in decision.partition_list

    with pytest.raises(PlacementRefusedError) as error:
        place(grants=None)
    assert error.value.code == "no_candidates"
    # A CPU-only call needs only the partition grant.
    assert (
        place(
            request(gpus_per_node=0, gpu_type=None, nodes=10, time_seconds=None), grants=None
        ).partition_list
        == "cpu"
    )


def test_stale_inventory_refuses():
    with pytest.raises(PlacementRefusedError) as error:
        place(inventory=inventory(max_age=timedelta(hours=1)))
    assert error.value.code == "stale"
    assert "v7" in str(error.value)


def test_native_submission_requires_a_verified_shared_workdir():
    unverified = [
        capability("h200_32gpu", gpu_types=H200, priority=10),
        capability("h200_long", gpu_types=H200, priority=20),
    ]
    decision = place(inventory=inventory(partitions=unverified))
    assert decision.mode == "single"
    assert decision.partition_list == "h200_32gpu"


@pytest.mark.parametrize("state", ["idle*", "idle$", "idle@", "mixed!", "idle%", "reserved"])
def test_flagged_or_reserved_nodes_are_not_usable(state):
    sinfo = f"cpu|up|20|64|256000|infinite|(null)|x86|{state}"
    with pytest.raises(PlacementRefusedError) as error:
        place(
            request(gpus_per_node=0, gpu_type=None, nodes=1, time_seconds=None),
            obs=observation(sinfo=sinfo),
        )
    assert reasons(error.value.decision)["cpu"] == "nodes"


@pytest.mark.parametrize("state", ["idle~", "idle#", "mixed"])
def test_powered_off_nodes_remain_usable(state):
    sinfo = f"cpu|up|20|64|256000|infinite|(null)|x86|{state}"
    decision = place(
        request(gpus_per_node=0, gpu_type=None, nodes=1, time_seconds=None),
        obs=observation(sinfo=sinfo),
    )
    assert decision.partition_list == "cpu"


def test_confirm_placement_requires_evidence_and_reads_tres():
    decision = place(inventory=inventory("h200_32gpu", "h200_long"))
    for unknown in (None, "", "mps:100", "cpu=8,mem=1G"):
        assert not confirm_placement(decision, "h200_long", unknown)["consistent"]
    tres = confirm_placement(decision, "h200_long", "cpu=8,gres/gpu=8,gres/gpu:h200=8")
    assert tres["consistent"] and tres["gpu_type"] == "h200"
    assert not confirm_placement(decision, "h200_long", "gres/gpu=8,gres/gpu:gb200=8")["consistent"]
    pending = confirm_placement(decision, "h200_32gpu,h200_long", None)
    assert pending["consistent"] and not pending["placed"]
    assert not confirm_placement(decision, "h200_32gpu,gb200", None)["consistent"]
    with pytest.raises(DiscoveryUnavailableError) as error:
        confirm_placement(decision, "h200_long", f"gres/gpu:{SECRET}=8")
    assert "SENTINEL" not in str(error.value)


def test_naive_times_are_refused():
    with pytest.raises(PlacementRefusedError) as error:
        place(now=datetime(2026, 12, 8, 12, 0))
    assert error.value.code == "invalid"
    with pytest.raises(DiscoveryUnavailableError):
        PartitionObservation("site", datetime(2026, 12, 8), "sinfo+scontrol", {}, "0" * 64)


def test_refusal_message_is_bounded_and_names_only_usable_partitions():
    rows = [f"p{i}|up|1|64|256000|infinite|(null)|x86|down" for i in range(4000)]
    scontrol = "\n".join(f"PartitionName=p{i} State=UP" for i in range(4000))
    twenty = inventory(partitions=[capability(f"p{i}") for i in range(20)])
    with pytest.raises(PlacementRefusedError) as error:
        place(
            request(gpus_per_node=0, gpu_type=None, nodes=1, time_seconds=None),
            obs=observation(sinfo="\n".join(rows), scontrol=scontrol),
            inventory=twenty,
            entitled={f"p{i}" for i in range(15)},
        )
    message = str(error.value)
    assert len(message) < 600
    assert "p3999" not in message and "p17" not in message
    assert "and 5 more" in message
    assert len(reasons(error.value.decision)) == 4000


@pytest.mark.parametrize("time_seconds", [True, 1.5, "3600"])
def test_time_must_be_integer_seconds(time_seconds):
    with pytest.raises(PlacementRefusedError) as error:
        request(time_seconds=time_seconds)
    assert error.value.code == "invalid"


@pytest.mark.parametrize("state", ["idle+drain", "mixed+maint", "allocated+reserved", "idle+"])
def test_compound_states_are_usable_only_when_every_word_is(state):
    sinfo = f"cpu|up|20|64|256000|infinite|(null)|x86|{state}"
    with pytest.raises(PlacementRefusedError) as error:
        place(
            request(gpus_per_node=0, gpu_type=None, nodes=1, time_seconds=None),
            obs=observation(sinfo=sinfo),
        )
    assert reasons(error.value.decision)["cpu"] == "nodes"


def test_a_compound_of_usable_states_stays_usable():
    sinfo = "cpu|up|20|64|256000|infinite|(null)|x86|mixed+planned"
    decision = place(
        request(gpus_per_node=0, gpu_type=None, nodes=1, time_seconds=None),
        obs=observation(sinfo=sinfo),
    )
    assert decision.partition_list == "cpu"


def _with(**kwargs):
    return select_placement(
        request(),
        observation(),
        inventory("h200_32gpu", "h200_long"),
        enabled=True,
        entitled_partitions=ALL,
        gpu_entitlement=GRANTS,
        now=NOW,
        **kwargs,
    )


def test_admission_refusals_become_exclusions_before_the_choice():
    seen = []

    def admit(candidate):
        seen.append(candidate.partition)
        if candidate.partition == "h200_32gpu":
            return Exclusion(candidate.partition, "admission:limit_gpu", "over the limit")
        return None

    decision = _with(admit=admit)
    assert seen == ["h200_32gpu", "h200_long"]  # in preference order
    assert decision.partition_list == "h200_long" and decision.mode == "single"
    assert reasons(decision)["h200_32gpu"] == "admission:limit_gpu"


def test_admission_refusing_every_candidate_refuses_before_submission():
    with pytest.raises(PlacementRefusedError) as error:
        _with(admit=lambda c: Exclusion(c.partition, "admission:x", "no"))
    assert error.value.code == "no_candidates"
    assert "h200_32gpu: admission:x" in str(error.value)


def test_native_needs_permission_and_a_shared_extra_contract():
    assert _with().mode == "native"
    assert _with(native=False).partition_list == "h200_32gpu"
    assert _with(native_key=lambda c: c.partition).mode == "single"
    assert _with(native_key=lambda c: "same").mode == "native"


def test_each_partition_is_checked_with_its_own_allocation():
    # `h200_32gpu`'s own default memory exceeds its nodes; `h200_long`'s fits.
    def shape_for(name):
        return request(memory_mb=4_000_000 if name == "h200_32gpu" else 100_000)

    decision = _with(shape_for=shape_for)
    assert decision.partition_list == "h200_long"
    assert reasons(decision)["h200_32gpu"] == "nodes"
    assert decision.record()["allocations"]["h200_long"]["memory_mb"] == 100_000


def test_partitions_with_different_allocations_never_share_a_native_list():
    assert _with(shape_for=lambda name: request(cpus=8)).mode == "native"
    split = _with(shape_for=lambda name: request(cpus=8 if name == "h200_32gpu" else 16))
    assert split.mode == "single" and split.partition_list == "h200_32gpu"


def test_a_per_partition_allocation_never_changes_the_contract():
    with pytest.raises(PlacementRefusedError) as error:
        _with(shape_for=lambda name: request(gpus_per_node=4))
    assert error.value.code == "invalid"
    with pytest.raises(PlacementRefusedError) as error:
        _with(shape_for=lambda name: Exclusion(name, "shape", "no"))
    assert "h200_32gpu: shape" in str(error.value)


def test_unknown_default_qos_is_refused_where_qos_is_restricted():
    scontrol = SCONTROL.replace(
        "PartitionName=h200_32gpu AllowAccounts=ALL DenyAccounts= AllowQos=ALL",
        "PartitionName=h200_32gpu AllowAccounts=ALL DenyAccounts= AllowQos=gold",
    )
    decision = place(
        obs=observation(scontrol=scontrol), inventory=inventory("h200_32gpu", "h200_long")
    )
    assert reasons(decision)["h200_32gpu"] == "qos"
    assert decision.partition_list == "h200_long"
    assert (
        "h200_32gpu"
        in place(
            req=request(qos="gold"),
            obs=observation(scontrol=scontrol),
            inventory=inventory("h200_32gpu", "h200_long"),
        ).partition_list
    )


def test_an_unlimited_time_needs_a_partition_without_a_finite_limit():
    with pytest.raises(PlacementRefusedError) as error:
        place(req=request(time_seconds=None, time_unlimited=True))
    assert "h200_32gpu: time" in str(error.value)
    cpu = place(req=request(gpus_per_node=0, gpu_type=None, time_seconds=None, time_unlimited=True))
    assert cpu.partition_list == "cpu"
    with pytest.raises(PlacementRefusedError):
        request(time_seconds=60, time_unlimited=True)


@pytest.mark.parametrize("field", ["MaxTime", "MaxNodes", "AllowAccounts", "AllowQos"])
def test_missing_scontrol_limits_are_unknown_never_unlimited(field):
    scontrol = "\n".join(
        " ".join(t for t in line.split() if not t.startswith(f"{field}="))
        if line.startswith("PartitionName=h200_32gpu ")
        else line
        for line in SCONTROL.splitlines()
    )
    obs = observation(scontrol=scontrol)
    assert not obs.partitions["h200_32gpu"].limits_known
    assert obs.partitions["h200_long"].limits_known
    decision = place(obs=obs, inventory=inventory("h200_32gpu", "h200_long"))
    assert reasons(decision)["h200_32gpu"] == "limits_unknown"
