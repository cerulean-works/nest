"""
Choosing the GPU type a call requires when `@nest.remote` names none.

GPU type names belong to an HPC Platform's operator inventory (see [`gpu_types`]),
so, like partitions, they are best chosen per Platform from the command line rather
than in code. [`gpu_type_selection.resolve_gpu_type_choice`] decides, in this order:

1. `gpu_type=` of `@nest.remote` (or [`remote.Resources`]): a hard requirement for
   a function that only runs on that hardware, always sent as given.
2. `NEST_GPU_TYPE`, for every call of the process.
3. The choice saved with `nest gpu-types use` for the call's Platform (the one the
   Controller reports in `GetCapabilities`), on this Nest and for this account.
   A choice saved for another Platform never applies.
4. Nothing: an untyped GPU request (`--gpus-per-node=<n>`), exactly as before GPU
   types were selectable, so the request (and its digest) is unchanged.

A type, whichever step chose it, is a strict constraint, never a preference. It is
sent only to a Controller whose `GetCapabilities` lists
[`gpu_types.PROTOCOL_CAPABILITY`] (`gpu_type/v1`); with any other Controller the
call is refused before anything is sent ([`errors.UnsupportedFeatureError`]), never
run on untyped GPUs instead. That Controller still decides: it validates the type
against its operator's capability inventory and the Project's grants for the call's
partition and refuses, never substitutes, what it cannot enforce.

Saved choices live in `gpu-types.json` beside `NEST_PREFERENCES_FILE` (by default
`~/.config/nest/gpu-types.json`), readable only by their owner, keyed exactly like
saved partitions (see [`partition_selection`]).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import grpc

from .config import ClientConfig
from .gpu_types import parse_gpu_type
from .partition_selection import LIST_TIMEOUT, ChoiceStore, choices_file, saved_choice
from .proto import execution_pb2, execution_pb2_grpc

GPU_TYPES_KIND = "nest-gpu-types"
GPU_TYPES_VERSION = 1
GPU_TYPES_FILE = "gpu-types.json"

SOURCES = ("explicit", "NEST_GPU_TYPE", "saved", "untyped")
"""Where [`gpu_type_selection.GpuTypeChoice.source`] says the type came from."""


@dataclass(frozen=True)
class GpuTypeChoice:
    """
    The GPU type a call requires.

    Attributes:
        gpu_type (`str | None`): The type sent, or `None` for untyped GPUs (nothing
            is sent).
        source (`str`): One of [`gpu_type_selection.SOURCES`].
        platform (`str | None`): The Platform a saved choice was looked up for,
            when the Controller was asked.
    """

    gpu_type: str | None
    source: str
    platform: str | None = None


class GpuTypeStore(ChoiceStore):
    """The saved GPU type choices (`nest gpu-types use`); see `ChoiceStore`."""

    KIND = GPU_TYPES_KIND
    VERSION = GPU_TYPES_VERSION
    ITEMS = "gpu_types"
    FIELD = "gpu_type"
    WHAT = "GPU type"

    @staticmethod
    def check(value: str) -> str:
        gpu_type = parse_gpu_type(value)
        if gpu_type is None:  # Only for None, which a saved record never holds.
            raise ValueError("A GPU type is required")
        return gpu_type


def store_for(config: ClientConfig) -> GpuTypeStore | None:
    """The GPU type choices file of `config` (beside its preferences file), or `None`."""
    path = choices_file(config, GPU_TYPES_FILE)
    return GpuTypeStore(path) if path else None


def resolve_gpu_type_choice(
    config: ClientConfig,
    explicit: str | None,
    user_id: object,
    platform: Callable[[], str],
) -> GpuTypeChoice:
    """
    Decides the GPU type of a call; see the module documentation.

    Args:
        config ([`config.ClientConfig`]): The client settings (`NEST_GPU_TYPE`).
        explicit (`str | None`): The call's own `gpu_type=`, if any.
        user_id (`object`): The signed-in Nest User, keying the saved choice;
            `None` without a session.
        platform (`Callable[[], str]`): Asks the Controller which Platform it runs
            calls on (empty when it does not say). Called only when this account
            has a saved choice on this Nest, so a call without one makes no extra
            RPC.

    Returns:
        [`gpu_type_selection.GpuTypeChoice`]: The type to send, if any.
    """
    if explicit:
        return GpuTypeChoice(explicit, "explicit")
    if config.gpu_type:
        return GpuTypeChoice(config.gpu_type, "NEST_GPU_TYPE")
    if config.service_identity:
        # A CI service principal is not a User: it has no saved choice.
        return GpuTypeChoice(None, "untyped")
    chosen, slug = saved_choice(config, store_for(config), user_id, platform)
    if chosen is None:
        return GpuTypeChoice(None, "untyped", slug)
    return GpuTypeChoice(chosen, "saved", slug)


def how_to_change(choice: GpuTypeChoice) -> str:
    """How a person changes a GPU type that did not come from the call itself."""
    if choice.source == "NEST_GPU_TYPE":
        return "It came from NEST_GPU_TYPE; unset it or set another type."
    if choice.source == "saved":
        return (
            f"It is your saved choice for Platform {choice.platform!r}; change it with "
            "`nest gpu-types use <TYPE>` or `nest gpu-types forget`."
        )
    return ""


# Command line ---------------------------------------------------------------------


@dataclass(frozen=True)
class ListedGpuType:
    """A pair `ListGpuTypes` returned; see `execution_pb2.GpuTypeInfo`."""

    gpu_type: str
    partition: str
    default_partition: bool
    architecture: str
    max_gpus_per_node: int
    max_gpus_per_project: int | None
    max_gpus: int | None
    project_gpus_in_use: int
    project_gpus_counted: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "gpu_type": self.gpu_type,
            "partition": self.partition,
            "default_partition": self.default_partition,
            "architecture": self.architecture,
            "max_gpus_per_node": self.max_gpus_per_node,
            "max_gpus_per_project": self.max_gpus_per_project,
            "max_gpus": self.max_gpus,
            "project_gpus_in_use": self.project_gpus_in_use,
            "project_gpus_counted": self.project_gpus_counted,
        }


@dataclass(frozen=True)
class GpuTypeListing:
    """`ListGpuTypes`: the inventory's version, whether it is stale, and the pairs."""

    platform: str
    inventory_version: int
    inventory_stale: bool
    gpu_types: tuple[ListedGpuType, ...]


def list_gpu_types(channel: grpc.Channel, metadata: Any) -> GpuTypeListing | None:
    """
    The GPU types the Project in `metadata` may require on the Controller's
    Platform, or `None` when the Controller cannot list them (`UNIMPLEMENTED`: it
    predates `ListGpuTypes`; `FAILED_PRECONDITION`: it has no inventory or no
    Execution Registry).

    Raises:
        `grpc.RpcError`: For any other refusal, such as `NOT_FOUND`.
    """
    stub = execution_pb2_grpc.ExecutionServiceStub(channel)
    try:
        reply = stub.ListGpuTypes(
            execution_pb2.ListGpuTypesRequest(), timeout=LIST_TIMEOUT, metadata=metadata
        )
    except grpc.RpcError as exc:
        code = cast(grpc.Call, exc).code()
        if code in (grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.FAILED_PRECONDITION):
            return None
        raise
    return GpuTypeListing(
        platform=reply.platform,
        inventory_version=reply.inventory_version,
        inventory_stale=reply.inventory_stale,
        gpu_types=tuple(
            ListedGpuType(
                gpu_type=g.gpu_type,
                partition=g.partition,
                default_partition=g.default_partition,
                architecture=g.architecture,
                max_gpus_per_node=g.max_gpus_per_node,
                max_gpus_per_project=g.max_gpus_per_project or None,
                max_gpus=g.max_gpus or None,
                project_gpus_in_use=g.project_gpus_in_use,
                # A Controller before field 9 counts only attributed GPUs.
                project_gpus_counted=max(g.project_gpus_counted, g.project_gpus_in_use),
            )
            for g in reply.gpu_types
        ),
    )
