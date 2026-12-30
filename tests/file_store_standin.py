"""
A stand-in for the S3-compatible file store, for tests only (#527).

Why it exists: moto does not check the sha256 a link signs and does not check
signatures, so a test on moto alone can show that the product's check refuses a
store that answers wrongly, never that it passes a store that answers right. This
server answers like a service that checks both, and the product's own sending of
a link is used as it is.

What it is not: a real service. It is a small HTTP server written for these
tests, with the rules of the checks and nothing more (see the list at the end
of this text), and a test that passes on it shows what the product does when a
store answers as the design needs, not what any real service does.

It runs on the loopback address with a port the system gives, started and
stopped by the handle a test holds: a thread and a socket. It logs nothing: a
signed link carries its signature in its query, so no request line is printed.

What it answers: the upload of an object through a link and of one part of a
multipart upload, with the signature made again and the body's sha256 checked (`unchecked` leaves
a check out);
`GetBucketVersioning`, `GetBucketEncryption` and `GetObjectLockConfiguration`
as a test sets them; the listing of versions; and `DeleteObject`, with or
without a version ID, in one call for up to a thousand of them; and one page of
the listing of versions at a time when `page_size` is set.

For the acts of the Controller on the files of a file set (#527, PR 4a) it
also answers `Get Object`; a `Put Object` the Controller makes itself, with
its checksum and "don't overwrite"; and `ListObjectsV2` by prefix, in pages
of the size the request asks for. It knows path-style
addressing, one bucket, the checksum
header `x-amz-checksum-sha256` and "don't overwrite" as `*` only. It does not
answer the other calls of a multipart upload, chunked uploads or security
tokens; a request it does not know gets 501. A delete follows the documentation of S3: by version ID, and a delete
without one inserts a delete marker where versioning is enabled or suspended.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import ssl
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self, cast
from urllib.parse import parse_qsl, quote, unquote, urlsplit
from xml.etree import ElementTree
from xml.sax.saxutils import escape

LOOPBACK = "127.0.0.1"
XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n'
S3_XMLNS = "http://s3.amazonaws.com/doc/2006-03-01/"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
NO_CONFIGURATION = "The bucket does not have this configuration."
PUT_PART = 1024 * 1024
"""How many bytes of the body of a `PUT` are read before `during_put` is called."""


class FileStore:
    """
    The stand-in's state and its server. `with FileStore(...) as store:` starts
    and stops it.

    A test sets the answers the checks read:
    `versioning` (`Enabled`, `Suspended`, `off`, `error`, or any other text to
    stand for a store that says nothing useful), `encryption` (the rules of a
    default encryption configuration, `None` for a bucket without one, or
    `error`) and `object_lock` (`False`, `True` or `error`). `error` answers
    503, as a store that cannot be reached does; `unsupported` answers 501, as a
    store that does not make the call does.

    `versions` is every version and delete marker the store holds, in the order
    they were made: `{"key", "id", "body"}` with `body` `None` for a delete
    marker. `put` makes a version without a request, to prepare a state.
    `failures` holds the type names of the stand-in's own errors.

    A test sets configuration while requests are quiescent. Request handlers
    snapshot their knobs under `_lock`; bucket, region, signing keys and the
    server lifecycle stay fixed for the server's life.
    """

    def __init__(
        self, *, bucket: str, access_key_id: str, secret_access_key: str, region: str = "us-east-1"
    ):
        self.bucket = bucket
        self.region = region
        self._keys = {access_key_id: secret_access_key}
        self._lock = threading.RLock()
        self.versioning: Any = "off"
        self.encryption: Any = None
        self.object_lock: Any = False
        self.redirect: int | None = None
        """The status sent to any upload the stand-in would take, in place of 200:
        a store that answers a redirect."""
        self.unchecked: set[str] = set()
        """The checks the stand-in leaves out, by name: `signature` makes it send
        no request back for a signature that differs from the one it makes again,
        as a store that only looks for the signed headers does. The signed headers
        must still be there, and the checksum must still match."""
        self.page_size: int | None = None
        """The most versions and delete markers one page of the listing of the
        versions holds; every entry is on one page when it is unset."""
        self.undeletable: set[str] = set()
        """The IDs of versions and delete markers the stand-in answers it did not
        remove, when it is asked to remove several at a time."""
        self.uploads: dict[str, int] = {}
        """The status sent to an upload in place of its refusal, by the error code
        of the refusal: `{"BadDigest": 501}` answers 501 where the stand-in would
        answer 400."""
        self.versions: list[dict[str, Any]] = []
        self.places: dict[tuple[str, str], int] = {}
        """Where every version and delete marker was made, by key and by version
        ID, counting from 0. A place stays after its version is removed, so a
        listing goes on after the markers of its request even then."""
        self.made = 0
        """How many versions and delete markers were made."""
        self.listings: list[tuple[str, str]] = []
        """Every listing of the objects asked for since the test cleared the list:
        the prefix and the key the request asks to start after (an empty text
        when it asks for none)."""
        self.objects_page: int | None = None
        """The most keys one page of the listing of objects holds when the request
        asks for none; every key is on one page when it is unset."""
        self.refusal: int | None = None
        """The status sent in place of any answer to a request on an object or on
        the listing of objects: a store that cannot be reached (503) or that
        refuses the credentials (403)."""
        self.parts: dict[tuple[str, str, int], bytes] = {}
        self.failures: list[str] = []
        self.now = _now
        """The clock; a test sets it to make a link expired."""
        self.refuse_links = 0
        """How many requests through a link are refused next, be it one to upload
        or one to download, each with the 403 a store answers to a link that
        ran out or was not signed right; each such request takes one off the
        count."""
        self.during_put: Callable[[str], None] | None = None
        """A call made after the first `PUT_PART` bytes of the body of a `PUT`
        were read and before the rest, with the key of the object: a test
        changes a file in the middle of its sending. The body of any other
        request is read at once."""
        self.early: tuple[int, int, float] | None = None
        """When set, the status the stand-in answers to the next upload through a
        link, the bytes of its body it reads first, and for how many seconds it
        then holds the connection open without reading on; the rest of the body
        is not read."""
        self.silent: float = 0.0
        """When above zero, for how many seconds the next upload through a link
        is held with nothing of its body read and nothing answered: a store
        that answers nothing. The count is set back to zero then."""
        self.refuse_unread = 0
        """How many requests through a link are refused next before their body
        is read, each with the 403 a store answers to a link that ran out. The
        connection is closed then, with its body unread."""
        self.answers: deque[dict[str, Any]] = deque()
        """The answers made for the next requests through a link, one per
        request, in order ([`FileStore.then`]). A request through a link that
        has no answer made goes on as the stand-in answers it."""
        self.link_requests: list[str] = []
        """The methods of the requests made through a link, as `PUT` or `GET`,
        since the test cleared the list."""
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self._scheme = "http"
        """What the server speaks: `http`, or `https` when it was started over TLS."""

    def _running(self) -> tuple[_Server, threading.Thread]:
        """The server and its thread; stops when the stand-in is not started."""
        if self._server is None or self._thread is None:
            raise RuntimeError("the stand-in is not started")
        return self._server, self._thread

    @property
    def endpoint_url(self) -> str:
        server, _ = self._running()
        return f"{self._scheme}://{LOOPBACK}:{server.server_address[1]}"

    def start(self, context: ssl.SSLContext | None = None) -> None:
        """Starts the server, over TLS when a `context` is given."""
        self._server = _Server((LOOPBACK, 0), _Handler)
        if context is not None:
            self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
            self._scheme = "https"
        self._server.store = self
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stops the server by its handles: the thread's loop and the socket."""
        server, thread = self._running()
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def then(self, times: int = 1, **what: Any) -> None:
        """Makes the answer of each of the next `times` requests through a
        link. `status` is the status the stand-in answers, with a text that
        says `MARKER` (as the text of a store that failed); `drop` closes the
        connection without an answer, after reading the body when the value is
        `read`; `hold` keeps the connection open for that many seconds without
        reading the body or answering; `short` answers a download with the
        first so many bytes of the file only. With `keep` true, an upload is
        kept before its answer, as one is whose answer of 200 was lost."""
        with self._lock:
            self.answers.extend([what] * times)

    def put(self, key: str, body: bytes) -> None:
        self._store(key, body)

    def keys(self) -> list[str]:
        """The keys with a version or a delete marker, each once, in order."""
        with self._lock:
            return list(dict.fromkeys(v["key"] for v in self.versions))

    def _store(self, key: str, body: bytes) -> None:
        with self._lock:
            if self.versioning == "Enabled":
                self._add(key, _new_id(), body)
                return
            kept = [v for v in self.versions if not (v["key"] == key and v["id"] == "null")]
            kept.append(self._add(key, "null", body))
            self.versions[:] = kept

    def _add(self, key: str, version_id: str, body: bytes | None) -> dict[str, Any]:
        """Puts a version, or a delete marker for `body` `None`, in the store with
        its place in the order of the store."""
        with self._lock:
            self.made += 1
            version = {"key": key, "id": version_id, "body": body}
            self.versions.append(version)
            self.places[(key, version_id)] = self.made - 1
            return version

    def _delete(self, key: str, version_id: str | None) -> None:
        with self._lock:
            if version_id is not None:
                self.versions[:] = [
                    v for v in self.versions if not (v["key"] == key and v["id"] == version_id)
                ]
                return
            # A delete without a version: with versioning on, or suspended, a delete
            # marker is inserted; otherwise the one version is removed.
            if self.versioning != "Enabled":
                self.versions[:] = [
                    v for v in self.versions if not (v["key"] == key and v["id"] == "null")
                ]
            if self.versioning in ("Enabled", "Suspended"):
                self._add(key, _new_id(), None)

    # The signature.

    def auth_error(
        self, method: str, path: str, query: str, headers: Any, body: bytes
    ) -> str | None:
        """The error code of a request that is not signed the way its maker says,
        or `None`. The signature is made again from the request as it came: the
        method, the path, the query, the headers the request names as signed, and
        the body's hash."""
        with self._lock:
            unchecked = set(self.unchecked)
            now = self.now
        # The query as the signature is made over it: every parameter but the
        # signature, each name and value URI-encoded, in order of the names.
        pairs = sorted(
            f"{quote(name, safe='-_.~')}={quote(value, safe='-_.~')}"
            for name, value in parse_qsl(query, keep_blank_values=True)
            if name != "X-Amz-Signature"
        )
        query_values = dict(parse_qsl(query, keep_blank_values=True))
        if "X-Amz-Algorithm" in query_values:
            # A request signed in its query, as a link is.
            if query_values["X-Amz-Algorithm"] != "AWS4-HMAC-SHA256":
                return "AuthorizationQueryParametersError"
            date = query_values.get("X-Amz-Date", "")
            credential = query_values.get("X-Amz-Credential", "")
            given = query_values.get("X-Amz-Signature", "")
            names = query_values.get("X-Amz-SignedHeaders", "").split(";")
            payload = headers.get("x-amz-content-sha256") or UNSIGNED_PAYLOAD
        else:
            # A request signed in its Authorization header.
            rest = headers.get("Authorization", "").partition(" ")[2]
            fields = dict(field.strip().partition("=")[::2] for field in rest.split(","))
            date = headers.get("x-amz-date", "")
            credential = fields.get("Credential", "")
            given = fields.get("Signature", "")
            names = fields.get("SignedHeaders", "").split(";")
            payload = headers.get("x-amz-content-sha256", "")
        canonical_query = "&".join(sorted(pairs))
        scope = credential.split("/")
        if len(scope) != 5 or scope[1:] != [date[:8], self.region, "s3", "aws4_request"]:
            return "SignatureDoesNotMatch"
        if scope[0] not in self._keys:
            return "InvalidAccessKeyId"
        if (
            not names
            or names != sorted(names)
            or names != [n.strip() for n in names]
            or "host" not in names
        ):
            return "SignatureDoesNotMatch"
        lines = []
        for name in names:
            values = headers.get_all(name)
            if values is None:
                # A header the signature was made with is not in the request.
                return "SignatureDoesNotMatch"
            lines.append(f"{name}:{' '.join(','.join(values).split())}")
        if payload != UNSIGNED_PAYLOAD and payload != hashlib.sha256(body).hexdigest():
            return "XAmzContentSHA256Mismatch"
        canonical = "\n".join(
            (method, path, canonical_query, "\n".join(lines), "", ";".join(names), payload)
        )
        key = ("AWS4" + self._keys[scope[0]]).encode()
        for part in (date[:8], self.region, "s3", "aws4_request"):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        string_to_sign = "\n".join(
            (
                "AWS4-HMAC-SHA256",
                date,
                "/".join(scope[1:]),
                hashlib.sha256(canonical.encode()).hexdigest(),
            )
        )
        made = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(made, given) and "signature" not in unchecked:
            return "SignatureDoesNotMatch"
        if "X-Amz-Algorithm" in query_values:
            try:
                end = datetime.strptime(date, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC) + timedelta(
                    seconds=int(query_values.get("X-Amz-Expires", ""))
                )
            except ValueError:
                return "AuthorizationQueryParametersError"
            if now() > end:
                # A link that is too old is refused, like any other.
                return "AccessDenied"
        return None

    # The answers, as a service gives them.

    def bucket_answer(self, name: str, query: dict[str, str]) -> tuple[int, str]:
        with self._lock:
            setting = getattr(self, {"object-lock": "object_lock"}.get(name, name))
        if setting == "error":
            return 503, _error("SlowDown", "Please reduce your request rate.")
        if setting == "unsupported":
            # The store says it does not make this call.
            return 501, _error("NotImplemented", "A header you provided is not implemented.")
        if setting is None or setting is False:
            code = {"object-lock": "ObjectLockConfigurationNotFoundError"}.get(
                name, "ServerSideEncryptionConfigurationNotFoundError"
            )
            return 404, _error(code, NO_CONFIGURATION)
        if name == "versioning":
            return (
                200,
                f"{XML_HEAD}<VersioningConfiguration><Status>{escape(str(setting))}</Status></VersioningConfiguration>",
            )
        if name == "encryption":
            rules = "".join(
                "<Rule><ApplyServerSideEncryptionByDefault>"
                f"<SSEAlgorithm>{escape(rule['SSEAlgorithm'])}</SSEAlgorithm>"
                + (
                    f"<KMSMasterKeyID>{escape(rule['KMSMasterKeyID'])}</KMSMasterKeyID>"
                    if rule.get("KMSMasterKeyID")
                    else ""
                )
                + "</ApplyServerSideEncryptionByDefault></Rule>"
                for rule in setting
            )
            return 200, (
                f"{XML_HEAD}<ServerSideEncryptionConfiguration "
                f'xmlns="{S3_XMLNS}">{rules}</ServerSideEncryptionConfiguration>'
            )
        return 200, (
            f"{XML_HEAD}<ObjectLockConfiguration><ObjectLockEnabled>Enabled</ObjectLockEnabled>"
            "</ObjectLockConfiguration>"
        )

    def objects_xml(
        self, prefix: str, token: str = "", most: int | None = None, after: str = ""
    ) -> str:
        """One page of the answer to the listing of objects by prefix: the keys
        that start with `prefix`, in order, each with the size of its newest
        version, when that is not a delete marker (a key whose newest version is
        a marker is left out). The page holds the keys after the one `token`
        names, as many as `most` says, or as `objects_page` says when the
        request asks for none. The token of the next page is the last key of
        this one, when there is a next page. `after` is the key the request asks
        to start after (`start-after`, as S3 names it), honoured when no token is
        given, as S3 does."""
        with self._lock:
            latest: dict[str, Any] = {}
            for v in self.versions:
                latest[v["key"]] = v
            page_size = self.objects_page
        keys = sorted(
            key for key, v in latest.items() if key.startswith(prefix) and v["body"] is not None
        )
        if token:
            keys = [key for key in keys if key > token]
        elif after:
            keys = [key for key in keys if key > after]
        size = page_size if most is None else most
        page = keys if size is None else keys[:size]
        out = [
            f"<Contents><Key>{escape(key)}</Key><Size>{len(latest[key]['body'])}</Size></Contents>"
            for key in page
        ]
        more = len(page) < len(keys)
        end = (
            "<IsTruncated>true</IsTruncated>"
            f"<NextContinuationToken>{escape(page[-1])}</NextContinuationToken>"
            if more
            else "<IsTruncated>false</IsTruncated>"
        )
        return f"{XML_HEAD}<ListBucketResult>{''.join(out)}{end}</ListBucketResult>"

    def versions_xml(self, prefix: str, key_marker: str = "", version_marker: str = "") -> str:
        """One page of the answer to the listing of versions: the entries that
        start with `prefix`, from the one after the key and the version ID named
        as the markers of the request, as many as `page_size` when it is set.
        The markers of the next page are named when there is one.

        The order is the one of the service: by key, and inside a key the last
        made first. A listing goes on after the place of the markers even when
        that version is gone, as a removal during the listing makes happen."""

        with self._lock:
            versions = list(self.versions)
            places = dict(self.places)
            page_size = self.page_size

        def order(version: dict[str, Any]) -> tuple[str, int]:
            return (version["key"], -places[(version["key"], version["id"])])

        entries = sorted((v for v in versions if v["key"].startswith(prefix)), key=order)
        marker = (key_marker, version_marker)
        if marker in places:
            place = (key_marker, -places[marker])
            entries = [v for v in entries if order(v) > place]
        page = entries if page_size is None else entries[:page_size]
        latest: dict[str, Any] = {}
        for v in versions:
            latest[v["key"]] = v
        out = []
        for v in page:
            tag = "Version" if v["body"] is not None else "DeleteMarker"
            out.append(
                f"<{tag}><Key>{escape(v['key'])}</Key><VersionId>{escape(v['id'])}</VersionId>"
                f"<IsLatest>{str(v is latest[v['key']]).lower()}</IsLatest>"
            )
            if v["body"] is not None:
                out.append(f"<Size>{len(v['body'])}</Size>")
            out.append(f"</{tag}>")
        more = len(page) < len(entries)
        end = (
            f"<IsTruncated>true</IsTruncated>"
            f"<NextKeyMarker>{escape(page[-1]['key'])}</NextKeyMarker>"
            f"<NextVersionIdMarker>{escape(page[-1]['id'])}</NextVersionIdMarker>"
            if more
            else "<IsTruncated>false</IsTruncated>"
        )
        return f"{XML_HEAD}<ListVersionsResult>" + "".join(out) + end + "</ListVersionsResult>"


def _now() -> datetime:
    return datetime.now(UTC)


def _new_id() -> str:
    return os.urandom(16).hex()


def _error(code: str, message: str) -> str:
    return f"{XML_HEAD}<Error><Code>{code}</Code><Message>{escape(message)}</Message></Error>"


class _Server(ThreadingHTTPServer):
    """The stand-in's server: it holds the store, and prints no traceback."""

    # The queue of 5 that is the default is shorter than the 16 connections
    # that a send with jobs=16 opens at once, so a connection was reset or
    # timed out at times on a busy machine.
    request_queue_size = 128

    store: FileStore

    def handle_error(self, request: Any, client_address: Any) -> None:
        """`socketserver` prints a traceback for a dropped request otherwise; the
        handler has counted it instead."""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        """No request line is logged: a link's query holds its signature."""
        del format, args

    def do_GET(self) -> None:
        self.answer()

    def do_PUT(self) -> None:
        self.answer()

    def do_DELETE(self) -> None:
        self.answer()

    def do_POST(self) -> None:
        self.answer()

    def answer(self) -> None:
        store = cast(_Server, self.server).store
        through = "X-Amz-Algorithm" in self.path
        what = None
        with store._lock:
            if through:
                store.link_requests.append(self.command)
            if through and store.answers:
                what = store.answers.popleft()
        if what is not None:
            if "drop" in what:
                if what["drop"] == "read":
                    self.rfile.read(int(self.headers.get("Content-Length", "0")))
                return
            if "hold" in what:
                time.sleep(float(what["hold"]))
                return
            if "short" in what:
                key = unquote(urlsplit(self.path).path).split("/", 2)[-1]
                with store._lock:
                    latest = [w for w in store.versions if w["key"] == key][-1:]
                    body = latest[0]["body"][: int(what["short"])] if latest else b""
                    length = len(latest[0]["body"])
                self.send_response(200)
                self.send_header("Content-Length", str(length))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
            if what.get("keep") and self.command == "PUT":
                # The upload is kept as the stand-in keeps one, as a store does
                # that took the body and lost its answer.
                key = unquote(urlsplit(self.path).path).split("/", 2)[-1]
                store._store(key, self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            self._send(int(what["status"]), "MARKER")
            return
        with store._lock:
            early = store.early
            if early is not None and self.command == "PUT" and through:
                store.early = None
        if early is not None and self.command == "PUT" and through:
            status, read, held = early
            try:
                self.rfile.read(read)
            except OSError:
                pass
            self._send(status)
            if held:
                # The connection stays open, with the rest of the body unread.
                time.sleep(held)
            return
        with store._lock:
            silent = store.silent if self.command == "PUT" and through else 0.0
            if silent:
                store.silent = 0.0
        if silent:
            time.sleep(silent)
            return
        with store._lock:
            refused = bool(store.refuse_unread) and self.command == "PUT" and through
            if refused:
                store.refuse_unread -= 1
        if refused:
            self._send(403, _error("AccessDenied", "Access Denied."))
            return
        with store._lock:
            during_put = store.during_put
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if during_put is None or self.command != "PUT":
                body = self.rfile.read(length)
            else:
                first = self.rfile.read(min(length, PUT_PART))
        except ValueError, OSError:
            body, length, first = b"", 0, b""
        if during_put is not None and self.command == "PUT":
            key = unquote(urlsplit(self.path).path).split("/", 2)[-1]
            during_put(key)
            try:
                body = first + self.rfile.read(length - len(first))
            except OSError:
                body = first
        try:
            self._answer(store, body)
        except Exception as exc:  # noqa: BLE001
            with store._lock:
                store.failures.append(type(exc).__name__)
            self._send(500, _error("InternalError", "The stand-in failed."))

    def _send(self, status: int, text: str = "") -> None:
        if status in (400, 403, 412) and self.command == "PUT":
            # The status a test set for an upload refused with this error code.
            code = text.partition("<Code>")[2].partition("</Code>")[0]
            store = cast(_Server, self.server).store
            with store._lock:
                status = store.uploads.get(code, status)
        data = text.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _answer(self, store: FileStore, body: bytes) -> None:
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        items = path.split("/")[1:]
        bucket, key = (items[0] if items else ""), "/".join(items[1:])
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        if bucket != store.bucket:
            self._send(404, _error("NoSuchBucket", "The specified bucket does not exist."))
            return
        with store._lock:
            refused = bool(store.refuse_links) and "X-Amz-Algorithm" in query
            if refused:
                store.refuse_links -= 1
        if refused:
            self._send(403, _error("AccessDenied", "Access Denied."))
            return
        code = store.auth_error(self.command, parts.path, parts.query, self.headers, body)
        if code is not None:
            self._send(403, _error(code, "The request is not signed right."))
            return
        listed = self.command == "GET" and not key and query.get("list-type") == "2"
        with store._lock:
            if listed:
                store.listings.append((query.get("prefix", ""), query.get("start-after", "")))
            refusal = store.refusal
        if (key or listed) and refusal is not None:
            code = "AccessDenied" if refusal == 403 else "SlowDown"
            self._send(refusal, _error(code, "The request is refused."))
            return
        if self.command == "GET" and key and "uploadId" not in query:
            self._get(store, key)
            return
        if listed:
            asked = query.get("max-keys", "")
            self._send(
                200,
                store.objects_xml(
                    query.get("prefix", ""),
                    query.get("continuation-token", ""),
                    int(asked) if asked.isdigit() else None,
                    query.get("start-after", ""),
                ),
            )
            return
        if self.command == "GET" and not key:
            for name in ("object-lock", "encryption", "versioning"):
                if name in query:
                    status, text = store.bucket_answer(name, query)
                    self._send(status, text)
                    return
            if "versions" in query:
                self._send(
                    200,
                    store.versions_xml(
                        query.get("prefix", ""),
                        query.get("key-marker", ""),
                        query.get("version-id-marker", ""),
                    ),
                )
                return
        if self.command == "POST" and not key and "delete" in query:
            self._delete_many(store, body)
            return
        if self.command == "DELETE" and key:
            store._delete(key, query.get("versionId"))
            self._send(204)
            return
        if self.command == "PUT" and key:
            self._put(store, key, query, body)
            return
        self._send(501, _error("NotImplemented", "A header you provided is not implemented."))
        return

    def _get(self, store: FileStore, key: str) -> None:
        """`GetObject`: the newest version of the key, or `NoSuchKey` when the
        key has none or its newest version is a delete marker."""
        with store._lock:
            latest = [w for w in store.versions if w["key"] == key][-1:]
            body = latest[0]["body"] if latest else None
        if body is None:
            self._send(404, _error("NoSuchKey", "The specified key does not exist."))
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _delete_many(self, store: FileStore, body: bytes) -> None:
        """`DeleteObjects`: every version named in the body is removed, except the
        ones in `undeletable`, which are answered as errors."""
        root = ElementTree.fromstring(body)
        errors = []
        with store._lock:
            for item in root.iter():
                if item.tag.rpartition("}")[2] != "Object":
                    continue
                fields = {child.tag.rpartition("}")[2]: child.text or "" for child in item}
                key = fields.get("Key", "")
                version_id = fields.get("VersionId")
                if version_id in store.undeletable:
                    errors.append(
                        f"<Error><Key>{escape(key)}</Key><VersionId>{escape(version_id or '')}</VersionId>"
                        "<Code>AccessDenied</Code><Message>Access Denied.</Message></Error>"
                    )
                else:
                    store._delete(key, version_id)
        self._send(200, f"{XML_HEAD}<DeleteResult>{''.join(errors)}</DeleteResult>")

    def _put(self, store: FileStore, key: str, query: dict[str, str], body: bytes) -> None:
        signed = self.headers.get("x-amz-checksum-sha256")
        if (
            signed is not None
            and signed != base64.b64encode(hashlib.sha256(body).digest()).decode()
        ):
            self._send(
                400,
                _error(
                    "BadDigest",
                    "The checksum value you specified did not match the checksum value calculated for the request.",
                ),
            )
            return
        if "partNumber" in query and "uploadId" in query:
            with store._lock:
                store.parts[(key, query["uploadId"], int(query["partNumber"]))] = body
            self._send(200)
            return
        refused = False
        with store._lock:
            if self.headers.get("if-none-match") == "*":
                latest = [w for w in store.versions if w["key"] == key][-1:]
                # The newest version of the key exists and is not a delete marker.
                refused = bool(latest and latest[0]["body"] is not None)
            if not refused:
                store._store(key, body)
            status = 200 if store.redirect is None else store.redirect
        if refused:
            self._send(
                412,
                _error(
                    "PreconditionFailed",
                    "At least one of the preconditions you specified did not hold.",
                ),
            )
            return
        self._send(status)
