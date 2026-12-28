"""
File transfer (#527): a bucket client and the checks a Controller makes of the
file store before it uses it. The settings are `NEST_FILES_*` (`config`).

Off by default (`NEST_FILES_BACKEND=none`). With `s3` the Controller refuses to
start until the feature is complete: there is no setting that turns the refusal
off, and merged code turns nothing on. Until then only the tests call into this
module.

A file goes straight between a user's machine and the store through a link that
[`files.FileBucketClient.upload_link`] signs for one key, size and sha256, and
"don't overwrite". The store must refuse other bytes, or a damaged file would be
taken for a good one. Whether it does cannot be seen from its answers to
ordinary calls, so [`files.FileBucketClient.check_store`] sends wrong bytes through
a real link at every start, and tells three outcomes apart:

- `passed`: every check held;
- `refused`: the store gave a wrong answer, among others an answer the SDK
  cannot read. The start is refused, or, after the start, file transfer stays
  unavailable;
- `not reachable`: a connection error, a timeout, or an answer of 500 or above
  other than 501. The Controller starts, file transfer stays unavailable, and
  the checks are made again. A 501 answer is a wrong answer: the store says it
  does not support the call, and waiting does not help.

A link works for one file and for a short time, so it is never logged, shown in
an error or put on a command line. An error names an HTTP status or the name of
an exception's type, never the text a store sends. The SDK's libraries write a
link's signature and an answer's bytes into DEBUG records, so a client of this
module gives their loggers a level of their own, INFO or stricter ([`files._quiet_sdk`]).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import logging
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from .archive import check_key

__all__ = ["PASSED", "REFUSED", "UNREACHABLE", "FileBucketClient", "StoreFailed"]

PASSED = "passed"
REFUSED = "refused"
UNREACHABLE = "not reachable"
"""The outcomes of a check of the file store."""

NO_OBJECT_LOCK_CODE = "ObjectLockConfigurationNotFoundError"
"""The error code of `GetObjectLockConfiguration` for a bucket without an Object Lock
configuration, which means that Object Lock is off. Another code with the same status
(a bucket that does not exist) is a wrong answer."""

NO_ENCRYPTION_RULE_CODE = "ServerSideEncryptionConfigurationNotFoundError"
"""The error code of `GetBucketEncryption` for a bucket without a default encryption
rule. Another code with the same status (a bucket that does not exist) is a wrong answer."""

NOT_SUPPORTED = 501
"""The status of an answer that says the call is not supported: a wrong answer, not a
store that cannot be reached."""

DELETE_BATCH = 1000
"""The most versions one `DeleteObjects` call takes."""

SEND_SECONDS = 30.0
"""Seconds a request sent through a link may take."""
_LINKS = threading.Lock()
"""Held while a link is made, by every client of this module: two clients of one
S3 client, and two threads of one client, make their links one after the other.
A link is signed through a hook on the event bus of the S3 client that holds the
request being signed, and that hook is shared by every call of that client, so a
link made at the same time by another caller would write its request into it."""

PROBE_PREFIX = "nest-check"
"""The checks write below this prefix, under a random name made for each start, so
that two Controllers starting at the same time never touch each other's objects."""


class NotAllRemoved(Exception):
    """A store answered that it did not remove every version it was asked to. Its
    text is empty: what the store said about each version is not shown."""


class StoreFailed(Exception):
    """A call the Controller makes to the store itself did not answer what was
    asked: the store could not be reached, refused the call or answered a wrong
    way. Its text says what the error is, an HTTP status or the name of the type
    of the SDK's error, never a bucket name, a key or a link. `status` is the
    HTTP status of the answer when there was one.

    Attributes:
        status (`int | None`): The HTTP status of the store's answer, or `None`
            when the store answered none.
        key_is_missing (`bool`): Whether the store said that there is no object
            at the key that was asked for. Nothing else of that answer is kept:
            neither its code as text nor its message. A bucket that does not
            exist answers with the same status and is not that answer.
    """

    def __init__(self, described: str, status: int | None = None, key_is_missing: bool = False):
        super().__init__(described)
        self.status = status
        self.key_is_missing = key_is_missing


class NotAnAnswer(Exception):
    """The store sent something that is not an HTTP answer. Its text is the name
    of the exception's type only: the exception the library raised holds what the
    store sent."""


def _send(url: str, headers: dict[str, str], body: bytes) -> int:
    """The HTTP status of one PUT through a link. The store's answer is not read.

    Raises:
        `NotAnAnswer`: The store's answer is not an HTTP answer, or the URL or
            a header could not be sent.
        `OSError`: The store could not be reached.
    """
    try:
        request = urllib.request.Request(url, data=body, headers=headers, method="PUT")
        with urllib.request.urlopen(request, timeout=SEND_SECONDS) as answer:
            return answer.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:
        # A connection error, left to the caller. It comes first, as
        # `http.client.RemoteDisconnected` is one as well as an error of the HTTP
        # library: a store that closes the connection without an answer could not
        # be reached for this upload, and its answer is not one that cannot be read.
        raise
    except (http.client.HTTPException, ValueError) as exc:
        # `http.client` raises the first for an answer it cannot read; its text holds
        # what it read. `urllib` raises the second for a URL or a header it cannot
        # send; its text holds the URL. Neither text leaves this function.
        raise NotAnAnswer(type(exc).__name__) from None


def _status_of_put(url: str, headers: dict[str, str], body: bytes) -> int | None:
    """The HTTP status of one PUT through a link, or `None` when the store could
    not be reached: a connection error, a timeout, or an answer of 500 or above
    other than 501 (see [`files._why`]). Raises what [`files._send`] raises for
    an answer that is not an HTTP answer."""
    try:
        status = _send(url, headers, body)
    except OSError:
        return None
    return None if status >= 500 and status != NOT_SUPPORTED else status


def _quiet_sdk() -> None:
    """No DEBUG record of the SDK's libraries, which hold a link's signature and
    the bytes of an answer. Each of `botocore`, `boto3` and `urllib3` gets a
    level of its own: the stricter of INFO and the level in effect at that
    moment. One that inherits WARNING gets WARNING, one that inherits DEBUG
    gets INFO, and one with a stricter level keeps it, so nothing gets louder
    than it was. The level is the logger's own, so that a parent's level changed
    later, the root logger's to DEBUG, does not bring the records back. A level
    on a parent covers its children, as `botocore.auth` and `botocore.parsers`
    have no level of its own; a filter on the parent alone would not. The same
    loggers serve the client of the run archive, which is
    made quieter as well."""
    for name in ("botocore", "boto3", "urllib3"):
        logger = logging.getLogger(name)
        logger.setLevel(max(logging.INFO, logger.getEffectiveLevel()))


def _changed_signature(link: str) -> str:
    """The link with one character of its signature changed and all else as it is:
    the key in its path, and every signed header, among them the length and the
    checksum."""
    head, mark, tail = link.partition("X-Amz-Signature=")
    return head + mark + ("0" if tail[:1] != "0" else "1") + tail[1:]


class _Answers(threading.local):
    """Whether the SDK made up the status of the last answer of this thread: see
    `_note_made_up`."""

    yes: bool = False


_MADE_UP = _Answers()
_MADE_UP_HOOK = "nest.files._note_made_up"
"""What registers `_note_made_up` once on an S3 client's event bus, however many
clients of the file store are made on that client."""


def _note_made_up(response: tuple[Any, Any] | None, **_: Any) -> None:
    """A hook on the event bus of the S3 client. For a 200 answer whose body it
    cannot read, the SDK makes a 500 of it and retries it, as a body cut short can
    also look like that. The answer the transport gave still has its own status,
    and this notes when the two differ."""
    http, _parsed = response if response is not None else (None, None)
    came = getattr(getattr(http, "raw", None), "status", None)
    _MADE_UP.yes = came is not None and came != getattr(http, "status_code", None)


def _status(exc: Exception) -> int | None:
    """The HTTP status of the answer an error of the SDK names, or `None` when it
    names none: the status was made up by the SDK (`_note_made_up`), the error
    has no answer (`HTTPClientError` and its subclasses carry `None`, as a read
    timeout or a closed connection does), its `response` is not what the SDK
    gives an answer, or the status is not an integer."""
    if _MADE_UP.yes:
        return None
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status if type(status) is int else None


def _connection_error(exc: Exception) -> bool:
    import botocore.exceptions

    return isinstance(
        exc,
        (
            botocore.exceptions.ConnectionError,
            botocore.exceptions.HTTPClientError,
            botocore.exceptions.SSLError,
            TimeoutError,
        ),
    )


def _why(exc: Exception) -> str:
    """The outcome an error means: a store that could not be reached, or that
    answered with a 5xx status other than 501, is `not reachable`; anything else
    is a wrong answer. A 501 answer is a definite "not supported": waiting does
    not help."""
    status = _status(exc)
    if status is not None:
        return UNREACHABLE if status >= 500 and status != NOT_SUPPORTED else REFUSED
    if isinstance(exc, OSError):
        return UNREACHABLE
    return UNREACHABLE if _connection_error(exc) else REFUSED


def _no_key(exc: Exception) -> bool:
    """Whether an error of the SDK says that there is no object at the key the
    Controller asked for: that answer and no other, whatever its HTTP status."""
    response = getattr(exc, "response", None)
    error = response.get("Error") if isinstance(response, dict) else None
    return isinstance(error, dict) and error.get("Code") == "NoSuchKey"


def _describe(exc: Exception) -> str:
    """What an error is, without any text a store chose: its HTTP status, or else
    the name of its type."""
    status = _status(exc)
    return f"HTTP {status}" if status is not None else type(exc).__name__


class FileBucketClient:
    """
    The client of the bucket that holds users' files (`NEST_FILES_S3_*`): an
    S3-compatible service by endpoint, region and path-style or virtual-host
    addressing, signed with SigV4. It needs the `s3` extra.

    Args:
        bucket (`str`): The bucket.
        region (`str`): The region requests are signed for.
        access_key_id (`str`), secret_access_key (`str`): The credentials.
        endpoint_url (`str | None`): An S3-compatible endpoint; AWS when unset.
        path_style (`bool`): Path-style addressing instead of virtual hosts.
        link_seconds (`int`): How long a link works.
        client: A ready S3 client, for tests.
    """

    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        access_key_id: str,
        secret_access_key: str,
        endpoint_url: str | None = None,
        path_style: bool = False,
        link_seconds: int,
        client: Any = None,
    ):
        import botocore.exceptions
        import botocore.parsers

        self._errors = (
            botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError,
            # A body the SDK cannot read raises this one, which is neither of the
            # two above. Its text holds bytes of the answer, so it is never shown.
            botocore.parsers.ResponseParserError,
            NotAllRemoved,
        )
        self._client_error = botocore.exceptions.ClientError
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
                    retries={"max_attempts": 2, "mode": "standard"},
                    connect_timeout=10,
                    read_timeout=60,
                    # Only the endpoint the settings name is used: never AWS_ENDPOINT_URL*
                    # or ~/.aws/config.
                    ignore_configured_endpoint_urls=True,
                    # The checksum is sent and checked here, explicitly, not by the SDK.
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                ),
            )
        self._client = client
        _quiet_sdk()
        events = getattr(getattr(client, "meta", None), "events", None)
        if events is not None:
            events.register("needs-retry.s3.*", _note_made_up, unique_id=_MADE_UP_HOOK)
        self.bucket = bucket
        self.link_seconds = link_seconds
        self.versioning = "off"
        """The bucket's versioning state as the last check or removal read it:
        `Enabled`, `Suspended` or `off`."""

    def upload_link(self, key: str, *, size: int, sha256: str) -> tuple[str, dict[str, str]]:
        """
        A link that uploads a file of `size` bytes with `sha256` to `key`, and
        the headers the client must send with it: they are signed, so a store
        that checks signatures refuses the request when one is missing or
        changed. The link is for one file and for `link_seconds`: log neither
        the link nor the headers.

        Raises:
            `ValueError`: If `key` is not a key the bucket may hold.
            `StoreFailed`: When the link could not be made.
        """
        full = check_key(key)
        # One link is made at a time: see `_LINKS`.
        with _LINKS:
            held: dict[str, Any] = {}

            def hold(request, **_):
                held["request"] = request

            self._client.meta.events.register_first("before-sign.s3.PutObject", hold)
            try:
                # An error of the signing is `StoreFailed`, as for any other call.
                self._asked(
                    lambda: self._client.generate_presigned_url(
                        "put_object",
                        Params={
                            "Bucket": self.bucket,
                            "Key": full,
                            "ContentLength": size,
                            "ChecksumAlgorithm": "SHA256",
                            "ChecksumSHA256": base64.b64encode(bytes.fromhex(sha256)).decode(),
                            "IfNoneMatch": "*",
                        },
                        ExpiresIn=self.link_seconds,
                    )
                )
            finally:
                self._client.meta.events.unregister("before-sign.s3.PutObject", hold)
            request = held["request"]
            headers = {
                name.lower(): str(value)
                for name, value in request.headers.items()
                if name.lower() != "content-type"
            }
            return request.url, headers

    def download_link(self, key: str) -> str:
        """A link that downloads `key`, for `link_seconds`. Log it never.

        Raises:
            `StoreFailed`: When the link could not be made.
        """
        return self._asked(
            lambda: self._client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": check_key(key)},
                ExpiresIn=self.link_seconds,
            )
        )

    def _asked(self, call: Callable[[], Any]) -> Any:
        """What one call of the SDK answers. An error of the SDK, or a connection
        error, is `StoreFailed` that says what it is and nothing the store chose
        to send: neither its text nor a key is shown."""
        try:
            return call()
        except (OSError, *self._errors) as exc:
            failed = StoreFailed(_describe(exc), _status(exc), key_is_missing=_no_key(exc))
        # Raised outside the `except` block: an exception raised in it keeps the
        # one handled there as its context, even with `from None`, and that one
        # holds what the store answered. Outside, nothing of it is kept.
        raise failed

    def put(self, key: str, body: bytes, *, sha256: str) -> bool:
        """Writes `body` to `key` as the Controller does, with `sha256` and "don't
        overwrite": an object at the key already is never replaced.

        Returns:
            `bool`: Whether the body was written; `False` when an object is at
            the key already.

        Raises:
            `ValueError`: If `key` is not a key the bucket may hold.
            `StoreFailed`: For any other wrong answer, or a store that could not be
                reached.
        """
        full = check_key(key)
        try:
            self._asked(
                lambda: self._client.put_object(
                    Bucket=self.bucket,
                    Key=full,
                    Body=body,
                    ContentLength=len(body),
                    ChecksumAlgorithm="SHA256",
                    ChecksumSHA256=base64.b64encode(bytes.fromhex(sha256)).decode(),
                    IfNoneMatch="*",
                )
            )
        except StoreFailed as exc:
            # The store has an object at the key: "don't overwrite" was refused.
            if exc.status == 412:
                return False
            raise
        return True

    def get(self, key: str) -> bytes:
        """Reads the object at `key`.

        Raises:
            `ValueError`: If `key` is not a key the bucket may hold.
            `StoreFailed`: When there is no object at the key (then `key_is_missing`
                is true), the answer was wrong, or the store could not be reached.
        """
        full = check_key(key)
        answer = self._asked(lambda: self._client.get_object(Bucket=self.bucket, Key=full))
        return self._asked(lambda: answer["Body"].read())

    def list_objects(
        self, prefix: str, *, start_after: str | None = None, stop_at: str | None = None
    ) -> list[tuple[str, int]]:
        """Every key that starts with `prefix`, in order, with its size, over every
        page of the store's listing. An object written or removed while the pages
        are read may be listed or left out.

        Args:
            prefix (`str`): The keys all start with it.
            start_after (`str`, *optional*): The keys come after this one, which
                is not listed. It must start with `prefix`.
            stop_at (`str`, *optional*): No key that is this one or comes after it
                is listed. It must start with `prefix`.

        Raises:
            `ValueError`: If `prefix` is not a key the bucket may hold, or one
                followed by a slash, or if `start_after` or `stop_at` does not
                start with `prefix`.
            `StoreFailed`: When an answer was wrong or the store could not be reached.
        """
        # A prefix is a key, or a key and a slash: the start of the keys of a folder.
        check_key(prefix.removesuffix("/"))
        for bound in (start_after, stop_at):
            if bound is not None and not bound.startswith(prefix):
                raise ValueError("A bound of the listing starts with the prefix.")
        # The client of the store refuses a parameter that is None, so the bound
        # is sent only when there is one.
        asked: dict[str, str] = {"Bucket": self.bucket, "Prefix": prefix}
        if start_after is not None:
            asked["StartAfter"] = start_after
        pages = self._client.get_paginator("list_objects_v2").paginate(**asked)

        def read() -> list[tuple[str, int]]:
            # The store's listing has a start and no end: the reading stops at
            # the first key outside the range, so no page after it is asked for.
            found: list[tuple[str, int]] = []
            for page in pages:
                for entry in page.get("Contents", ()):
                    if stop_at is not None and entry["Key"] >= stop_at:
                        return found
                    found.append((entry["Key"], entry["Size"]))
            return found

        return self._asked(read)

    def remove(self, keys: list[str]) -> None:
        """Removes each key with all its versions and delete markers, and makes
        no delete marker. Every page of the store's listing of the versions is
        read first, then the versions are deleted in batches of
        `DELETE_BATCH`. Versions and delete markers made after the listing stay.
        The bucket's versioning is read at each call: a delete without a version
        ID inserts a delete marker where versioning is on or suspended, so it is
        made only where versioning is `off`.

        Raises:
            `NotAllRemoved`: The store answered that it did not remove every
                version of a batch.
        """
        state = self._client.get_bucket_versioning(Bucket=self.bucket).get("Status") or "off"
        self.versioning = state
        for key in keys:
            full = check_key(key)
            pages = self._client.get_paginator("list_object_versions").paginate(
                Bucket=self.bucket, Prefix=full
            )
            listed = [
                entry
                for page in pages
                for name in ("Versions", "DeleteMarkers")
                for entry in page.get(name, ())
                if entry["Key"] == full
            ]
            for start in range(0, len(listed), DELETE_BATCH):
                answer = self._client.delete_objects(
                    Bucket=self.bucket,
                    Delete={
                        "Objects": [
                            {"Key": full, "VersionId": entry["VersionId"]}
                            for entry in listed[start : start + DELETE_BATCH]
                        ],
                        "Quiet": True,
                    },
                )
                if answer.get("Errors"):
                    raise NotAllRemoved
            if state == "off":
                self._client.delete_object(Bucket=self.bucket, Key=full)

    def check_store(self) -> tuple[str, str]:
        """
        The checks a Controller makes of the file store before it uses it:
        Object Lock is off, the store says whether versioning is on, the bucket
        has a default encryption rule, and a link is checked the way the design
        needs (see [`files.FileBucketClient._check_links`]).

        Returns:
            `tuple[str, str]`: The outcome, one of `passed`, `refused` and
            `not reachable`, and a message, empty when all held and otherwise
            made for operators. It names no link and no text the store sent.
        """
        for check in (
            self._check_object_lock,
            self._check_versioning,
            self._check_encryption,
            self._check_links,
        ):
            try:
                outcome, message = check()
            except (OSError, KeyError, *self._errors) as exc:
                outcome, message = _why(exc), _describe(exc)
            if outcome == REFUSED:
                return REFUSED, f"The file store is refused: {message}"
            if outcome == UNREACHABLE:
                return UNREACHABLE, f"The file store could not be checked: {message}"
        return PASSED, ""

    def _check_object_lock(self) -> tuple[str, str]:
        try:
            self._client.get_object_lock_configuration(Bucket=self.bucket)
        except self._client_error as exc:
            status = _status(exc)
            # A 404 alone says nothing: it is also the answer to a bucket that
            # does not exist. Only this code means that Object Lock is off. Any
            # other status goes up and is named by its status alone.
            if status != 404:
                raise
            if exc.response.get("Error", {}).get("Code") != NO_OBJECT_LOCK_CODE:
                return REFUSED, f"it did not say whether Object Lock is on (HTTP {status})"
            return PASSED, ""
        return REFUSED, "the bucket has Object Lock on, which keeps objects from being deleted"

    def _check_versioning(self) -> tuple[str, str]:
        state = self._client.get_bucket_versioning(Bucket=self.bucket).get("Status") or "off"
        if state not in ("Enabled", "Suspended", "off"):
            return REFUSED, "it does not say whether versioning is on"
        self.versioning = state
        return PASSED, ""

    def _check_encryption(self) -> tuple[str, str]:
        try:
            answer = self._client.get_bucket_encryption(Bucket=self.bucket)
        except self._client_error as exc:
            status = _status(exc)
            # A 404 alone says nothing: it is also the answer to a bucket that
            # does not exist. Only this code means that there is no rule. Any
            # other status goes up and is named by its status alone.
            if status != 404:
                raise
            if exc.response.get("Error", {}).get("Code") != NO_ENCRYPTION_RULE_CODE:
                return REFUSED, (
                    f"it did not say whether it has a default encryption rule (HTTP {status})"
                )
            return REFUSED, "it has no default encryption rule"
        rules = answer["ServerSideEncryptionConfiguration"]["Rules"]
        algorithms = {
            rule.get("ApplyServerSideEncryptionByDefault", {}).get("SSEAlgorithm") for rule in rules
        }
        if algorithms & {"AES256", "aws:kms"}:
            return PASSED, ""
        return REFUSED, "its default encryption rule names neither AES256 nor aws:kms"

    def _check_links(self) -> tuple[str, str]:
        """Wrong bytes through a link are refused, a file whose sha256 the link
        signed is taken, the same file again through a second link is refused, and
        an upload whose signed header was left out is refused. Then two more, each
        with every signed header as it is: a link whose signature was changed by one
        character, and a body one byte longer than its link was signed for, with
        the checksum of the whole body. The last three are what a store that does
        not check signatures, or the size a link was signed for, lets through. The
        objects the checks
        write are removed afterwards, with all their versions, and the store is
        read again after that: a store that says it deletes and does not cannot
        hold user files. An outcome the uploads gave before is kept, as the first
        failure names the store's problem."""
        good = bytes(1024)
        probes = [f"{PROBE_PREFIX}/{uuid4().hex}/probe" for _ in range(4)]
        result: tuple[str, str] = (UNREACHABLE, "the uploads through a link were not made")
        try:
            result = self._upload_probes(probes, good, b"\xff" * len(good))
        finally:
            cleanup = self._removed(probes)
            if result[0] == PASSED and cleanup is not None:
                result = cleanup
        return result

    def _removed(self, probes: list[str]) -> tuple[str, str] | None:
        """`None` when the probe files are gone with all their versions and the
        store's listings after the removal show none of them. Otherwise the
        outcome every other call gives its error (see [`files._why`]): a
        connection error, a timeout or a 5xx answer other than 501 is `not
        reachable`, as the check then does not know whether the store keeps the
        files, and anything else is `refused`. So is a store that still holds a
        version, a delete marker or an object of the probe files after the
        removal. The message names the status or the type of the error, and no
        link and no text the store sent."""
        try:
            self.remove(probes)
            left = self._left(probes)
        except (OSError, KeyError, *self._errors) as exc:
            return _why(exc), f"the files the check wrote could not be removed ({_describe(exc)})"
        if left:
            return REFUSED, "the files the check wrote are still in the store after their removal"
        return None

    def _left(self, probes: list[str]) -> bool:
        """Whether the store still holds a version, a delete marker or an object
        of any of the keys. Both listings are read: `list_object_versions` holds the
        versions and the delete markers, `list_objects_v2` the objects."""
        for key in probes:
            full = check_key(key)
            listings = ("list_object_versions", "list_objects_v2")
            for listing in listings:
                pages = self._client.get_paginator(listing).paginate(
                    Bucket=self.bucket, Prefix=full
                )
                for page in pages:
                    for name in ("Versions", "DeleteMarkers", "Contents"):
                        if any(entry["Key"] == full for entry in page.get(name, ())):
                            return True
        return False

    def _upload_probes(self, probes: list[str], good: bytes, other: bytes) -> tuple[str, str]:
        """The link checks, each with its own probe file: see `_check_links`. The
        status rules of an upload through a link are in `sent`; a probe that must
        be refused is read in `not_refused`."""

        def sent(link: str, headers: dict[str, str], body: bytes) -> int | tuple[str, str]:
            """The HTTP status of one upload through a link, or the outcome that
            ends the checks: the store could not be reached, its answer is not
            an HTTP answer, it answers 501, so it does not support what a link
            uses, or a redirect, whatever the upload was."""
            try:
                status = _status_of_put(link, headers, body)
            except NotAnAnswer as exc:
                return (
                    REFUSED,
                    f"the store's answer to an upload through a link is not an HTTP answer ({exc})",
                )
            if status is None:
                return UNREACHABLE, "the uploads through a link could not reach the store"
            if status == NOT_SUPPORTED:
                return REFUSED, "the store does not support an upload through a link (HTTP 501)"
            if 300 <= status < 400:
                return (
                    REFUSED,
                    f"the store answered an upload through a link with a redirect (HTTP {status})",
                )
            return status

        def put(key: str, body: bytes, *, condition: bool = True) -> int | tuple[str, str]:
            """What `sent` answers for a link made for `good` bytes and its signed
            headers. Without `condition`, the signed header that says "don't
            overwrite" is left out."""
            link, headers = self.upload_link(key, size=len(good), sha256=sha)
            if not condition:
                del headers["if-none-match"]
            return sent(link, headers, body)

        def refused(what: str) -> tuple[str, str]:
            return REFUSED, f"the store {what}"

        def not_refused(
            send: Callable[[], int | tuple[str, str]],
            upload: str,
            taken: str,
            *,
            overwrite: bool = False,
        ) -> tuple[str, str] | None:
            """The outcome when the store did not refuse, as it must, the upload of
            `upload` that `send` makes; `None` when it refused. A refusal is an
            answer of 4xx. 412 says that the condition of a request failed, so
            it is a refusal of an upload that would overwrite an object only
            (`overwrite`): to any other upload it is a wrong answer, like an
            answer that takes the upload is."""
            answer = send()
            if isinstance(answer, tuple):
                return answer
            if answer < 400:
                return refused(taken)
            if answer == 412 and not overwrite:
                return refused(
                    f"answered HTTP 412 to {upload}, an answer that belongs to a refused overwrite"
                )
            return None

        sha = hashlib.sha256(good).hexdigest()
        signed = "a file whose sha256 the link signed"
        answer = not_refused(
            lambda: put(probes[0], other),
            "bytes whose sha256 is not the one the link signed",
            "accepted bytes whose sha256 is not the one the link signed",
        )
        if answer is not None:
            return answer
        answer = put(probes[0], good)
        if isinstance(answer, tuple):
            return answer
        if answer >= 400:
            return refused(f"refused {signed} (HTTP {answer})")
        answer = not_refused(
            lambda: put(probes[0], good),
            f"{signed}, a second time",
            "replaced an object although the link said not to",
            overwrite=True,
        )
        if answer is not None:
            return answer
        answer = not_refused(
            lambda: put(probes[1], good, condition=False),
            "an upload whose signed header was left out",
            "does not check a link's signature: it accepted an upload whose signed header was left out",
        )
        if answer is not None:
            return answer

        # Every signed header as it is, and one character of the signature changed.
        # A store that only looks for the signed headers takes this one.
        link, headers = self.upload_link(probes[2], size=len(good), sha256=sha)
        answer = not_refused(
            lambda: sent(_changed_signature(link), headers, good),
            "an upload whose link's signature was changed",
            "does not check a link's signature: it accepted an upload whose link's signature was changed",
        )
        if answer is not None:
            return answer

        # A link for a file one byte shorter, with the checksum of the whole body,
        # which the body then matches: only the signed length can refuse it. The
        # length sent is the body's own. A store that lets it through lets a user
        # say a smaller size than the file has.
        link, headers = self.upload_link(probes[3], size=len(good) - 1, sha256=sha)
        headers["content-length"] = str(len(good))
        answer = not_refused(
            lambda: sent(link, headers, good),
            "a body one byte longer than its link was signed for",
            "does not check the size a link was signed for: it accepted a body longer than its link was signed for",
        )
        if answer is not None:
            return answer
        return PASSED, ""
