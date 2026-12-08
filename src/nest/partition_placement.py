"""
Automatic Slurm partition placement: read-only discovery and candidate eligibility for
`partition="auto"` (E09, first slice).

A caller who opts in states hardware and workload requirements, such as 8 H200 GPUs per
node on 2 nodes for 2 hours. Nest finds the operator-approved partitions that can hold
exactly that request and hands the final placement to Slurm:

1. [`partition_placement.discover`] runs one bounded, read-only `sinfo` query for the
   operator's partitions and parses it into a [`partition_placement.DiscoverySnapshot`]
   that records its source and observation time.
2. [`partition_placement.place`] filters the operator's
   [`partition_placement.PartitionCapability`] records against the request, the caller's
   current entitlement and that snapshot. It returns one
   [`partition_placement.PlacementDecision`], or raises
   [`partition_placement.PlacementRefused`] with a reason for every excluded partition.

The request is a hard constraint. Nest never changes the GPU type, account, QoS,
Platform, HPC identity or resource shape to find a candidate. A partition that Slurm
shows as up with idle nodes is still excluded unless the operator has approved it for
automatic placement, the caller is entitled to it, and its verified capabilities match.
Observed idle counts never grant permission and never promise a start time.

The decision submits one job. When the site supports native multi-partition submission
and every candidate shares one submission contract (account, QoS, GPU argv, runtime,
architecture, cache), the job goes to all of them with `--partition=a,b` and Slurm picks
the partition. Otherwise exactly one candidate is chosen deterministically. Nest never
submits competing copies.

This module is pure apart from the transport call in `discover`. It does not touch the
registry, admission or the protocol, and it holds no configuration of its own: the
Controller builds the capability, policy and entitlement records from operator-owned
Platform policy and passes them in.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from .config import slurm_time_seconds

AUTO = "auto"
"""The `partition` value that opts a call into automatic placement."""

SINFO_FORMAT = "%R|%a|%l|%D|%c|%m|%G|%b|%T"
"""`sinfo` fields, separated by `|`: partition, availability, time limit, node count,
CPUs per node, memory per node (MB), GRES, active features, and node state."""

DISCOVERY_OUTPUT_LIMIT = 1 << 20
"""Most `sinfo` output, in bytes, that discovery accepts before it fails closed."""

MAX_DISCOVERY_PARTITIONS = 64
"""Most partitions one discovery query may name."""

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
"""Slurm partition, account, QoS, GRES type and feature names Nest accepts."""

_ARCHITECTURES = frozenset({"x86_64", "aarch64"})

_SCHEDULABLE_STATES = frozenset(
    {"idle", "mixed", "allocated", "completing", "planned", "reserved", "cloud"}
    | {"powered_down", "powering_up"}
)
"""Node state words whose nodes can run a newly submitted job, now or after current
work. A compound state such as `idle+drain` is usable only if every word is. Everything
else (down, drained, draining, fail, maint, unknown and so on) counts as unusable, so an
unfamiliar state never makes a partition look larger than it is."""

_GRES_ITEM = re.compile(
    r"(?P<name>[A-Za-z][A-Za-z0-9_]*)(?::(?P<type>[A-Za-z0-9][A-Za-z0-9_.-]*))?:(?P<count>[0-9]+)"
    r"(?:\([^)]*\))?"
)


class PlacementRefused(Exception):
    """
    No partition is eligible for the request, or the evidence is not good enough to
    choose one. Raised before anything is staged or submitted.

    Attributes:
        code (`str`): Stable reason: `not_enabled`, `invalid_request`,
            `discovery_unavailable`, `discovery_stale`, `no_eligible_partition`, or
            `insufficient_evidence`.
        exclusions (`tuple[Exclusion, ...]`): Why each partition was excluded.
    """

    def __init__(self, code: str, message: str, exclusions: tuple[Exclusion, ...] = ()):
        if exclusions:
            details = "; ".join(f"{e.partition}: {e.detail}" for e in exclusions)
            message = f"{message} ({details})"
        super().__init__(message)
        self.code = code
        self.exclusions = exclusions


class DiscoveryError(PlacementRefused):
    """The read-only partition query failed, timed out, or returned output Nest can't trust."""

    def __init__(self, message: str):
        super().__init__("discovery_unavailable", message)


# --- Observations ---------------------------------------------------------------------


@dataclass(frozen=True)
class Gres:
    """
    One generic resource of a node, such as `gpu:h200:8`.

    Attributes:
        name (`str`): Resource name, such as `gpu`.
        type (`str | None`): Scheduler type, such as `h200`. `None` for an untyped GRES,
            which cannot prove a GPU type.
        count (`int`): Units per node.
    """

    name: str
    type: str | None
    count: int


def parse_gres(value: str) -> tuple[Gres, ...]:
    """
    Parses an `sinfo` GRES field such as `gpu:h200:8(S:0-1),nvme:1`.

    `(null)` and an empty field mean no GRES.

    Raises:
        [`partition_placement.DiscoveryError`]: If an item is malformed.
    """
    value = value.strip()
    if value in ("", "(null)"):
        return ()
    items: list[Gres] = []
    for item in _split_gres(value):
        match = _GRES_ITEM.fullmatch(item)
        if match is None:
            raise DiscoveryError(f"sinfo reported a GRES item Nest can't parse: {item!r}")
        items.append(Gres(match["name"], match["type"], int(match["count"])))
    return tuple(items)


def _split_gres(value: str) -> list[str]:
    # Commas also appear inside socket lists such as `(S:0,1)`.
    items, depth, start = [], 0, 0
    for index, char in enumerate(value):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            items.append(value[start:index])
            start = index + 1
    items.append(value[start:])
    return [item.strip() for item in items]


@dataclass(frozen=True)
class NodeGroup:
    """
    Nodes of one partition that `sinfo --exact` reports with identical attributes.

    Attributes:
        count (`int`): Nodes in the group.
        cpus (`int`): CPUs per node.
        memory_mb (`int`): Memory per node, in megabytes.
        gres (`tuple[Gres, ...]`): Generic resources per node.
        features (`frozenset[str]`): Active node features (`--constraint` names).
        state (`str`): Node state, lowercase, such as `idle` or `drained`.
    """

    count: int
    cpus: int
    memory_mb: int
    gres: tuple[Gres, ...]
    features: frozenset[str]
    state: str

    @property
    def schedulable(self) -> bool:
        return all(word in _SCHEDULABLE_STATES for word in self.state.split("+"))

    def gpus(self, gres_type: str | None = None) -> int:
        """GPUs per node, of `gres_type` only when given."""
        return sum(
            g.count
            for g in self.gres
            if g.name == "gpu" and (gres_type is None or g.type == gres_type)
        )

    def gpu_types(self) -> frozenset[str | None]:
        return frozenset(g.type for g in self.gres if g.name == "gpu" and g.count > 0)


@dataclass(frozen=True)
class PartitionObservation:
    """
    What `sinfo` reported for one partition.

    Attributes:
        partition (`str`): Partition name.
        available (`bool`): Whether the partition is `up`.
        max_time_seconds (`int | None`): Partition time limit. `None` for `infinite`.
        nodes (`tuple[NodeGroup, ...]`): Its node groups.
    """

    partition: str
    available: bool
    max_time_seconds: int | None
    nodes: tuple[NodeGroup, ...]

    def mixed_gpu_types(self) -> bool:
        """Whether its nodes carry more than one GPU type, or typed and untyped GPUs."""
        types: set[str | None] = set()
        for group in self.nodes:
            types |= group.gpu_types()
        return len(types) > 1


@dataclass(frozen=True)
class DiscoverySnapshot:
    """
    One read-only observation of the operator's partitions.

    Attributes:
        source (`str`): Where it came from, such as `sinfo@login1.example`.
        observed_at (`datetime`): When the query returned, timezone-aware UTC.
        command (`str`): The exact query that ran.
        partitions (`Mapping[str, PartitionObservation]`): Observations by name.
    """

    source: str
    observed_at: datetime
    command: str
    partitions: Mapping[str, PartitionObservation]

    def age(self, now: datetime) -> timedelta:
        return now - self.observed_at


def sinfo_command(partitions: Iterable[str]) -> str:
    """
    The read-only `sinfo` query for `partitions`, safe to run through a login shell.

    Only operator-listed partition names reach it, and each is validated and quoted.

    Raises:
        `ValueError`: If there are no partitions, too many, or a name is invalid.
    """
    names = sorted(set(partitions))
    if not names:
        raise ValueError("discovery needs at least one operator-listed partition")
    if len(names) > MAX_DISCOVERY_PARTITIONS:
        raise ValueError(f"discovery queries at most {MAX_DISCOVERY_PARTITIONS} partitions")
    for name in names:
        _check_name(name, "partition")
    return (
        "sinfo --noheader --exact "
        f"--partition={shlex.quote(','.join(names))} --format={shlex.quote(SINFO_FORMAT)}"
    )


def parse_sinfo(output: str, partitions: Iterable[str]) -> dict[str, PartitionObservation]:
    """
    Parses [`partition_placement.sinfo_command`] output into observations.

    Rows for partitions that were not asked for are ignored, so Slurm can never add a
    candidate. Partitions with no rows are absent from the result.

    Raises:
        [`partition_placement.DiscoveryError`]: If a row is malformed or inconsistent.
    """
    wanted = set(partitions)
    rows: dict[str, list[tuple[bool, int | None, NodeGroup]]] = {}
    for line_number, line in enumerate(output.splitlines(), start=1):
        if not line.strip():
            continue
        fields = line.split("|")
        if len(fields) != 9:
            raise DiscoveryError(f"sinfo line {line_number} has {len(fields)} fields, expected 9")
        name, avail, limit, count, cpus, memory, gres, features, state = (f.strip() for f in fields)
        if name not in wanted:
            continue
        try:
            group = NodeGroup(
                count=_positive_int(count),
                cpus=_positive_int(cpus),
                memory_mb=_positive_int(memory),
                gres=parse_gres(gres),
                features=_features(features),
                state=state.lower().rstrip("*~#!%$@^-"),
            )
        except ValueError as exc:
            raise DiscoveryError(f"sinfo line {line_number}: {exc}") from None
        rows.setdefault(name, []).append((avail.lower() == "up", _time_limit(limit), group))
    observations: dict[str, PartitionObservation] = {}
    for name, entries in rows.items():
        if len({(available, limit) for available, limit, _ in entries}) != 1:
            raise DiscoveryError(f"sinfo reported conflicting limits for partition {name!r}")
        available, limit, _ = entries[0]
        observations[name] = PartitionObservation(
            name, available, limit, tuple(group for _, _, group in entries)
        )
    return observations


def _positive_int(value: str) -> int:
    if not value.isdigit() or int(value) <= 0:
        raise ValueError(f"expected an exact positive integer, got {value!r}")
    return int(value)


def _features(value: str) -> frozenset[str]:
    if value in ("", "(null)"):
        return frozenset()
    names = frozenset(v.strip() for v in value.split(","))
    for name in names:
        if _NAME.fullmatch(name) is None:
            raise ValueError(f"invalid feature name {name!r}")
    return names


def _time_limit(value: str) -> int | None:
    if value.lower() in ("infinite", "unlimited"):
        return None
    seconds = slurm_time_seconds(value)
    if seconds is None:
        raise DiscoveryError(f"sinfo reported a time limit Nest can't parse: {value!r}")
    return seconds


class BoundedRunner(Protocol):
    """What discovery needs from a Slurm transport: one bounded read-only command."""

    def run_bounded(self, command: str, limit: int) -> bytes: ...


def discover(
    transport: BoundedRunner,
    partitions: Iterable[str],
    source: str,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> DiscoverySnapshot:
    """
    Runs the read-only partition query through `transport` and parses the result.

    The transport's own timeout bounds the call, and the output is capped at
    `DISCOVERY_OUTPUT_LIMIT` bytes. The observation time is taken when the query returns.

    Raises:
        [`partition_placement.DiscoveryError`]: If the query fails, times out, returns
            too much, or returns output Nest can't parse. The cause is chained; no
            partial snapshot is returned.
    """
    names = sorted(set(partitions))
    command = sinfo_command(names)
    try:
        output = transport.run_bounded(command, DISCOVERY_OUTPUT_LIMIT)
    except Exception as exc:
        raise DiscoveryError(
            f"Partition discovery on {source} failed ({type(exc).__name__}); automatic "
            "placement needs a current observation"
        ) from exc
    observed_at = clock()
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError:
        raise DiscoveryError("sinfo output is not UTF-8") from None
    return DiscoverySnapshot(source, observed_at, command, parse_sinfo(text, names))


# --- Operator records and the request -------------------------------------------------


@dataclass(frozen=True)
class GpuBinding:
    """
    How one partition makes Slurm enforce a logical GPU type.

    Exactly one of `gres_type` and `constraint` is set. A typed GRES request
    (`--gres=gpu:<gres_type>:<n>`) or a node feature constraint (`--constraint=<name>`)
    is enforced by the scheduler; a partition name or a free count is not.

    Attributes:
        gres_type (`str | None`): The Slurm GRES type, such as `h200`.
        constraint (`str | None`): A node feature the operator verified to mark nodes of
            this type, such as `gb200`.
    """

    gres_type: str | None = None
    constraint: str | None = None

    def __post_init__(self) -> None:
        if (self.gres_type is None) == (self.constraint is None):
            raise ValueError("GpuBinding needs exactly one of gres_type and constraint")
        _check_name(self.gres_type or self.constraint or "", "GPU binding")

    def sbatch_args(self, gpus_per_node: int) -> tuple[str, ...]:
        if self.gres_type is not None:
            return (f"--gres=gpu:{self.gres_type}:{gpus_per_node}",)
        return (f"--gres=gpu:{gpus_per_node}", f"--constraint={self.constraint}")

    def matching_gpus(self, group: NodeGroup) -> int:
        """GPUs of this type per node in `group`, as the scheduler can enforce them."""
        if self.gres_type is not None:
            return group.gpus(self.gres_type)
        return group.gpus() if self.constraint in group.features else 0


@dataclass(frozen=True)
class PartitionCapability:
    """
    The operator's verified record of one partition, for automatic placement.

    Built by the Controller from operator-owned Platform policy, never from a client.
    Anything not recorded here is treated as unsupported.

    Attributes:
        partition (`str`): Slurm partition name.
        auto (`bool`): Whether the operator approved it for `partition="auto"`.
        architecture (`str`): CPU architecture of its nodes, `x86_64` or `aarch64`.
        gpu_types (`Mapping[str, GpuBinding]`): Logical GPU types, such as `h200`, and
            how Slurm enforces each.
        runtime_digests (`frozenset[str]`): Runtime image digests verified on it.
        cuda_version (`str | None`): Highest CUDA version its driver supports, such as
            `12.8`. `None` if unverified, which refuses GPU requests needing a version.
        cache_scope (`str`): Environment cache and work directory scope. Candidates with
            different scopes do not share a submission contract.
        accounts (`frozenset[str]`): Slurm accounts the partition accepts.
        qos (`frozenset[str]`): QoS names the partition accepts. Empty accepts only an
            omitted QoS.
        max_nodes (`int`): Most nodes per job.
        max_gpus_per_node (`int`): Most GPUs per node per job.
        max_time_seconds (`int`): Longest walltime the operator allows here.
        cpu_only (`bool`): Whether CPU-only calls may run here.
        priority (`int`): Operator order for single-candidate choice; lower first.
    """

    partition: str
    architecture: str
    runtime_digests: frozenset[str]
    cache_scope: str
    accounts: frozenset[str]
    max_nodes: int
    max_gpus_per_node: int
    max_time_seconds: int
    auto: bool = True
    gpu_types: Mapping[str, GpuBinding] = field(default_factory=dict)
    cuda_version: str | None = None
    qos: frozenset[str] = frozenset()
    cpu_only: bool = True
    priority: int = 0

    def __post_init__(self) -> None:
        _check_name(self.partition, "partition")
        if self.architecture not in _ARCHITECTURES:
            raise ValueError(f"unknown architecture {self.architecture!r}")
        for name in (*self.accounts, *self.qos):
            _check_name(name, "account or QoS")
        object.__setattr__(self, "gpu_types", dict(self.gpu_types))


@dataclass(frozen=True)
class PlacementPolicy:
    """
    The operator's automatic placement policy for one Project on one Platform.

    Attributes:
        platform (`str`): Platform slug or ID, for the record.
        version (`str`): Policy version, recorded with every decision.
        enabled (`bool`): Whether `partition="auto"` is enabled for this Project ×
            Platform. Off by default.
        capabilities (`tuple[PartitionCapability, ...]`): Operator-listed partitions.
        native_multi_partition (`bool`): Whether the site was verified to accept one job
            with a comma-separated `--partition` list.
        max_observation_age (`timedelta`): Oldest snapshot a decision may use.
        default_gpu_type (`str | None`): The validated GPU type for GPU calls that name
            none. `None` refuses such calls instead of picking across types.
    """

    platform: str
    version: str
    capabilities: tuple[PartitionCapability, ...]
    enabled: bool = False
    native_multi_partition: bool = False
    max_observation_age: timedelta = timedelta(minutes=2)
    default_gpu_type: str | None = None

    def __post_init__(self) -> None:
        names = [c.partition for c in self.capabilities]
        if len(names) != len(set(names)):
            raise ValueError("a partition is listed more than once in the placement policy")

    def discoverable(self) -> tuple[str, ...]:
        """Partitions discovery should query: those approved for automatic placement."""
        return tuple(sorted(c.partition for c in self.capabilities if c.auto))


@dataclass(frozen=True)
class PlacementEntitlement:
    """
    What the caller may use right now, resolved server-side for this Project × Platform.

    Attributes:
        account (`str`): The resolved Slurm account. Never changed by placement.
        partitions (`frozenset[str]`): Partitions the account is entitled to select.
        qos (`frozenset[str]`): QoS names the caller may use.
    """

    account: str
    partitions: frozenset[str]
    qos: frozenset[str] = frozenset()


@dataclass(frozen=True)
class PlacementRequest:
    """
    The hard requirements of one opted-in call.

    Attributes:
        gpus_per_node (`int`): GPUs per node.
        nodes (`int`): Nodes.
        cpus_per_node (`int`): CPUs per node.
        memory_mb_per_node (`int`): Memory per node, in megabytes.
        time_seconds (`int`): Walltime.
        architecture (`str`): Architecture of the verified runtime image.
        runtime_digest (`str`): The verified runtime image digest.
        gpu_type (`str | None`): Logical GPU type. `None` follows the policy default.
        qos (`str | None`): QoS, or `None` to omit it.
        min_cuda_version (`str | None`): CUDA version the runtime needs.
    """

    gpus_per_node: int
    nodes: int
    cpus_per_node: int
    memory_mb_per_node: int
    time_seconds: int
    architecture: str
    runtime_digest: str
    gpu_type: str | None = None
    qos: str | None = None
    min_cuda_version: str | None = None

    def record(self) -> dict[str, Any]:
        return {
            "gpu_type": self.gpu_type,
            "gpus_per_node": self.gpus_per_node,
            "nodes": self.nodes,
            "cpus_per_node": self.cpus_per_node,
            "memory_mb_per_node": self.memory_mb_per_node,
            "time_seconds": self.time_seconds,
            "architecture": self.architecture,
            "runtime_digest": self.runtime_digest,
            "qos": self.qos,
            "min_cuda_version": self.min_cuda_version,
        }


# --- Decision -------------------------------------------------------------------------


@dataclass(frozen=True)
class Exclusion:
    """
    Why one partition is not a candidate.

    Attributes:
        partition (`str`): Partition name.
        code (`str`): Stable reason, such as `gpu_type_unsupported` or `not_entitled`.
        detail (`str`): Human-readable explanation.
    """

    partition: str
    code: str
    detail: str


@dataclass(frozen=True)
class Candidate:
    """
    An eligible partition and what submitting to it requires.

    Attributes:
        capability (`PartitionCapability`): The operator record.
        gpu_args (`tuple[str, ...]`): Arguments that enforce the GPU type and count.
    """

    capability: PartitionCapability
    gpu_args: tuple[str, ...]

    @property
    def partition(self) -> str:
        return self.capability.partition

    def contract(self, request: PlacementRequest, account: str) -> tuple[Any, ...]:
        """Everything that must match for candidates to share one native submission."""
        return (
            account,
            request.qos,
            self.gpu_args,
            self.capability.architecture,
            request.runtime_digest,
            self.capability.cache_scope,
        )


@dataclass(frozen=True)
class PlacementDecision:
    """
    The one submission automatic placement allows.

    `partitions` is the candidate list Slurm receives, not the actual placement: Slurm
    chooses the partition when the job starts, and the actual partition and GPU type
    must be recorded from scheduler observations.

    Attributes:
        mode (`str`): `native_multi` for one job submitted to several partitions, or
            `single` for one deterministically chosen partition.
        partitions (`tuple[str, ...]`): The submitted partition list.
        gpu_type (`str | None`): The enforced GPU type, unchanged from the request or
            the policy default.
        gpu_type_origin (`str | None`): `request` or `policy_default`.
        account (`str`): The account, unchanged.
        candidates (`tuple[str, ...]`): All eligible partitions, in decision order.
        exclusions (`tuple[Exclusion, ...]`): Why other partitions were excluded.
        policy_version (`str`): Version of the policy used.
        observation_source (`str`): Where the snapshot came from.
        observed_at (`datetime`): When it was taken.
        decided_at (`datetime`): When the decision was made.
        request (`PlacementRequest`): The requirements.
        gpu_args (`tuple[str, ...]`): GPU arguments, identical for every submitted
            partition.
    """

    mode: str
    partitions: tuple[str, ...]
    gpu_type: str | None
    gpu_type_origin: str | None
    account: str
    candidates: tuple[str, ...]
    exclusions: tuple[Exclusion, ...]
    policy_version: str
    observation_source: str
    observed_at: datetime
    decided_at: datetime
    request: PlacementRequest
    gpu_args: tuple[str, ...]

    def sbatch_args(self) -> tuple[str, ...]:
        """Validated `sbatch` arguments for the partition list and GPU type."""
        return (f"--partition={','.join(self.partitions)}", *self.gpu_args)

    def record(self) -> dict[str, Any]:
        """JSON-ready provenance for the attempt. Actual placement is recorded later."""
        return {
            "mode": self.mode,
            "requested": self.request.record(),
            "gpu_type": self.gpu_type,
            "gpu_type_origin": self.gpu_type_origin,
            "account": self.account,
            "submitted_partitions": list(self.partitions),
            "candidates": list(self.candidates),
            "exclusions": [
                {"partition": e.partition, "code": e.code, "detail": e.detail}
                for e in self.exclusions
            ],
            "policy_version": self.policy_version,
            "observation": {
                "source": self.observation_source,
                "observed_at": self.observed_at.isoformat(),
                "age_seconds": (self.decided_at - self.observed_at).total_seconds(),
            },
            "decided_at": self.decided_at.isoformat(),
            "actual_partition": None,
            "actual_gpu_type": None,
        }


Admission = Callable[[PartitionCapability], str | None]
"""Checks quota admission for one candidate; returns a refusal reason or `None`."""

_CLOCK_SKEW = timedelta(seconds=5)


def place(
    request: PlacementRequest,
    policy: PlacementPolicy,
    entitlement: PlacementEntitlement,
    snapshot: DiscoverySnapshot,
    now: datetime,
    admission: Admission | None = None,
) -> PlacementDecision:
    """
    Chooses the one submission for an opted-in call, or refuses.

    Call it again with the current entitlement and admission inside the transaction
    that records the attempt, so a grant revoked since an earlier check is enforced.

    Raises:
        [`partition_placement.PlacementRefused`]: If automatic placement is not enabled,
            the request is invalid, the snapshot is stale, or no partition is eligible.
    """
    if not policy.enabled:
        raise PlacementRefused(
            "not_enabled",
            f"Automatic partition placement is not enabled for this Project on {policy.platform}",
        )
    gpu_type, origin = _requested_gpu_type(request, policy)
    age = snapshot.age(now)
    if age > policy.max_observation_age or age < -_CLOCK_SKEW:
        raise PlacementRefused(
            "discovery_stale",
            f"The partition observation from {snapshot.source} is {age.total_seconds():.0f}s "
            f"old; automatic placement needs one newer than "
            f"{policy.max_observation_age.total_seconds():.0f}s",
        )

    candidates: list[Candidate] = []
    exclusions: list[Exclusion] = []
    for capability in sorted(policy.capabilities, key=lambda c: (c.priority, c.partition)):
        reason = _exclusion(capability, request, gpu_type, entitlement, snapshot)
        if reason is None and admission is not None:
            refused = admission(capability)
            if refused is not None:
                reason = ("admission", refused)
        if reason is not None:
            exclusions.append(Exclusion(capability.partition, *reason))
            continue
        binding = capability.gpu_types.get(gpu_type) if gpu_type else None
        gpu_args = binding.sbatch_args(request.gpus_per_node) if binding else ()
        candidates.append(Candidate(capability, gpu_args))

    if not candidates:
        raise PlacementRefused(
            "no_eligible_partition",
            "No partition on this Platform satisfies the request; nothing was submitted",
            tuple(exclusions),
        )

    contracts = {c.contract(request, entitlement.account) for c in candidates}
    if policy.native_multi_partition and len(candidates) > 1 and len(contracts) == 1:
        mode, chosen = "native_multi", candidates
    else:
        mode, chosen = "single", candidates[:1]
    return PlacementDecision(
        mode=mode,
        partitions=tuple(c.partition for c in chosen),
        gpu_type=gpu_type,
        gpu_type_origin=origin,
        account=entitlement.account,
        candidates=tuple(c.partition for c in candidates),
        exclusions=tuple(exclusions),
        policy_version=policy.version,
        observation_source=snapshot.source,
        observed_at=snapshot.observed_at,
        decided_at=now,
        request=request,
        gpu_args=chosen[0].gpu_args,
    )


def _requested_gpu_type(
    request: PlacementRequest, policy: PlacementPolicy
) -> tuple[str | None, str | None]:
    for name in ("nodes", "cpus_per_node", "memory_mb_per_node", "time_seconds"):
        if getattr(request, name) <= 0:
            raise PlacementRefused("invalid_request", f"{name} must be positive")
    if request.gpus_per_node < 0:
        raise PlacementRefused("invalid_request", "gpus_per_node must not be negative")
    if request.architecture not in _ARCHITECTURES:
        raise PlacementRefused("invalid_request", f"unknown architecture {request.architecture!r}")
    if request.min_cuda_version is not None and _version(request.min_cuda_version) == (-1,):
        raise PlacementRefused(
            "invalid_request", f"invalid CUDA version {request.min_cuda_version!r}"
        )
    if request.gpus_per_node == 0:
        if request.gpu_type is not None:
            raise PlacementRefused(
                "invalid_request", f"gpu_type={request.gpu_type!r} needs at least one GPU"
            )
        return None, None
    if request.gpu_type is not None:
        return request.gpu_type, "request"
    if policy.default_gpu_type is not None:
        return policy.default_gpu_type, "policy_default"
    raise PlacementRefused(
        "invalid_request",
        "This Platform has more than one GPU type and no default; name one with gpu_type",
    )


def _exclusion(
    capability: PartitionCapability,
    request: PlacementRequest,
    gpu_type: str | None,
    entitlement: PlacementEntitlement,
    snapshot: DiscoverySnapshot,
) -> tuple[str, str] | None:
    """The first reason `capability` can't take `request`, or `None` if it can."""
    if not capability.auto:
        return ("not_auto_eligible", "not approved for automatic placement")
    if capability.partition not in entitlement.partitions:
        return ("not_entitled", "the Project's account is not entitled to this partition")
    if entitlement.account not in capability.accounts:
        return ("account_not_accepted", f"does not accept account {entitlement.account!r}")
    if request.qos is not None and (
        request.qos not in entitlement.qos or request.qos not in capability.qos
    ):
        return ("qos_not_permitted", f"QoS {request.qos!r} is not permitted here")
    if capability.architecture != request.architecture:
        return (
            "architecture_mismatch",
            f"{capability.architecture} nodes can't run the {request.architecture} runtime",
        )
    if request.runtime_digest not in capability.runtime_digests:
        return ("runtime_unverified", "the runtime image is not verified on this partition")
    if request.nodes > capability.max_nodes:
        return ("node_limit", f"allows at most {capability.max_nodes} nodes")
    if request.time_seconds > capability.max_time_seconds:
        return ("time_limit", f"allows at most {capability.max_time_seconds}s of walltime")

    binding: GpuBinding | None = None
    if gpu_type is None:
        if not capability.cpu_only:
            return ("cpu_only_refused", "the operator reserves it for GPU calls")
    else:
        binding = capability.gpu_types.get(gpu_type)
        if binding is None:
            return ("gpu_type_unsupported", f"has no verified {gpu_type!r} GPUs")
        if request.gpus_per_node > capability.max_gpus_per_node:
            return ("gpu_limit", f"allows at most {capability.max_gpus_per_node} GPUs per node")
        if request.min_cuda_version is not None and (
            capability.cuda_version is None
            or _version(capability.cuda_version) < _version(request.min_cuda_version)
        ):
            return (
                "driver_incompatible",
                f"its driver does not verifiably support CUDA {request.min_cuda_version}",
            )

    observation = snapshot.partitions.get(capability.partition)
    if observation is None:
        return ("not_observed", "discovery did not report it")
    if not observation.available:
        return ("unavailable", "Slurm reports the partition is not up")
    if observation.max_time_seconds is not None and (
        request.time_seconds > observation.max_time_seconds
    ):
        return ("time_limit", f"Slurm limits it to {observation.max_time_seconds}s")
    if binding is not None:
        if binding.gres_type is None and not any(
            binding.constraint in g.features for g in observation.nodes
        ):
            return (
                "gpu_type_unverified",
                f"no node reports the {binding.constraint!r} feature that enforces {gpu_type!r}",
            )
        if binding.gres_type is not None and not any(
            g.gpus(binding.gres_type) for g in observation.nodes
        ):
            return (
                "gpu_type_unverified",
                f"no node reports typed GRES gpu:{binding.gres_type}",
            )

    fitting = sum(
        group.count
        for group in observation.nodes
        if group.schedulable
        and group.cpus >= request.cpus_per_node
        and group.memory_mb >= request.memory_mb_per_node
        and (binding is None or binding.matching_gpus(group) >= request.gpus_per_node)
    )
    if fitting < request.nodes:
        return (
            "insufficient_nodes",
            f"{fitting} usable node(s) fit the per-node shape; {request.nodes} needed",
        )
    return None


def _version(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in value.split("."))
    except ValueError:
        return (-1,)


def _check_name(value: str, kind: str) -> None:
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise ValueError(f"invalid {kind} name {value!r}")
