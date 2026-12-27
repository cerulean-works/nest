"""
What a caller sees of a run's packages on a Platform whose compute nodes have no network
(#435 Phase 2): how far the download is, and the notice that a working environment
couldn't be built again.

Shared by the Controller, which fills in the messages, and the SDK and CLI, which show
them. Package names come from a user's `uv.lock`. They are part of a run's output
(`artifact.read_sensitive`), so [`package_status.rebuild_notice`] leaves them out unless
its caller asks for them.
"""

from __future__ import annotations

import os
import re
import threading
import time
import warnings
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.protobuf.message import DecodeError

from ._logging import get_logger
from .proto import execution_pb2

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from .admission import RegistryAdmission
    from .db.executions import Attempt
    from .db.packages import EnvironmentSelection, PackageDownload

__all__ = [
    "REBUILD_NOTICE_METADATA",
    "EnvironmentRebuildWarning",
    "active_downloads",
    "download_message",
    "download_text",
    "in_time",
    "notice_text",
    "read_notice",
    "read_rebuild_notice",
    "read_selections",
    "rebuild_notice",
    "shortened",
    "valid_names",
    "warn_rebuild",
]

logger = get_logger(__name__)

REBUILD_NOTICE_METADATA = "nest-rebuild-notice-bin"
"""Trailing metadata of a blocking call: a serialized `RebuildNotice`, shortened."""

MAX_SHOWN_NAMES = 20
"""Most names in metadata and in the SDK's warning."""

_MAX_METADATA_NAME_BYTES = 2048
"""Of all names together: gRPC refuses replies with more than 8 KiB of metadata."""

_MAX_METADATA_BYTES = 4096

NOTICE_SECONDS = 2.0
"""Longest a blocking call's finished result waits for its notice."""

_NOTICE_READS = threading.BoundedSemaphore(4)
"""So that reads that hang hold no more of the pool's connections than this."""

# A normalized package name, as `wheel_selection` checks it. Names are checked again here,
# so nothing else from the database or the network reaches a terminal.
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_MAX_NAME = 200


def valid_names(names: Iterable[str]) -> list[str]:
    """The distinct normalized package names among `names`, sorted."""
    return sorted({n for n in names if len(n) <= _MAX_NAME and _NAME.fullmatch(n)})


# For the Controller --------------------------------------------------------------------


def active_downloads(
    admission: RegistryAdmission, attempts: Iterable[Attempt], *, project_id: Any
) -> Mapping[int, PackageDownload]:
    """
    The downloads that `attempts` wait for, by attempt ID, in one query. Nothing is read
    on a Platform without a wheel store, or when none of them can wait.
    """
    if admission.profile.wheel_store is None:
        return {}
    waiting = [a.id for a in attempts if a.status == "submitting" and a.sbatch_fence == "armed"]
    if not waiting:
        return {}
    from .db.packages import PackageRegistry

    return PackageRegistry(admission.registry.database).active_downloads(
        waiting, project_id=project_id
    )


def download_message(download: PackageDownload) -> execution_pb2.PackageDownload:
    """An active download, as `ExecutionStatus.package_download`."""
    return execution_pb2.PackageDownload(
        phase=download.phase,
        files=download.files,
        files_done=download.files_done,
        bytes=download.bytes,
        bytes_done=download.bytes_done,
    )


def rebuild_notice(
    selection: EnvironmentSelection | None, *, names: bool = False
) -> execution_pb2.RebuildNotice | None:
    """
    The notice for a run whose environment couldn't be built again, or `None`.

    Args:
        selection ([`db.packages.EnvironmentSelection`] or `None`): The result linked to
            the run's attempt.
        names (`bool`): Whether the caller may read the run's output, decided for this
            answer. Otherwise the notice only says how many packages there are.
    """
    if selection is None or selection.result != "refused":
        return None
    found = {refusal.name for refusal in selection.refusals}
    return execution_pb2.RebuildNotice(
        environment_id=selection.environment_id,
        packages=len(found),
        names=valid_names(found) if names else (),
    )


def read_rebuild_notice(
    admission: RegistryAdmission, record: Mapping[str, Any], *, names: bool = False
) -> execution_pb2.RebuildNotice | None:
    """
    The notice for the latest attempt of an authorized `record`
    ([`db.ExecutionRegistry.execution_owner`]), read within its Project. `None` without
    a read on a Platform without a wheel store.

    Args:
        names (`bool`): As for [`package_status.rebuild_notice`]. Decide it with the rule
            for the run's output, never with `run.read` alone.
    """
    attempt_id = record.get("attempt_id")
    if attempt_id is None:
        return None
    found = read_selections(admission, record["execution_id"], project_id=record["project_id"])
    return rebuild_notice(found.get(attempt_id), names=names)


def read_selections(
    admission: RegistryAdmission, execution_id: str, *, project_id: Any
) -> Mapping[int, EnvironmentSelection]:
    """The results linked to an authorized execution's attempts, by attempt ID. **They have
    the package names**: show them through [`package_status.rebuild_notice`]. Nothing is
    read on a Platform without a wheel store."""
    if admission.profile.wheel_store is None:
        return {}
    from .db.packages import PackageRegistry

    return PackageRegistry(admission.registry.database).selections(
        execution_id, project_id=project_id
    )


def in_time[T](read: Callable[[], T | None], seconds: float = NOTICE_SECONDS) -> T | None:
    """
    What `read` returns, or `None` once `seconds` are over or if it fails. It runs on a
    thread of its own, because nothing else ends the wait for a database that hangs.
    """
    until = time.monotonic() + seconds
    if not _NOTICE_READS.acquire(timeout=seconds):
        logger.warning("A notice was left out: too many reads hang")
        return None
    found: list[T | None] = []

    def work() -> None:
        try:
            found.append(read())
        except Exception:
            logger.exception("A notice could not be read")
            found.append(None)
        finally:
            _NOTICE_READS.release()

    thread = threading.Thread(target=work, name="nest-notice-read", daemon=True)
    try:
        thread.start()
    except RuntimeError:  # No thread can start, for example at the end of the process.
        _NOTICE_READS.release()
        return None
    thread.join(max(0.0, until - time.monotonic()))
    if not found:
        logger.warning("A notice was left out: its read took longer than %g s", seconds)
        return None
    return found[0]


def shortened(notice: execution_pb2.RebuildNotice) -> execution_pb2.RebuildNotice:
    """`notice` as it fits in a blocking call's metadata: the total stays."""
    kept: list[str] = []
    size = 0
    for name in notice.names[:MAX_SHOWN_NAMES]:
        size += len(name)
        if size > _MAX_METADATA_NAME_BYTES:
            break
        kept.append(name)
    return execution_pb2.RebuildNotice(
        environment_id=notice.environment_id, packages=notice.packages, names=kept
    )


# For the SDK and CLI -------------------------------------------------------------------


def read_notice(metadata: Iterable[tuple[str, Any]] | None) -> execution_pb2.RebuildNotice | None:
    """The notice in a call's trailing metadata. `None` when there is none, or for
    anything a Controller wouldn't send: a notice never makes a call fail."""
    for key, value in metadata or ():
        if key != REBUILD_NOTICE_METADATA:
            continue
        if not isinstance(value, bytes) or len(value) > _MAX_METADATA_BYTES:
            return None
        try:
            notice = execution_pb2.RebuildNotice.FromString(value)
        except DecodeError:
            logger.debug("Malformed notice in the trailing metadata")
            return None
        return notice if notice.packages > 0 else None
    return None


class EnvironmentRebuildWarning(UserWarning):
    """The environment of a run works, but can't be built again on its Platform."""


_MAX_WARNED = 1000
_warned: OrderedDict[str, None] = OrderedDict()
_warned_lock = threading.Lock()


def warn_rebuild(notice: execution_pb2.RebuildNotice | None, execution_id: str | None) -> None:
    """
    Shows a notice as an [`package_status.EnvironmentRebuildWarning`] that points at the
    caller's code, once per environment in this process (for the last 1,000 of them).

    Never raises, because the run's result would be lost otherwise: with a filter that
    makes it an error, or a `warnings.showwarning` that fails, it is logged.
    """
    if notice is None:
        return
    with _warned_lock:
        if notice.environment_id in _warned:
            return
        _warned[notice.environment_id] = None
        if len(_warned) > _MAX_WARNED:
            _warned.popitem(last=False)
    text = notice_text(notice, limit=MAX_SHOWN_NAMES, execution_id=execution_id or "")
    try:
        warnings.warn(
            text,
            EnvironmentRebuildWarning,
            # With the separator: not a caller's `nest_project` directory beside it.
            skip_file_prefixes=(f"{Path(__file__).parent}{os.sep}",),
        )
    except EnvironmentRebuildWarning:
        logger.warning("%s", text)
    except Exception:
        logger.exception("%s", text)


def _amount(count: int) -> str:
    """`312 MB`, `1.2 GB`: decimal units, as package indexes give sizes."""
    if count < 1_000_000:
        return f"{count // 1000} kB"
    if count < 999_500_000:
        return f"{count / 1e6:.0f} MB"
    return f"{count / 1e9:.1f} GB"


def download_text(download: execution_pb2.PackageDownload) -> str:
    """A package download as a short phrase, such as `Downloading packages (312 MB of
    1.2 GB)`, or with the number of files when the total size is unknown. A phase that
    only a newer Controller knows is never called a download."""
    if download.phase not in ("waiting", "downloading", "checking"):
        return "Preparing packages"
    if download.phase == "waiting" or not download.HasField("files"):
        return "Waiting to download packages"
    if download.HasField("bytes"):
        done = f"{_amount(download.bytes_done)} of {_amount(download.bytes)}"
    else:
        done = f"{download.files_done} of {download.files} files"
    return f"Downloading packages ({done})"


def notice_text(
    notice: execution_pb2.RebuildNotice, *, limit: int | None = None, execution_id: str = ""
) -> str:
    """
    The notice as a sentence.

    Args:
        limit (`int`, *optional*): Most names to show.
        execution_id (`str`, *optional*): Names the command that shows every name, when
            some are left out.
    """
    start = "This environment works, but it can't be rebuilt on this Platform: "
    names = valid_names(notice.names)
    total = max(notice.packages, len(names))
    shown = names[:limit]
    rest = total - len(shown)
    if not shown:
        what = "1 package has" if total == 1 else f"{total} packages have"
        text = f"{start}{what} no usable wheel."
        if not notice.names:
            text += " Only the run's submitter and the Project's Owners and Admins can see " + (
                "its name." if total == 1 else "their names."
            )
        return text
    if not rest:
        return f"{start}{', '.join(shown)} {'has' if total == 1 else 'have'} no usable wheel."
    text = f"{start}{', '.join(shown)} and {rest} more have no usable wheel."
    if execution_id:
        text += f" `nest execution status {execution_id}` shows all names."
    return text
