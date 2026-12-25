import shlex
from datetime import UTC, datetime, timedelta

import pytest

from nest.gpu_types import (
    DEFAULT_MAX_AGE,
    GpuTypeCapability,
    GpuTypeEntitlement,
    GpuTypeError,
    PartitionCapability,
    PlatformCapabilities,
    ResolvedGpuType,
    RuntimeArtifact,
    observed_gpu_type,
    observed_gpu_types,
    parse_gpu_type,
    requested_digest_gpu_type,
    resolve_gpu_type,
)

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
X86 = RuntimeArtifact("sha256:" + "a" * 64, "x86_64")
ARM = RuntimeArtifact("sha256:" + "b" * 64, "aarch64")

# Two contrasting synthetic Platforms. Partition names deliberately say nothing true
# about their hardware, so a test passes only if the inventory, not a name, decides.
#
# Site A: x86_64 H200 nodes with a typed GRES whose site name differs from the
# logical type, and a mixed partition that types every GPU by GRES.
SITE_A = PlatformCapabilities(
    "site-a",
    4,
    NOW - timedelta(days=1),
    partitions=(
        PartitionCapability(
            "batch_big",
            "x86_64",
            (("h200", GpuTypeCapability(gres_type="nvidia_h200_141gb", max_gpus_per_node=8)),),
            runtimes=(X86,),
            workdir="/work/nest-a",
        ),
        PartitionCapability(
            "mixed",
            "x86_64",
            (
                ("h200", GpuTypeCapability(gres_type="nvidia_h200_141gb", max_gpus_per_node=8)),
                ("l40s", GpuTypeCapability(gres_type="l40s", max_gpus_per_node=4)),
            ),
            runtimes=(X86,),
            workdir="/work/nest-a",
        ),
        PartitionCapability("cpu_build", "x86_64", runtimes=(X86,), workdir="/work/nest-a"),
    ),
)

# Site B: GB200 (Grace, aarch64) nodes typed only by a scheduler-enforced node
# feature, an H200 partition on x86_64, an unverified-feature partition, and a GB200
# partition with no verified runtime yet.
SITE_B = PlatformCapabilities(
    "site-b",
    1,
    NOW - timedelta(hours=2),
    partitions=(
        PartitionCapability(
            "h200_32gpu",
            "aarch64",
            (
                (
                    "gb200",
                    GpuTypeCapability(
                        constraint="gb200", scheduler_enforced=True, max_gpus_per_node=4
                    ),
                ),
            ),
            runtimes=(ARM,),
            workdir="/scratch/nest-b",
        ),
        PartitionCapability(
            "gpu_x86",
            "x86_64",
            (("h200", GpuTypeCapability(gres_type="h200", max_gpus_per_node=8)),),
            runtimes=(X86,),
            workdir="/scratch/nest-b",
        ),
        PartitionCapability(
            "mixed_unverified",
            "aarch64",
            (
                (
                    "gb200",
                    GpuTypeCapability(
                        constraint="grace", scheduler_enforced=False, max_gpus_per_node=4
                    ),
                ),
                ("gh200", GpuTypeCapability(gres_type="gh200", max_gpus_per_node=4)),
            ),
            runtimes=(ARM,),
            workdir="/scratch/nest-b",
        ),
        PartitionCapability(
            "gb200_new",
            "aarch64",
            (("gb200", GpuTypeCapability(gres_type="gb200", max_gpus_per_node=4)),),
            runtimes=(X86,),
            workdir="/scratch/nest-b",
        ),
        PartitionCapability("arm_build", "aarch64", runtimes=(ARM,), workdir="/scratch/nest-b"),
        PartitionCapability("x86_build", "x86_64", runtimes=(X86,), workdir="/scratch/nest-b"),
        PartitionCapability("arm_other_fs", "aarch64", runtimes=(ARM,), workdir="/home/nest-b"),
        PartitionCapability("arm_unverified_fs", "aarch64", runtimes=(ARM,)),
    ),
)

GRANTS_A = GpuTypeEntitlement.of({("batch_big", "h200"), ("mixed", "h200"), ("mixed", "l40s")})
GRANTS_B = GpuTypeEntitlement.of(
    {
        ("h200_32gpu", "gb200"),
        ("gpu_x86", "h200"),
        ("mixed_unverified", "gb200"),
        ("gb200_new", "gb200"),
    }
)


def resolve(requested, partition, gpu=8, site=SITE_A, grants=GRANTS_A, **kwargs):
    kwargs.setdefault("now", NOW)
    return resolve_gpu_type(
        requested,
        gpus_per_node=gpu,
        partition=partition,
        inventory=site,
        entitlement=grants,
        **kwargs,
    )


def refused(code, *args, **kwargs):
    with pytest.raises(GpuTypeError) as caught:
        resolve(*args, **kwargs)
    assert caught.value.code == code, caught.value
    return caught.value


# Default regression ------------------------------------------------------------


@pytest.mark.parametrize("site", [None, SITE_A, SITE_B])
@pytest.mark.parametrize("partition", ["batch_big", "mixed", "anything"])
def test_omitted_type_keeps_todays_untyped_flag(site, partition):
    resolved = resolve(None, partition, gpu=2, site=site, grants=None)

    assert resolved.sbatch_args() == ("--gpus-per-node=2",)
    assert resolved.gpu_type is None
    assert resolved.origin == "native"
    assert resolved.record()["resolved"] is None


def test_omitted_type_without_gpus_adds_no_flag():
    assert resolve(None, "batch_big", gpu=0, site=None).sbatch_args() == ()


def test_digest_of_a_request_without_type_is_unchanged():
    assert requested_digest_gpu_type(None) == {}
    assert requested_digest_gpu_type("h200") == {"gpu_type": "h200"}


# Typed GRES and constraints -------------------------------------------------------


def test_typed_gres_alias_lowers_to_site_gres_name():
    resolved = resolve("h200", "batch_big")

    assert resolved.sbatch_args() == ("--gpus-per-node=nvidia_h200_141gb:8",)
    assert resolved.architecture == "x86_64"
    assert resolved.runtime == X86


def test_mixed_partition_types_each_gpu_by_gres():
    assert resolve("l40s", "mixed", gpu=4).sbatch_args() == ("--gpus-per-node=l40s:4",)
    assert resolve("h200", "mixed", gpu=1).sbatch_args() == ("--gpus-per-node=nvidia_h200_141gb:1",)


@pytest.mark.parametrize("attested", [{}, {"scheduler_enforced": False}])
def test_constraint_without_explicit_attestation_is_refused(attested):
    site = PlatformCapabilities(
        "site-e",
        1,
        NOW,
        (
            PartitionCapability(
                "grace",
                "aarch64",
                (
                    (
                        "gb200",
                        GpuTypeCapability(constraint="gb200", max_gpus_per_node=4, **attested),
                    ),
                ),
                runtimes=(ARM,),
            ),
        ),
    )
    grants = GpuTypeEntitlement.of({("grace", "gb200")})

    refused("unenforced", "gb200", "grace", gpu=1, site=site, grants=grants)


def test_typed_gres_is_enforced_without_attestation():
    assert GpuTypeCapability(gres_type="h200").enforced
    assert not GpuTypeCapability(constraint="h200").enforced
    assert GpuTypeCapability(constraint="h200", scheduler_enforced=True).enforced


def test_scheduler_enforced_constraint_keeps_count_untyped():
    resolved = resolve("gb200", "h200_32gpu", gpu=4, site=SITE_B, grants=GRANTS_B)

    assert resolved.sbatch_args() == ("--gpus-per-node=4", "--constraint=gb200")
    assert resolved.architecture == "aarch64"


def test_unverified_constraint_on_mixed_partition_is_refused():
    refused("unenforced", "gb200", "mixed_unverified", gpu=1, site=SITE_B, grants=GRANTS_B)


def test_partition_name_never_implies_type():
    # `h200_32gpu` holds GB200 nodes on site B: an h200 request is a mismatch there.
    refused("mismatch", "h200", "h200_32gpu", gpu=1, site=SITE_B, grants=LEFTOVER_B)


def test_mixed_partition_needs_only_the_requested_type_enforced():
    # gh200 is a typed GRES, so it is placed safely even though gb200 on the same
    # partition has only an unverified feature.
    grants = GpuTypeEntitlement.of({("mixed_unverified", "gh200")})
    resolved = resolve("gh200", "mixed_unverified", gpu=2, site=SITE_B, grants=grants)

    assert resolved.sbatch_args() == ("--gpus-per-node=gh200:2",)


def test_record_has_provenance_and_observed_type():
    resolved = resolve("h200", "batch_big", gpu=2)

    assert resolved.record(observed="h200") == {
        "requested": "h200",
        "resolved": "h200",
        "observed": "h200",
        "origin": "request",
        "partition": "batch_big",
        "gpus_per_node": 2,
        "enforcement": {"gres_type": "nvidia_h200_141gb"},
        "architecture": "x86_64",
        "runtime_digest": X86.image_digest,
        "inventory": {"platform_id": "site-a", "version": 4},
    }


# Refusals before submission -------------------------------------------------------


def test_type_without_gpus_is_refused():
    refused("no_gpus", "h200", "batch_big", gpu=0)


# A grant left over after the operator changed the inventory: the only way an
# entitled Project reaches the inventory checks with a type or partition that is gone.
LEFTOVER_A = GpuTypeEntitlement.of(
    GRANTS_A.grants | {("batch_big", "b300"), ("batch_big", "l40s"), ("gone", "h200")}
)
LEFTOVER_B = GpuTypeEntitlement.of(GRANTS_B.grants | {("gpu_x86", "gb200"), ("h200_32gpu", "h200")})


def test_unknown_type_is_refused():
    refused("unknown_type", "b300", "batch_big", grants=LEFTOVER_A)


def test_type_on_another_partition_is_a_mismatch_not_a_substitution():
    refused("mismatch", "l40s", "batch_big", grants=LEFTOVER_A)
    refused("mismatch", "gb200", "gpu_x86", site=SITE_B, grants=LEFTOVER_B)
    refused("mismatch", "h200", "h200_32gpu", site=SITE_B, grants=LEFTOVER_B)


@pytest.mark.parametrize(
    ("gpu_type", "partition"),
    [
        ("b300", "batch_big"),
        ("l40s", "batch_big"),
        ("h200", "gone"),
        ("h200", "batch_big"),
        ("gb200", "mixed_unverified"),
        ("gb200", "gb200_new"),
    ],
)
@pytest.mark.parametrize("site", [SITE_A, SITE_B])
def test_project_without_grant_learns_nothing_about_the_inventory(gpu_type, partition, site):
    for grants in (None, GpuTypeEntitlement()):
        refused("not_entitled", gpu_type, partition, site=site, grants=grants)


def test_explicit_type_without_inventory_is_unsupported():
    refused("unsupported", "h200", "batch_big", site=None)


def test_unlisted_partition_fails_closed():
    refused("unknown_partition", "h200", "gone", grants=LEFTOVER_A)


@pytest.mark.parametrize(
    "verified_at",
    [NOW - DEFAULT_MAX_AGE - timedelta(seconds=1), NOW + timedelta(minutes=5)],
)
def test_stale_or_future_inventory_fails_closed(verified_at):
    site = PlatformCapabilities("site-a", 4, verified_at, SITE_A.partitions)

    refused("stale", "h200", "batch_big", site=site)


def test_ungranted_and_revoked_types_are_refused():
    refused("not_entitled", "h200", "batch_big", grants=None)
    refused("not_entitled", "h200", "batch_big", grants=GpuTypeEntitlement())
    revoked = GpuTypeEntitlement.of(GRANTS_A.grants - {("mixed", "l40s")})
    assert resolve("h200", "mixed", gpu=1, grants=revoked).gpu_type == "h200"
    refused("not_entitled", "l40s", "mixed", gpu=1, grants=revoked)


def test_grant_is_per_partition():
    only_mixed = GpuTypeEntitlement.of({("mixed", "h200")})

    refused("not_entitled", "h200", "batch_big", grants=only_mixed)


def test_per_node_limit_is_per_type():
    # mixed holds 8-GPU h200 nodes and 4-GPU l40s nodes.
    assert resolve("h200", "mixed", gpu=8).gpus_per_node == 8
    assert resolve("l40s", "mixed", gpu=4).gpus_per_node == 4
    refused("limit", "l40s", "mixed", gpu=8)
    refused("limit", "h200", "mixed", gpu=9)


@pytest.mark.parametrize(
    "value",
    ["H200", "h200 --gres=gpu:9", "h200;id", "-h200", "", "a" * 33, "h200\n", 200, True],
)
def test_unsafe_or_malformed_type_is_refused(value):
    refused("invalid", value, "batch_big")


@pytest.mark.parametrize("gpu", [-1, True, 1.5, "8"])
def test_malformed_gpu_count_is_refused(gpu):
    refused("invalid", "h200", "batch_big", gpu=gpu)


def test_every_flag_is_a_single_shell_word():
    for site, grants, partition, gpu_type in [
        (SITE_A, GRANTS_A, "batch_big", "h200"),
        (SITE_A, GRANTS_A, "mixed", "l40s"),
        (SITE_B, GRANTS_B, "h200_32gpu", "gb200"),
    ]:
        args = resolve(gpu_type, partition, gpu=1, site=site, grants=grants).sbatch_args()
        for arg in args:
            assert shlex.split(shlex.join([arg])) == [arg]
            assert arg.startswith(("--gpus-per-node=", "--constraint="))


@pytest.mark.parametrize(
    "build",
    [
        lambda: GpuTypeCapability(gres_type="bad type"),
        lambda: GpuTypeCapability(constraint="a&b"),
        lambda: GpuTypeCapability(),
        lambda: GpuTypeCapability(gres_type="h200", constraint="h200"),
        lambda: PartitionCapability(
            "p",
            "x86_64",
            (
                ("h200", GpuTypeCapability(gres_type="nvidia_h200")),
                ("h200-nvl", GpuTypeCapability(gres_type="nvidia_h200")),
            ),
        ),
        lambda: PartitionCapability(
            "p",
            "x86_64",
            (
                ("h200", GpuTypeCapability(constraint="hopper", scheduler_enforced=True)),
                ("h100", GpuTypeCapability(constraint="hopper", scheduler_enforced=True)),
            ),
        ),
        lambda: RuntimeArtifact("sha256:short", "x86_64"),
        lambda: RuntimeArtifact("sha256:" + "a" * 64, "arm64"),
        lambda: PartitionCapability("p;q", "x86_64"),
        lambda: PartitionCapability("p", "riscv64"),
        lambda: PartitionCapability(
            "p",
            "x86_64",
            (
                ("h200", GpuTypeCapability(gres_type="h200")),
                ("h200", GpuTypeCapability(gres_type="other")),
            ),
        ),
        lambda: PlatformCapabilities("site", 1, datetime(2026, 12, 8)),
        lambda: PlatformCapabilities("site", 1, "2026-12-08T00:00:00Z"),  # ty: ignore[invalid-argument-type]
        lambda: PlatformCapabilities("site", "1", NOW),  # ty: ignore[invalid-argument-type]
        lambda: PlatformCapabilities("site", True, NOW),
        lambda: PlatformCapabilities("site", 1, NOW, max_age=timedelta.max),
        lambda: PlatformCapabilities("site", 1, NOW, max_age=timedelta(days=-1)),
        lambda: PlatformCapabilities("site", 1, NOW, max_age=timedelta(0)),
        lambda: GpuTypeCapability(gres_type="h200", max_gpus_per_node=8.5),  # ty: ignore[invalid-argument-type]
        lambda: GpuTypeCapability(gres_type="h200", max_gpus_per_node=-1),
        lambda: ResolvedGpuType(None, None, "native", "p", -3),
        lambda: ResolvedGpuType("x", "x", "request", "p", 2),
        lambda: ResolvedGpuType(None, None, "default", "p", 2),
        lambda: ResolvedGpuType(None, None, "native", "p", 2, GpuTypeCapability(gres_type="h200")),
        lambda: PlatformCapabilities(
            "site",
            1,
            NOW,
            (PartitionCapability("p", "x86_64"), PartitionCapability("p", "x86_64")),
        ),
    ],
)
def test_inventory_rejects_unsafe_or_inconsistent_entries(build):
    with pytest.raises(ValueError):
        build()


# Architecture, runtime and build compatibility -------------------------------------


def test_partition_runtime_for_another_architecture_is_refused():
    # gb200_new is aarch64 but only has the x86_64 image: never reuse it.
    refused("incompatible_runtime", "gb200", "gb200_new", gpu=1, site=SITE_B, grants=GRANTS_B)


def test_missing_runtime_is_refused():
    site = PlatformCapabilities(
        "site-a",
        4,
        NOW,
        (
            PartitionCapability(
                "batch_big",
                "x86_64",
                (("h200", GpuTypeCapability(gres_type="h200", max_gpus_per_node=8)),),
            ),
        ),
    )

    refused("incompatible_runtime", "h200", "batch_big", site=site, grants=GRANTS_A)


def test_cache_identity_is_architecture_scoped():
    same_digest_arm = RuntimeArtifact(X86.image_digest, "aarch64")

    assert X86.cache_id() != same_digest_arm.cache_id()
    assert X86.cache_id() != ARM.cache_id()
    assert X86.cache_id() == RuntimeArtifact(X86.image_digest, "x86_64").cache_id()


def test_gb200_and_h200_resolve_to_separate_runtimes_and_caches():
    gb200 = resolve("gb200", "h200_32gpu", gpu=4, site=SITE_B, grants=GRANTS_B)
    h200 = resolve("h200", "gpu_x86", gpu=4, site=SITE_B, grants=GRANTS_B)

    assert gb200.runtime is not None and h200.runtime is not None
    assert gb200.runtime.cache_id() != h200.runtime.cache_id()


def test_compatible_build_partition_is_accepted():
    resolved = resolve(
        "gb200", "h200_32gpu", gpu=4, site=SITE_B, grants=GRANTS_B, build_partition="arm_build"
    )
    assert resolved.gpu_type == "gb200"
    assert resolve("h200", "batch_big", build_partition="cpu_build").gpu_type == "h200"
    # The worker partition itself is always a valid build partition.
    assert resolve("h200", "batch_big", build_partition="batch_big").gpu_type == "h200"


@pytest.mark.parametrize(
    "build_partition", ["x86_build", "arm_other_fs", "arm_unverified_fs", "not_listed"]
)
def test_incompatible_build_partition_is_refused(build_partition):
    refused(
        "incompatible_build",
        "gb200",
        "h200_32gpu",
        gpu=4,
        site=SITE_B,
        grants=GRANTS_B,
        build_partition=build_partition,
    )


def test_unverified_workdirs_never_match():
    site = PlatformCapabilities(
        "site-c",
        1,
        NOW,
        (
            PartitionCapability(
                "gpu",
                "x86_64",
                (("h200", GpuTypeCapability(gres_type="h200", max_gpus_per_node=8)),),
                runtimes=(X86,),
            ),
            PartitionCapability("build", "x86_64", runtimes=(X86,)),
        ),
    )
    grants = GpuTypeEntitlement.of({("gpu", "h200")})

    assert resolve("h200", "gpu", site=site, grants=grants).gpu_type == "h200"
    refused("incompatible_build", "h200", "gpu", site=site, grants=grants, build_partition="build")


# Observed type ------------------------------------------------------------------


def test_observed_type_maps_site_gres_back_to_logical_name():
    batch_big = SITE_A.partitions[0]

    assert observed_gpu_type("cpu=8,gres/gpu=2,gres/gpu:nvidia_h200_141gb=2", batch_big) == "h200"


@pytest.mark.parametrize(
    "alloc_tres",
    [
        "cpu=8,gres/gpu=2",
        "cpu=8,gres/gpu:unknown=2",
        "gres/gpu:nvidia_h200_141gb=1,gres/gpu:l40s=1",
        "",
    ],
)
def test_observed_type_is_unknown_rather_than_guessed(alloc_tres):
    assert observed_gpu_type(alloc_tres, SITE_A.partitions[1]) is None


def test_each_type_of_a_mixed_allocation_maps_to_its_logical_name():
    mixed = SITE_A.partitions[1]

    assert observed_gpu_types(
        "cpu=8,gres/gpu=3,gres/gpu:nvidia_h200_141gb=1,gres/gpu:l40s=2", mixed
    ) == {"nvidia_h200_141gb": "h200", "l40s": "l40s"}
    # A name the inventory does not map, or a type allocated no GPU, is left out.
    assert observed_gpu_types("gres/gpu:nvidia_h200_141gb=0,gres/gpu:a100=1", mixed) == {}
    assert observed_gpu_types("cpu=8,gres/gpu=2", mixed) == {}


def test_naive_now_is_rejected():
    with pytest.raises(ValueError):
        resolve("h200", "batch_big", now=datetime(2026, 12, 8))
    with pytest.raises(ValueError):
        resolve(None, "batch_big", now=datetime(2026, 12, 8))


def test_inventory_containers_are_immutable_after_validation():
    partitions = [SITE_A.partitions[0]]
    site = PlatformCapabilities("site-a", 1, NOW, partitions)  # ty: ignore[invalid-argument-type]
    partitions.append(SITE_A.partitions[1])
    gpu_types = [("h200", GpuTypeCapability(gres_type="h200", max_gpus_per_node=1))]
    partition = PartitionCapability("p", "x86_64", gpu_types)  # ty: ignore[invalid-argument-type]

    assert site.partitions == (SITE_A.partitions[0],)
    assert isinstance(partition.gpu_types, tuple)
    hash(site)
    hash(partition)


def test_parse_gpu_type_accepts_canonical_names():
    assert parse_gpu_type(None) is None
    assert parse_gpu_type("gb200") == "gb200"
    assert parse_gpu_type("h200-nvl") == "h200-nvl"


# Shared inventory for automatic placement --------------------------------------

ARM_NEXT = RuntimeArtifact("sha256:" + "c" * 64, "aarch64")


def multi_runtime_site(**kwargs):
    return PlatformCapabilities(
        "site-d",
        2,
        NOW,
        (
            PartitionCapability(
                "grace",
                "aarch64",
                (("gb200", GpuTypeCapability(gres_type="gb200", max_gpus_per_node=4)),),
                runtimes=(X86, ARM, ARM_NEXT),
                workdir="/w",
            ),
            PartitionCapability("grace_build", "aarch64", runtimes=(ARM,), workdir="/w"),
        ),
        **kwargs,
    )


GRANTS_D = GpuTypeEntitlement.of({("grace", "gb200")})


def test_several_runtimes_need_a_selected_digest():
    site = multi_runtime_site()

    refused("incompatible_runtime", "gb200", "grace", gpu=1, site=site, grants=GRANTS_D)
    chosen = resolve(
        "gb200", "grace", gpu=1, site=site, grants=GRANTS_D, runtime_digest=ARM_NEXT.image_digest
    )
    assert chosen.runtime == ARM_NEXT


def test_selected_digest_must_match_the_partition_architecture():
    refused(
        "incompatible_runtime",
        "gb200",
        "grace",
        gpu=1,
        site=multi_runtime_site(),
        grants=GRANTS_D,
        runtime_digest=X86.image_digest,
    )


def test_build_partition_must_verify_the_selected_runtime():
    site = multi_runtime_site()
    kwargs = {"gpu": 1, "site": site, "grants": GRANTS_D, "build_partition": "grace_build"}

    assert resolve("gb200", "grace", runtime_digest=ARM.image_digest, **kwargs).runtime == ARM
    refused("incompatible_build", "gb200", "grace", runtime_digest=ARM_NEXT.image_digest, **kwargs)


def test_partition_defaults_for_placement():
    partition = multi_runtime_site().partitions[0]

    assert partition.gpu_types == (
        ("gb200", GpuTypeCapability(gres_type="gb200", max_gpus_per_node=4)),
    )
    assert partition.compatible_runtimes() == (ARM, ARM_NEXT)
    assert partition.priority == 100


def test_placement_policy_fields_are_validated():
    site = multi_runtime_site(default_gpu_type="gb200", native_multi_partition=True)
    assert site.default_gpu_type == "gb200"
    assert site.source == "operator"
    # Fixed placement ignores the default: an omitted type stays untyped.
    assert resolve(None, "grace", gpu=1, site=site, grants=None).sbatch_args() == (
        "--gpus-per-node=1",
    )
    for bad in (
        {"default_gpu_type": "h200"},
        {"default_gpu_type": "GB200"},
        {"native_multi_partition": "yes"},
        {"source": "bad source"},
    ):
        with pytest.raises(ValueError):
            multi_runtime_site(**bad)
    with pytest.raises(ValueError):
        PartitionCapability("p", "x86_64", priority=-1)
    with pytest.raises(ValueError):
        PartitionCapability("p", "x86_64", runtimes=(X86, X86))
