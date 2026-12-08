"""
Explicit GPU type selection against an operator-controlled Platform capability
inventory (E04 extension).

GPU count, GPU type and partition are independent. `gpu` stays GPUs per node; an
explicit GPU type is a hard requirement, never a preference: Nest never substitutes
one type for another (H200 for GB200 or the reverse). Omitting the type keeps today's
behavior exactly: no extra flag, no inventory needed.

The inventory is server-owned operator configuration. For every partition it records
which GPU types the nodes carry and how Slurm enforces each type:

- `gres`: a typed GRES name, lowered to `--gpus-per-node=<gres_type>:<count>`.
- `constraint`: a node feature the operator verified selects only nodes of that
  type, lowered to `--constraint=<feature>` beside `--gpus-per-node=<count>`.
- `partition`: the partition holds only that type, so the partition itself enforces
  it. Allowed only on a partition that lists exactly one type.

It also records each partition's CPU architecture, driver CUDA version, node limits,
walltime and work directory, and the runtime images per CPU architecture. Nothing is
inferred: not a GPU type from a partition name, not a CPU architecture from a GPU
name, not permission from a listed capability. Unknown, stale or incompatible
inventory fails closed before anything is staged or submitted. Slurm stays
authoritative and may still refuse or queue a valid request.

This module is pure: it validates, resolves and lowers to argv, and never touches the
network, the registry or the protocol.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

ARCHITECTURES = ("x86_64", "aarch64")
"""CPU architectures as `uname -m` reports them on the compute nodes."""

ENFORCEMENTS = ("gres", "constraint", "partition")
"""How Slurm enforces a GPU type on a partition."""

ORIGINS = ("request", "native")
"""`request`: the caller named the type. `native`: no type; Slurm places as today."""

_GPU_TYPE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_CUDA = re.compile(r"(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})")
_CLOCK_SKEW = timedelta(minutes=5)


class GpuTypeError(ValueError):
    """
    A GPU type request or inventory that Nest refuses. Raised before anything is
    staged or submitted.

    Attributes:
        code (`str`): Stable reason: `invalid`, `unknown`, `no_gpu`, `unavailable`,
            `stale`, `unknown_partition`, `mismatch`, `not_entitled`, `limit`,
            `no_runtime`, or `incompatible`.
        field (`str | None`): The offending field, such as `gpu_type`.
    """

    def __init__(self, code: str, message: str, field: str | None = None):
        super().__init__(message)
        self.code = code
        self.field = field


def parse_gpu_type(value: Any) -> str | None:
    """
    Validates a requested GPU type, such as `"h200"`. Case-insensitive; returned in
    lower case. `None` means no type is requested.

    Raises:
        [`gpu_types.GpuTypeError`]: If the value is not a short name of letters,
            digits, `_` and `-` (so `"h200:8"`, `"h200,gb200"` or `"--gres=gpu"` are
            refused rather than reaching the command line).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise GpuTypeError("invalid", "gpu_type must be a string such as 'h200'", "gpu_type")
    if not value.isascii() or not _GPU_TYPE.fullmatch(value.lower()):
        raise GpuTypeError(
            "invalid",
            f"gpu_type {value!r} is not a GPU type name; use a name such as 'h200' "
            "(letters, digits, '_' and '-'; one type, no count or flags)",
            "gpu_type",
        )
    return value.lower()


def _cuda_version(value: str, what: str) -> tuple[int, int]:
    match = _CUDA.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise GpuTypeError("invalid", f"{what} must be a CUDA version such as '13.0'")
    return int(match[1]), int(match[2])


def _check_identifier(value: Any, what: str) -> None:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise GpuTypeError("invalid", f"Invalid {what} {value!r}")


def _check_count(value: Any, what: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise GpuTypeError("invalid", f"{what} must be a positive integer")


@dataclass(frozen=True)
class GpuOffer:
    """
    One GPU type on one partition, and how Slurm enforces it.

    Attributes:
        gpu_type (`str`): Logical type, such as `h200`.
        enforcement (`str`): `gres`, `constraint` or `partition`.
        value (`str | None`): The typed GRES name for `gres` (which may differ from
            the logical type, such as `nvidia_h200`), the node feature for
            `constraint`, and `None` for `partition`.
        max_gpus_per_node (`int`): GPUs of this type on one node.
        max_nodes (`int`): Nodes of this type a job may span.
    """

    gpu_type: str
    enforcement: str
    value: str | None
    max_gpus_per_node: int
    max_nodes: int

    def __post_init__(self) -> None:
        if parse_gpu_type(self.gpu_type) != self.gpu_type:
            raise GpuTypeError("invalid", f"GPU type {self.gpu_type!r} must be lower case")
        if self.enforcement not in ENFORCEMENTS:
            raise GpuTypeError(
                "invalid",
                f"Unknown enforcement {self.enforcement!r} for {self.gpu_type}; use "
                f"{', '.join(ENFORCEMENTS)}",
            )
        if self.enforcement == "partition":
            if self.value is not None:
                raise GpuTypeError(
                    "invalid", f"{self.gpu_type}: partition enforcement takes no value"
                )
        else:
            _check_identifier(self.value, f"{self.enforcement} value for {self.gpu_type}")
        _check_count(self.max_gpus_per_node, f"{self.gpu_type} max_gpus_per_node")
        _check_count(self.max_nodes, f"{self.gpu_type} max_nodes")


@dataclass(frozen=True)
class PartitionCapability:
    """
    What the operator verified about one Slurm partition.

    Attributes:
        name (`str`): Slurm partition name.
        cpu_architecture (`str`): Compute nodes' `uname -m`: `x86_64` or `aarch64`.
        cuda_driver (`str`): Highest CUDA version the nodes' driver supports.
        workdir (`str`): Worker work directory these nodes see.
        offers (`tuple[GpuOffer, ...]`): GPU types on the partition. A partition
            with more than one type must enforce each with `gres` or `constraint`.
        max_time_minutes (`int | None`): Partition walltime limit, if any.
    """

    name: str
    cpu_architecture: str
    cuda_driver: str
    workdir: str
    offers: tuple[GpuOffer, ...]
    max_time_minutes: int | None = None

    def __post_init__(self) -> None:
        _check_identifier(self.name, "partition name")
        if self.cpu_architecture not in ARCHITECTURES:
            raise GpuTypeError(
                "invalid",
                f"Partition {self.name}: unknown CPU architecture {self.cpu_architecture!r}; "
                f"use {', '.join(ARCHITECTURES)}",
            )
        _cuda_version(self.cuda_driver, f"Partition {self.name} cuda_driver")
        if not isinstance(self.workdir, str) or not self.workdir.startswith("/"):
            raise GpuTypeError("invalid", f"Partition {self.name}: workdir must be absolute")
        if not isinstance(self.offers, tuple) or not all(
            isinstance(offer, GpuOffer) for offer in self.offers
        ):
            raise GpuTypeError("invalid", f"Partition {self.name}: offers must be GpuOffer")
        types = [offer.gpu_type for offer in self.offers]
        if len(set(types)) != len(types):
            raise GpuTypeError("invalid", f"Partition {self.name} lists a GPU type twice")
        if len(self.offers) > 1:
            for offer in self.offers:
                if offer.enforcement == "partition":
                    raise GpuTypeError(
                        "invalid",
                        f"Partition {self.name} mixes GPU types, so {offer.gpu_type} needs a "
                        "typed GRES or a verified node feature constraint; the partition "
                        "alone cannot enforce it",
                    )
        if self.max_time_minutes is not None:
            _check_count(self.max_time_minutes, f"Partition {self.name} max_time_minutes")

    def offer(self, gpu_type: str) -> GpuOffer | None:
        for offer in self.offers:
            if offer.gpu_type == gpu_type:
                return offer
        return None


@dataclass(frozen=True)
class RuntimeImage:
    """
    A verified worker runtime image for one CPU architecture.

    Attributes:
        digest (`str`): `sha256:` image digest.
        cpu_architecture (`str`): `x86_64` or `aarch64`.
        cuda (`str`): CUDA version the image's stack needs from the driver.
    """

    digest: str
    cpu_architecture: str
    cuda: str

    def __post_init__(self) -> None:
        if not isinstance(self.digest, str) or not _DIGEST.fullmatch(self.digest):
            raise GpuTypeError("invalid", f"Invalid runtime image digest {self.digest!r}")
        if self.cpu_architecture not in ARCHITECTURES:
            raise GpuTypeError(
                "invalid", f"Unknown runtime image architecture {self.cpu_architecture!r}"
            )
        _cuda_version(self.cuda, "Runtime image cuda")


_KEYS = {
    "inventory": {"platform_id", "version", "verified_at", "max_age_hours", "gpu_types"}
    | {"partitions", "runtimes"},
    "partition": {"name", "cpu_architecture", "cuda_driver", "workdir", "offers"}
    | {"max_time_minutes"},
    "offer": {"gpu_type", "enforcement", "value", "max_gpus_per_node", "max_nodes"},
    "runtime": {"digest", "cpu_architecture", "cuda"},
}


def _fields(kind: str, data: Any) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        raise GpuTypeError("invalid", f"Each {kind} must be a mapping")
    unknown = set(data) - _KEYS[kind]
    if unknown:
        raise GpuTypeError(
            "invalid", f"Unknown {kind} keys: {', '.join(sorted(map(str, unknown)))}"
        )
    return dict(data)


@dataclass(frozen=True)
class PlatformCapabilities:
    """
    A Platform's operator-controlled capability inventory, versioned and dated.

    An inventory older than `max_age` is stale: explicit GPU type requests are refused
    until the operator verifies the Platform again and republishes it.

    Attributes:
        platform_id (`str`): The Platform it describes.
        version (`int`): Nonnegative version, bumped on every change.
        verified_at (`datetime`): When the operator last verified it (timezone-aware).
        max_age (`timedelta`): How long the verification stays valid.
        gpu_types (`frozenset[str]`): Logical GPU types the Platform defines.
        partitions (`tuple[PartitionCapability, ...]`): Verified partitions.
        runtimes (`tuple[RuntimeImage, ...]`): At most one image per architecture.
    """

    platform_id: str
    version: int
    verified_at: datetime
    max_age: timedelta
    gpu_types: frozenset[str]
    partitions: tuple[PartitionCapability, ...]
    runtimes: tuple[RuntimeImage, ...]

    def __post_init__(self) -> None:
        _check_identifier(self.platform_id, "Platform ID")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 0:
            raise GpuTypeError("invalid", "Inventory version must be a nonnegative integer")
        if not isinstance(self.verified_at, datetime) or self.verified_at.tzinfo is None:
            raise GpuTypeError("invalid", "verified_at must be a timezone-aware datetime")
        if not isinstance(self.max_age, timedelta) or self.max_age <= timedelta(0):
            raise GpuTypeError("invalid", "max_age must be a positive duration")
        for gpu_type in self.gpu_types:
            if parse_gpu_type(gpu_type) != gpu_type:
                raise GpuTypeError("invalid", f"GPU type {gpu_type!r} must be lower case")
        names = [partition.name for partition in self.partitions]
        if len(set(names)) != len(names):
            raise GpuTypeError("invalid", "A partition is listed twice")
        for partition in self.partitions:
            for offer in partition.offers:
                if offer.gpu_type not in self.gpu_types:
                    raise GpuTypeError(
                        "invalid",
                        f"Partition {partition.name} offers {offer.gpu_type}, which the "
                        "Platform does not define",
                    )
        architectures = [runtime.cpu_architecture for runtime in self.runtimes]
        if len(set(architectures)) != len(architectures):
            raise GpuTypeError("invalid", "More than one runtime image for one architecture")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PlatformCapabilities:
        """
        Parses operator configuration, such as a JSON file. Unknown keys are refused
        so a misspelled field cannot silently weaken the inventory.

        Raises:
            [`gpu_types.GpuTypeError`]: If anything is missing, unknown or invalid.
        """
        fields = _fields("inventory", data)
        try:
            verified_at = datetime.fromisoformat(str(fields["verified_at"]))
            hours = fields["max_age_hours"]
            if not isinstance(hours, int | float) or isinstance(hours, bool):
                raise TypeError("max_age_hours must be a number")
            partitions = []
            for item in fields["partitions"]:
                partition = _fields("partition", item)
                partition["offers"] = tuple(
                    GpuOffer(**_fields("offer", offer)) for offer in partition["offers"]
                )
                partitions.append(PartitionCapability(**partition))
            return cls(
                platform_id=fields["platform_id"],
                version=fields["version"],
                verified_at=verified_at,
                max_age=timedelta(hours=hours),
                gpu_types=frozenset(fields["gpu_types"]),
                partitions=tuple(partitions),
                runtimes=tuple(
                    RuntimeImage(**_fields("runtime", item)) for item in fields["runtimes"]
                ),
            )
        except GpuTypeError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise GpuTypeError("invalid", f"Invalid capability inventory: {exc}") from exc

    def partition(self, name: str) -> PartitionCapability | None:
        for partition in self.partitions:
            if partition.name == name:
                return partition
        return None

    def runtime(self, cpu_architecture: str) -> RuntimeImage | None:
        for runtime in self.runtimes:
            if runtime.cpu_architecture == cpu_architecture:
                return runtime
        return None

    def is_fresh(self, now: datetime) -> bool:
        """Whether the verification is neither expired nor dated in the future."""
        return self.verified_at - _CLOCK_SKEW <= now <= self.verified_at + self.max_age


@dataclass(frozen=True)
class GpuTypeEntitlement:
    """
    GPU types a Project may request explicitly on a Platform with its resolved Slurm
    account and execution authority, from server-side grants. Never built from client
    input. Build it fresh for each request so a revocation applies to the next one.

    Attributes:
        gpu_types (`frozenset[str]`): Entitled logical GPU types.
    """

    gpu_types: frozenset[str] = frozenset()


@dataclass(frozen=True)
class GpuPlacement:
    """
    The GPU type of one job after resolution, with its provenance.

    Attributes:
        requested (`str | None`): The caller's type, as sent.
        gpu_type (`str | None`): The type that will be enforced; equal to `requested`.
        origin (`str`): `request` or `native`.
        partition (`str`): The partition the type was checked against.
        gpu (`int`): GPUs per node.
        enforcement (`str | None`): `gres`, `constraint` or `partition`.
        sbatch_args (`tuple[str, ...]`): GPU flags replacing `--gpus-per-node=<gpu>`;
            empty for `native`, which keeps today's flags.
        cpu_architecture (`str | None`): The partition's verified CPU architecture.
        runtime_digest (`str | None`): The runtime image for that architecture.
        platform_id (`str | None`), inventory_version (`int | None`): The inventory
            resolved against.
    """

    requested: str | None
    gpu_type: str | None
    origin: str
    partition: str
    gpu: int
    enforcement: str | None = None
    sbatch_args: tuple[str, ...] = ()
    cpu_architecture: str | None = None
    runtime_digest: str | None = None
    platform_id: str | None = None
    inventory_version: int | None = None

    def cache_identity(self, environment_hash: str) -> str:
        """
        An environment cache key that also covers the compute nodes' CPU architecture
        and runtime image, so an aarch64 partition never reuses an x86_64 cache.

        Raises:
            [`gpu_types.GpuTypeError`]: For a `native` placement, which has no
                verified architecture; it keeps the existing cache identity.
        """
        if self.cpu_architecture is None or self.runtime_digest is None:
            raise GpuTypeError(
                "unavailable",
                "A native placement has no verified architecture; keep its existing cache key",
            )
        payload = f"{environment_hash}\0{self.cpu_architecture}\0{self.runtime_digest}"
        return hashlib.sha256(payload.encode()).hexdigest()

    def record(self) -> dict[str, Any]:
        """
        A JSON-ready record for the attempt: requested and resolved type, origin,
        enforcement, architecture, runtime and inventory version. The observed type
        is recorded separately, from the worker and Slurm accounting.
        """
        return {
            "requested": self.requested,
            "resolved": self.gpu_type,
            "origin": self.origin,
            "partition": self.partition,
            "enforcement": self.enforcement,
            "cpu_architecture": self.cpu_architecture,
            "runtime_digest": self.runtime_digest,
            "inventory": (
                {"platform_id": self.platform_id, "version": self.inventory_version}
                if self.platform_id is not None
                else None
            ),
        }

    def record_json(self) -> str:
        """[`gpu_types.GpuPlacement.record`] as canonical JSON."""
        return json.dumps(self.record(), sort_keys=True, separators=(",", ":"))


def requested_digest_gpu_type(gpu_type: str | None) -> dict[str, Any]:
    """
    What the idempotency digest includes: the requested type only, and nothing when
    none is requested, so the digest of a request without a type stays unchanged.
    """
    return {"gpu_type": gpu_type} if gpu_type is not None else {}


def resolve(
    gpu_type: Any,
    *,
    gpu: int,
    partition: str,
    nodes: int | None = None,
    time_minutes: int | None = None,
    inventory: PlatformCapabilities | None = None,
    entitlement: GpuTypeEntitlement | None = None,
    now: datetime | None = None,
) -> GpuPlacement:
    """
    Resolves a job's GPU type on its already-resolved partition.

    The partition comes from the fixed or default placement (or a separately
    authorized explicit partition); this function never chooses or changes one,
    nor the account, Platform or execution authority.

    Args:
        gpu_type (`str | None`): The caller's type; `None` keeps today's behavior.
        gpu (`int`): GPUs per node.
        partition (`str`): The partition the job will be submitted to.
        nodes (`int`, *optional*): Nodes of a distributed call; one otherwise.
        time_minutes (`int`, *optional*): The job's walltime.
        inventory ([`gpu_types.PlatformCapabilities`], *optional*): The Platform's
            inventory. Required for an explicit type.
        entitlement ([`gpu_types.GpuTypeEntitlement`], *optional*): Types the
            Project may request; none by default.
        now (`datetime`, *optional*): Current time. Defaults to now in UTC.

    Raises:
        [`gpu_types.GpuTypeError`]: If the type is invalid or unknown, no GPU is
            requested, the inventory is missing or stale, the partition is unknown
            or does not offer the type, the Project is not entitled, the shape
            exceeds the partition's limits, or no compatible runtime image exists.
    """
    requested = parse_gpu_type(gpu_type)
    if not isinstance(gpu, int) or isinstance(gpu, bool) or gpu < 0:
        raise GpuTypeError("invalid", "gpu must be a nonnegative integer", "gpu")
    if requested is None:
        return GpuPlacement(None, None, "native", partition, gpu)

    if gpu == 0:
        raise GpuTypeError(
            "no_gpu",
            f"gpu_type={requested!r} needs at least one GPU; set gpu= to the GPUs per node",
            "gpu_type",
        )
    if inventory is None:
        raise GpuTypeError(
            "unavailable",
            "This Platform has no verified GPU capability inventory, so an explicit "
            "gpu_type cannot be enforced; omit gpu_type or ask the operator",
            "gpu_type",
        )
    now = now or datetime.now(UTC)
    if not inventory.is_fresh(now):
        raise GpuTypeError(
            "stale",
            f"The GPU capability inventory of {inventory.platform_id} (v{inventory.version}, "
            f"verified {inventory.verified_at.isoformat()}) is out of date, so gpu_type "
            "cannot be checked; ask the operator to verify and republish it",
            "gpu_type",
        )
    if requested not in inventory.gpu_types:
        known = ", ".join(sorted(inventory.gpu_types)) or "none"
        raise GpuTypeError(
            "unknown",
            f"Unknown gpu_type {requested!r} on {inventory.platform_id}; known types: {known}",
            "gpu_type",
        )
    if requested not in (entitlement or GpuTypeEntitlement()).gpu_types:
        raise GpuTypeError(
            "not_entitled",
            f"gpu_type={requested!r} is not granted to this Project on {inventory.platform_id}",
            "gpu_type",
        )
    capability = inventory.partition(partition)
    if capability is None:
        raise GpuTypeError(
            "unknown_partition",
            f"Partition {partition!r} is not in the GPU capability inventory of "
            f"{inventory.platform_id}, so gpu_type={requested!r} cannot be enforced there",
            "partition",
        )
    offer = capability.offer(requested)
    if offer is None:
        offered = ", ".join(sorted(o.gpu_type for o in capability.offers)) or "no GPUs"
        raise GpuTypeError(
            "mismatch",
            f"Partition {partition!r} offers {offered}, not {requested!r}; Nest does not "
            "substitute another GPU type. Choose a partition with that type or omit gpu_type",
            "gpu_type",
        )

    node_count = 1 if nodes is None else nodes
    if not isinstance(node_count, int) or isinstance(node_count, bool) or node_count < 1:
        raise GpuTypeError("invalid", "nodes must be a positive integer", "nodes")
    if gpu > offer.max_gpus_per_node:
        raise GpuTypeError(
            "limit",
            f"gpu={gpu} exceeds the {offer.max_gpus_per_node} {requested} GPUs per node on "
            f"partition {partition!r}",
            "gpu",
        )
    if node_count > offer.max_nodes:
        raise GpuTypeError(
            "limit",
            f"nodes={node_count} exceeds the {offer.max_nodes} {requested} nodes a job may "
            f"use on partition {partition!r}",
            "nodes",
        )
    if (
        time_minutes is not None
        and capability.max_time_minutes is not None
        and time_minutes > capability.max_time_minutes
    ):
        raise GpuTypeError(
            "limit",
            f"time={time_minutes} min exceeds partition {partition!r}'s "
            f"{capability.max_time_minutes} min limit",
            "time",
        )

    runtime = inventory.runtime(capability.cpu_architecture)
    if runtime is None:
        raise GpuTypeError(
            "no_runtime",
            f"Partition {partition!r} runs {capability.cpu_architecture}, and "
            f"{inventory.platform_id} has no verified {capability.cpu_architecture} runtime "
            "image; another architecture's image or environment cannot be reused",
            "gpu_type",
        )
    if _cuda_version(runtime.cuda, "Runtime image cuda") > _cuda_version(
        capability.cuda_driver, "cuda_driver"
    ):
        raise GpuTypeError(
            "incompatible",
            f"The {runtime.cpu_architecture} runtime image needs CUDA {runtime.cuda}, but "
            f"partition {partition!r}'s driver supports up to {capability.cuda_driver}",
            "gpu_type",
        )

    if offer.enforcement == "gres":
        args: tuple[str, ...] = (f"--gpus-per-node={offer.value}:{gpu}",)
    elif offer.enforcement == "constraint":
        args = (f"--gpus-per-node={gpu}", f"--constraint={offer.value}")
    else:
        args = (f"--gpus-per-node={gpu}",)
    return GpuPlacement(
        requested=requested,
        gpu_type=requested,
        origin="request",
        partition=partition,
        gpu=gpu,
        enforcement=offer.enforcement,
        sbatch_args=args,
        cpu_architecture=capability.cpu_architecture,
        runtime_digest=runtime.digest,
        platform_id=inventory.platform_id,
        inventory_version=inventory.version,
    )


def check_build_compatible(
    inventory: PlatformCapabilities, worker_partition: str, build_partition: str
) -> None:
    """
    Checks that an environment built on `build_partition` can run on
    `worker_partition`: the same verified CPU architecture and work directory, so the
    same runtime image and cache. Checked separately from the worker placement.

    Raises:
        [`gpu_types.GpuTypeError`]: If either partition is not in the inventory, or
            their architecture or work directory differ.
    """

    def find(name: str) -> PartitionCapability:
        capability = inventory.partition(name)
        if capability is None:
            raise GpuTypeError(
                "unknown_partition",
                f"Partition {name!r} is not in the GPU capability inventory of "
                f"{inventory.platform_id}",
                "partition",
            )
        return capability

    worker = find(worker_partition)
    build = find(build_partition)
    if worker.cpu_architecture != build.cpu_architecture:
        raise GpuTypeError(
            "incompatible",
            f"The environment build partition {build_partition!r} runs "
            f"{build.cpu_architecture}, but worker partition {worker_partition!r} runs "
            f"{worker.cpu_architecture}; an environment built for one cannot run on the other",
            "partition",
        )
    if worker.workdir != build.workdir:
        raise GpuTypeError(
            "incompatible",
            f"The environment build partition {build_partition!r} uses work directory "
            f"{build.workdir}, but worker partition {worker_partition!r} uses "
            f"{worker.workdir}",
            "partition",
        )
