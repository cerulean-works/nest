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

Nothing archived ever expires (maintainer decision 3 on #431), and large bytes
never go into PostgreSQL. A cluster file is deleted only by the verified sweep
([`archive.RunSweeper`], #431 Phase 2), which is off unless `NEST_ARCHIVE_SWEEP`
is set, and then only once the archived copy and the cluster file have both
been re-read and matched the recorded size and sha256. The durable backend is
S3 ([`archive.S3ArchiveStore`]); the local backend
([`archive.LocalArchiveStore`]) is for development and tests: it is not a
durable deployment archive.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import IO, TYPE_CHECKING, Any, Protocol
from uuid import UUID, uuid4

from . import signals
from ._logging import get_logger, redact
from .admission import REMOTE_APPLICATION_ERROR
from .db.archive import (
    ArchivedObject,
    ArchiveIndex,
    ArchiveJob,
    LeaseLost,
    LogExcerpt,
    SweepCopy,
    SweepJob,
)
from .db.connection import DatabaseError
from .errors import InfrastructureError
from .outcome import WORKER_PROTOCOL, separates_output
from .source import ARCHIVE_FILE as SOURCE_FILE

if TYPE_CHECKING:
    from .audit import AuditLog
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
    "RunSweeper",
    "S3ArchiveStore",
    "make_excerpt",
]

logger = get_logger("nest.archive")

ARCHIVE_BACKENDS = ("none", "local", "s3")
"""`NEST_ARCHIVE_BACKEND` values: `none` (the default: no archive), `local`
(development and tests only) and `s3`."""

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

SETTLE_SECONDS = 2
"""Seconds since a cluster file was last modified before it is archived, so a job
still writing its log is left for a later batch. A file rewritten while it is read
shows a new identity anyway: it carries the modification and change times to the
nanosecond, checked at every window and once more after the last.

That identity is only as fine as the work filesystem's timestamps. One that keeps
whole seconds (its `stat -c %y` always ends `.000000000`) cannot show a rewrite of
the same size within the same second, and then only this settle time guards it,
which holds while the clocks of the node writing the file and of the login node
differ by less than it. ext4, XFS, GPFS and NFS with a nanosecond-capable server
keep nanoseconds; the Phase 0 site check confirms the work filesystem does (see
the Nest Agent design)."""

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


class ProvenanceRefused(Exception):
    """An attempt's file named by its Slurm job ID could not be shown to be its own."""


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

    Every path is walked one component at a time on directory descriptors opened
    with `O_NOFOLLOW` from a descriptor of `root` pinned when the store is made,
    so a symbolic link, or a directory swapped for one, is refused wherever it is
    below `root`. An object is written to a new temporary file beside it, no more
    than its declared size, checked against its declared size and sha256, flushed
    to disk and linked into place: a link never replaces an existing object, so
    an object, once written, is never changed, and a reader never sees part of
    one. A key whose object exists already is accepted only with the same bytes.
    Only regular files are read. Verification ([`archive.LocalArchiveStore.head`])
    re-reads the file.

    Args:
        root (`str`): An existing absolute directory.

    Raises:
        `ValueError`: If `root` is not an existing absolute directory.
    """

    _DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    def __init__(self, root: str):
        if not os.path.isabs(root) or not os.path.isdir(root):
            raise ValueError("The local archive directory must be an existing absolute directory")
        self.root = os.path.realpath(root)
        self._root_fd = os.open(self.root, self._DIR_FLAGS)

    def __del__(self):
        fd = getattr(self, "_root_fd", None)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    def _directory(self, parts: list[str], *, create: bool) -> int | None:
        """
        A new descriptor of the directory `parts` below the root, walked without
        following a symbolic link, made when `create`; `None` when it is missing
        and not `create`.
        """
        fd = os.dup(self._root_fd)
        try:
            for part in parts:
                if create:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(part, 0o700, dir_fd=fd)
                try:
                    child = os.open(part, self._DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if create:
                        raise
                    os.close(fd)
                    return None
                except OSError as exc:
                    if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                        raise
                    raise ArchiveError(
                        "An archive path goes through a symbolic link or a file"
                    ) from None
                os.close(fd)
                fd = child
        except BaseException:
            os.close(fd)
            raise
        return fd

    @staticmethod
    def _split(key: str) -> tuple[list[str], str]:
        *parts, name = check_key(key).split("/")
        return parts, name

    def put(self, key: str, data: IO[bytes], *, size: int, sha256: str) -> ObjectInfo:
        parts, name = self._split(key)
        if type(size) is not int or size < 0:
            raise ValueError("size must be a non-negative integer")
        try:
            directory = self._directory(parts, create=True)
            assert directory is not None
            try:
                existing = self._head_at(directory, name)
                if existing is not None:
                    if (existing.size, existing.sha256) == (size, sha256):
                        return ObjectInfo(key, size, sha256)
                    raise ArchiveError("The archive already holds other content under this key")
                temporary = f".tmp-{uuid4().hex}"
                fd = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=directory,
                )
                try:
                    with os.fdopen(fd, "wb") as out:
                        digest, written = hashlib.sha256(), 0
                        while True:
                            # Never more than the declared size, plus one byte to tell.
                            chunk = data.read(min(1024 * 1024, size - written + 1))
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > size:
                                raise ArchiveError(
                                    "The object's bytes do not match its declared size and sha256"
                                )
                            digest.update(chunk)
                            out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    if (written, digest.hexdigest()) != (size, sha256):
                        raise ArchiveError(
                            "The object's bytes do not match its declared size and sha256"
                        )
                    try:
                        # A link never replaces an object a concurrent writer put first.
                        os.link(
                            temporary,
                            name,
                            src_dir_fd=directory,
                            dst_dir_fd=directory,
                            follow_symlinks=False,
                        )
                    except FileExistsError:
                        existing = self._head_at(directory, name)
                        if existing is None or (existing.size, existing.sha256) != (size, sha256):
                            raise ArchiveError(
                                "The archive already holds other content under this key"
                            ) from None
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(temporary, dir_fd=directory)
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            raise ArchiveError(
                f"The local archive could not write an object ({exc.strerror})"
            ) from None
        return ObjectInfo(key, size, sha256)

    def _open_at(self, directory: int, name: str) -> int | None:
        """A descriptor of the regular file `name` in `directory`, or `None`."""
        try:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory
            )
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ArchiveError("An archived object is a symbolic link") from None
            raise
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ArchiveError("An archived object is not a regular file")
        return fd

    def _open(self, key: str) -> int | None:
        parts, name = self._split(key)
        try:
            directory = self._directory(parts, create=False)
            if directory is None:
                return None
            try:
                return self._open_at(directory, name)
            finally:
                os.close(directory)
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

    @staticmethod
    def _hash(fd: int) -> tuple[int, str]:
        digest, size = hashlib.sha256(), 0
        with os.fdopen(fd, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
        return size, digest.hexdigest()

    def _head_at(self, directory: int, name: str) -> ObjectInfo | None:
        fd = self._open_at(directory, name)
        if fd is None:
            return None
        size, sha256 = self._hash(fd)
        return ObjectInfo(name, size, sha256)

    def head(self, key: str) -> ObjectInfo | None:
        fd = self._open(key)
        if fd is None:
            return None
        try:
            size, sha256 = self._hash(fd)
        except OSError as exc:
            raise ArchiveError(
                f"The local archive could not read an object ({exc.strerror})"
            ) from None
        return ObjectInfo(key, size, sha256)

    def list_prefix(self, prefix: str) -> list[str]:
        parts = check_key(prefix).split("/")
        try:
            directory = self._directory(parts, create=False)
        except OSError as exc:
            raise ArchiveError(
                f"The local archive could not list objects ({exc.strerror})"
            ) from None
        if directory is None:
            return []
        keys = []
        try:
            # fwalk never follows a symbolic link, to a directory or otherwise.
            for path, _, files, dir_fd in os.fwalk(".", dir_fd=directory):
                for name in files:
                    if name.startswith("."):
                        continue
                    mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
                    if stat.S_ISREG(mode):
                        keys.append(os.path.normpath(os.path.join(prefix, path, name)))
        finally:
            os.close(directory)
        return sorted(keys)


class S3ArchiveStore:
    """
    An [`archive.ArchiveStore`] in an S3 bucket (`NEST_ARCHIVE_BACKEND=s3`): any
    S3-compatible service, by endpoint, region, bucket and path-style or virtual
    addressing, signed with SigV4. Needs the `s3` extra (`cerulean-nest[s3]`),
    imported only when this backend is configured.

    An object is checked against its declared size and sha256 before it is sent,
    and sent with that sha256 (`x-amz-checksum-sha256`), which a store that
    supports checksums verifies on receipt, and with `If-None-Match: *`, so it
    never replaces an object already there: a key whose object exists already is
    accepted only with the same bytes. Verification
    ([`archive.S3ArchiveStore.head`]) does not trust what the store reports alone:
    it reads the object back and hashes it, and refuses it if the store's own
    checksum, when it reports one, disagrees. Credentials are passed to the
    client only, never logged, and errors name the S3 error code alone.

    Args:
        bucket (`str`): The bucket.
        region (`str`): The region it is signed for.
        access_key_id (`str`), secret_access_key (`str`): The credentials.
        endpoint_url (`str`, *optional*): An S3-compatible endpoint; AWS when unset.
        path_style (`bool`, *optional*): Path-style addressing instead of virtual hosts.
        prefix (`str`, *optional*): A key prefix inside the bucket, like an archive key.
        client (*optional*): A ready S3 client, for tests.

    Raises:
        [`archive.ArchiveError`]: If the `s3` extra is not installed.
    """

    _READ_BYTES = SEGMENT_BYTES

    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        endpoint_url: str | None = None,
        path_style: bool = False,
        prefix: str | None = None,
        client: Any = None,
    ):
        try:
            import botocore.exceptions
        except ImportError:
            raise ArchiveError(
                "NEST_ARCHIVE_BACKEND=s3 needs the s3 extra: install cerulean-nest[s3]"
            ) from None
        self._errors = (botocore.exceptions.BotoCoreError, botocore.exceptions.ClientError)
        self._client_error = botocore.exceptions.ClientError
        self.bucket = bucket
        self.prefix = check_key(prefix) if prefix else None
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "s3",
                region_name=region,
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path" if path_style else "virtual"},
                    retries={"max_attempts": 5, "mode": "standard"},
                    connect_timeout=10,
                    read_timeout=60,
                    # Only NEST_ARCHIVE_S3_ENDPOINT, which startup validates, names
                    # the endpoint: never AWS_ENDPOINT_URL* or ~/.aws/config.
                    ignore_configured_endpoint_urls=True,
                    # Checksums are sent and checked here, explicitly, not by the SDK.
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                ),
            )
        self._client = client

    def _key(self, key: str) -> str:
        check_key(key)
        return f"{self.prefix}/{key}" if self.prefix else key

    _SAFE_CODES = frozenset(
        {
            "AccessDenied",
            "BadDigest",
            "ConditionalRequestConflict",
            "EntityTooLarge",
            "ExpiredToken",
            "InternalError",
            "InvalidAccessKeyId",
            "InvalidArgument",
            "InvalidBucketName",
            "InvalidDigest",
            "InvalidRange",
            "InvalidRequest",
            "InvalidToken",
            "NoSuchBucket",
            "NoSuchKey",
            "NotImplemented",
            "PreconditionFailed",
            "RequestTimeTooSkewed",
            "RequestTimeout",
            "ServiceUnavailable",
            "SignatureDoesNotMatch",
            "SlowDown",
            "XAmzContentSHA256Mismatch",
            "400",
            "403",
            "404",
            "409",
            "412",
            "500",
            "501",
            "503",
        }
    )
    """S3 error codes an error message may name. Any other code the endpoint sends
    is reported as `unknown`: a misconfigured or hostile endpoint chooses that text."""

    def _code(self, exc: Exception) -> str:
        if isinstance(exc, self._client_error):
            error = exc.response.get("Error", {})
            code = str(error.get("Code") or "")
            return code if code in self._SAFE_CODES else "unknown"
        return type(exc).__name__

    def _status(self, exc: Exception) -> int | None:
        if isinstance(exc, self._client_error):
            meta = exc.response.get("ResponseMetadata", {})
            return meta.get("HTTPStatusCode")
        return None

    def put(self, key: str, data: IO[bytes], *, size: int, sha256: str) -> ObjectInfo:
        full = self._key(key)
        if type(size) is not int or size < 0:
            raise ValueError("size must be a non-negative integer")
        existing = self.head(key)
        if existing is not None:
            if (existing.size, existing.sha256) == (size, sha256):
                return ObjectInfo(key, size, sha256)
            raise ArchiveError("The archive already holds other content under this key")
        with tempfile.SpooledTemporaryFile(_SPOOL_BYTES) as body:
            digest, written = hashlib.sha256(), 0
            while True:
                # Never more than the declared size, plus one byte to tell.
                chunk = data.read(min(1024 * 1024, size - written + 1))
                if not chunk:
                    break
                written += len(chunk)
                if written > size:
                    break
                digest.update(chunk)
                body.write(chunk)
            if (written, digest.hexdigest()) != (size, sha256):
                raise ArchiveError("The object's bytes do not match its declared size and sha256")
            body.seek(0)
            try:
                self._client.put_object(
                    Bucket=self.bucket,
                    Key=full,
                    Body=body,
                    ContentLength=size,
                    ChecksumAlgorithm="SHA256",
                    ChecksumSHA256=base64.b64encode(bytes.fromhex(sha256)).decode(),
                    IfNoneMatch="*",
                )
            except self._errors as exc:
                # Another writer put this key first: accepted only with the same bytes.
                if self._status(exc) not in (409, 412):
                    raise ArchiveError(
                        f"The S3 archive could not write an object ({self._code(exc)})"
                    ) from None
                existing = self.head(key)
                if existing is None or (existing.size, existing.sha256) != (size, sha256):
                    raise ArchiveError(
                        "The archive already holds other content under this key"
                    ) from None
        return ObjectInfo(key, size, sha256)

    def get_range(self, key: str, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0:
            raise ValueError("offset and length must not be negative")
        if length == 0:
            return b""
        try:
            response = self._client.get_object(
                Bucket=self.bucket,
                Key=self._key(key),
                Range=f"bytes={offset}-{offset + length - 1}",
            )
            return response["Body"].read(length + 1)[:length]
        except self._errors as exc:
            code = self._code(exc)
            if code == "InvalidRange":
                return b""
            if code in ("NoSuchKey", "404"):
                raise ArchiveError("The archived object is missing") from None
            raise ArchiveError(f"The S3 archive could not read an object ({code})") from None

    def head(self, key: str) -> ObjectInfo | None:
        full = self._key(key)
        try:
            meta = self._client.head_object(Bucket=self.bucket, Key=full, ChecksumMode="ENABLED")
        except self._errors as exc:
            if self._status(exc) == 404:
                return None
            raise ArchiveError(
                f"The S3 archive could not look up an object ({self._code(exc)})"
            ) from None
        size = meta.get("ContentLength")
        if type(size) is not int or size < 0:
            raise ArchiveError("The S3 archive reported no size for an object")
        digest, read = hashlib.sha256(), 0
        try:
            body = self._client.get_object(Bucket=self.bucket, Key=full)["Body"]
            for chunk in iter(lambda: body.read(self._READ_BYTES), b""):
                digest.update(chunk)
                read += len(chunk)
                if read > size:
                    break
        except self._errors as exc:
            raise ArchiveError(
                f"The S3 archive could not read an object ({self._code(exc)})"
            ) from None
        if read != size:
            raise ArchiveError("An archived object's bytes do not match its reported size")
        sha256 = digest.hexdigest()
        reported = meta.get("ChecksumSHA256")
        if reported is not None:
            # Each object is one PutObject, so a checksum the store reports must be
            # that object's full sha256; a composite (`...-N`), malformed or
            # different one is refused, never skipped.
            try:
                digest = base64.b64decode(reported, validate=True)
            except ValueError, TypeError:
                digest = b""
            if len(digest) != 32 or digest.hex() != sha256:
                raise ArchiveError("An archived object's bytes do not match the store's checksum")
        return ObjectInfo(key, size, sha256)

    def list_prefix(self, prefix: str) -> list[str]:
        full = self._key(prefix) + "/"
        strip = len(self.prefix) + 1 if self.prefix else 0
        keys = []
        try:
            for page in self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=full
            ):
                keys.extend(item["Key"][strip:] for item in page.get("Contents", ()))
        except self._errors as exc:
            raise ArchiveError(
                f"The S3 archive could not list objects ({self._code(exc)})"
            ) from None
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
    age: int | None = None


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
        settle (`int`, *optional*): Seconds a file must be unmodified before it
            is archived; [`archive.SETTLE_SECONDS`] unless a test sets 0.
        sweeper ([`archive.RunSweeper`], *optional*): Run after each batch when
            the sweep is enabled; `None` (the default) never deletes anything.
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
        settle: int = SETTLE_SECONDS,
        sweeper: RunSweeper | None = None,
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
        self.settle = settle
        self.sweeper = sweeper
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
            except LeaseLost:
                # Another archiver claimed it after this lease ran out: it is theirs.
                logger.warning(
                    "Run archive lease lost execution_id=%s attempt=%s",
                    job.execution_id,
                    job.attempt_number,
                )
                continue
            except ProvenanceRefused as exc:
                if self.index.refuse(job.attempt_id, job.lease_token, str(exc)):
                    signals.emit("archive", outcome="refused")
                    logger.error(
                        "archive_refused: run not archived execution_id=%s attempt=%s reason=%s",
                        job.execution_id,
                        job.attempt_number,
                        exc,
                    )
                continue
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
                    job.lease_token,
                    reason,
                    backoff=timedelta(seconds=self.interval),
                    max_backoff=max(MAX_BACKOFF, timedelta(seconds=self.interval)),
                    max_tries=MAX_TRIES,
                )
                signals.emit("archive", outcome="failed" if status == "failed" else "retry")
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
            if self.index.archived(job.attempt_id, job.lease_token):
                signals.emit("archive", outcome="archived")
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
        """
        Archives every stream and the result of one attempt; raises on a failure.

        Every file is read from the attempt's own directory, named by its
        execution ID and attempt number, so it is its own. The worker and build
        logs are there only when the Controller that submitted them recorded so
        (`worker_log_in_attempt`, `build_log_in_attempt`, 0047). A log written to
        the work directory under its Slurm job ID alone, which Slurm can hand out
        again, cannot be shown to be the attempt's: nothing of it is kept, not even
        its excerpt, its stream is recorded `incomplete` (`provenance_mismatch`),
        and the attempt's archive is refused ([`archive.ProvenanceRefused`]) once
        its other files are archived. The run itself is never changed.

        Raises:
            [`db.archive.LeaseLost`]: If another archiver claimed the attempt.
            [`archive.ProvenanceRefused`]: If a log's provenance did not match.
        """
        refused: list[str] = []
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
        worker = job.worker_log_owner
        self._archive_stream(
            job,
            "worker",
            None,
            f"{prefix}/logs/worker",
            lambda offset, limit: self.backend.read_log_window(
                job.slurm_job_id, offset=offset, limit=limit, in_attempt=worker
            ),
            provenance=worker is not None,
            refused=refused,
        )
        if job.build_job_id is not None and job.environment_id is not None:
            build_job, build = job.build_job_id, job.build_log_owner
            self._archive_stream(
                job,
                "build",
                None,
                f"{prefix}/logs/build",
                lambda offset, limit: self.backend.read_log_window(
                    build_job, offset=offset, limit=limit, job="environment", in_attempt=build
                ),
                provenance=build is not None,
                refused=refused,
            )
        # Only an attempt in its own directory: an older worker shares one per execution.
        if job.worker_protocol is not None and job.worker_protocol >= WORKER_PROTOCOL:
            if job.status == "succeeded" or (
                job.status == "failed" and job.error_kind == REMOTE_APPLICATION_ERROR
            ):
                self._archive_file(job, "result", "output.pkl", f"{prefix}/result/output.pkl")
            self._archive_file(job, "source", SOURCE_FILE, f"{prefix}/source/{SOURCE_FILE}")
        if refused:
            raise ProvenanceRefused(f"provenance_mismatch: {', '.join(refused)}")

    # Streams -----------------------------------------------------------------

    def _capture(self, read: Callable[[int, int], LogWindow | None], cap: int) -> _Captured | None:
        """
        Reads a file in bounded windows: all of it, or its first and last halves of
        `cap` when it is longer. `None` when it does not exist.

        Every window must come from the same file, as the login node identifies
        it (device, inode, modification and change times to the nanosecond), at
        the same size and offset; one more read after the last window checks the
        file is still that one; and the file must have been unmodified for
        `settle` seconds when first read. A file replaced or rewritten while it is
        read, even at the same size, is refused rather than archived as a mix of
        two, and so is one the login node cannot identify.

        Raises:
            [`archive.ArchiveError`]: If the file changed while it was read, was
                modified too recently, or could not be identified.
        """
        chunk = self.backend.MAX_LOG_BYTES
        first = read(0, chunk)
        if first is None:
            return None
        if first.identity is None or first.age is None:
            raise ArchiveError("The file could not be identified on the login node")
        if first.age < self.settle:
            raise ArchiveError("The file was modified too recently to archive")
        size, identity = first.size, first.identity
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
                    if (
                        window is None
                        or window.size != size
                        or window.identity != identity
                        or window.offset != offset
                        or not window.data
                    ):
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
            # Still the same file, unchanged, after the last window was read.
            closing = read(0, 1)
            if closing is None or (closing.size, closing.identity) != (size, identity):
                raise ArchiveError("The file changed while it was archived")
        except BaseException:
            for part in parts:
                part.file.close()
            raise
        gap = (kept[0][1], kept[1][0]) if len(kept) == 2 else None
        return _Captured(
            size, parts, whole.hexdigest() if whole is not None else None, gap, first.age
        )

    def _archive_stream(
        self,
        job: ArchiveJob,
        stream: str,
        rank: int | None,
        prefix: str,
        read: Callable[[int, int], LogWindow | None],
        *,
        record_missing: bool = True,
        provenance: bool = True,
        refused: list[str] | None = None,
    ) -> bool:
        """
        Keeps a stream's excerpt, archives and verifies its segments and manifest,
        and records its state. Returns whether the file existed and was read.

        Without `provenance` (a log not in the attempt's own directory), nothing is
        read at all, whether or not a file is there: the stream is recorded
        `provenance_mismatch` and named in `refused`, and `False` is returned.
        """
        self.index.renew(job.attempt_id, job.lease_token, self.lease)
        if not provenance:
            self.index.record_stream(
                job.attempt_id,
                job.lease_token,
                stream,
                rank,
                state="incomplete",
                reason="provenance_mismatch",
            )
            if refused is not None:
                refused.append(stream)
            return False
        captured = self._capture(read, self.max_stream_bytes)
        if captured is None:
            if record_missing:
                self.index.record_stream(
                    job.attempt_id,
                    job.lease_token,
                    stream,
                    rank,
                    state="incomplete",
                    reason="file_missing",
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
                job.lease_token,
                stream,
                rank,
                make_excerpt(captured.size, head_bytes, tail_bytes, tail_offset),
            )
            segments = []
            for part in captured.parts:
                obj = self._put(f"{prefix}/{part.offset}", part.file, part.size, part.sha256())
                segment = ArchivedObject(obj.key, obj.size, obj.sha256, part.offset)
                self.index.record_object(
                    job.attempt_id, job.lease_token, "log", stream, rank, segment, segment=True
                )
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
            job.lease_token,
            "manifest",
            stream,
            rank,
            ArchivedObject(manifest_obj.key, manifest_obj.size, manifest_obj.sha256),
            segment=False,
        )
        self.index.record_stream(
            job.attempt_id,
            job.lease_token,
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
        self.index.renew(job.attempt_id, job.lease_token, self.lease)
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
            job.lease_token,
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
            if self.sweeper is None or self._stop.is_set():
                continue
            try:
                self.sweeper.sweep()
            except DatabaseError as exc:
                logger.error("Run sweep batch failed: %s", exc)
            except Exception:
                # The loop must outlive one bad batch; nothing more is deleted.
                logger.exception("Run sweep batch failed")

    def start(self) -> RunArchiver:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)


class SweepRefused(Exception):
    """
    An archived copy or its cluster file did not match the recorded size and
    sha256: nothing more of the attempt is ever swept.

    Attributes:
        swept_bytes (`int`): Bytes deleted for the attempt before the mismatch.
    """

    def __init__(self, message: str, swept_bytes: int = 0):
        super().__init__(message)
        self.swept_bytes = swept_bytes


class RunSweeper:
    """
    Deletes the cluster copies of archived files (#431 Phase 2): off unless
    `NEST_ARCHIVE_SWEEP=true`, and run by the archiver's thread after each batch.

    An attempt is due once it is `archived` and `NEST_RETENTION_DAYS` have passed
    since it ended and was archived ([`db.archive.ArchiveIndex.claim_sweep`]). Only
    files the archive holds whole are swept: each `complete` log stream (never a
    truncated or missing one) and the result, in the attempt's own directory. The
    source archive and `input.pkl` are not swept here. For each file, the sweep
    first reads every archived byte back from the store and checks each object's
    and the whole file's size and sha256 against the index, then asks the login
    node to delete the cluster file only if it is still a regular file of exactly
    that size and sha256 ([`backends.slurm.SlurmBackend.delete_verified_file`]).

    It fails closed: a mismatch anywhere refuses the attempt for good (recorded
    `refused`, logged as `sweep_refused`) with nothing more deleted; an error
    reaching the store, the database or the login node deletes nothing more and
    leaves the attempt due for a later batch.

    Each attempt is claimed for `lease` under its own token, and the claim is
    renewed, under a row lock checked against the database's clock, before each
    deletion; the outcome is recorded only while it is still held. So two
    Controllers never sweep one attempt at once, and a sweeper whose claim ran
    out (or was refused by another) deletes nothing more. Each claim also
    carries a higher generation, which its first remote step records beside
    the attempt's files ([`backends.slurm.SlurmBackend.sweep_fence`]); every
    later step runs under a lock there and is refused for an older generation,
    so even a sweeper paused after its last renewal deletes nothing once
    another has taken the attempt over.

    Args:
        index ([`db.archive.ArchiveIndex`]): The index.
        store ([`archive.ArchiveStore`]): Where the archived copies are.
        backend ([`backends.slurm.SlurmBackend`]): The served Platform's backend.
        platform_id (`UUID`): The served Platform.
        retention (`timedelta`): How long after an attempt ended and was archived
            its cluster copies are kept.
        batch (`int`): Most attempts one batch sweeps.
        lease (`timedelta`, *optional*): How long a claim on an attempt lasts
            without renewal; ten minutes.
        audit ([`audit.AuditLog`], *optional*): Records each attempt's outcome as
            `artifact.swept` (`succeeded`, or `failed` with `copy_mismatch`).
    """

    def __init__(
        self,
        index: ArchiveIndex,
        store: ArchiveStore,
        backend: SlurmBackend,
        platform_id: UUID,
        *,
        retention: timedelta,
        batch: int,
        lease: timedelta = timedelta(minutes=10),
        audit: AuditLog | None = None,
    ):
        if retention <= timedelta(0) or batch < 1 or lease <= timedelta(0):
            raise ValueError("retention, batch and lease must be positive")
        self.lease = lease
        self.audit = audit
        self.index = index
        self.store = store
        self.backend = backend
        self.platform_id = platform_id
        self.retention = retention
        self.batch = batch

    def sweep(self) -> int:
        """
        Runs one batch: sweeps each due attempt, or refuses it.

        Returns:
            `int`: How many attempts were due.
        """
        jobs = self.index.claim_sweep(
            self.platform_id, retention=self.retention, limit=self.batch, lease=self.lease
        )
        for job in jobs:
            try:
                swept = self.sweep_attempt(job)
            except LeaseLost:
                logger.warning(
                    "Run sweep claim lost execution_id=%s attempt=%s",
                    job.execution_id,
                    job.attempt_number,
                )
                continue
            except SweepRefused as exc:
                if self.index.record_sweep(
                    job.attempt_id, job.sweep_token, swept_bytes=exc.swept_bytes, refused=str(exc)
                ):
                    self._audit(job, exc.swept_bytes, refused=True)
                    signals.emit("sweep", outcome="refused")
                    logger.error(
                        "sweep_refused: cluster files kept execution_id=%s attempt=%s reason=%s",
                        job.execution_id,
                        job.attempt_number,
                        exc,
                    )
                continue
            except (ArchiveError, DatabaseError, InfrastructureError, OSError, ValueError) as exc:
                reason = (
                    f"{type(exc).__name__}: {exc.kind}"
                    if isinstance(exc, InfrastructureError)
                    else type(exc).__name__
                    if isinstance(exc, DatabaseError)
                    else f"{type(exc).__name__}: {exc}"
                )
                signals.emit("sweep", outcome="retry")
                logger.warning(
                    "Run sweep try failed execution_id=%s attempt=%s reason=%s",
                    job.execution_id,
                    job.attempt_number,
                    reason,
                )
                continue
            if self.index.record_sweep(job.attempt_id, job.sweep_token, swept_bytes=swept):
                self._audit(job, swept, refused=False)
                signals.emit("sweep", outcome="swept")
                logger.info(
                    "artifact.swept execution_id=%s attempt=%s bytes=%s",
                    job.execution_id,
                    job.attempt_number,
                    swept,
                )
        return len(jobs)

    def _audit(self, job: SweepJob, swept: int, *, refused: bool) -> None:
        if self.audit is None:
            return
        self.audit.record(
            "artifact.swept",
            "failed" if refused else "succeeded",
            resource_type="execution",
            resource_id=job.execution_id,
            reason="copy_mismatch" if refused else None,
            details={"attempt": job.attempt_number, "bytes": swept},
        )

    def sweep_attempt(self, job: SweepJob) -> int:
        """
        Sweeps one attempt's verified copies; returns the bytes deleted.

        Raises:
            [`archive.SweepRefused`]: If a copy did not match.
            [`db.archive.LeaseLost`]: If the claim on the attempt ended.
        """
        swept = 0
        root, fence = self.backend.attempt_fence_path(job.execution_id, job.attempt_number)
        # Fence the attempt on the login node before anything else, so no remote
        # step of an older claim can happen after this one's outcome.
        self.index.renew_sweep(job.attempt_id, job.sweep_token, self.lease)
        fenced = self.backend.sweep_fence(
            root, fence, generation=job.sweep_generation, job_id=job.slurm_job_id
        )
        if fenced == "fenced":
            raise LeaseLost("A newer sweep fenced this attempt")
        if fenced == "mismatch fence":
            # The fence cannot be read or trusted, so an older claim's command is
            # not positively fenced out: settle nothing, try again later.
            raise ArchiveError("attempt directory fence is unusable, try again")
        if fenced.startswith("mismatch"):
            raise SweepRefused(f"attempt directory {fenced}")
        for copy in self.index.sweep_copies(job.attempt_id):
            where = self._path(job, copy)
            if where is None:
                continue
            label = copy.kind if copy.stream is None else copy.stream
            if copy.rank is not None:
                label = f"{label}/rank-{copy.rank}"
            try:
                self._verify(copy)
            except SweepRefused as exc:
                raise SweepRefused(f"{label}: {exc}", swept) from None
            # Still this sweeper's, right before the one write; the login node
            # refuses it anyway once a newer claim has fenced the attempt.
            self.index.renew_sweep(job.attempt_id, job.sweep_token, self.lease)
            outcome = self.backend.delete_verified_file(
                *where,
                fence=fence,
                generation=job.sweep_generation,
                size=copy.size,
                sha256=copy.sha256,
                job_id=job.slurm_job_id,
            )
            if outcome == "deleted":
                swept += copy.size
            elif outcome == "fenced":
                raise LeaseLost("A newer sweep fenced this attempt")
            elif outcome == "mismatch fence":
                raise ArchiveError(f"{label}: attempt directory fence is unusable, try again")
            elif outcome in ("mismatch unreadable", "mismatch gone"):
                # It could not be opened or vanished: nothing says it is another
                # file, so try again later rather than refuse.
                raise ArchiveError(f"{label}: cluster copy {outcome.split()[1]}, try again")
            elif outcome != "missing":
                raise SweepRefused(f"{label}: cluster copy {outcome}", swept)
        return swept

    def _path(self, job: SweepJob, copy: SweepCopy) -> tuple[str, str] | None:
        """The cluster file of a copy, or `None` when it is not in the attempt's directory."""
        if copy.kind == "result":
            return self.backend.archived_file_path("result", job.execution_id, job.attempt_number)
        if copy.stream == "output":
            return self.backend.archived_file_path(
                "output", job.execution_id, job.attempt_number, rank=copy.rank
            )
        if copy.stream == "worker" and job.worker_log_in_attempt:
            return self.backend.archived_file_path(
                "worker", job.execution_id, job.attempt_number, job_id=job.slurm_job_id
            )
        if copy.stream == "build" and job.build_log_in_attempt and job.build_job_id is not None:
            return self.backend.archived_file_path(
                "build", job.execution_id, job.attempt_number, job_id=job.build_job_id
            )
        return None

    def _verify(self, copy: SweepCopy) -> None:
        """
        Reads every archived byte of a copy back from the store and checks it
        against the index: objects contiguous from 0 to the file's size, each
        object's size and sha256, and the whole file's.

        Raises:
            [`archive.SweepRefused`]: On any mismatch.
            [`archive.ArchiveError`]: If the store cannot be read now.
        """
        whole, expected = hashlib.sha256(), 0
        if not copy.objects:
            raise SweepRefused("no archived object")
        for obj in copy.objects:
            if obj.byte_offset != expected:
                raise SweepRefused("archived objects do not cover the file")
            digest, offset = hashlib.sha256(), 0
            while offset < obj.size:
                chunk = self.store.get_range(
                    obj.object_key, offset, min(SEGMENT_BYTES, obj.size - offset)
                )
                if not chunk:
                    raise SweepRefused("an archived object is shorter than recorded")
                digest.update(chunk)
                whole.update(chunk)
                offset += len(chunk)
            if self.store.get_range(obj.object_key, obj.size, 1):
                raise SweepRefused("an archived object is longer than recorded")
            if digest.hexdigest() != obj.sha256:
                raise SweepRefused("an archived object does not match its sha256")
            expected += obj.size
        if expected != copy.size or whole.hexdigest() != copy.sha256:
            raise SweepRefused("the archived copy does not match the file's size and sha256")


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
        if archived is not None and archived.reason == "provenance_mismatch":
            raise ArchiveError("The archived copy was refused: its Slurm job ID was not its own")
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

    def has_result(self, attempt_id: int) -> bool:
        """Whether a verified result of the attempt is indexed. Reads nothing from the store."""
        return self.index.result(attempt_id) is not None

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
