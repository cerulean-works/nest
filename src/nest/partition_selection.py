"""
Choosing the Slurm partition a call runs on when `@nest.remote` names none.

Partition names belong to an HPC Platform (`16gpus` on one cluster means nothing on
another), so they are best chosen per Platform from the command line rather than in
code. [`partition_selection.resolve_partition`] decides, in this order:

1. `partition=` of `@nest.remote` (or [`remote.Resources`]): an explicit override
   for a function that needs specific hardware, always sent as given.
2. `NEST_PARTITION`, for every call of the process.
3. The choice saved with `nest partitions use` for the call's Platform (the one the
   Controller reports in `GetCapabilities`), on this Nest and for this account.
   A choice saved for another Platform never applies.
4. Nothing: the Platform's default partition. No partition is sent, exactly as
   before partitions were selectable, so the request (and its digest) is unchanged.

The Controller still decides: a partition the Platform does not list, or that the
Project's Slurm account is not entitled to, is refused and never replaced with
another one, whichever step chose it.

`auto` (see [`config.AUTO_PARTITION`]) asks the Controller to place the call itself.
It may be chosen at any step, but it is sent only to a Controller whose
`GetCapabilities` lists `partition_auto`; anywhere else the call is refused before
anything is sent ([`errors.UnsupportedFeatureError`]), never run on the default
partition instead. The Controller then places it only when the operator enabled
automatic placement for the Project's Slurm account (see
[`partition_discovery`]).

Saved choices live in `partitions.json` beside `NEST_PREFERENCES_FILE` (by default
`~/.config/nest/partitions.json`), readable only by their owner. They hold no
secret: only the sign-in origin (or, for a Controller without sign-in, its
address), the Nest User ID, the Platform slug and the partition name.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import grpc

from ._logging import get_logger
from .config import AUTO_PARTITION, ClientConfig, check_call_partition
from .project_selection import read_private_json, write_private_json
from .proto import execution_pb2, execution_pb2_grpc

logger = get_logger("nest.partition_selection")

PARTITIONS_KIND = "nest-partitions"
PARTITIONS_VERSION = 1
PARTITIONS_FILE = "partitions.json"
LIST_TIMEOUT = 30.0
"""Seconds `nest partitions` waits for `GetCapabilities` or `ListPartitions`."""

SOURCES = ("explicit", "NEST_PARTITION", "saved", "platform default")
"""Where [`partition_selection.PartitionChoice.source`] says the partition came from."""


@dataclass(frozen=True)
class PartitionChoice:
    """
    The partition a call runs on.

    Attributes:
        partition (`str | None`): The partition sent, or `None` for the Platform's
            default (nothing is sent).
        source (`str`): One of [`partition_selection.SOURCES`].
        platform (`str | None`): The Platform a saved choice was looked up for,
            when the Controller was asked.
    """

    partition: str | None
    source: str
    platform: str | None = None


@dataclass(frozen=True)
class PartitionKey:
    """Whose choice, on which Nest and Platform: a choice applies only to the same three."""

    origin: str
    user_id: str
    platform: str


def origin_of(config: ClientConfig) -> str:
    """The Nest a choice belongs to: its sign-in origin, else the Controller's address."""
    return config.auth_url or f"controller:{config.address.lower()}"


def partition_key(config: ClientConfig, user_id: object, platform: str) -> PartitionKey:
    """The key of a choice for this account on `platform` of this Nest."""
    return PartitionKey(origin_of(config), str(user_id) if user_id else "", platform)


class ChoiceStore:
    """
    Per-Platform choices of one kind, one per [`partition_selection.PartitionKey`],
    in a JSON file written atomically with mode `0600` in a `0700` directory. An
    unreadable or foreign file is treated as empty and replaced on the next save.
    Subclasses name the file's `KIND`, the list key `ITEMS`, the record field
    `FIELD` and the value check.

    Args:
        path (`str`): Absolute path of the file.
    """

    KIND = ""
    VERSION = 1
    ITEMS = ""
    FIELD = ""
    WHAT = "choice"

    def __init__(self, path: str):
        self.path = path

    @staticmethod
    def check(value: str) -> str:
        """Returns `value` when it is a valid choice; raises `ValueError` otherwise."""
        raise NotImplementedError

    def _records(self) -> list[dict[str, Any]]:
        data = read_private_json(self.path)
        if (
            not isinstance(data, dict)
            or data.get("kind") != self.KIND
            or data.get("version") != self.VERSION
            or not isinstance(data.get(self.ITEMS), list)
        ):
            return []
        return [
            record
            for record in data[self.ITEMS]
            if isinstance(record, dict)
            and all(
                isinstance(record.get(k), str)
                for k in ("origin", "user_id", "platform", self.FIELD)
            )
        ]

    @staticmethod
    def _matches(record: dict[str, Any], key: PartitionKey) -> bool:
        return (
            record["origin"] == key.origin
            and record["user_id"] == key.user_id
            and record["platform"] == key.platform
        )

    def get(self, key: PartitionKey) -> str | None:
        """The saved value for `key`, or `None`. A malformed value is ignored."""
        for record in self._records():
            if self._matches(record, key):
                try:
                    return self.check(record[self.FIELD])
                except ValueError:
                    logger.warning("Ignoring a malformed saved %s", self.WHAT)
                    return None
        return None

    def saved_for(self, origin: str, user_id: str) -> dict[str, str]:
        """Every saved choice of this account on this Nest, by Platform."""
        return {
            r["platform"]: r[self.FIELD]
            for r in self._records()
            if r["origin"] == origin and r["user_id"] == user_id
        }

    def set(self, key: PartitionKey, value: str) -> None:
        """Saves `value` for `key`, replacing only that key's choice."""
        self.check(value)
        records = [r for r in self._records() if not self._matches(r, key)]
        records.append(
            {
                "origin": key.origin,
                "user_id": key.user_id,
                "platform": key.platform,
                self.FIELD: value,
                "saved_at": datetime.now(UTC).isoformat(),
            }
        )
        self._write(records)

    def remove(self, key: PartitionKey) -> bool:
        """Forgets `key`'s choice. Returns whether there was one."""
        records = self._records()
        kept = [r for r in records if not self._matches(r, key)]
        if len(kept) == len(records):
            return False
        self._write(kept)
        return True

    def _write(self, records: list[dict[str, Any]]) -> None:
        write_private_json(
            self.path, {"kind": self.KIND, "version": self.VERSION, self.ITEMS: records}
        )


class PartitionStore(ChoiceStore):
    """The saved partition choices (`nest partitions use`); see `ChoiceStore`."""

    KIND = PARTITIONS_KIND
    VERSION = PARTITIONS_VERSION
    ITEMS = "partitions"
    FIELD = "partition"
    WHAT = "partition"

    @staticmethod
    def check(value: str) -> str:
        return check_call_partition(value)


def choices_file(config: ClientConfig, name: str) -> str | None:
    """The path of choices file `name` beside `config`'s preferences file, or `None`."""
    if not config.preferences_file:
        return None
    return os.path.join(os.path.dirname(config.preferences_file), name)


def store_for(config: ClientConfig) -> PartitionStore | None:
    """The partition choices file of `config` (beside its preferences file), or `None`."""
    path = choices_file(config, PARTITIONS_FILE)
    return PartitionStore(path) if path else None


def saved_choice(
    config: ClientConfig,
    store: ChoiceStore | None,
    user_id: object,
    platform: Callable[[], str],
) -> tuple[str | None, str | None]:
    """
    This account's saved choice in `store` for the Controller's Platform:
    `(value, platform)`. `platform()` is called only when the account saved any
    choice on this Nest; `(None, None)` when it has none or the Controller names no
    Platform, `(None, slug)` when none is saved for that Platform.
    """
    if store is None:
        return None, None
    if not store.saved_for(origin_of(config), str(user_id) if user_id else ""):
        return None, None
    slug = platform()
    if not slug:
        logger.warning(
            "The Controller does not report its Platform, so no saved %s applies", store.WHAT
        )
        return None, None
    return store.get(partition_key(config, user_id, slug)), slug


def resolve_partition(
    config: ClientConfig,
    explicit: str | None,
    user_id: object,
    platform: Callable[[], str],
) -> PartitionChoice:
    """
    Decides the partition of a call; see the module documentation.

    Args:
        config ([`config.ClientConfig`]): The client settings (`NEST_PARTITION`).
        explicit (`str | None`): The call's own `partition=`, if any.
        user_id (`object`): The signed-in Nest User, keying the saved choice;
            `None` without a session.
        platform (`Callable[[], str]`): Asks the Controller which Platform it runs
            calls on (empty when it does not say). Called only when this account
            has a saved choice on this Nest, so a call without one makes no extra
            RPC.

    Returns:
        [`partition_selection.PartitionChoice`]: The partition to send, if any.
    """
    if explicit:
        return PartitionChoice(explicit, "explicit")
    if config.partition:
        if config.service_identity:
            # Sent as given: the Controller refuses any partition from a service
            # principal (partition_not_permitted), never runs it elsewhere. Say
            # where it came from, since that refusal cannot.
            logger.warning(
                "NEST_PARTITION is set, but a CI service principal cannot select a "
                "partition, so the Controller will refuse the call; unset NEST_PARTITION"
            )
        return PartitionChoice(config.partition, "NEST_PARTITION")
    if config.service_identity:
        # A CI service principal is not a User: it has no saved choice, and always
        # runs on the Platform's default partition.
        return PartitionChoice(None, "platform default")
    chosen, slug = saved_choice(config, store_for(config), user_id, platform)
    if chosen is None:
        return PartitionChoice(None, "platform default", slug)
    return PartitionChoice(chosen, "saved", slug)


def how_to_change(choice: PartitionChoice) -> str:
    """How a person changes a partition that did not come from the call itself."""
    if choice.source == "NEST_PARTITION":
        return "It came from NEST_PARTITION; unset it or set another partition."
    if choice.source == "saved":
        return (
            f"It is your saved choice for Platform {choice.platform!r}; change it with "
            "`nest partitions use <NAME>` or `nest partitions forget`."
        )
    return ""


def is_auto(partition: str | None) -> bool:
    """Whether `partition` asks the Controller to place the call itself."""
    return partition == AUTO_PARTITION


# Command line ---------------------------------------------------------------------


@dataclass(frozen=True)
class ListedPartition:
    """A partition `ListPartitions` returned; see `execution_pb2.PartitionInfo`."""

    name: str
    is_default: bool
    entitled: bool
    cpus_per_node: int | None
    max_gpus: int | None
    max_nodes: int | None
    max_time: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "is_default": self.is_default,
            "entitled": self.entitled,
            "cpus_per_node": self.cpus_per_node,
            "max_gpus": self.max_gpus,
            "max_nodes": self.max_nodes,
            "max_time": self.max_time,
        }


def controller_capabilities(channel: grpc.Channel, metadata: Any) -> tuple[str, frozenset[str]]:
    """
    The Controller's `GetCapabilities`: the Platform it runs calls on (empty when it
    does not say: it predates this, or does not admit through the Execution
    Registry, so it cannot select a partition) and the request features it honors.
    Both empty for a Controller that answers `UNIMPLEMENTED`.

    Raises:
        `grpc.RpcError`: For a refusal other than `UNIMPLEMENTED`.
    """
    stub = execution_pb2_grpc.ExecutionServiceStub(channel)
    try:
        reply = stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=LIST_TIMEOUT, metadata=metadata
        )
    except grpc.RpcError as exc:
        if cast(grpc.Call, exc).code() == grpc.StatusCode.UNIMPLEMENTED:
            return "", frozenset()
        raise
    return reply.platform, frozenset(reply.features)


def controller_platform(channel: grpc.Channel, metadata: Any) -> str:
    """The Platform of [`partition_selection.controller_capabilities`]."""
    return controller_capabilities(channel, metadata)[0]


def list_partitions(
    channel: grpc.Channel, metadata: Any
) -> tuple[str, list[ListedPartition]] | None:
    """
    The partitions a call may select on the Controller's Platform, for the Project
    in `metadata`: `(platform, partitions)`, or `None` when the Controller cannot
    list them (`UNIMPLEMENTED`: it predates `ListPartitions`; `FAILED_PRECONDITION`:
    it has no Execution Registry, so calls cannot select a partition there).

    Raises:
        `grpc.RpcError`: For any other refusal, such as `NOT_FOUND`.
    """
    stub = execution_pb2_grpc.ExecutionServiceStub(channel)
    try:
        reply = stub.ListPartitions(
            execution_pb2.ListPartitionsRequest(), timeout=LIST_TIMEOUT, metadata=metadata
        )
    except grpc.RpcError as exc:
        code = cast(grpc.Call, exc).code()
        if code in (grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.FAILED_PRECONDITION):
            return None
        raise
    return reply.platform, [
        ListedPartition(
            name=p.name,
            is_default=p.is_default,
            entitled=p.entitled,
            cpus_per_node=p.cpus_per_node or None,
            max_gpus=p.max_gpus or None,
            max_nodes=p.max_nodes or None,
            max_time=p.max_time or None,
        )
        for p in reply.partitions
    ]
