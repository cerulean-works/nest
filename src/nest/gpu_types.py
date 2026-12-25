"""
Explicit GPU type selection against an operator-controlled Platform capability
inventory (E04 extension, 2026-12-08).

GPU count, GPU type and partition are independent. `gpu` stays GPUs per node; an
explicit type is a strict constraint, never a preference, so an `h200` request never
runs on GB200 nodes or the other way round. Omitting the type keeps today's
behavior exactly: the job asks for an untyped `--gpus-per-node`.

```python
@nest.remote(gpu=8, gpu_type="h200", partition="h200_32gpu", nodes=2)
def train(): ...
```

An explicit type is honored only when the operator's inventory says how Slurm
enforces it on the selected partition: a typed GRES (`--gpus-per-node=<type>:<n>`) or
a node feature that the scheduler enforces (`--constraint=<feature>`). Nest never
infers a GPU type or a permission from a partition name, a GPU name or free resource
counts. Unknown, stale or incompatible capability fails closed before submission.

GPU names do not imply a CPU architecture either. Every partition declares its own
architecture and the runtime image verified for it, and environment caches are
keyed by that architecture, so a GB200 (Grace, `aarch64`) partition never reuses an
`x86_64` runtime or environment, and a build partition must match its worker
partition's architecture, runtime and work directory.

This module is pure: it validates, resolves and lowers to argv, and never touches
the network, the registry or the protocol.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

PROTOCOL_CAPABILITY = "gpu_type/v1"
"""The name a Controller advertises once it enforces explicit GPU types. A client
sends an explicit type only to a Controller that advertises it, so an older
Controller can never silently drop the constraint."""

ARCHITECTURES = frozenset({"x86_64", "aarch64"})
"""CPU architectures as `uname -m` reports them."""

DEFAULT_MAX_AGE = timedelta(days=30)
"""How long a verified inventory is trusted before explicit types are refused."""

MAX_MAX_AGE = timedelta(days=366)
"""The longest `max_age` an inventory may declare."""

_GPU_TYPE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class GpuTypeError(ValueError):
    """
    An explicit GPU type that Nest refuses to submit. Raised before anything is staged.

    Attributes:
        code (`str`): Stable reason: `invalid`, `no_gpus`, `unsupported`, `stale`,
            `unknown_partition`, `unknown_type`, `mismatch`, `unenforced`,
            `not_entitled`, `limit`, `incompatible_runtime` or `incompatible_build`.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _check(pattern: re.Pattern[str], value: object, what: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"Invalid {what} {value!r}")
    return value


def _count(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{what} must be a nonnegative integer, not {value!r}")
    return value


def _aware(value: object, what: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{what} must be a timezone-aware datetime")
    return value


def parse_gpu_type(value: object) -> str | None:
    """
    Validates a caller's `gpu_type`.

    Returns:
        `str | None`: The type, or `None` when omitted.

    Raises:
        [`gpu_types.GpuTypeError`]: `invalid` unless the value is a lowercase name of
            letters, digits, `_`, `.` or `-`, at most 32 characters, such as `h200`.
    """
    if value is None:
        return None
    if not isinstance(value, str) or _GPU_TYPE.fullmatch(value) is None:
        raise GpuTypeError(
            "invalid",
            f"gpu_type={value!r} is not a GPU type name; use a lowercase name such as 'h200'",
        )
    return value


@dataclass(frozen=True)
class GpuTypeCapability:
    """
    One GPU type on one partition: how Slurm enforces it and how many fit on a node.
    Exactly one of `gres_type` and `constraint` is set.

    Attributes:
        gres_type (`str | None`): The GRES type in the site's `gres.conf`, such as
            `nvidia_h200`, which may differ from the logical name.
        constraint (`str | None`): A node feature that selects only nodes of this type.
        scheduler_enforced (`bool`, *optional*): The operator's explicit attestation
            that every node with the feature has only GPUs of this type, so Slurm
            cannot place the job on another type. Defaults to `False`, which refuses
            the constraint: a feature is never trusted by default. A typed GRES is
            always enforced and ignores this field.
        max_gpus_per_node (`int`): GPUs of this type on each of its nodes. A request
            for more is refused, so a mixed partition's larger nodes never admit a
            request for its smaller type.
    """

    gres_type: str | None = None
    constraint: str | None = None
    scheduler_enforced: bool = False
    max_gpus_per_node: int = 0

    def __post_init__(self) -> None:
        _count(self.max_gpus_per_node, "max_gpus_per_node")
        if not isinstance(self.scheduler_enforced, bool):
            raise ValueError("scheduler_enforced must be a bool")  # noqa: TRY004
        if (self.gres_type is None) == (self.constraint is None):
            raise ValueError("Set exactly one of gres_type and constraint")
        if self.gres_type is not None:
            _check(_IDENTIFIER, self.gres_type, "GRES type")
        if self.constraint is not None:
            _check(_IDENTIFIER, self.constraint, "node feature")

    @property
    def enforced(self) -> bool:
        return self.gres_type is not None or self.scheduler_enforced


@dataclass(frozen=True)
class RuntimeArtifact:
    """
    A runtime image verified on a partition's nodes.

    Attributes:
        image_digest (`str`): `sha256:<hex>` digest of the deployed SIF.
        architecture (`str`): The image's CPU architecture, one of
            `gpu_types.ARCHITECTURES`.
    """

    image_digest: str
    architecture: str

    def __post_init__(self) -> None:
        _check(_DIGEST, self.image_digest, "image digest")
        if self.architecture not in ARCHITECTURES:
            raise ValueError(f"Unknown CPU architecture {self.architecture!r}")

    def cache_id(self) -> str:
        """
        The environment cache identity of this runtime: a SHA-256 of the image digest
        and architecture, so environments built for one architecture are never found
        by the other.
        """
        payload = f"{self.image_digest}:{self.architecture}".encode()
        return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class PartitionCapability:
    """
    What the operator verified about one partition.

    Attributes:
        name (`str`): Slurm partition name.
        architecture (`str`): Compute nodes' CPU architecture.
        gpu_types (`tuple[tuple[str, GpuTypeCapability], ...]`): Logical GPU types
            on the partition. On a partition with more than one type, a request for a
            type is accepted only when that type is enforced, so Slurm cannot place it
            on another type's nodes.
        runtimes (`tuple[RuntimeArtifact, ...]`): Runtime images verified on these
            nodes. Only those of the partition's own architecture are ever used; none
            refuses explicit types.
        workdir (`str`): Identity of the shared work directory the nodes mount. Empty
            means unverified: such a partition never shares a build or a
            multi-partition submission with another.
        priority (`int`): Operator preference for automatic placement; lower first.
            Fixed placement ignores it.
    """

    name: str
    architecture: str
    gpu_types: tuple[tuple[str, GpuTypeCapability], ...] = ()
    runtimes: tuple[RuntimeArtifact, ...] = ()
    workdir: str = ""
    priority: int = 100

    def __post_init__(self) -> None:
        object.__setattr__(self, "gpu_types", tuple(tuple(pair) for pair in self.gpu_types))
        object.__setattr__(self, "runtimes", tuple(self.runtimes))
        _count(self.priority, "priority")
        _check(_IDENTIFIER, self.name, "partition name")
        if self.architecture not in ARCHITECTURES:
            raise ValueError(f"Unknown CPU architecture {self.architecture!r}")
        names = [name for name, _ in self.gpu_types]
        for name in names:
            _check(_GPU_TYPE, name, "GPU type")
        if len(set(names)) != len(names):
            raise ValueError(f"Partition {self.name} lists a GPU type twice")
        if any(not isinstance(rule, GpuTypeCapability) for _, rule in self.gpu_types):
            raise ValueError("GPU types must map to GpuTypeCapability")
        # One GRES type or feature naming two logical types would make both the
        # request and the observed allocation ambiguous.
        for attribute in ("gres_type", "constraint"):
            values = [getattr(rule, attribute) for _, rule in self.gpu_types]
            values = [value for value in values if value is not None]
            if len(set(values)) != len(values):
                raise ValueError(f"Partition {self.name} maps one {attribute} to two GPU types")
        if any(not isinstance(runtime, RuntimeArtifact) for runtime in self.runtimes):
            raise ValueError("runtimes must be RuntimeArtifact")
        if len(set(self.runtimes)) != len(self.runtimes):
            raise ValueError(f"Partition {self.name} lists a runtime twice")
        if not isinstance(self.workdir, str):
            raise ValueError("workdir must be a string")  # noqa: TRY004

    def capability(self, gpu_type: str) -> GpuTypeCapability | None:
        for name, rule in self.gpu_types:
            if name == gpu_type:
                return rule
        return None

    def compatible_runtimes(self) -> tuple[RuntimeArtifact, ...]:
        """The verified runtimes built for this partition's architecture."""
        return tuple(r for r in self.runtimes if r.architecture == self.architecture)


@dataclass(frozen=True)
class GpuTypeLimit:
    """
    The operator's cap on one logical GPU type's live use on a Platform, enforced at
    admission against the GPUs that live attempts attributed to the type reserve
    (see [`gpu_types.attributed_gpu_type`]). Unset bounds nothing.

    Attributes:
        max_gpus_per_project (`int | None`): GPUs of the type one Project's live
            attempts may hold together on the Platform.
        max_gpus (`int | None`): GPUs of the type every Project's live attempts on
            this deployment may hold together on the Platform. Another deployment
            sharing the HPC account keeps its own count.
    """

    max_gpus_per_project: int | None = None
    max_gpus: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_gpus_per_project", "max_gpus"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100_000
            ):
                raise ValueError(f"{name} must be a whole number from 1 to 100000, not {value!r}")
        if self.max_gpus_per_project is None and self.max_gpus is None:
            raise ValueError("Set max_gpus_per_project, max_gpus or both")
        if (
            self.max_gpus_per_project is not None
            and self.max_gpus is not None
            and self.max_gpus_per_project > self.max_gpus
        ):
            raise ValueError("max_gpus_per_project cannot be above max_gpus")


@dataclass(frozen=True)
class PlatformCapabilities:
    """
    A Platform's versioned, operator-controlled capability inventory. Never built
    from client input.

    Attributes:
        platform_id (`str`): The Platform it describes.
        version (`int`): Bumped on every change; attempts record it.
        verified_at (`datetime`): When the operator last verified it. Must be
            timezone-aware.
        partitions (`tuple[PartitionCapability, ...]`): Verified partitions.
        max_age (`timedelta`, *optional*): How long it stays trusted. Defaults to
            `gpu_types.DEFAULT_MAX_AGE`.
        source (`str`, *optional*): Where the operator verified it, such as
            `operator` or a change ticket ID. Recorded, never trusted as evidence.
        default_gpu_type (`str | None`, *optional*): The validated type automatic
            placement uses when a call omits one. It must be offered on some
            partition. Fixed placement ignores it, so omitting `gpu_type` keeps the
            untyped request.
        native_multi_partition (`bool`, *optional*): Whether the operator verified
            that `sbatch --partition=p1,p2` places one job in one listed partition.
        limits (`tuple[tuple[str, GpuTypeLimit], ...]`, *optional*): Per-type caps
            on live use, each for a type offered on some partition.
    """

    platform_id: str
    version: int
    verified_at: datetime
    partitions: tuple[PartitionCapability, ...] = ()
    max_age: timedelta = DEFAULT_MAX_AGE
    source: str = "operator"
    default_gpu_type: str | None = None
    native_multi_partition: bool = False
    limits: tuple[tuple[str, GpuTypeLimit], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "partitions", tuple(self.partitions))
        object.__setattr__(self, "limits", tuple(tuple(pair) for pair in self.limits))
        _check(_IDENTIFIER, self.platform_id, "Platform ID")
        _count(self.version, "Inventory version")
        _aware(self.verified_at, "verified_at")
        if not isinstance(self.max_age, timedelta) or not (
            timedelta(0) < self.max_age <= MAX_MAX_AGE
        ):
            raise ValueError(f"max_age must be a timedelta in (0, {MAX_MAX_AGE.days} days]")
        if any(not isinstance(p, PartitionCapability) for p in self.partitions):
            raise ValueError("partitions must be PartitionCapability")
        names = [partition.name for partition in self.partitions]
        if len(set(names)) != len(names):
            raise ValueError("The inventory lists a partition twice")
        _check(_IDENTIFIER, self.source, "inventory source")
        if not isinstance(self.native_multi_partition, bool):
            raise ValueError("native_multi_partition must be a bool")  # noqa: TRY004
        if self.default_gpu_type is not None and not self.known_type(
            _check(_GPU_TYPE, self.default_gpu_type, "default GPU type")
        ):
            raise ValueError(f"default_gpu_type {self.default_gpu_type!r} is not offered")
        limited = [name for name, _ in self.limits]
        if len(set(limited)) != len(limited):
            raise ValueError("The inventory limits a GPU type twice")
        for name, limit in self.limits:
            if not isinstance(limit, GpuTypeLimit):
                raise ValueError("limits must map to GpuTypeLimit")  # noqa: TRY004
            if not self.known_type(_check(_GPU_TYPE, name, "GPU type")):
                raise ValueError(f"A limit names GPU type {name!r}, which no partition offers")

    def partition(self, name: str) -> PartitionCapability | None:
        for partition in self.partitions:
            if partition.name == name:
                return partition
        return None

    def known_type(self, gpu_type: str) -> bool:
        return any(partition.capability(gpu_type) for partition in self.partitions)

    @property
    def architecture(self) -> str | None:
        """
        The compute nodes' CPU architecture when every described partition shares
        one (configuration refuses a Platform that mixes them), else `None`.
        """
        architectures = {partition.architecture for partition in self.partitions}
        return architectures.pop() if len(architectures) == 1 else None

    def limit(self, gpu_type: str) -> GpuTypeLimit | None:
        for name, limit in self.limits:
            if name == gpu_type:
                return limit
        return None

    def stale(self, now: datetime) -> bool:
        age = _aware(now, "now") - self.verified_at
        return not (timedelta(0) <= age <= self.max_age)


@dataclass(frozen=True)
class GpuTypeEntitlement:
    """
    The `(partition, gpu_type)` pairs a Project may select explicitly on a Platform,
    from current server-side grants. A revoked grant is simply absent.
    """

    grants: frozenset[tuple[str, str]] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "grants", frozenset(tuple(pair) for pair in self.grants))

    @classmethod
    def of(cls, pairs: Iterable[tuple[str, str]]) -> GpuTypeEntitlement:
        return cls(frozenset(pairs))

    def allows(self, partition: str, gpu_type: str) -> bool:
        return (partition, gpu_type) in self.grants


@dataclass(frozen=True)
class ResolvedGpuType:
    """
    A job's GPU request after resolution, with its provenance.

    Attributes:
        requested (`str | None`): The caller's `gpu_type`, as sent.
        gpu_type (`str | None`): The enforced type; `None` when untyped.
        origin (`str`): `request` for an explicit type, `default` for the
            inventory's `default_gpu_type` that automatic placement applied to a call
            without one (`requested` is then `None`), `native` for untyped GPUs.
        partition (`str`): The partition it was validated against.
        gpus_per_node (`int`): GPUs per node.
        capability ([`gpu_types.GpuTypeCapability`] or `None`): How Slurm enforces it.
        architecture (`str | None`): The partition's CPU architecture, when known.
        runtime ([`gpu_types.RuntimeArtifact`] or `None`): The worker runtime.
        inventory (`tuple[str, int] | None`): Platform ID and inventory version.
    """

    requested: str | None
    gpu_type: str | None
    origin: str
    partition: str
    gpus_per_node: int
    capability: GpuTypeCapability | None = None
    architecture: str | None = None
    runtime: RuntimeArtifact | None = None
    inventory: tuple[str, int] | None = None

    def __post_init__(self) -> None:
        _count(self.gpus_per_node, "gpus_per_node")
        _check(_IDENTIFIER, self.partition, "partition name")
        if self.origin == "native":
            if self.gpu_type is not None or self.capability is not None:
                raise ValueError("A native GPU request has no type")
        elif self.origin in ("request", "default"):
            _check(_GPU_TYPE, self.gpu_type, "GPU type")
            if (self.origin == "default") != (self.requested is None):
                raise ValueError("Only a default GPU type has no requested type")
            if self.gpus_per_node == 0 or not isinstance(self.capability, GpuTypeCapability):
                raise ValueError("A typed GPU request needs GPUs and a GpuTypeCapability")
        else:
            raise ValueError(f"Unknown origin {self.origin!r}")

    def sbatch_args(self) -> tuple[str, ...]:
        """
        The GPU flags for `sbatch`: nothing without GPUs, an untyped
        `--gpus-per-node=<n>` without a type (today's flag), a typed
        `--gpus-per-node=<gres_type>:<n>`, or `--gpus-per-node=<n>` with
        `--constraint=<feature>`.
        """
        if self.gpus_per_node == 0:
            return ()
        return gpu_flags(self.gpus_per_node, self.capability)

    def record(self, observed: str | None = None) -> dict[str, Any]:
        """
        A JSON-ready record for the attempt: requested, resolved and, once known,
        observed GPU type, with origin, enforcement, architecture, runtime digest and
        inventory version.
        """
        rule = self.capability
        return {
            "requested": self.requested,
            "resolved": self.gpu_type,
            "observed": observed,
            "origin": self.origin,
            "partition": self.partition,
            "gpus_per_node": self.gpus_per_node,
            "enforcement": (
                None
                if rule is None
                else {"gres_type": rule.gres_type}
                if rule.gres_type is not None
                else {"constraint": rule.constraint}
            ),
            "architecture": self.architecture,
            "runtime_digest": self.runtime.image_digest if self.runtime else None,
            "inventory": (
                None
                if self.inventory is None
                else {"platform_id": self.inventory[0], "version": self.inventory[1]}
            ),
        }


def gpu_flags(gpus_per_node: int, capability: GpuTypeCapability | None) -> tuple[str, ...]:
    """
    The `sbatch` GPU flags for `gpus_per_node` (at least 1) GPUs: untyped
    `--gpus-per-node=<n>` without a capability, a typed
    `--gpus-per-node=<gres_type>:<n>`, or `--gpus-per-node=<n>` with
    `--constraint=<feature>`. Every name comes from a validated capability.
    """
    if capability is None:
        return (f"--gpus-per-node={gpus_per_node}",)
    if capability.gres_type is not None:
        return (f"--gpus-per-node={capability.gres_type}:{gpus_per_node}",)
    return (f"--gpus-per-node={gpus_per_node}", f"--constraint={capability.constraint}")


def requested_digest_gpu_type(gpu_type: str | None) -> dict[str, Any]:
    """
    What the idempotency digest includes: the requested type, and nothing at all when
    omitted, so the digest of a request without `gpu_type` stays exactly as it was.
    """
    return {"gpu_type": gpu_type} if gpu_type is not None else {}


def resolve_gpu_type(
    requested: object,
    *,
    gpus_per_node: int,
    partition: str,
    inventory: PlatformCapabilities | None,
    entitlement: GpuTypeEntitlement | None,
    now: datetime,
    build_partition: str | None = None,
    runtime_digest: str | None = None,
) -> ResolvedGpuType:
    """
    Validates a job's GPU type against the Platform inventory and the Project's
    grants. Slurm stays authoritative; this only refuses what cannot be honored.

    Without an explicit type nothing is checked or changed: the job keeps its untyped
    GPU request, even on a mixed partition or without an inventory.

    Args:
        requested (`object`): The caller's `gpu_type`, or `None`.
        gpus_per_node (`int`): GPUs per node.
        partition (`str`): The fixed or default partition the job will run on, after
            partition selection and authorization.
        inventory ([`gpu_types.PlatformCapabilities`] or `None`): The Platform's
            inventory; `None` when the operator has not published one.
        entitlement ([`gpu_types.GpuTypeEntitlement`] or `None`): Current grants.
        now (`datetime`): Current time, timezone-aware.
        build_partition (`str | None`, *optional*): A separate environment build
            partition, which must be compatible with `partition`.
        runtime_digest (`str | None`, *optional*): The runtime image the Controller
            selected. Needed only when the partition verifies more than one image for
            its architecture.

    Raises:
        [`gpu_types.GpuTypeError`]: If the type is invalid, given with zero GPUs, not
            supported, stale, unknown, absent from the partition, unenforced, not
            granted, over the per-node limit, or the runtime or build partition is
            incompatible.
    """
    gpu_type = parse_gpu_type(requested)
    _aware(now, "now")
    if isinstance(gpus_per_node, bool) or not isinstance(gpus_per_node, int):
        raise GpuTypeError("invalid", "gpu must be an integer")
    if gpus_per_node < 0:
        raise GpuTypeError("invalid", "gpu cannot be negative")
    if gpu_type is None:
        return ResolvedGpuType(None, None, "native", partition, gpus_per_node)

    if gpus_per_node == 0:
        raise GpuTypeError(
            "no_gpus", f"gpu_type={gpu_type!r} needs gpu=1 or more; a CPU-only call has no type"
        )
    if inventory is None:
        raise GpuTypeError(
            "unsupported",
            f"gpu_type={gpu_type!r} cannot be honored: this Platform has no verified GPU "
            "capability inventory. Omit gpu_type or ask the operator to publish one.",
        )
    if inventory.stale(now):
        raise GpuTypeError(
            "stale",
            f"gpu_type={gpu_type!r} cannot be honored: the Platform's GPU capability "
            f"inventory (v{inventory.version}) is out of date and must be re-verified",
        )
    # Deny by default before anything about the inventory is revealed: a Project
    # without the grant learns only that it lacks it, never which types or
    # partitions exist.
    if entitlement is None or not entitlement.allows(partition, gpu_type):
        raise GpuTypeError(
            "not_entitled",
            f"gpu_type={gpu_type!r} on partition {partition!r} is not granted to this "
            "Project on this Platform",
        )
    capability = inventory.partition(partition)
    if capability is None:
        raise GpuTypeError(
            "unknown_partition",
            f"Partition {partition!r} has no verified GPU capabilities, so "
            f"gpu_type={gpu_type!r} cannot be honored there",
        )
    if not inventory.known_type(gpu_type):
        raise GpuTypeError("unknown_type", f"gpu_type={gpu_type!r} is not offered on this Platform")
    rule = capability.capability(gpu_type)
    if rule is None:
        raise GpuTypeError(
            "mismatch",
            f"Partition {partition!r} has no {gpu_type!r} GPUs; Nest does not substitute "
            "another GPU type or partition",
        )
    if not rule.enforced:
        raise GpuTypeError(
            "unenforced",
            f"Slurm cannot be relied on to place gpu_type={gpu_type!r} on partition "
            f"{partition!r}: its node feature is not verified as scheduler-enforced",
        )
    if gpus_per_node > rule.max_gpus_per_node:
        raise GpuTypeError(
            "limit",
            f"gpu={gpus_per_node} exceeds the {rule.max_gpus_per_node} {gpu_type!r} GPUs "
            f"per node of partition {partition!r}",
        )
    runtimes = capability.compatible_runtimes()
    if runtime_digest is not None:
        runtimes = tuple(r for r in runtimes if r.image_digest == runtime_digest)
    if len(runtimes) != 1:
        raise GpuTypeError(
            "incompatible_runtime",
            f"No single runtime image is verified for partition {partition!r} "
            f"({capability.architecture}); Nest does not run an image built for another "
            "architecture",
        )
    (runtime,) = runtimes
    if build_partition is not None and build_partition != partition:
        build = inventory.partition(build_partition)
        if (
            build is None
            or build.architecture != capability.architecture
            or runtime not in build.runtimes
            or not capability.workdir
            or build.workdir != capability.workdir
        ):
            raise GpuTypeError(
                "incompatible_build",
                f"Build partition {build_partition!r} is not verified to share partition "
                f"{partition!r}'s CPU architecture, runtime image and work directory",
            )
    return ResolvedGpuType(
        requested=gpu_type,
        gpu_type=gpu_type,
        origin="request",
        partition=partition,
        gpus_per_node=gpus_per_node,
        capability=rule,
        architecture=capability.architecture,
        runtime=runtime,
        inventory=(inventory.platform_id, inventory.version),
    )


def attributed_gpu_type(
    inventory: PlatformCapabilities | None, partition: str, explicit: str | None
) -> str | None:
    """
    The logical GPU type a call's GPUs are counted against at admission: its explicit
    type, else the only type the inventory lists for its partition. An untyped call
    on a partition with several types (or none in the inventory) is attributed to no
    type: Slurm may place it on any of them. Where such a type is capped, admission
    refuses the call rather than leave it uncounted (`gpu_type_required`).
    """
    if explicit is not None:
        return explicit
    capability = inventory.partition(partition) if inventory is not None else None
    if capability is None or len(capability.gpu_types) != 1:
        return None
    return capability.gpu_types[0][0]


_ALLOCATED_GPU = re.compile(r"gres/gpu:([A-Za-z0-9_.-]+)=([0-9]+)")


def observed_gpu_type(alloc_tres: str, capability: PartitionCapability) -> str | None:
    """
    Maps Slurm's allocation record back to a logical GPU type.

    Args:
        alloc_tres (`str`): `sacct`'s `AllocTRES`, such as
            `cpu=8,gres/gpu=2,gres/gpu:nvidia_h200=2`.
        capability ([`gpu_types.PartitionCapability`]): The partition it ran on.

    Returns:
        `str | None`: The single logical type whose typed GRES Slurm allocated, or
        `None` when Slurm recorded no typed GPU, more than one type, or a type the
        inventory does not map. Unknown is reported as unknown, never guessed.
    """
    allocated = {match.group(1) for match in _ALLOCATED_GPU.finditer(alloc_tres)}
    if len(allocated) != 1:
        return None
    (gres_type,) = allocated
    names = [name for name, rule in capability.gpu_types if rule.gres_type == gres_type]
    return names[0] if len(names) == 1 else None


def observed_gpu_types(alloc_tres: str, capability: PartitionCapability) -> dict[str, str]:
    """
    Maps each typed GRES Slurm allocated with at least one GPU to the logical GPU
    type the inventory maps it to, for allocations of one type or several (#457).

    Returns:
        `dict[str, str]`: Slurm's GRES name to the logical type, such as
        `{"nvidia_h100": "h100"}`. A name the inventory does not map to exactly one
        type is left out: it stays under Slurm's own name, never guessed.
    """
    mapped: dict[str, str] = {}
    for match in _ALLOCATED_GPU.finditer(alloc_tres):
        gres_type = match.group(1)
        if int(match.group(2)) <= 0 or gres_type in mapped:
            continue
        names = [name for name, rule in capability.gpu_types if rule.gres_type == gres_type]
        if len(names) == 1:
            mapped[gres_type] = names[0]
    return mapped


_INVENTORY_KEYS = frozenset(
    {
        "version",
        "verified_at",
        "max_age_days",
        "source",
        "default_gpu_type",
        "native_multi_partition",
        "partitions",
        "gpu_type_limits",
    }
)
_PARTITION_KEYS = frozenset({"architecture", "gpu_types", "runtimes", "workdir", "priority"})
_TYPE_KEYS = frozenset({"gres_type", "constraint", "scheduler_enforced", "max_gpus_per_node"})
_LIMIT_KEYS = frozenset({"max_gpus_per_project", "max_gpus"})


def _mapping(value: object, what: str, keys: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a JSON object")  # noqa: TRY004
    unknown = sorted(str(key) for key in value if key not in keys)
    if unknown:
        raise ValueError(f"{what} has unknown key(s) {', '.join(unknown)}")
    return value


def parse_inventory(data: object, platform_id: str) -> PlatformCapabilities:
    """
    Builds a Platform's inventory from the operator's JSON document (the Controller's
    `<prefix>GPU_TYPES` or `<prefix>GPU_TYPES_FILE`). Every field is checked and an
    unknown key is an error, so a typo never silently loosens a constraint.

    ```json
    {
      "version": 3,
      "verified_at": "2026-12-01T00:00:00Z",
      "max_age_days": 30,
      "source": "change-1234",
      "partitions": {
        "h200_32gpu": {
          "architecture": "x86_64",
          "workdir": "scratch-a",
          "runtimes": ["sha256:<64 hex>"],
          "gpu_types": {"h200": {"gres_type": "nvidia_h200", "max_gpus_per_node": 8}}
        }
      },
      "gpu_type_limits": {"h200": {"max_gpus_per_project": 16, "max_gpus": 32}}
    }
    ```

    A partition's `runtimes` are the SIF digests verified on its nodes, all built for
    its `architecture`. A GPU type sets exactly one of `gres_type` and `constraint`;
    a constraint also needs `"scheduler_enforced": true` to be accepted.

    Raises:
        `ValueError`: If the document is not a valid inventory.
    """
    top = _mapping(data, "The GPU type inventory", _INVENTORY_KEYS)
    for key in ("version", "verified_at", "partitions"):
        if key not in top:
            raise ValueError(f"The GPU type inventory needs {key!r}")
    verified_raw = top["verified_at"]
    if not isinstance(verified_raw, str):
        raise ValueError("verified_at must be an ISO 8601 time such as 2026-12-01T00:00:00Z")  # noqa: TRY004
    try:
        verified_at = datetime.fromisoformat(verified_raw)
    except ValueError:
        raise ValueError(
            f"verified_at must be an ISO 8601 time such as 2026-12-01T00:00:00Z, got "
            f"{verified_raw[:40]!r}"
        ) from None
    if verified_at.tzinfo is None:
        raise ValueError("verified_at needs a time zone, such as a trailing Z")
    max_age_days = top.get("max_age_days", DEFAULT_MAX_AGE.days)
    if (
        isinstance(max_age_days, bool)
        or not isinstance(max_age_days, int)
        or not 1 <= max_age_days <= MAX_MAX_AGE.days
    ):
        raise ValueError(
            f"max_age_days must be a whole number from 1 to {MAX_MAX_AGE.days}, got "
            f"{max_age_days!r}"
        )
    partitions_raw = top["partitions"]
    if not isinstance(partitions_raw, Mapping) or not partitions_raw:
        raise ValueError("partitions must be a non-empty JSON object keyed by partition name")
    partitions = []
    for name, raw in partitions_raw.items():
        entry = _mapping(raw, f"Partition {name!r}", _PARTITION_KEYS)
        architecture = entry.get("architecture")
        if architecture not in ARCHITECTURES:
            raise ValueError(
                f"Partition {name!r} needs an architecture, one of {sorted(ARCHITECTURES)}"
            )
        types_raw = entry.get("gpu_types", {})
        if not isinstance(types_raw, Mapping):
            raise ValueError(f"Partition {name!r}: gpu_types must be a JSON object")  # noqa: TRY004
        types = []
        for gpu_type, rule in types_raw.items():
            fields = dict(_mapping(rule, f"GPU type {gpu_type!r} of {name!r}", _TYPE_KEYS))
            if "max_gpus_per_node" not in fields:
                raise ValueError(f"GPU type {gpu_type!r} of {name!r} needs max_gpus_per_node")
            try:
                types.append((gpu_type, GpuTypeCapability(**fields)))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"GPU type {gpu_type!r} of {name!r}: {exc}") from None
        digests = entry.get("runtimes", [])
        if not isinstance(digests, list):
            raise ValueError(f"Partition {name!r}: runtimes must be a list of sha256 digests")  # noqa: TRY004
        partitions.append(
            PartitionCapability(
                name=name,
                architecture=architecture,
                gpu_types=tuple(types),
                runtimes=tuple(RuntimeArtifact(digest, architecture) for digest in digests),
                workdir=entry.get("workdir", ""),
                priority=entry.get("priority", 100),
            )
        )
    limits_raw = top.get("gpu_type_limits", {})
    if not isinstance(limits_raw, Mapping):
        raise ValueError("gpu_type_limits must be a JSON object keyed by GPU type")  # noqa: TRY004
    limits = []
    for gpu_type, raw in limits_raw.items():
        fields = dict(_mapping(raw, f"The limit of GPU type {gpu_type!r}", _LIMIT_KEYS))
        try:
            limits.append((gpu_type, GpuTypeLimit(**fields)))
        except ValueError as exc:
            raise ValueError(f"The limit of GPU type {gpu_type!r}: {exc}") from None
    return PlatformCapabilities(
        platform_id=platform_id,
        version=top["version"],
        verified_at=verified_at,
        partitions=tuple(partitions),
        max_age=timedelta(days=max_age_days),
        source=top.get("source", "operator"),
        default_gpu_type=top.get("default_gpu_type"),
        native_multi_partition=top.get("native_multi_partition", False),
        limits=tuple(limits),
    )
