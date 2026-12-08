"""
GPU-type-aware Slurm partition discovery and candidate selection for opt-in automatic
placement (E09, first slice).

A caller who opts in with `partition="auto"` states hardware and workload requirements;
Nest finds the partitions that can satisfy them and lets Slurm choose among them. This
module is the read-only, pure part of that flow:

1. [`partition_discovery.discover`] runs two fixed, read-only Slurm queries (`sinfo` and
   `scontrol show partition`) through a caller-supplied runner and parses them into a
   timestamped [`partition_discovery.PartitionObservation`]. No caller text reaches the
   command line.
2. [`partition_discovery.select_placement`] filters the observed partitions against an
   operator-owned [`partition_discovery.PlatformInventory`] and the caller's Project ×
   Platform entitlements, records why every other partition was excluded, and returns a
   [`partition_discovery.PlacementDecision`]: one native `--partition=p1,p2` list when the
   site supports it and every candidate shares one contract, otherwise exactly one
   candidate chosen deterministically. With no eligible candidate, or evidence that is
   stale or incomplete, it refuses before anything is submitted.
3. [`partition_discovery.confirm_placement`] checks Slurm's actual placement against the
   decision, so the record distinguishes the candidate list from where the job ran.

Visibility in `sinfo`, idle node counts or start estimates never grant permission and
never promise a start time: eligibility needs the operator inventory, the caller's
entitlements and Slurm's partition limits all to agree. An explicit GPU type is a hard
constraint; no candidate ever substitutes another type, account, Platform, HPC principal
or resource shape. Slurm remains the scheduler.

This module never touches the network, the registry, admission or the protocol; the
Controller revalidates entitlements and admission before its single submission.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from nest.config import slurm_time_seconds

AUTO = "auto"
"""The `partition` value that opts a call into automatic placement."""

SINFO_FORMAT = "%R|%a|%D|%c|%m|%l|%G|%f|%T"
"""`sinfo` fields, one row per partition and node configuration: partition, availability,
node count, CPUs per node, memory per node (MB), partition time limit, GRES, features
and node state."""

SINFO_COMMAND = f"sinfo --noheader --exact --format='{SINFO_FORMAT}'"
"""Read-only query of node configurations per partition. `--exact` keeps nodes with
different CPUs, memory, GRES or features in separate rows."""

SCONTROL_COMMAND = "scontrol show partition --oneliner"
"""Read-only query of partition limits and account/QoS restrictions."""

MAX_OUTPUT_BYTES = 1024 * 1024
"""Largest query output Nest parses; more is treated as unavailable evidence."""

MAX_ROWS = 4096
"""Most `sinfo` rows or `scontrol` partitions Nest parses."""

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_GRES_ITEM = re.compile(
    r"(?P<name>[A-Za-z0-9_.-]{1,64})(?::(?P<type>[A-Za-z0-9_.-]{1,64}))?:(?P<count>\d{1,9})"
)
_TRES_GPU = re.compile(r"gres/gpu(?::(?P<type>[A-Za-z0-9_.-]{1,64}))?=(?P<count>\d{1,9})")
_COUNT = re.compile(r"(?P<value>\d{1,12})(?P<plus>\+)?")
_MAX_TIME_TEXT = 32
_MAX_SHOWN = 10
"""Most exclusions named in a refusal message."""
_STATE = re.compile(r"(?P<base>[a-z]{1,32})(?P<flags>[^a-z]*)")
_USABLE_STATES = frozenset({"idle", "mixed", "allocated", "completing", "planned"})
"""Node states that can run a job now or later. Down, drained, failed, unknown,
maintenance and reserved nodes do not count toward capacity."""
_HARMLESS_FLAGS = frozenset("~#")
"""State suffixes that keep a node usable: `~` powered off and `#` powering up, which
Slurm resumes for a job. Any other suffix, such as `*` (not responding), `$`
(maintenance), `@` (pending reboot), `!` or `%` (powering down), makes it unusable."""


class DiscoveryUnavailableError(RuntimeError):
    """
    Slurm partition discovery failed, timed out, or returned output Nest cannot trust.

    Automatic placement refuses rather than guessing; the Controller does not submit.
    """


class PlacementRefusedError(ValueError):
    """
    No partition can safely run the request. Raised before anything is staged or submitted.

    Attributes:
        code (`str`): Stable reason: `disabled`, `stale`, `invalid`, or `no_candidates`.
        decision (`PlacementDecision | None`): The evaluated candidates and exclusions,
            when evaluation got that far, for the caller's diagnostic and audit record.
    """

    def __init__(self, code: str, message: str, decision: PlacementDecision | None = None):
        super().__init__(message)
        self.code = code
        self.decision = decision


@dataclass(frozen=True)
class NodeGroup:
    """
    Nodes of one partition that share a configuration, as one `sinfo --exact` row.

    Attributes:
        count (`int`): Nodes in the group.
        cpus (`int`): CPUs per node. A `+` in Slurm's output keeps the minimum.
        memory_mb (`int`): Memory per node in megabytes, minimum when Slurm shows `+`.
        gres (`tuple[tuple[str, str | None, int], ...]`): `(name, type, count)` per node,
            such as `("gpu", "h200", 8)`. An untyped GRES has type `None`.
        features (`frozenset[str]`): Node features usable as `--constraint`.
        state (`str`): Node state in lowercase, with Slurm's flag suffixes.
    """

    count: int
    cpus: int
    memory_mb: int
    gres: tuple[tuple[str, str | None, int], ...] = ()
    features: frozenset[str] = frozenset()
    state: str = "idle"

    @property
    def usable(self) -> bool:
        match = _STATE.fullmatch(self.state)
        return (
            match is not None
            and match["base"] in _USABLE_STATES
            and set(match["flags"]) <= _HARMLESS_FLAGS
        )

    def gpus(self, gres_type: str | None) -> int:
        """GPUs per node of `gres_type`, or of any type when `None`."""
        return sum(
            count
            for name, kind, count in self.gres
            if name == "gpu" and (gres_type is None or kind == gres_type)
        )


@dataclass(frozen=True)
class PartitionState:
    """
    One partition as Slurm reported it.

    Attributes:
        name (`str`): Partition name.
        available (`bool`): Whether `sinfo` and `scontrol` both report the partition up.
        node_groups (`tuple[NodeGroup, ...]`): Node configurations in the partition.
        max_time_seconds (`int | None`): Partition time limit; `None` is unlimited.
        max_nodes (`int | None`): Most nodes per job; `None` is unlimited.
        allow_accounts (`frozenset[str] | None`): Accounts allowed; `None` is all.
        deny_accounts (`frozenset[str]`): Accounts refused.
        allow_qos (`frozenset[str] | None`): QoS allowed; `None` is all.
        deny_qos (`frozenset[str]`): QoS refused.
        limits_known (`bool`): Whether `scontrol` reported this partition. Without its
            limits a partition is never eligible.
    """

    name: str
    available: bool
    node_groups: tuple[NodeGroup, ...] = ()
    max_time_seconds: int | None = None
    max_nodes: int | None = None
    allow_accounts: frozenset[str] | None = None
    deny_accounts: frozenset[str] = frozenset()
    allow_qos: frozenset[str] | None = None
    deny_qos: frozenset[str] = frozenset()
    limits_known: bool = False


@dataclass(frozen=True)
class PartitionObservation:
    """
    A timestamped snapshot of the Platform's partitions.

    Attributes:
        platform (`str`): Logical HPC Platform the queries ran on.
        observed_at (`datetime`): When the queries finished, timezone-aware.
        source (`str`): How the snapshot was obtained, such as `sinfo+scontrol`.
        partitions (`dict[str, PartitionState]`): Partitions by name.
        digest (`str`): SHA-256 of the raw query output, for provenance.
    """

    platform: str
    observed_at: datetime
    source: str
    partitions: Mapping[str, PartitionState]
    digest: str

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None:
            raise DiscoveryUnavailableError("observed_at must be timezone-aware")

    def age(self, now: datetime) -> timedelta:
        return now - self.observed_at


@dataclass(frozen=True)
class GpuTypeCapability:
    """
    How the operator verified that Slurm enforces one stable GPU type on a partition.

    Attributes:
        gres_type (`str`): The Slurm GRES type, such as `h200` in `gpu:h200:8`.
        constraint (`str | None`): A node feature that selects only this type, for a
            partition whose nodes carry untyped GRES. `None` relies on typed GRES.
    """

    gres_type: str
    constraint: str | None = None

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.gres_type):
            raise ValueError(f"Invalid GRES type {self.gres_type!r}")
        if self.constraint is not None and not _NAME.fullmatch(self.constraint):
            raise ValueError(f"Invalid node feature {self.constraint!r}")


@dataclass(frozen=True)
class PartitionCapability:
    """
    Operator-approved facts about one partition. Only listed partitions can be candidates.

    Attributes:
        name (`str`): Partition name.
        gpu_types (`dict[str, GpuTypeCapability]`): Stable GPU type names the operator
            verified on this partition. A partition with GPUs whose type is not listed
            never matches an explicit GPU type.
        architecture (`str`): Verified CPU architecture of its nodes, such as `x86_64`
            or `aarch64`. Never inferred from a GPU name.
        runtime_digests (`frozenset[str]`): Worker runtime image digests verified on
            this partition's nodes, drivers and architecture.
        workdir (`str | None`): Shared work directory group; candidates of one native
            multi-partition submission must share it.
        priority (`int`): Operator preference; lower is tried first, ties by name.
    """

    name: str
    architecture: str
    runtime_digests: frozenset[str]
    gpu_types: Mapping[str, GpuTypeCapability] = field(default_factory=dict)
    workdir: str | None = None
    priority: int = 100

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.name):
            raise ValueError(f"Invalid partition name {self.name!r}")
        for gpu_type, verified in self.gpu_types.items():
            if not _NAME.fullmatch(gpu_type) or not isinstance(verified, GpuTypeCapability):
                raise ValueError(f"Invalid GPU type entry {gpu_type!r} on {self.name}")


@dataclass(frozen=True)
class PlatformInventory:
    """
    Operator-owned placement policy for one Platform.

    Attributes:
        platform (`str`): Logical HPC Platform.
        policy_version (`str`): Version recorded with every decision.
        partitions (`dict[str, PartitionCapability]`): Allowlisted partitions.
        default_gpu_type (`str | None`): Validated type used when a GPU request omits
            one. `None` requires an explicit type for automatic GPU placement.
        native_multi_partition (`bool`): Whether the operator verified that this site's
            `sbatch --partition=p1,p2` places one job in one of the listed partitions.
        max_age (`timedelta`): Oldest observation a decision may use.
    """

    platform: str
    policy_version: str
    partitions: Mapping[str, PartitionCapability]
    default_gpu_type: str | None = None
    native_multi_partition: bool = False
    max_age: timedelta = timedelta(minutes=2)

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.platform):
            raise ValueError(f"Invalid Platform {self.platform!r}")
        if self.default_gpu_type is not None and not _NAME.fullmatch(self.default_gpu_type):
            raise ValueError(f"Invalid default GPU type {self.default_gpu_type!r}")
        for key, capability in self.partitions.items():
            # Allowlist and entitlement checks use the key; argv uses the name.
            if not isinstance(capability, PartitionCapability) or key != capability.name:
                raise ValueError(f"Inventory key {key!r} must equal its partition's name")


@dataclass(frozen=True)
class PlacementRequest:
    """
    The resource shape and contract of one call that opted into `partition="auto"`.

    Every field is a hard constraint: candidates must satisfy all of them unchanged.

    Attributes:
        nodes (`int`): Nodes.
        gpus_per_node (`int`): GPUs per node; `0` for a CPU-only call.
        gpu_type (`str | None`): Stable GPU type, such as `h200`. `None` follows the
            inventory's validated default.
        cpus (`int`): CPUs per node the call needs; `0` for no requirement.
        memory_mb (`int`): Memory per node in megabytes; `0` for no requirement.
        time_seconds (`int | None`): Walltime; `None` uses the partition default.
        account (`str`): The Slurm account the Controller already resolved for the
            Project on this Platform. Never changed by placement.
        qos (`str | None`): The resolved QoS, if any. Never changed by placement.
        runtime_digest (`str`): Digest of the worker runtime image the call will use.
        architecture (`str`): CPU architecture of that runtime image.
    """

    nodes: int
    gpus_per_node: int
    account: str
    runtime_digest: str
    architecture: str
    gpu_type: str | None = None
    cpus: int = 0
    memory_mb: int = 0
    time_seconds: int | None = None
    qos: str | None = None

    def __post_init__(self) -> None:
        for name in ("nodes", "gpus_per_node", "cpus", "memory_mb"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise PlacementRefusedError("invalid", f"{name} must be a nonnegative integer")
        if self.nodes < 1:
            raise PlacementRefusedError("invalid", "nodes must be at least 1")
        if self.time_seconds is not None and (
            not isinstance(self.time_seconds, int)
            or isinstance(self.time_seconds, bool)
            or self.time_seconds <= 0
        ):
            raise PlacementRefusedError("invalid", "time must be a positive integer of seconds")
        if self.gpu_type is not None:
            if self.gpus_per_node == 0:
                raise PlacementRefusedError(
                    "invalid", f"gpu_type={self.gpu_type!r} needs gpu of at least 1"
                )
            if not _NAME.fullmatch(self.gpu_type):
                raise PlacementRefusedError("invalid", f"Invalid gpu_type {self.gpu_type!r}")
        if not _NAME.fullmatch(self.account):
            raise PlacementRefusedError("invalid", f"Invalid Slurm account {self.account!r}")
        if self.qos is not None and not _NAME.fullmatch(self.qos):
            raise PlacementRefusedError("invalid", f"Invalid QoS {self.qos!r}")


@dataclass(frozen=True)
class Candidate:
    """
    A partition that satisfies the request.

    Attributes:
        partition (`str`): Partition name.
        gres_type (`str | None`): Slurm GRES type the job must request, or `None` for
            CPU-only.
        constraint (`str | None`): Node feature the job must request to enforce the
            GPU type, or `None`.
        workdir (`str | None`): Shared work directory group.
        priority (`int`): Operator preference.
    """

    partition: str
    gres_type: str | None
    constraint: str | None
    workdir: str | None
    priority: int

    def contract(self) -> tuple[str | None, str | None, str | None]:
        """What must match for candidates to share one native submission."""
        return (self.gres_type, self.constraint, self.workdir)


@dataclass(frozen=True)
class Exclusion:
    """
    Why a partition is not a candidate.

    Attributes:
        partition (`str`): Partition name.
        reason (`str`): Stable code: `not_allowlisted`, `not_entitled`, `unavailable`,
            `limits_unknown`, `account`, `qos`, `gpu_type`, `architecture`, `runtime`,
            `time`, `max_nodes`, `nodes`.
        detail (`str`): Human-readable explanation.
    """

    partition: str
    reason: str
    detail: str


@dataclass(frozen=True)
class PlacementDecision:
    """
    The evaluated candidates and the partitions Nest will submit to.

    Attributes:
        request (`PlacementRequest`): The request as evaluated.
        gpu_type (`str | None`): The effective GPU type, explicit or default.
        candidates (`tuple[Candidate, ...]`): Every eligible partition, in preference
            order.
        exclusions (`tuple[Exclusion, ...]`): Every rejected partition, by name.
        submitted (`tuple[Candidate, ...]`): The partitions of the one submission: all
            candidates for a native multi-partition submission, otherwise one.
        mode (`str`): `native` or `single`.
        observation (`PartitionObservation`): The evidence used.
        evaluated_at (`datetime`): When the decision was made.
        policy_version (`str`): Inventory policy version.
    """

    request: PlacementRequest
    gpu_type: str | None
    candidates: tuple[Candidate, ...]
    exclusions: tuple[Exclusion, ...]
    submitted: tuple[Candidate, ...]
    mode: str
    observation: PartitionObservation
    evaluated_at: datetime
    policy_version: str

    @property
    def partition_list(self) -> str:
        """The `--partition` value: comma-separated submitted partitions."""
        return ",".join(c.partition for c in self.submitted)

    def sbatch_args(self) -> tuple[str, ...]:
        """
        The placement flags of the one submission.

        GPU count and type flags belong to the canonical E04 GPU lowering; this adds the
        partition list and, when the GPU type is enforced by a node feature, its
        constraint.
        """
        args = [f"--partition={self.partition_list}"]
        constraint = self.submitted[0].constraint
        if constraint is not None:
            args.append(f"--constraint={constraint}")
        return tuple(args)

    def record(self) -> dict[str, Any]:
        """Provenance for the attempt: request, evidence, candidates and exclusions."""
        request = self.request
        return {
            "requested": {
                "partition": AUTO,
                "nodes": request.nodes,
                "gpus_per_node": request.gpus_per_node,
                "gpu_type": request.gpu_type,
                "cpus": request.cpus,
                "memory_mb": request.memory_mb,
                "time_seconds": request.time_seconds,
                "account": request.account,
                "qos": request.qos,
                "runtime_digest": request.runtime_digest,
                "architecture": request.architecture,
            },
            "gpu_type": self.gpu_type,
            "policy_version": self.policy_version,
            "observation": {
                "platform": self.observation.platform,
                "source": self.observation.source,
                "observed_at": self.observation.observed_at.isoformat(),
                "age_seconds": round(self.observation.age(self.evaluated_at).total_seconds(), 3),
                "digest": self.observation.digest,
            },
            "candidates": [c.partition for c in self.candidates],
            "exclusions": [
                {"partition": e.partition, "reason": e.reason, "detail": e.detail}
                for e in self.exclusions
            ],
            "mode": self.mode,
            "submitted_partitions": [c.partition for c in self.submitted],
        }

    def record_json(self) -> str:
        return json.dumps(self.record(), sort_keys=True, separators=(",", ":"))


def _bounded(output: str, command: str) -> str:
    if len(output.encode(errors="replace")) > MAX_OUTPUT_BYTES:
        raise DiscoveryUnavailableError(
            f"`{command}` returned more than {MAX_OUTPUT_BYTES} bytes; refusing to parse it"
        )
    return output


def _count(value: str, what: str) -> int:
    match = _COUNT.fullmatch(value.strip())
    if not match:
        raise DiscoveryUnavailableError(f"unparseable {what}")
    return int(match["value"])


def parse_gres(value: str) -> tuple[tuple[str, str | None, int], ...]:
    """
    Parses a `sinfo` `%G` value such as `gpu:h200:8(S:0-1),gpu:4`.

    `(null)` and empty values mean no GRES.

    Raises:
        [`partition_discovery.DiscoveryUnavailableError`]: If an item is unparseable.
            The message never contains the value.
    """
    value = value.strip()
    if value in ("", "(null)"):
        return ()
    items: list[tuple[str, str | None, int]] = []
    # Socket bindings such as `(S:0-1)` and `(IDX:0-7)` may contain commas.
    for raw in re.sub(r"\([^)]*\)", "", value).split(","):
        raw = raw.strip()
        if not raw:
            continue
        match = _GRES_ITEM.fullmatch(raw)
        if not match:
            raise DiscoveryUnavailableError("unparseable GRES")
        items.append((match["name"], match["type"], int(match["count"])))
    return tuple(items)


def _observed_gpus(value: str) -> tuple[set[str | None], bool]:
    """GPU types and whether any GPU is present, from GRES or allocated TRES text."""
    if "gres/" in value or "=" in value:
        types: set[str | None] = set()
        gpus = False
        for item in value.split(","):
            item = item.strip()
            if not item.startswith("gres/gpu"):
                continue
            match = _TRES_GPU.fullmatch(item)
            if not match:
                raise DiscoveryUnavailableError("unparseable TRES")
            if int(match["count"]):
                gpus = True
                # The untyped total `gres/gpu=N` accompanies typed entries; skip it.
                if match["type"] is not None:
                    types.add(match["type"])
        return types, gpus
    items = [(kind, count) for name, kind, count in parse_gres(value) if name == "gpu"]
    return {kind for kind, count in items if count}, any(count for _, count in items)


def _time_limit(value: str) -> int | None:
    value = value.strip()
    if value.lower() in ("infinite", "unlimited"):
        return None
    seconds = slurm_time_seconds(value) if len(value) <= _MAX_TIME_TEXT else None
    if seconds is None:
        raise DiscoveryUnavailableError("unparseable time limit")
    return seconds


def parse_sinfo(output: str) -> dict[str, list[tuple[bool, NodeGroup, int | None]]]:
    """
    Parses `SINFO_COMMAND` output into node groups per partition.

    Returns:
        `dict`: Partition name to `(available, group, time_limit_seconds)` rows. Rows
        with an invalid partition name are dropped.

    Raises:
        [`partition_discovery.DiscoveryUnavailableError`]: If a row is malformed or the
            output exceeds `MAX_ROWS`.
    """
    rows: dict[str, list[tuple[bool, NodeGroup, int | None]]] = {}
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) > MAX_ROWS:
        raise DiscoveryUnavailableError(f"sinfo returned more than {MAX_ROWS} rows")
    for index, line in enumerate(lines, 1):
        try:
            name, row = _sinfo_row(line)
        except DiscoveryUnavailableError as exc:
            # Remote values never enter the message: only the command, row and reason.
            raise DiscoveryUnavailableError(f"sinfo row {index}: {exc}") from None
        if name is not None and row is not None:
            rows.setdefault(name, []).append(row)
    return rows


def _sinfo_row(line: str) -> tuple[str | None, tuple[bool, NodeGroup, int | None] | None]:
    fields = line.strip().split("|")
    if len(fields) != 9:
        raise DiscoveryUnavailableError("malformed row")
    name, avail, nodes, cpus, memory, limit, gres, features, state = fields
    if not _NAME.fullmatch(name):
        return None, None
    group = NodeGroup(
        count=_count(nodes, "node count"),
        cpus=_count(cpus, "CPU count"),
        memory_mb=_count(memory, "memory"),
        gres=parse_gres(gres),
        features=frozenset(
            f for f in features.split(",") if f and f != "(null)" and _NAME.fullmatch(f)
        ),
        state=state.strip().lower(),
    )
    return name, (avail.strip().lower() == "up", group, _time_limit(limit))


def _name_set(value: str | None) -> frozenset[str] | None:
    if value is None or value in ("", "ALL"):
        return None
    return frozenset(v for v in value.split(",") if v)


def _optional_set(value: str | None) -> frozenset[str]:
    if value is None or value in ("", "(null)", "N/A"):
        return frozenset()
    return frozenset(v for v in value.split(",") if v)


def parse_scontrol_partitions(output: str) -> dict[str, dict[str, str]]:
    """
    Parses `SCONTROL_COMMAND` output into `key=value` fields per partition.

    Raises:
        [`partition_discovery.DiscoveryUnavailableError`]: If a line has no partition
            name or the output exceeds `MAX_ROWS`.
    """
    partitions: dict[str, dict[str, str]] = {}
    lines = [line for line in output.splitlines() if line.strip()]
    if len(lines) > MAX_ROWS:
        raise DiscoveryUnavailableError(f"scontrol returned more than {MAX_ROWS} partitions")
    for index, line in enumerate(lines, 1):
        fields: dict[str, str] = {}
        for token in line.split():
            key, sep, value = token.partition("=")
            if sep:
                fields[key] = value
        name = fields.get("PartitionName")
        if name is None:
            raise DiscoveryUnavailableError(f"scontrol partition {index}: no PartitionName")
        if _NAME.fullmatch(name):
            partitions[name] = fields
    return partitions


def build_observation(
    platform: str, sinfo_output: str, scontrol_output: str, observed_at: datetime
) -> PartitionObservation:
    """
    Combines parsed `sinfo` and `scontrol` output into one observation.

    A partition both commands report up is available. One missing from `scontrol` keeps
    `limits_known=False` and can never be a candidate.

    Raises:
        [`partition_discovery.DiscoveryUnavailableError`]: If either output is
            oversized or malformed, or `observed_at` is naive.
    """
    if observed_at.tzinfo is None:
        raise DiscoveryUnavailableError("observed_at must be timezone-aware")
    sinfo = parse_sinfo(_bounded(sinfo_output, SINFO_COMMAND))
    limits = parse_scontrol_partitions(_bounded(scontrol_output, SCONTROL_COMMAND))
    partitions: dict[str, PartitionState] = {}
    for name in sorted(set(sinfo) | set(limits)):
        rows = sinfo.get(name, [])
        fields = limits.get(name)
        sinfo_up = bool(rows) and all(up for up, _, _ in rows)
        # Rows of one partition should agree; if not, keep the strictest finite limit.
        finite = [limit for _, _, limit in rows if limit is not None]
        max_time = min(finite) if finite else None
        if fields is None:
            partitions[name] = PartitionState(
                name=name,
                available=False,
                node_groups=tuple(group for _, group, _ in rows),
                max_time_seconds=max_time,
            )
            continue
        max_nodes_text = fields.get("MaxNodes", "UNLIMITED")
        try:
            if "MaxTime" in fields:
                max_time = _time_limit(fields["MaxTime"])
            max_nodes = (
                None
                if max_nodes_text.upper() == "UNLIMITED"
                else _count(max_nodes_text, "MaxNodes")
            )
        except DiscoveryUnavailableError as exc:
            raise DiscoveryUnavailableError(f"scontrol partition {name}: {exc}") from None
        partitions[name] = PartitionState(
            name=name,
            available=sinfo_up and fields.get("State", "").upper() == "UP",
            node_groups=tuple(group for _, group, _ in rows),
            max_time_seconds=max_time,
            max_nodes=max_nodes,
            allow_accounts=_name_set(fields.get("AllowAccounts")),
            deny_accounts=_optional_set(fields.get("DenyAccounts")),
            allow_qos=_name_set(fields.get("AllowQos")),
            deny_qos=_optional_set(fields.get("DenyQos")),
            limits_known=True,
        )
    digest = hashlib.sha256(
        b"\0".join(
            (sinfo_output.encode(errors="replace"), scontrol_output.encode(errors="replace"))
        )
    ).hexdigest()
    return PartitionObservation(
        platform=platform,
        observed_at=observed_at,
        source="sinfo+scontrol",
        partitions=partitions,
        digest=digest,
    )


def discover(
    platform: str,
    run: Callable[[str], str],
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> PartitionObservation:
    """
    Runs the two read-only Slurm queries on the Platform and parses the result.

    Args:
        platform (`str`): Logical HPC Platform the runner reaches.
        run (`Callable[[str], str]`): Runs one fixed command with the Controller's
            authorized, bounded transport, such as the Slurm backend's remote runner,
            and returns its standard output. It must enforce its own timeout.
        clock (`Callable[[], datetime]`, *optional*): Timezone-aware current time.

    Raises:
        [`partition_discovery.DiscoveryUnavailableError`]: If either query fails, times
            out, or returns output Nest cannot parse.
    """
    outputs = []
    for command in (SINFO_COMMAND, SCONTROL_COMMAND):
        try:
            outputs.append(run(command))
        except DiscoveryUnavailableError:
            raise
        except Exception as exc:
            raise DiscoveryUnavailableError(
                f"Slurm partition discovery failed on Platform {platform!r} running "
                f"`{command.split()[0]}`: {type(exc).__name__}"
            ) from exc
    return build_observation(platform, outputs[0], outputs[1], clock())


def _evaluate(
    state: PartitionState | None,
    capability: PartitionCapability,
    request: PlacementRequest,
    gpu_type: str | None,
) -> Candidate | Exclusion:
    name = capability.name

    def exclude(reason: str, detail: str) -> Exclusion:
        return Exclusion(name, reason, detail)

    if state is None:
        return exclude("unavailable", "Slurm did not report the partition")
    if not state.limits_known:
        return exclude("limits_unknown", "scontrol did not report the partition's limits")
    if not state.available:
        return exclude("unavailable", "Slurm did not report the partition up")
    if request.account in state.deny_accounts or (
        state.allow_accounts is not None and request.account not in state.allow_accounts
    ):
        return exclude("account", f"account {request.account!r} is not allowed")
    if request.qos is not None and (
        request.qos in state.deny_qos
        or (state.allow_qos is not None and request.qos not in state.allow_qos)
    ):
        return exclude("qos", f"QoS {request.qos!r} is not allowed")
    if capability.architecture != request.architecture:
        return exclude(
            "architecture",
            f"nodes are {capability.architecture}; the runtime is {request.architecture}",
        )
    if request.runtime_digest not in capability.runtime_digests:
        return exclude("runtime", "the runtime image is not verified on this partition")

    gres_type: str | None = None
    constraint: str | None = None
    if request.gpus_per_node:
        verified = capability.gpu_types.get(gpu_type) if gpu_type else None
        if verified is None:
            return exclude("gpu_type", f"GPU type {gpu_type!r} is not verified on this partition")
        gres_type, constraint = verified.gres_type, verified.constraint
    if request.time_seconds is not None and (
        state.max_time_seconds is not None and request.time_seconds > state.max_time_seconds
    ):
        return exclude("time", f"time exceeds the partition limit of {state.max_time_seconds}s")
    if state.max_nodes is not None and request.nodes > state.max_nodes:
        return exclude("max_nodes", f"nodes exceeds the partition limit of {state.max_nodes}")

    def fits(group: NodeGroup) -> bool:
        if not group.usable or group.cpus < request.cpus or group.memory_mb < request.memory_mb:
            return False
        if not request.gpus_per_node:
            return True
        if constraint is not None:
            return constraint in group.features and group.gpus(None) >= request.gpus_per_node
        # A typed request only counts GPUs Slurm itself labels with that type.
        return group.gpus(gres_type) >= request.gpus_per_node

    capacity = sum(group.count for group in state.node_groups if fits(group))
    if capacity < request.nodes:
        return exclude(
            "nodes",
            f"{capacity} usable node(s) match the per-node shape; {request.nodes} needed",
        )
    return Candidate(name, gres_type, constraint, capability.workdir, capability.priority)


def select_placement(
    request: PlacementRequest,
    observation: PartitionObservation,
    inventory: PlatformInventory,
    *,
    enabled: bool,
    entitled_partitions: Iterable[str],
    now: datetime | None = None,
) -> PlacementDecision:
    """
    Chooses the partitions of the one submission for a `partition="auto"` call.

    Args:
        request (`PlacementRequest`): The call's immutable resource shape and contract.
        observation (`PartitionObservation`): Fresh evidence from
            [`partition_discovery.discover`].
        inventory (`PlatformInventory`): The operator's policy for this Platform.
        enabled (`bool`): Whether operator policy enables automatic placement for the
            selected Project × Platform.
        entitled_partitions (`Iterable[str]`): Partitions the Project's current grants
            permit on this Platform, as authorization resolved them server-side.
        now (`datetime`, *optional*): Evaluation time. Defaults to the current time.

    Returns:
        [`partition_discovery.PlacementDecision`]: A native multi-partition list when the
        inventory verified native support and every candidate shares one contract,
        otherwise the single most preferred candidate (lowest priority, then name).

    Raises:
        [`partition_discovery.PlacementRefusedError`]: If automatic placement is not
            enabled, the observation is for another Platform or too old, or no partition
            is eligible. The error carries the decision when candidates were evaluated.
    """
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise PlacementRefusedError("invalid", "now must be timezone-aware")
    if not enabled:
        raise PlacementRefusedError(
            "disabled",
            f'partition="auto" is not enabled for this Project on Platform '
            f"{inventory.platform!r}; ask a Platform admin, or choose a fixed partition",
        )
    if observation.platform != inventory.platform:
        raise PlacementRefusedError(
            "invalid",
            f"Observation is for Platform {observation.platform!r}, not {inventory.platform!r}",
        )
    age = observation.age(now)
    if age > inventory.max_age or age < -timedelta(seconds=5):
        raise PlacementRefusedError(
            "stale",
            f"Partition evidence is {int(age.total_seconds())}s old (limit "
            f"{int(inventory.max_age.total_seconds())}s); nothing was submitted. Retry.",
        )

    gpu_type = request.gpu_type
    if request.gpus_per_node and gpu_type is None:
        gpu_type = inventory.default_gpu_type
    entitled = frozenset(entitled_partitions)
    candidates: list[Candidate] = []
    exclusions: list[Exclusion] = []
    for name in sorted(set(observation.partitions) | set(inventory.partitions)):
        capability = inventory.partitions.get(name)
        if capability is None:
            exclusions.append(
                Exclusion(name, "not_allowlisted", "the operator has not approved this partition")
            )
            continue
        if name not in entitled:
            exclusions.append(
                Exclusion(name, "not_entitled", "the Project has no grant for this partition")
            )
            continue
        result = _evaluate(observation.partitions.get(name), capability, request, gpu_type)
        if isinstance(result, Candidate):
            candidates.append(result)
        else:
            exclusions.append(result)

    candidates.sort(key=lambda c: (c.priority, c.partition))
    if not candidates:
        decision = PlacementDecision(
            request,
            gpu_type,
            (),
            tuple(exclusions),
            (),
            "none",
            observation,
            now,
            inventory.policy_version,
        )
        # Name only partitions the Project may use; the full list stays in the decision.
        relevant = [e for e in exclusions if e.reason not in ("not_allowlisted", "not_entitled")]
        shown = "; ".join(f"{e.partition}: {e.reason}" for e in relevant[:_MAX_SHOWN])
        if len(relevant) > _MAX_SHOWN:
            shown += f"; and {len(relevant) - _MAX_SHOWN} more"
        summary = shown or "no partition is both approved and granted to this Project"
        wanted = f"{request.nodes} node(s) x {request.gpus_per_node} GPU"
        if gpu_type:
            wanted += f" ({gpu_type})"
        raise PlacementRefusedError(
            "no_candidates",
            f"No partition on Platform {inventory.platform!r} can run {wanted}; nothing was "
            f"submitted. Excluded: {summary}",
            decision,
        )

    if (
        inventory.native_multi_partition
        and len(candidates) > 1
        and len({c.contract() for c in candidates}) == 1
    ):
        submitted, mode = tuple(candidates), "native"
    else:
        submitted, mode = (candidates[0],), "single"
    return PlacementDecision(
        request=request,
        gpu_type=gpu_type,
        candidates=tuple(candidates),
        exclusions=tuple(exclusions),
        submitted=submitted,
        mode=mode,
        observation=observation,
        evaluated_at=now,
        policy_version=inventory.policy_version,
    )


def confirm_placement(
    decision: PlacementDecision, partition: str, gres: str | None
) -> dict[str, Any]:
    """
    Checks where Slurm actually placed the job against the decision.

    Args:
        decision (`PlacementDecision`): The decision the job was submitted with.
        partition (`str`): The partition Slurm reports for the job.
        gres (`str | None`): The GPUs Slurm reports for the allocation, as GRES
            (`gpu:h200:8`) or allocated TRES (`cpu=8,gres/gpu=8,gres/gpu:h200=8`), or
            `None` if not reported.

    Returns:
        `dict`: The actual placement record: `partition`, `placed` (`False` while a
        pending job still shows the submitted list), `gpu_type` (the observed GPU
        type, or `None` when unreported or untyped) and `consistent`. `consistent` is
        `False` when a partition was not submitted, a GPU-type decision sees no GPUs,
        or the observed type differs from the decision's; the caller must surface
        that rather than accept it.

    Raises:
        [`partition_discovery.DiscoveryUnavailableError`]: If `gres` is unparseable.
            The message never contains the value.
    """
    types, gpus = _observed_gpus(gres or "")
    observed_type = next(iter(types)) if len(types) == 1 else None
    submitted = {c.partition: c for c in decision.submitted}
    reported = partition.split(",")
    placed = len(reported) == 1
    if not set(reported) <= set(submitted):
        consistent = False
    elif not placed:
        # A pending native job still shows the submitted list; nothing is placed yet.
        consistent = True
    else:
        candidate = submitted[partition]
        if candidate.gres_type is None:
            consistent = True
        elif not gpus:
            # A typed decision must see GPUs; no report is unknown, never confirmation.
            consistent = False
        else:
            # A constraint-enforced type runs on untyped GRES; a typed one must match.
            allowed = {candidate.gres_type} | ({None} if candidate.constraint else set())
            consistent = types <= allowed
    return {
        "partition": partition,
        "placed": placed,
        "gpu_type": observed_type,
        "consistent": consistent,
    }
