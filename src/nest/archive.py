"""
The run archive (#392 a, b; #431 Phase 1): log excerpts in the database and a
verified copy of each final run's logs and result in an archive store.

Off by default (`NEST_ARCHIVE_BACKEND=none`): nothing here runs and every read
goes to the cluster, as before. With a backend configured:

- One [`archive.RunArchiver`] per Controller archives its served Platform's
  final Mode A attempts (succeeded, failed or cancelled, with a Slurm job),
  newest first, a batch per interval, through the same backend and SSH
  transport as the Controller's other reads. For each log stream (the
  function's output, per rank for a distributed call; the worker log; the
  environment build log) it keeps an excerpt of at most 64 KiB in the database
  (the whole file, or its first and last 32 KiB, masked), uploads the stream as segments, verifies each against
  the store, then writes and verifies the stream's manifest. A stream longer
  than [`archive.MAX_STREAM_BYTES`] (256 MiB) keeps its first and last halves
  and records the gap in its manifest. The result (`output.pkl`) is archived
  whole, when the attempt left one, and so is the attempt's source archive
  (`source.tar.gz`), for reproducibility. `input.pkl` is never archived: it may
  hold user data. A failure is retried with backoff and, after the last try, the
  attempt is `failed` and logged as `archive_failed`.
- Reads ([`archive.ArchiveReader`]) fall back to the archive, then the excerpt,
  only when the cluster file is missing. They follow the same per-stream access
  rules as cluster reads, run after the same checks, and are audited with their
  `source`.

No cluster file is ever deleted here (that is the sweep of Phase 2), nothing
archived ever expires (maintainer decision 3 on #431), and large bytes never go
into PostgreSQL. The local backend
([`archive.LocalArchiveStore`]) is for development and tests: it is not a
durable deployment archive.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import IO, TYPE_CHECKING, Any, Protocol
from uuid import UUID

from ._logging import get_logger, redact
from .admission import REMOTE_APPLICATION_ERROR
from .db.archive import ArchivedObject, ArchiveIndex, ArchiveJob, LogExcerpt
from .db.connection import DatabaseError
from .errors import InfrastructureError
from .outcome import WORKER_PROTOCOL, separates_output
from .source import ARCHIVE_FILE as SOURCE_FILE

if TYPE_CHECKING:
    from .backends.slurm import LogWindow, SlurmBackend

__all__ = [
    "ARCHIVE_BACKENDS",
    "EXCERPT_BYTES",
    "MAX_STREAM_BYTES",
    "ArchiveError",
    "ArchiveReader",
    "ArchiveStore",
    "LocalArchiveStore",
    "ObjectInfo",
    "RunArchiver",
    "make_excerpt",
]

logger = get_logger("nest.archive")

ARCHIVE_BACKENDS = ("none", "local")
"""`NEST_ARCHIVE_BACKEND` values: `none` (the default: no archive) and `local`."""

EXCERPT_BYTES = 64 * 1024
"""Most bytes of one stream's excerpt in the database (maintainer decision 4 on
#431): a file up to this size whole, a longer one's first and last halves."""

MAX_STREAM_BYTES = 256 * 1024 * 1024
"""Most bytes of one stream the archive keeps (maintainer decision 4 on #431): its
first half and its last half (the tail of the file as it ended), with the gap
between them recorded in the stream's manifest."""

SEGMENT_BYTES = 4 * 1024 * 1024
"""Most bytes of one archived log object. A stream is stored as segments of at
most this size, so every read can check a whole segment's sha256 at bounded
cost."""

MAX_ARCHIVED_RANKS = 1024
"""Most ranks of one distributed call whose output is archived."""

MAX_TRIES = 10
"""Tries of one attempt before it is `failed`."""

MAX_BACKOFF = timedelta(hours=1)
"""The longest wait between two tries of one attempt."""

_SPOOL_BYTES = 8 * 1024 * 1024
_KEY_SEGMENT = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*"
_KEY = re.compile(rf"{_KEY_SEGMENT}(/{_KEY_SEGMENT})*")


class ArchiveError(Exception):
    """The archive store could not write, verify or read an object."""


@dataclass(frozen=True)
class ObjectInfo:
    """An object's key, and its size and sha256 (hex) as the store reports them."""

    key: str
    size: int
    sha256: str


class ArchiveStore(Protocol):
    """
    Where archived objects live. Keys are relative paths of IDs only
    (`runs/<project>/<execution>/<attempt>/...`, `builds/<platform>/<lock>/<build>/...`);
    an object, once written, is never changed.
    """

    def put(self, key: str, data: IO[bytes], *, size: int, sha256: str) -> ObjectInfo:
        """Writes `data` as `key`, refused unless it is exactly `size` bytes with `sha256`."""
        ...

    def get_range(self, key: str, offset: int, length: int) -> bytes:
        """At most `length` bytes of `key` from `offset`."""
        ...

    def head(self, key: str) -> ObjectInfo | None:
        """The stored object's size and sha256, or `None` when there is none."""
        ...

    def list_prefix(self, prefix: str) -> list[str]:
        """The keys under `prefix`, sorted."""
        ...


def check_key(key: str) -> str:
    """
    Returns `key` when it is a relative path of plain segments (letters, digits,
    `_`, `-`, `.`; none starts with `.`), at most 1,024 characters.

    Raises:
        `ValueError`: Otherwise.
    """
    if not isinstance(key, str) or len(key) > 1024 or not _KEY.fullmatch(key):
        raise ValueError("Invalid archive key")
    return key


class LocalArchiveStore:
    """
    An [`archive.ArchiveStore`] in a local directory, for development and tests.

    An object is written to a temporary file beside it, checked against its
    declared size and sha256, flushed to disk and renamed into place, so a reader
    never sees part of one. Verification ([`archive.LocalArchiveStore.head`])
    re-reads the file. Paths are never followed through a symbolic link below
    `root`.

    Args:
        root (`str`): An existing absolute directory.

    Raises:
        `ValueError`: If `root` is not an existing absolute directory.
    """

    def __init__(self, root: str):
        if not os.path.isabs(root) or not os.path.isdir(root):
            raise ValueError("The local archive directory must be an existing absolute directory")
        self.root = os.path.realpath(root)

    def _path(self, key: str) -> str:
        return os.path.join(self.root, check_key(key))

    def _check_inside(self, path: str) -> None:
        if os.path.realpath(path) != os.path.normpath(path):
            raise ArchiveError("An archive path goes through a symbolic link")

    def _make_dirs(self, directory: str) -> None:
        """Creates `directory` below the root one component at a time, never
        through a symbolic link (refused before anything is created past it)."""
        current = self.root
        for part in os.path.relpath(directory, self.root).split(os.sep):
            current = os.path.join(current, part)
            try:
                os.mkdir(current, 0o700)
            except FileExistsError:
                pass
            if os.path.islink(current) or not os.path.isdir(current):
                raise ArchiveError("An archive path goes through a symbolic link")

    def put(self, key: str, data: IO[bytes], *, size: int, sha256: str) -> ObjectInfo:
        path = self._path(key)
        directory = os.path.dirname(path)
        try:
            self._make_dirs(directory)
            self._check_inside(directory)
            existing = self.head(key)
            if existing is not None:
                if (existing.size, existing.sha256) == (size, sha256):
                    return existing
                raise ArchiveError("The archive already holds other content under this key")
            fd, temporary = tempfile.mkstemp(dir=directory, prefix=".tmp-")
            try:
                digest, written = hashlib.sha256(), 0
                with os.fdopen(fd, "wb") as out:
                    for chunk in iter(lambda: data.read(1024 * 1024), b""):
                        digest.update(chunk)
                        written += len(chunk)
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                if (written, digest.hexdigest()) != (size, sha256):
                    raise ArchiveError(
                        "The object's bytes do not match its declared size and sha256"
                    )
                os.chmod(temporary, 0o600)
                try:
                    # A link never replaces an object a concurrent writer put first.
                    os.link(temporary, path, follow_symlinks=False)
                except FileExistsError:
                    existing = self.head(key)
                    if existing is None or (existing.size, existing.sha256) != (size, sha256):
                        raise ArchiveError(
                            "The archive already holds other content under this key"
                        ) from None
            finally:
                if os.path.lexists(temporary):
                    os.unlink(temporary)
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as exc:
            raise ArchiveError(
                f"The local archive could not write an object ({exc.strerror})"
            ) from None
        return ObjectInfo(key, size, sha256)

    def _open(self, key: str) -> int | None:
        path = self._path(key)
        try:
            self._check_inside(os.path.dirname(path))
            return os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ArchiveError(
                f"The local archive could not open an object ({exc.strerror})"
            ) from None

    def get_range(self, key: str, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise ValueError("offset and length must not be negative")
        fd = self._open(key)
        if fd is None:
            raise ArchiveError("The archived object is missing")
        try:
            return os.pread(fd, length, offset)
        except OSError as exc:
            raise ArchiveError(
                f"The local archive could not read an object ({exc.strerror})"
            ) from None
        finally:
            os.close(fd)

    def head(self, key: str) -> ObjectInfo | None:
        fd = self._open(key)
        if fd is None:
            return None
        try:
            digest, size = hashlib.sha256(), 0
            with os.fdopen(fd, "rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
                    size += len(chunk)
        except OSError as exc:
            raise ArchiveError(
                f"The local archive could not read an object ({exc.strerror})"
            ) from None
        return ObjectInfo(key, size, digest.hexdigest())

    def list_prefix(self, prefix: str) -> list[str]:
        base = self._path(prefix)
        keys = []
        for directory, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(directory, d))]
            for name in files:
                if name.startswith("."):
                    continue
                keys.append(os.path.relpath(os.path.join(directory, name), self.root))
        return sorted(keys)


def _fit(text: str, limit: int, *, keep_end: bool = False) -> str:
    """`text` cut to at most `limit` bytes of UTF-8, at a character boundary."""
    data = text.encode()
    if len(data) <= limit:
        return text
    data = data[-limit:] if keep_end else data[:limit]
    return data.decode("utf-8", errors="ignore")


def _text(data: bytes) -> str:
    """`data` decoded as UTF-8 with replacement, NUL replaced too (PostgreSQL text
    cannot hold it), and masked."""
    return redact(data.decode("utf-8", errors="replace").replace("\x00", "\ufffd"))


def make_excerpt(size: int, head: bytes, tail: bytes = b"", tail_offset: int = 0) -> LogExcerpt:
    """
    A stream's excerpt of at most [`archive.EXCERPT_BYTES`], decoded as UTF-8 with
    replacement (NUL included) and masked.

    A file of at most [`archive.EXCERPT_BYTES`] is kept whole, as `head` with no
    tail, so no line is split. A longer one keeps its first half and its last
    (`tail` read from `tail_offset`), each cut to whole lines where it meets the
    part not kept, so no part of a line (or of a secret registered line by line)
    is kept. Masking or replacement can lengthen the text, so each part is cut
    again to its share after.
    """
    half = EXCERPT_BYTES // 2
    if size <= EXCERPT_BYTES:
        text = _text(head[:size])
        return LogExcerpt(size=size, head=_fit(text, EXCERPT_BYTES), tail="", tail_offset=size)
    head = head[:half]
    cut = head.rfind(b"\n")
    head = head[: cut + 1] if cut >= 0 else b""
    if len(tail) > half:
        tail_offset += len(tail) - half
        tail = tail[-half:]
    cut = tail.find(b"\n")
    skipped = cut + 1 if cut >= 0 else len(tail)
    tail, tail_offset = tail[skipped:], tail_offset + skipped
    return LogExcerpt(
        size=size,
        head=_fit(_text(head), half),
        tail=_fit(_text(tail), half, keep_end=True),
        tail_offset=min(tail_offset, size) if tail else size,
    )


@dataclass
class _Part:
    """Bytes `[offset, offset + size)` of a stream, spooled, with their sha256."""

    offset: int
    file: IO[bytes]
    size: int = 0
    digest: Any = field(default_factory=hashlib.sha256)

    def sha256(self) -> str:
        return self.digest.hexdigest()


def _tail(parts: list[_Part], length: int) -> tuple[bytes, int]:
    """The last `length` bytes of the trailing parts, which are contiguous, and
    where they start."""
    chunks: list[bytes] = []
    want, start = length, parts[-1].offset + parts[-1].size
    for part in reversed(parts):
        if want <= 0 or part.offset + part.size != start:
            break
        keep = min(want, part.size)
        part.file.seek(part.size - keep)
        chunks.append(part.file.read(keep))
        part.file.seek(0)
        want, start = want - keep, start - keep
    return b"".join(reversed(chunks)), start


@dataclass
class _Captured:
    size: int
    parts: list[_Part]
    whole_sha256: str | None
    gap: tuple[int, int] | None


class RunArchiver:
    """
    Archives one Platform's final attempts on a daemon thread. See the module
    documentation.

    Args:
        index ([`db.archive.ArchiveIndex`]): The queue and index.
        store ([`archive.ArchiveStore`]): Where objects go.
        backend ([`backends.slurm.SlurmBackend`]): The served Platform's backend,
            shared with the Controller's other reads.
        platform_id (`UUID`): The served Platform.
        interval (`float`): Seconds between batches.
        batch (`int`): Most attempts one batch archives.
        max_stream_bytes (`int`, *optional*): Most bytes kept of one stream;
            [`archive.MAX_STREAM_BYTES`] unless a test sets a smaller cap.
        lease (`float`, *optional*): Seconds a claimed attempt stays reserved for
            this archiver; defaults to an hour.
    """

    def __init__(
        self,
        index: ArchiveIndex,
        store: ArchiveStore,
        backend: SlurmBackend,
        platform_id: UUID,
        *,
        interval: float,
        batch: int,
        max_stream_bytes: int = MAX_STREAM_BYTES,
        lease: float = 3600.0,
    ):
        if interval <= 0 or batch < 1 or max_stream_bytes < 4 * EXCERPT_BYTES:
            raise ValueError("interval and batch must be positive, and the stream cap large enough")
        self.index = index
        self.store = store
        self.backend = backend
        self.platform_id = platform_id
        self.interval = interval
        self.batch = batch
        self.max_stream_bytes = max_stream_bytes
        self.lease = timedelta(seconds=lease)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nest-archive", daemon=True)

    # One batch ---------------------------------------------------------------

    def archive(self) -> int:
        """
        Runs one batch: claims due attempts and archives each, or schedules its
        retry.

        Returns:
            `int`: How many attempts were claimed.
        """
        jobs = self.index.claim(self.platform_id, limit=self.batch, lease=self.lease)
        archived = 0
        for job in jobs:
            try:
                self.archive_attempt(job)
            except (ArchiveError, DatabaseError, InfrastructureError, OSError, ValueError) as exc:
                # A database error is retried like any other, so one bad row cannot
                # hold the batch; if the database is unreachable, retry() raises and
                # the batch ends. Its message names the database, so it is not kept.
                if isinstance(exc, InfrastructureError):
                    reason = f"{type(exc).__name__}: {exc.kind}"
                elif isinstance(exc, DatabaseError):
                    reason = type(exc).__name__
                else:
                    reason = f"{type(exc).__name__}: {exc}"
                status = self.index.retry(
                    job.attempt_id,
                    reason,
                    backoff=timedelta(seconds=self.interval),
                    max_backoff=max(MAX_BACKOFF, timedelta(seconds=self.interval)),
                    max_tries=MAX_TRIES,
                )
                if status == "failed":
                    logger.error(
                        "archive_failed: run not archived after %s tries execution_id=%s "
                        "attempt=%s reason=%s",
                        MAX_TRIES,
                        job.execution_id,
                        job.attempt_number,
                        reason,
                    )
                else:
                    logger.warning(
                        "Run archive try failed execution_id=%s attempt=%s reason=%s",
                        job.execution_id,
                        job.attempt_number,
                        reason,
                    )
                continue
            if self.index.archived(job.attempt_id):
                archived += 1
        if jobs:
            pending, failed = self.index.backlog(self.platform_id)
            logger.info(
                "Run archive batch platform_id=%s claimed=%s archived=%s backlog=%s failed=%s",
                self.platform_id,
                len(jobs),
                archived,
                pending,
                failed,
            )
        return len(jobs)

    def archive_attempt(self, job: ArchiveJob) -> None:
        """Archives every stream and the result of one attempt; raises on a failure."""
        prefix = f"runs/{job.project_id}/{job.execution_id}/{job.attempt_number}"
        if separates_output(job.worker_protocol):
            ranks: Iterator[int | None] = (
                iter(range(MAX_ARCHIVED_RANKS)) if job.distributed else iter([None])
            )
            for rank in ranks:
                key = f"{prefix}/logs/output" + (f"/rank-{rank}" if rank is not None else "")
                found = self._archive_stream(
                    job,
                    "output",
                    rank,
                    key,
                    lambda offset, limit, r=rank: self.backend.read_output_window(
                        job.execution_id,
                        job.attempt_number,
                        rank=r,
                        job_id=job.slurm_job_id,
                        offset=offset,
                        limit=limit,
                    ),
                    # Ranks are numbered from 0 up: the first missing one ends them,
                    # and only a missing rank 0 is recorded.
                    record_missing=rank in (None, 0),
                )
                if not found:
                    break
        self._archive_stream(
            job,
            "worker",
            None,
            f"{prefix}/logs/worker",
            lambda offset, limit: self.backend.read_log_window(
                job.slurm_job_id, offset=offset, limit=limit
            ),
        )
        if job.build_job_id is not None and job.environment_id is not None:
            build_job = job.build_job_id
            self._archive_stream(
                job,
                "build",
                None,
                f"builds/{job.platform_id}/{job.environment_id}/{build_job}/logs/build",
                lambda offset, limit: self.backend.read_log_window(
                    build_job, offset=offset, limit=limit, job="environment"
                ),
            )
        # Only an attempt in its own directory: an older worker shares one per execution.
        if job.worker_protocol is not None and job.worker_protocol >= WORKER_PROTOCOL:
            if job.status == "succeeded" or (
                job.status == "failed" and job.error_kind == REMOTE_APPLICATION_ERROR
            ):
                self._archive_file(job, "result", "output.pkl", f"{prefix}/result/output.pkl")
            self._archive_file(job, "source", SOURCE_FILE, f"{prefix}/source/{SOURCE_FILE}")

    # Streams -----------------------------------------------------------------

    def _capture(self, read: Callable[[int, int], LogWindow | None], cap: int) -> _Captured | None:
        """
        Reads a file in bounded windows: all of it, or its first and last halves of
        `cap` when it is longer. `None` when it does not exist.

        Raises:
            [`archive.ArchiveError`]: If the file changed while it was read.
        """
        chunk = self.backend.MAX_LOG_BYTES
        first = read(0, chunk)
        if first is None:
            return None
        size = first.size
        kept = [(0, size)] if size <= cap else [(0, cap // 2), (size - (cap - cap // 2), size)]
        ranges = [
            (start, min(start + SEGMENT_BYTES, end))
            for first_byte, end in kept
            for start in range(first_byte, end, SEGMENT_BYTES)
        ] or [(0, 0)]
        whole = hashlib.sha256() if size <= cap else None
        parts: list[_Part] = []
        window: LogWindow | None = first
        try:
            for start, end in ranges:
                part = _Part(start, tempfile.SpooledTemporaryFile(_SPOOL_BYTES))  # noqa: SIM115
                parts.append(part)
                offset = start
                while offset < end:
                    if window is None or window.offset != offset:
                        window = read(offset, min(chunk, end - offset))
                    if window is None or window.size != size or not window.data:
                        raise ArchiveError("The file changed while it was archived")
                    data = window.data[: end - offset]
                    part.file.write(data)
                    part.digest.update(data)
                    if whole is not None:
                        whole.update(data)
                    part.size += len(data)
                    offset += len(data)
                    window = None
                part.file.seek(0)
        except BaseException:
            for part in parts:
                part.file.close()
            raise
        gap = (kept[0][1], kept[1][0]) if len(kept) == 2 else None
        return _Captured(size, parts, whole.hexdigest() if whole is not None else None, gap)

    def _archive_stream(
        self,
        job: ArchiveJob,
        stream: str,
        rank: int | None,
        prefix: str,
        read: Callable[[int, int], LogWindow | None],
        *,
        record_missing: bool = True,
    ) -> bool:
        """
        Keeps a stream's excerpt, archives and verifies its segments and manifest,
        and records its state. Returns whether the file existed.
        """
        captured = self._capture(read, self.max_stream_bytes)
        if captured is None:
            if record_missing:
                self.index.record_stream(
                    job.attempt_id, stream, rank, state="incomplete", reason="file_missing"
                )
            return False
        try:
            head = captured.parts[0]
            tail_bytes, tail_offset = b"", captured.size
            if captured.size <= EXCERPT_BYTES:
                head_bytes = head.file.read()
            else:
                head_bytes = head.file.read(EXCERPT_BYTES // 2)
                tail_bytes, tail_offset = _tail(captured.parts, EXCERPT_BYTES // 2)
            head.file.seek(0)
            self.index.record_excerpt(
                job.attempt_id,
                stream,
                rank,
                make_excerpt(captured.size, head_bytes, tail_bytes, tail_offset),
            )
            segments = []
            for part in captured.parts:
                obj = self._put(f"{prefix}/{part.offset}", part.file, part.size, part.sha256())
                segment = ArchivedObject(obj.key, obj.size, obj.sha256, part.offset)
                self.index.record_object(job.attempt_id, "log", stream, rank, segment, segment=True)
                segments.append(segment)
        finally:
            for part in captured.parts:
                part.file.close()
        manifest = json.dumps(
            {
                "version": 1,
                "execution_id": job.execution_id,
                "attempt": job.attempt_number,
                "stream": stream,
                "rank": rank,
                "size": captured.size,
                "sha256": captured.whole_sha256,
                "gap": list(captured.gap) if captured.gap else None,
                "segments": [
                    {
                        "key": s.object_key,
                        "offset": s.byte_offset,
                        "size": s.size,
                        "sha256": s.sha256,
                    }
                    for s in segments
                ],
            },
            sort_keys=True,
        ).encode()
        manifest_obj = self._put_bytes(f"{prefix}/manifest.json", manifest)
        self.index.record_object(
            job.attempt_id,
            "manifest",
            stream,
            rank,
            ArchivedObject(manifest_obj.key, manifest_obj.size, manifest_obj.sha256),
            segment=False,
        )
        self.index.record_stream(
            job.attempt_id,
            stream,
            rank,
            state="complete_truncated" if captured.gap else "complete",
            size=captured.size,
            gap=captured.gap,
            sha256=captured.whole_sha256,
            manifest_key=manifest_obj.key,
        )
        return True

    def _archive_file(self, job: ArchiveJob, kind: str, name: str, key: str) -> None:
        """
        Archives one file of the attempt's directory whole (`kind` `result` or
        `source`); a missing one is left out. A part of a pickle or of an archive
        is of no use, so a file past the cap stays only on the cluster.
        """
        limit = self.backend.config.max_result_bytes if kind == "result" else None
        cap = min(limit, self.max_stream_bytes) if limit is not None else self.max_stream_bytes
        captured = self._capture(
            lambda offset, length: self.backend.read_artifact_window(
                job.execution_id,
                job.attempt_number,
                name,
                job_id=job.slurm_job_id,
                offset=offset,
                limit=length,
            ),
            cap,
        )
        if captured is None:
            return
        try:
            if captured.gap is not None:
                logger.warning(
                    "Run %s too large to archive execution_id=%s attempt=%s size=%s",
                    kind,
                    job.execution_id,
                    job.attempt_number,
                    captured.size,
                )
                return
            part = captured.parts[0]
            obj = self._put(key, part.file, part.size, part.sha256())
        finally:
            for part in captured.parts:
                part.file.close()
        self.index.record_object(
            job.attempt_id,
            kind,
            None,
            None,
            ArchivedObject(obj.key, obj.size, obj.sha256),
            segment=False,
        )

    def _put(self, key: str, data: IO[bytes], size: int, sha256: str) -> ObjectInfo:
        """Writes an object, then verifies it against the store before it is indexed."""
        self.store.put(key, data, size=size, sha256=sha256)
        stored = self.store.head(key)
        if stored is None or (stored.size, stored.sha256) != (size, sha256):
            raise ArchiveError("An archived object did not verify against the store")
        return stored

    def _put_bytes(self, key: str, data: bytes) -> ObjectInfo:
        with tempfile.SpooledTemporaryFile(_SPOOL_BYTES) as file:
            file.write(data)
            file.seek(0)
            return self._put(key, file, len(data), hashlib.sha256(data).hexdigest())

    # Thread ------------------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            started = time.monotonic()
            try:
                self.archive()
            except DatabaseError as exc:
                logger.error("Run archive batch failed: %s", exc)
            except Exception:
                # The loop must outlive one bad batch; its rows stay queued.
                logger.exception("Run archive batch failed")
            logger.debug("Run archive batch took %.3fs", time.monotonic() - started)

    def start(self) -> RunArchiver:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)


class ArchiveReader:
    """
    Reads archived logs, excerpts and results for the Controller's and the
    Console's fallback reads. It reads only verified objects, and decides nothing
    about who may read what: callers check access first, as for a cluster read.
    """

    def __init__(self, index: ArchiveIndex, store: ArchiveStore):
        self.index = index
        self.store = store

    def source(self, attempt_id: int, stream: str, rank: int | None) -> str | None:
        """Where a missing cluster log can be read from: `archive`, `excerpt` or `None`."""
        return self.index.has_log(attempt_id, stream, rank)

    def log_window(
        self, attempt_id: int, stream: str, rank: int | None, *, offset: int | None, limit: int
    ) -> LogWindow | None:
        """
        A bounded window of an archived stream, as
        [`backends.slurm.SlurmBackend.read_log_window`] answers one from the
        cluster: the last `limit` kept bytes, or at most `limit` from `offset`. A
        window never spans a recorded gap; an `offset` inside one starts after it.
        Each read checks the whole segment it reads from against its sha256.
        `None` when the stream is not archived.
        """
        from .backends.slurm import LogWindow

        archived = self.index.stream(attempt_id, stream, rank)
        if archived is None or not archived.readable or archived.size is None:
            return None
        segments = archived.segments
        if offset is None:
            segment = segments[-1]
            start = max(segment.byte_offset, segment.end - limit)
        else:
            found = next((s for s in segments if s.end > offset), None)
            if found is None:
                return LogWindow(b"", offset, archived.size)
            segment, start = found, max(offset, found.byte_offset)
        whole = self.store.get_range(segment.object_key, 0, segment.size)
        if len(whole) != segment.size or hashlib.sha256(whole).hexdigest() != segment.sha256:
            raise ArchiveError("An archived log segment does not match its record")
        begin = start - segment.byte_offset
        return LogWindow(whole[begin : begin + limit], start, archived.size)

    def excerpt(self, attempt_id: int, stream: str, rank: int | None) -> LogExcerpt | None:
        return self.index.excerpt(attempt_id, stream, rank)

    def excerpt_window(
        self, attempt_id: int, stream: str, rank: int | None, *, offset: int | None, limit: int
    ) -> LogWindow | None:
        """
        A window of a stream's excerpt, already masked and cut to `limit` bytes.

        The excerpt holds two parts: its head, the file from 0 (at most half the
        excerpt, or the whole file), and its tail, from `tail_offset` to the end.
        Masked text does not map byte for byte onto the file, so a window is one
        part whole (cut to `limit`), and `next_offset` is the part's end in the
        file: the tail's start after the head, the file's size after the tail.
        Following `next_offset` from 0 reads the head, then the tail, and stops.
        No `offset` reads the tail (the head for a whole-file excerpt); an
        `offset` past the head reads the tail. `None` when no excerpt was kept.
        """
        from .backends.slurm import LogWindow

        excerpt = self.index.excerpt(attempt_id, stream, rank)
        if excerpt is None:
            return None
        size = excerpt.size
        if offset is not None and offset >= size:
            return LogWindow(b"", offset, size)
        if not excerpt.tail:
            data = excerpt.head.encode()
            data = data[-limit:] if offset is None else data[:limit]
            return LogWindow(data, 0, size, end=size)
        head_end = min(EXCERPT_BYTES // 2, excerpt.tail_offset)
        if offset is not None and offset < head_end:
            return LogWindow(excerpt.head.encode()[:limit], 0, size, end=excerpt.tail_offset)
        data = excerpt.tail.encode()
        data = data[-limit:] if offset is None else data[:limit]
        return LogWindow(data, excerpt.tail_offset, size, end=size)

    def result(self, attempt_id: int) -> bytes | None:
        """
        An attempt's archived result, checked against its recorded sha256, or
        `None` when none is archived. Never unpickled.

        Raises:
            [`archive.ArchiveError`]: If the stored bytes do not match the record.
        """
        obj = self.index.result(attempt_id)
        if obj is None:
            return None
        data = self.store.get_range(obj.object_key, 0, obj.size)
        if len(data) != obj.size or hashlib.sha256(data).hexdigest() != obj.sha256:
            raise ArchiveError("The archived result does not match its record")
        return data
