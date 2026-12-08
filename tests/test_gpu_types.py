import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nest.gpu_types import (
    GpuOffer,
    GpuPlacement,
    GpuTypeEntitlement,
    GpuTypeError,
    PartitionCapability,
    PlatformCapabilities,
    RuntimeImage,
    check_build_compatible,
    parse_gpu_type,
    requested_digest_gpu_type,
    resolve,
)

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
X86_IMAGE = "sha256:" + "a" * 64
ARM_IMAGE = "sha256:" + "b" * 64

# Profile 1 (synthetic): an x86_64 H200 site with typed GRES. The GRES name differs
# from the logical type, and one partition mixes H200 and L40S nodes.
TYPED: dict[str, Any] = {
    "platform_id": "site-typed",
    "version": 3,
    "verified_at": "2026-12-08T00:00:00+00:00",
    "max_age_hours": 168,
    "gpu_types": ["h200", "l40s"],
    "partitions": [
        {
            "name": "h200_32gpu",
            "cpu_architecture": "x86_64",
            "cuda_driver": "13.0",
            "workdir": "/work/nest",
            "max_time_minutes": 2880,
            "offers": [
                {
                    "gpu_type": "h200",
                    "enforcement": "gres",
                    "value": "nvidia_h200",
                    "max_gpus_per_node": 8,
                    "max_nodes": 4,
                }
            ],
        },
        {
            "name": "mixed",
            "cpu_architecture": "x86_64",
            "cuda_driver": "13.0",
            "workdir": "/work/nest",
            "offers": [
                {
                    "gpu_type": "h200",
                    "enforcement": "gres",
                    "value": "h200",
                    "max_gpus_per_node": 8,
                    "max_nodes": 1,
                },
                {
                    "gpu_type": "l40s",
                    "enforcement": "gres",
                    "value": "l40s",
                    "max_gpus_per_node": 4,
                    "max_nodes": 2,
                },
            ],
        },
        {
            "name": "cpu",
            "cpu_architecture": "x86_64",
            "cuda_driver": "13.0",
            "workdir": "/work/nest",
            "offers": [],
        },
    ],
    "runtimes": [{"digest": X86_IMAGE, "cpu_architecture": "x86_64", "cuda": "12.8"}],
}

# Profile 2 (synthetic): an aarch64 Grace GB200 site that enforces type with node
# feature constraints, beside an x86_64 H200 partition, and no x86 build nodes.
CONSTRAINED: dict[str, Any] = {
    "platform_id": "site-constrained",
    "version": 1,
    "verified_at": "2026-12-07T12:00:00+00:00",
    "max_age_hours": 72,
    "gpu_types": ["gb200", "h200"],
    "partitions": [
        {
            "name": "gb200",
            "cpu_architecture": "aarch64",
            "cuda_driver": "13.0",
            "workdir": "/arm/nest",
            "offers": [
                {
                    "gpu_type": "gb200",
                    "enforcement": "partition",
                    "value": None,
                    "max_gpus_per_node": 4,
                    "max_nodes": 18,
                }
            ],
        },
        {
            "name": "accel",
            "cpu_architecture": "aarch64",
            "cuda_driver": "13.0",
            "workdir": "/arm/nest",
            "offers": [
                {
                    "gpu_type": "gb200",
                    "enforcement": "constraint",
                    "value": "gpu_gb200",
                    "max_gpus_per_node": 4,
                    "max_nodes": 2,
                }
            ],
        },
        {
            "name": "h200",
            "cpu_architecture": "x86_64",
            "cuda_driver": "12.4",
            "workdir": "/x86/nest",
            "offers": [
                {
                    "gpu_type": "h200",
                    "enforcement": "partition",
                    "value": None,
                    "max_gpus_per_node": 8,
                    "max_nodes": 2,
                }
            ],
        },
    ],
    "runtimes": [
        {"digest": ARM_IMAGE, "cpu_architecture": "aarch64", "cuda": "12.8"},
        {"digest": X86_IMAGE, "cpu_architecture": "x86_64", "cuda": "12.8"},
    ],
}

ALL = GpuTypeEntitlement(frozenset({"h200", "l40s", "gb200"}))


def typed(**changes):
    return PlatformCapabilities.from_dict({**TYPED, **changes})


def constrained(**changes):
    return PlatformCapabilities.from_dict({**CONSTRAINED, **changes})


def run(gpu_type, *, inventory=None, entitlement=ALL, now=NOW, **options):
    options.setdefault("gpu", 8)
    options.setdefault("partition", "h200_32gpu")
    return resolve(
        gpu_type,
        inventory=typed() if inventory is None else inventory,
        entitlement=entitlement,
        now=now,
        **options,
    )


def refused(code, *args, **options):
    with pytest.raises(GpuTypeError) as info:
        run(*args, **options)
    assert info.value.code == code, str(info.value)
    return info.value


# Default regression: omitting the type changes nothing and needs no inventory.


@pytest.mark.parametrize("gpu", [0, 1, 8])
def test_omitted_type_is_native_and_needs_no_inventory(gpu):
    placement = resolve(None, gpu=gpu, partition="anything")
    assert placement == GpuPlacement(None, None, "native", "anything", gpu)
    assert placement.sbatch_args == ()
    assert requested_digest_gpu_type(None) == {}


def test_omitted_type_ignores_stale_inventory():
    placement = run(None, now=NOW + timedelta(days=365))
    assert placement.origin == "native" and placement.sbatch_args == ()


def test_native_placement_keeps_the_existing_cache_key():
    with pytest.raises(GpuTypeError, match="existing cache key"):
        resolve(None, gpu=1, partition="p").cache_identity("e" * 64)


# Typed GRES, aliases and mixed nodes.


def test_typed_gres_uses_the_operator_alias():
    placement = run("H200", gpu=8, nodes=2)
    assert placement.sbatch_args == ("--gpus-per-node=nvidia_h200:8",)
    assert placement.gpu_type == "h200" and placement.origin == "request"
    assert placement.cpu_architecture == "x86_64"
    assert placement.runtime_digest == X86_IMAGE


def test_mixed_partition_enforces_each_type_with_typed_gres():
    h200 = run("h200", partition="mixed", gpu=2)
    l40s = run("l40s", partition="mixed", gpu=2, nodes=2)
    assert h200.sbatch_args == ("--gpus-per-node=h200:2",)
    assert l40s.sbatch_args == ("--gpus-per-node=l40s:2",)


def test_mixed_partition_without_scheduler_enforcement_is_refused():
    partition = dict(TYPED["partitions"][1])
    partition["offers"] = [
        {**partition["offers"][0], "enforcement": "partition", "value": None},
        partition["offers"][1],
    ]
    with pytest.raises(GpuTypeError, match="mixes GPU types"):
        typed(partitions=[partition])


def test_constraint_enforcement_adds_the_verified_feature():
    placement = run("gb200", inventory=constrained(), partition="accel", gpu=4)
    assert placement.sbatch_args == ("--gpus-per-node=4", "--constraint=gpu_gb200")
    assert placement.cpu_architecture == "aarch64"
    assert placement.runtime_digest == ARM_IMAGE


def test_single_type_partition_enforces_by_partition():
    placement = run("gb200", inventory=constrained(), partition="gb200", gpu=4, nodes=18)
    assert placement.sbatch_args == ("--gpus-per-node=4",)
    assert placement.enforcement == "partition"


# Mismatch, unknown types and missing or stale inventory.


def test_no_substitution_between_h200_and_gb200():
    inventory = constrained()
    error = refused("mismatch", "gb200", inventory=inventory, partition="h200")
    assert "does not substitute" in str(error)
    refused("mismatch", "h200", inventory=inventory, partition="gb200", gpu=4)


def test_type_is_not_inferred_from_the_partition_name():
    # `h200_32gpu` is just a name: only the inventory says what it carries.
    partition = {**TYPED["partitions"][0], "offers": [TYPED["partitions"][1]["offers"][1]]}
    refused("mismatch", "h200", inventory=typed(partitions=[partition]), gpu=4)


def test_cpu_only_partition_has_no_gpu_type():
    refused("mismatch", "h200", partition="cpu")


def test_unknown_type_is_refused():
    error = refused("unknown", "a100")
    assert "h200, l40s" in str(error)


def test_zero_gpus_with_a_type_is_refused():
    refused("no_gpu", "h200", gpu=0)


def test_missing_inventory_fails_closed():
    with pytest.raises(GpuTypeError) as info:
        resolve("h200", gpu=1, partition="h200_32gpu", entitlement=ALL, now=NOW)
    assert info.value.code == "unavailable"


@pytest.mark.parametrize(
    "now", [NOW + timedelta(days=7), datetime(2026, 12, 7, 23, 50, tzinfo=UTC)]
)
def test_stale_or_future_inventory_fails_closed(now):
    refused("stale", "h200", now=now)


def test_unknown_partition_fails_closed():
    refused("unknown_partition", "h200", partition="h200_256gpu")


# Entitlement and revocation.


def test_type_needs_an_entitlement():
    refused("not_entitled", "h200", entitlement=None)
    refused("not_entitled", "h200", entitlement=GpuTypeEntitlement(frozenset({"l40s"})))


def test_revocation_applies_to_the_next_request():
    granted = GpuTypeEntitlement(frozenset({"h200"}))
    assert run("h200", entitlement=granted).gpu_type == "h200"
    refused("not_entitled", "h200", entitlement=GpuTypeEntitlement())


def test_entitlement_is_checked_before_partition_details():
    error = refused("not_entitled", "l40s", entitlement=GpuTypeEntitlement(frozenset({"h200"})))
    assert "offers" not in str(error)


# Resource limits.


@pytest.mark.parametrize(
    ("options", "field"),
    [
        ({"gpu": 9}, "gpu"),
        ({"nodes": 5}, "nodes"),
        ({"time_minutes": 2881}, "time"),
        ({"partition": "mixed", "gpu": 2, "nodes": 2}, "nodes"),
    ],
)
def test_limits_are_enforced_before_submission(options, field):
    assert refused("limit", "h200", **options).field == field


def test_limits_at_the_boundary_pass():
    assert run("h200", gpu=8, nodes=4, time_minutes=2880).gpu == 8


@pytest.mark.parametrize(
    ("options", "field"), [({"gpu": -1}, "gpu"), ({"gpu": True}, "gpu"), ({"nodes": 0}, "nodes")]
)
def test_invalid_shape_is_refused(options, field):
    assert refused("invalid", "h200", **options).field == field


# Architecture, runtime image and cache separation.


def test_arm_partition_never_reuses_an_x86_runtime():
    inventory = constrained(runtimes=[CONSTRAINED["runtimes"][1]])
    error = refused("no_runtime", "gb200", inventory=inventory, partition="gb200", gpu=4)
    assert "aarch64" in str(error)


def test_runtime_needing_a_newer_driver_is_refused():
    refused("incompatible", "h200", inventory=constrained(), partition="h200", gpu=8)


def test_cache_identity_separates_architectures():
    env = "e" * 64
    x86 = run("h200").cache_identity(env)
    arm = run("gb200", inventory=constrained(), partition="gb200", gpu=4).cache_identity(env)
    assert x86 != arm
    assert x86 == run("h200", partition="mixed", gpu=1).cache_identity(env)
    other_image = typed(runtimes=[{**TYPED["runtimes"][0], "digest": "sha256:" + "c" * 64}])
    assert run("h200", inventory=other_image).cache_identity(env) != x86


def test_build_partition_must_match_worker_architecture_and_workdir():
    inventory = constrained()
    check_build_compatible(inventory, "gb200", "accel")
    with pytest.raises(GpuTypeError, match="cannot run on the other") as info:
        check_build_compatible(inventory, "gb200", "h200")
    assert info.value.code == "incompatible"
    moved = {**CONSTRAINED["partitions"][1], "workdir": "/scratch/nest"}
    with pytest.raises(GpuTypeError, match="work directory"):
        check_build_compatible(
            constrained(partitions=[CONSTRAINED["partitions"][0], moved]), "gb200", "accel"
        )
    with pytest.raises(GpuTypeError) as info:
        check_build_compatible(inventory, "gb200", "unknown")
    assert info.value.code == "unknown_partition"


# Argv safety.


@pytest.mark.parametrize(
    "value",
    [
        "h200:8",
        "h200,gb200",
        "--gres=gpu:8",
        "h200 --account=x",
        "h200;id",
        "",
        "hа200",
        "x" * 33,
        8,
        ["h200"],
    ],
)
def test_unsafe_type_never_reaches_argv(value):
    with pytest.raises(GpuTypeError) as info:
        parse_gpu_type(value)
    assert info.value.code == "invalid"


@pytest.mark.parametrize(
    ("kind", "changes"),
    [
        ("offer", {"value": "h200 --qos=high"}),
        ("offer", {"value": "-x"}),
        ("offer", {"enforcement": "hint"}),
        ("offer", {"enforcement": "partition"}),
        ("offer", {"max_gpus_per_node": 0}),
        ("offer", {"gpu_type": "H200"}),
        ("partition", {"name": "p;rm"}),
        ("partition", {"cpu_architecture": "arm64"}),
        ("partition", {"cuda_driver": "13"}),
        ("partition", {"workdir": "relative"}),
        ("partition", {"max_time_minutes": 0}),
        ("partition", {"surprise": 1}),
    ],
)
def test_invalid_operator_inventory_is_refused(kind, changes):
    partition = dict(TYPED["partitions"][0])
    if kind == "offer":
        partition["offers"] = [{**partition["offers"][0], **changes}]
    else:
        partition.update(changes)
    with pytest.raises(GpuTypeError) as info:
        typed(partitions=[partition])
    assert info.value.code == "invalid"


@pytest.mark.parametrize(
    "changes",
    [
        {"runtimes": [{"digest": "latest", "cpu_architecture": "x86_64", "cuda": "12.8"}]},
        {"runtimes": TYPED["runtimes"] * 2},
        {"gpu_types": ["h200"]},
        {"partitions": TYPED["partitions"][:1] * 2},
        {"verified_at": "2026-12-08T00:00:00"},
        {"max_age_hours": 0},
        {"max_age_hours": "1"},
        {"version": -1},
        {"extra": True},
    ],
)
def test_invalid_inventory_is_refused(changes):
    with pytest.raises(GpuTypeError) as info:
        typed(**changes)
    assert info.value.code == "invalid"


def test_inventory_requires_every_field():
    data = dict(TYPED)
    del data["runtimes"]
    with pytest.raises(GpuTypeError, match="Invalid capability inventory"):
        PlatformCapabilities.from_dict(data)


def test_inventory_objects_validate_without_from_dict():
    offer = GpuOffer("h200", "gres", "h200", 8, 1)
    partition = PartitionCapability("p", "x86_64", "13.0", "/w", (offer,))
    image = RuntimeImage(X86_IMAGE, "x86_64", "12.8")
    inventory = PlatformCapabilities(
        "site", 0, NOW, timedelta(hours=1), frozenset({"h200"}), (partition,), (image,)
    )
    assert run("h200", inventory=inventory, partition="p", gpu=1).sbatch_args == (
        "--gpus-per-node=h200:1",
    )
    with pytest.raises(GpuTypeError):
        replace(inventory, verified_at=NOW.replace(tzinfo=None))


# Provenance and digest.


def test_record_carries_requested_resolved_origin_and_inventory():
    record = json.loads(run("H200").record_json())
    assert record == {
        "requested": "h200",
        "resolved": "h200",
        "origin": "request",
        "partition": "h200_32gpu",
        "enforcement": "gres",
        "cpu_architecture": "x86_64",
        "runtime_digest": X86_IMAGE,
        "inventory": {"platform_id": "site-typed", "version": 3},
    }
    native = resolve(None, gpu=1, partition="p").record()
    assert native["origin"] == "native" and native["inventory"] is None


def test_digest_includes_only_a_requested_type():
    assert requested_digest_gpu_type("h200") == {"gpu_type": "h200"}
    assert requested_digest_gpu_type(None) == {}
