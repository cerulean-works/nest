"""The stand-in for the file store is shown to refuse what a store must refuse
(#527). The links are made by the product's client; the requests go over HTTP
to the stand-in on the loopback address with nothing replaced."""

import base64
import hashlib
import http.client
import logging
import os
import re
import socket
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from email.message import Message
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import boto3
import botocore.auth
import botocore.exceptions
import pytest
from botocore.exceptions import ClientError
from botocore.parsers import ResponseParserError, RestXMLParser
from file_store_standin import NO_CONFIGURATION, FileStore, _Handler

from nest import files
from nest.files import PASSED, REFUSED, UNREACHABLE, FileBucketClient

BUCKET = "nest-files-test"


def sha_of(size=10):
    """The sha256 of a file of that many zero bytes, as a link is made for it."""
    return hashlib.sha256(bytes(size)).hexdigest()


KEY_ID = "testing"
SECRET = "testing-secret"
RULES = [{"SSEAlgorithm": "AES256"}]


@pytest.fixture
def store():
    with FileStore(bucket=BUCKET, access_key_id=KEY_ID, secret_access_key=SECRET) as held:
        held.encryption = RULES
        yield held


@pytest.fixture(autouse=True)
def nest_logs_reach_the_root():
    """The records of the loggers of Nest reach the root logger for a test, and
    what was found at the start is put back after it.

    A test that calls the real `configure_logging()` and ran before in the same
    process leaves two things on the `nest` logger: `propagate` at `False`, and
    a level of its own (INFO unless `NEST_LOG_LEVEL` says otherwise) that stops
    a DEBUG record. The tests here that hold every record on the root logger
    would then miss their own."""
    logger = logging.getLogger("nest")
    was = logger.propagate, logger.level
    logger.propagate, logger.level = True, logging.NOTSET
    try:
        yield
    finally:
        logger.propagate, logger.level = was


def client(store, **changes):
    settings = {
        "bucket": BUCKET,
        "region": "us-east-1",
        "access_key_id": KEY_ID,
        "secret_access_key": SECRET,
        "endpoint_url": None if store is None else store.endpoint_url,
        "path_style": True,
        "link_seconds": 900,
    }
    # Typed as any: a test changes one setting to a value of another type.
    arguments: Any = {**settings, **changes}
    return FileBucketClient(**arguments)


def link(client_, key="dir/file", body=b"the bytes of a file"):
    return (
        *client_.upload_link(key, size=len(body), sha256=hashlib.sha256(body).hexdigest()),
        body,
    )


def answer(url, headers, body):
    """The status and the error code of the answer, sent by a plain client."""
    request = urllib.request.Request(url, data=body, headers=headers, method="PUT")
    try:
        with urllib.request.urlopen(request, timeout=20) as got:
            return got.status, ""
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode().split("<Code>")[1].split("</Code>")[0]


def test_a_correct_upload_is_taken(store):
    url, headers, body = link(client(store))
    assert answer(url, headers, body) == (200, "")
    assert [(v["key"], v["body"]) for v in store.versions] == [("dir/file", body)]


def test_a_scripted_short_get_of_a_missing_key_sends_no_response(store):
    store.then(short=2, status=200)
    target = urlsplit(client(store).download_link("missing"))
    assert target.hostname is not None and target.port is not None
    connection = http.client.HTTPConnection(target.hostname, target.port, timeout=20)
    try:
        connection.request("GET", f"{target.path}?{target.query}")
        with pytest.raises(http.client.RemoteDisconnected):
            connection.getresponse()
    finally:
        connection.close()

    store.put("dir/file", b"faces")
    store.then(short=2, status=200)
    with urllib.request.urlopen(client(store).download_link("dir/file"), timeout=20) as response:
        assert response.status == 200
        assert response.headers["Content-Length"] == "5"
        assert response.read(2) == b"fa"


def test_concurrent_uploads_keep_every_object(store):
    """Real simultaneous writes cannot overwrite one another's store additions."""
    calls = [(f"dir/{number:04}", str(number).encode()) for number in range(1008)]

    def write(group):
        for key, body in group:
            store.put(key, body)

    previous = sys.getswitchinterval()
    try:
        sys.setswitchinterval(0.000001)
        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(write, (calls[number::16] for number in range(16))))
    finally:
        sys.setswitchinterval(previous)

    assert len(store.versions) == len(calls)
    assert {version["key"] for version in store.versions} == {
        f"dir/{number:04}" for number in range(1008)
    }
    assert store.failures == []


class LockCheckedVersions(list):
    """A versions list that makes an unlocked snapshot or replacement fail."""

    def __init__(self, lock):
        super().__init__()
        self._lock = lock

    def _check(self):
        assert self._lock._is_owned(), "versions touched without the store lock"

    def __iter__(self):
        self._check()
        return super().__iter__()

    def __setitem__(self, key, value):
        self._check()
        super().__setitem__(key, value)

    def append(self, value):
        self._check()
        super().append(value)


def test_store_read_modify_write_uses_the_owning_lock(store):
    # On the base this adds an unused lock: the unchecked snapshot then fails.
    lock = getattr(store, "_lock", threading.RLock())
    store._lock = lock
    store.versions = LockCheckedVersions(lock)

    store.put("dir/file", b"faces")

    assert store.keys() == ["dir/file"]
    with pytest.raises(AssertionError, match="versions touched without the store lock"):
        list(store.versions)
    with pytest.raises(AssertionError, match="versions touched without the store lock"):
        store.versions[:] = []
    with pytest.raises(AssertionError, match="versions touched without the store lock"):
        store.versions.append({})


class Meeting:
    """One forced meeting between an operation's read and its replacement.

    The main thread arms the meeting by iterating `versions`. If its outer lock
    is released while armed, a split implementation lets the competitor finish
    there. The fixed implementation replaces `versions` first, which disarms
    the meeting; `finish` then lets the competitor run after the operation.
    """

    def __init__(self):
        self.condition = threading.Condition()
        self.owner = threading.current_thread()
        self.armed = False
        self.released = False
        self.main_done = False
        self.competitor_done = False

    def arm(self):
        if threading.current_thread() is self.owner:
            self.armed = True

    def disarm(self):
        if threading.current_thread() is self.owner:
            self.armed = False

    def outer_released(self):
        with self.condition:
            if not self.armed:
                return
            self.released = True
            self.condition.notify_all()
            assert self.condition.wait_for(lambda: self.competitor_done, timeout=10)

    def finish(self):
        with self.condition:
            self.main_done = True
            self.condition.notify_all()

    def compete(self, call, errors):
        try:
            with self.condition:
                assert self.condition.wait_for(lambda: self.released or self.main_done, timeout=10)
            call()
        except Exception as error:  # noqa: BLE001 - a thread's fault is its result
            errors.append(error)
        finally:
            with self.condition:
                self.competitor_done = True
                self.condition.notify_all()


class MeetingLock:
    """An RLock wrapper that reports an armed outermost release to `Meeting`."""

    def __init__(self, lock, meeting):
        self.lock = lock
        self.meeting = meeting
        self.local = threading.local()

    def __enter__(self):
        self.lock.acquire()
        self.local.depth = getattr(self.local, "depth", 0) + 1
        return self

    def __exit__(self, *args):
        outer = self.local.depth == 1
        self.local.depth -= 1
        self.lock.release()
        if outer and threading.current_thread() is self.meeting.owner:
            self.meeting.outer_released()
        return False

    def __getattr__(self, name):
        return getattr(self.lock, name)


class MeetingVersions(list):
    """Checked read/replacement points of a store operation under `Meeting`."""

    def __init__(self, versions, meeting, lock):
        super().__init__(versions)
        self.meeting = meeting
        self.lock = lock

    def _check(self):
        assert self.lock._is_owned(), "versions touched without the store lock"

    def __iter__(self):
        self._check()
        self.meeting.arm()
        return super().__iter__()

    def __setitem__(self, key, value):
        self._check()
        self.meeting.disarm()
        super().__setitem__(key, value)

    def append(self, value):
        self._check()
        super().append(value)


def forced_meeting(store, operation, competitor):
    """Runs `operation` and `competitor` at the one deterministic meeting."""
    meeting = Meeting()
    store._lock = MeetingLock(store._lock, meeting)
    store.versions = MeetingVersions(store.versions, meeting, store._lock)
    errors = []
    thread = threading.Thread(target=meeting.compete, args=(competitor, errors))
    thread.start()
    try:
        operation()
    finally:
        meeting.finish()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert errors == []


def held_versions(store):
    """A consistent snapshot, also when `versions` checks lock ownership."""
    with store._lock:
        return list(store.versions)


def test_two_uploads_cannot_lose_an_update_at_a_forced_meeting(store):
    forced_meeting(
        store,
        lambda: store.put("dir/main", b"main"),
        lambda: store.put("dir/other", b"other"),
    )

    assert {version["key"]: version["body"] for version in held_versions(store)} == {
        "dir/main": b"main",
        "dir/other": b"other",
    }


def test_versioned_delete_and_upload_cannot_lose_the_upload_at_a_meeting(store):
    store.put("dir/file", b"old")

    forced_meeting(
        store,
        lambda: store._delete("dir/file", "null"),
        lambda: store.put("dir/file", b"new"),
    )

    assert [(version["key"], version["body"]) for version in held_versions(store)] == [
        ("dir/file", b"new")
    ]


def direct_put(store, body):
    """One `_Handler._put` with `If-None-Match`, without a socket."""
    handler = object.__new__(_Handler)
    headers = Message()
    headers["if-none-match"] = "*"
    handler.headers = headers
    statuses = []

    def send(status, text=""):
        assert not store._lock._is_owned(), "the response is sent under the store lock"
        statuses.append(status)

    handler._send = send
    handler._put(store, "dir/file", {}, body)
    return statuses


def test_conditional_check_and_put_are_atomic_at_a_forced_meeting(store):
    statuses = {}

    def main():
        statuses["main"] = direct_put(store, b"main")

    def other():
        statuses["other"] = direct_put(store, b"other")

    forced_meeting(store, main, other)

    assert statuses == {"main": [200], "other": [412]}
    assert [(version["key"], version["body"]) for version in held_versions(store)] == [
        ("dir/file", b"main")
    ]


def test_other_bytes_than_the_link_signed_are_refused(store):
    url, headers, body = link(client(store))
    assert answer(url, headers, b"x" * len(body)) == (400, "BadDigest")
    assert store.versions == []


def test_a_changed_signature_is_refused(store):
    url, headers, body = link(client(store))
    last = "0" if url[-1] != "0" else "1"
    assert answer(url[:-1] + last, headers, body) == (403, "SignatureDoesNotMatch")
    assert store.versions == []


def test_a_signed_header_left_out_or_changed_is_refused(store):
    url, headers, body = link(client(store))
    without = {name: value for name, value in headers.items() if name != "if-none-match"}
    assert answer(url, without, body) == (403, "SignatureDoesNotMatch")
    assert answer(url, {**headers, "if-none-match": "other"}, body) == (
        403,
        "SignatureDoesNotMatch",
    )
    assert store.versions == []


def test_a_second_upload_of_the_key_is_refused(store):
    url, headers, body = link(client(store))
    assert answer(url, headers, body)[0] == 200
    assert answer(*link(client(store))[:2], body) == (412, "PreconditionFailed")
    assert [(v["body"]) for v in store.versions] == [body]


def test_during_put_is_read_once_under_lock_and_called_without_it(store):
    reads, calls = [], []

    def changing(key):
        calls.append((key, store._lock._is_owned()))

    def reading(self):
        reads.append(self._lock._is_owned())
        return changing

    with mock.patch.object(FileStore, "during_put", new=property(reading), create=True):
        assert answer(*link(client(store))) == (200, "")

    assert reads == [True]
    assert calls == [("dir/file", False)]


def test_a_link_after_its_lifetime_is_refused(store):
    url, headers, body = link(client(store))
    store.now = lambda: datetime.now(UTC) + timedelta(days=2)
    assert answer(url, headers, body) == (403, "AccessDenied")


def test_refusal_is_read_once_under_the_store_lock(store):
    reads = []

    def reading(self):
        reads.append(self._lock._is_owned())
        return 503

    with mock.patch.object(FileStore, "refusal", new=property(reading), create=True):
        assert answer(*link(client(store))) == (503, "SlowDown")

    assert reads == [True]


def test_upload_status_mapping_is_read_once_under_the_store_lock(store):
    reads = []
    url, headers, body = link(client(store))

    def reading(self):
        reads.append(self._lock._is_owned())
        return {"BadDigest": 501}

    with mock.patch.object(FileStore, "uploads", new=property(reading), create=True):
        assert answer(url, headers, b"x" * len(body)) == (501, "BadDigest")

    assert reads == [True]


def test_an_access_key_the_store_does_not_know_is_refused(store):
    url, headers, body = link(client(store, access_key_id="another"))
    assert answer(url, headers, body) == (403, "InvalidAccessKeyId")


def test_the_upload_of_one_part_is_checked_the_same_way(store):
    import botocore.auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    def part(number):
        request = AWSRequest(
            method="PUT",
            url=f"{store.endpoint_url}/{BUCKET}/dir/part",
            params={"partNumber": number, "uploadId": "upload-1"},
        )
        botocore.auth.S3SigV4QueryAuth(
            Credentials(KEY_ID, SECRET), "s3", "us-east-1", expires=900
        ).add_auth(request)
        return request.url

    body = b"the bytes of one part"
    headers = {"Content-Length": str(len(body))}
    assert answer(part(1), headers, body) == (200, "")
    assert list(store.parts) == [("dir/part", "upload-1", 1)]
    other = {**headers, "X-Amz-Checksum-Sha256": base64.b64encode(bytes(32)).decode()}
    assert answer(part(1), other, body) == (400, "BadDigest")
    # The same link with another part number in it.
    assert answer(part(1).replace("partNumber=1", "partNumber=2"), headers, body) == (
        403,
        "SignatureDoesNotMatch",
    )


def test_the_versions_are_listed_and_each_is_deleted():
    with FileStore(bucket=BUCKET, access_key_id=KEY_ID, secret_access_key=SECRET) as store:
        store.versioning = "Enabled"
        store.put("a/one", b"1")
        store.put("a/one", b"11")
        store.put("b/two", b"2")
        listing = store.versions_xml("a/")
        assert listing.count("<Version>") == 2 and "b/two" not in listing
        store._delete("a/one", store.versions[0]["id"])
        assert [(v["key"], v["body"]) for v in store.versions] == [
            ("a/one", b"11"),
            ("b/two", b"2"),
        ]
        # A delete without a version makes a delete marker in a bucket with versioning on.
        store._delete("a/one", None)
        assert [(v["key"], v["body"] is None) for v in store.versions] == [
            ("a/one", False),
            ("b/two", False),
            ("a/one", True),
        ]


def test_the_listing_of_versions_is_in_pages():
    # Three pages of two entries and one, each naming the first entry of the next.
    with FileStore(bucket=BUCKET, access_key_id=KEY_ID, secret_access_key=SECRET) as store:
        store.versioning = "Enabled"
        store.page_size = 2
        for body in (b"1", b"2", b"3", b"4", b"5"):
            store.put("dir/file", body)
        store.put("other/file", b"other")
        seen = []
        marker: tuple[str, str] = ("", "")
        for _page in range(5):
            page = store.versions_xml("dir/file", *marker)
            seen += re.findall(r"<VersionId>([^<]+)</VersionId>", page)
            if "<IsTruncated>true" not in page:
                break
            marker = (
                page.split("<NextKeyMarker>")[1].split("</NextKeyMarker>")[0],
                page.split("<NextVersionIdMarker>")[1].split("</NextVersionIdMarker>")[0],
            )
        # The version made last comes first, as the service orders the versions of a key.
        assert seen == [v["id"] for v in store.versions[4::-1]]
        assert "other/file" not in store.versions_xml("dir/file")
        # The first page is removed, as a removal during the listing does. The
        # listing goes on after the place of its markers although that version
        # is gone; it does not start again from the beginning.
        for version_id in seen[:2]:
            store._delete("dir/file", version_id)
        store.page_size = None
        page = store.versions_xml("dir/file", "dir/file", seen[1])
        assert re.findall(r"<VersionId>([^<]+)</VersionId>", page) == seen[2:]
        assert "<IsTruncated>false</IsTruncated>" in page


@pytest.mark.parametrize("state", ["Enabled", "Suspended", "off"])
def test_a_removal_reads_every_page_and_deletes_in_batches(store, state):
    # Ruling on #549: every page is read first, then the versions are deleted.
    # The code before it deleted the versions of each page as it read it, which
    # loses versions on a store that answers an empty page when the marker names
    # a version that is gone, as moto does. This test shows the reading of every
    # page and the deletion in batches; it does not fail on that code, as that
    # code reaches every version on a store that goes on after the marker's
    # position. The old failure is shown by the moto test
    # `test_a_removal_reads_every_page_of_the_versions`.
    store.versioning = state
    store.page_size = 2
    for body in (b"1", b"2", b"3", b"4", b"5"):
        store.put("dir/file", body)
    # Where versioning is off or suspended, a put replaces the one version of the
    # key, so there is one page there.
    assert len(store.versions) == (5 if state == "Enabled" else 1)
    client(store).remove(["dir/file"])
    assert store.versions == []


def test_a_removal_of_more_than_a_thousand_versions_makes_two_batches(store):
    # A thousand versions is the most one call of the API takes.
    store.versioning = "Enabled"
    for number in range(files.DELETE_BATCH + 2):
        store.put("dir/file", str(number).encode())
    product = client(store)
    sizes = []
    real = product._client.delete_objects

    def noting(**call):
        sizes.append(len(call["Delete"]["Objects"]))
        return real(**call)

    with mock.patch.object(product._client, "delete_objects", noting):
        product.remove(["dir/file"])
    assert sizes == [1000, 2]
    assert store.versions == []
    assert store.failures == []


def test_a_version_the_store_did_not_remove_in_a_batch_is_refused(store):
    # The store answers with an error for the versions of the probes it was asked
    # to remove: the outcome is `refused`, and the message names the type only.
    product = client(store)
    store.versioning = "Enabled"

    def refusing():
        store.undeletable.update(v["id"] for v in store.versions)

    assert check_after_uploads(product, refusing) == (
        REFUSED,
        "the files the check wrote could not be removed (NotAllRemoved)",
    )
    assert len(store.versions) == 1
    assert store.failures == []


def test_versions_made_after_the_listing_stay(store):
    # The pages are read before anything is deleted, so a version made after the
    # listing, here while the first batch is deleted, is not in it and stays.
    store.versioning = "Enabled"
    product = client(store)
    real = product._client.delete_objects

    def adding(*arguments, **keywords):
        store.put("nest-check/made/late", b"made after the listing")
        return real(*arguments, **keywords)

    with mock.patch.object(product._client, "delete_objects", adding):
        outcome, _message = product.check_store()
    assert outcome == PASSED
    assert [v["key"] for v in store.versions] == ["nest-check/made/late"]


def test_the_store_prints_nothing(store, capfd):
    assert answer(*link(client(store))[:2], b"the bytes of a file") == (200, "")
    client(store).check_store()
    out, err = capfd.readouterr()
    assert (out, err) == ("", "")
    assert store.failures == []


def test_the_product_passes_the_store_and_leaves_no_probe(store):
    for state in ("off", "Enabled", "Suspended"):
        store.versioning = state
        product = client(store)
        assert product.check_store() == (PASSED, "")
        assert product.versioning == state
        assert store.keys() == []


def test_the_product_refuses_a_store_with_a_wrong_answer(store):
    for name, value in (("object_lock", True), ("encryption", None), ("versioning", "Maybe")):
        before = getattr(store, name)
        setattr(store, name, value)
        assert client(store).check_store()[0] == REFUSED
        setattr(store, name, before)


def test_the_product_cannot_reach_a_store_that_answers_503(store):
    for name in ("object_lock", "encryption", "versioning"):
        before = getattr(store, name)
        setattr(store, name, "error")
        assert client(store).check_store() == (
            UNREACHABLE,
            "The file store could not be checked: HTTP 503",
        )
        setattr(store, name, before)
    assert store.failures == []


def test_the_product_removes_every_version_of_a_key(store):
    store.versioning = "Enabled"
    product = client(store)
    assert answer(*link(product, "user/file")[:2], b"the bytes of a file")[0] == 200
    store.put("user/file", b"made by the test")
    assert len(store.versions) == 2
    product.remove(["user/file"])
    assert store.versions == []


def test_a_bucket_without_a_rule_and_a_bucket_that_is_not_there_are_told_apart(store):
    product = client(store)
    assert product._check_encryption() == (PASSED, "")
    store.encryption = None
    assert product._check_encryption() == (REFUSED, "it has no default encryption rule")
    assert client(store, bucket="another-bucket")._check_encryption() == (
        REFUSED,
        "it did not say whether it has a default encryption rule (HTTP 404)",
    )
    store.encryption = "error"
    with pytest.raises(ClientError) as refused:
        product._check_encryption()
    assert refused.value.response["ResponseMetadata"]["HTTPStatusCode"] == 503
    assert store.failures == []


def test_no_delete_marker_stays_after_the_check_with_versioning_suspended(store):
    store.versioning = "Suspended"
    assert client(store).check_store() == (PASSED, "")
    assert store.versions == []


def test_no_delete_marker_stays_after_a_removal_with_versioning_on_or_suspended(store):
    for state in ("Enabled", "Suspended"):
        store.versioning = state
        store.put("user/file", b"made by the test")
        store._delete("user/file", None)
        # A delete marker is there before the removal; with versioning on, a version too.
        assert any(v["body"] is None for v in store.versions)
        client(store).remove(["user/file"])
        assert store.versions == []


def test_a_bucket_without_object_lock_and_a_bucket_that_is_not_there_are_told_apart(store):
    product = client(store)
    assert product._check_object_lock() == (PASSED, "")
    assert client(store, bucket="another-bucket")._check_object_lock() == (
        REFUSED,
        "it did not say whether Object Lock is on (HTTP 404)",
    )
    assert client(store, bucket="another-bucket").check_store() == (
        REFUSED,
        "The file store is refused: it did not say whether Object Lock is on (HTTP 404)",
    )
    store.object_lock = "error"
    with pytest.raises(ClientError) as refused:
        product._check_object_lock()
    assert refused.value.response["ResponseMetadata"]["HTTPStatusCode"] == 503
    assert store.failures == []


def test_a_403_at_the_object_lock_check_is_reported_by_its_status_alone(store):
    # The store does not know the credentials; that is not a lock problem.
    product = client(store, secret_access_key="another-secret")
    with pytest.raises(ClientError) as refused:
        product._check_object_lock()
    assert refused.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    assert product.check_store() == (REFUSED, "The file store is refused: HTTP 403")
    assert store.failures == []


def test_a_501_answer_is_a_wrong_answer(store):
    # The store says it does not make the call: waiting does not help.
    store.versioning = "unsupported"
    assert client(store).check_store() == (REFUSED, "The file store is refused: HTTP 501")


def test_an_upload_through_a_link_that_cannot_be_sent_is_not_reachable():
    # A port of the loopback address on which nothing listens: the socket is bound
    # and never listens, so the connection is refused, with the product's own sender.
    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        product = client(store=None, endpoint_url=f"http://127.0.0.1:{held.getsockname()[1]}")
        assert product._check_links() == (
            UNREACHABLE,
            "the uploads through a link could not reach the store",
        )
        outcome, message = product.check_store()
        assert outcome == UNREACHABLE
        assert message.startswith("The file store could not be checked: ")


@contextmanager
def raw_store(sent: bytes) -> Generator[str]:
    """A socket of the loopback address that answers each request with `sent`,
    byte for byte, and closes the connection. The test holds the socket and the
    thread, and both are closed at the end."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        # The thread looks at `stop` between two waits for a connection.
        listener.settimeout(0.2)
        stop = threading.Event()

        def serve() -> None:
            while not stop.is_set():
                try:
                    connection, _ = listener.accept()
                except OSError:
                    # No connection came in this wait, or the listener was closed.
                    continue
                with connection:
                    # The headers, and what came with them of the body.
                    read = b""
                    while b"\r\n\r\n" not in read:
                        got = connection.recv(4096)
                        if not got:
                            break
                        read += got
                    head, _, body = read.partition(b"\r\n\r\n")
                    left = next(
                        (
                            int(line.partition(b":")[2])
                            for line in head.split(b"\r\n")
                            if line.lower().startswith(b"content-length:")
                        ),
                        0,
                    ) - len(body)
                    while left > 0:
                        got = connection.recv(min(left, 4096))
                        if not got:
                            break
                        left -= len(got)
                    connection.sendall(sent)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            stop.set()
            thread.join(timeout=10)
            listener.close()


NOT_AN_ANSWER = "The file store is refused: the store's answer to an upload through a link is not an HTTP answer"


@pytest.mark.parametrize(
    "sent, raised",
    [
        (b"this line is not a status line\r\n\r\n", "BadStatusLine"),
        (b"HTTP/1.1 200 " + b"x" * 70000 + b"\r\n\r\n", "LineTooLong"),
        (b"HTTP/1.1 200 OK\r\n" + b"X-Test: 1\r\n" * 101 + b"\r\n", "HTTPException"),
    ],
    ids=["bad status line", "line too long", "too many headers"],
)
def test_an_answer_that_is_not_an_http_answer_is_refused(sent, raised):
    # A store that answers an upload with something `http.client` cannot read. The
    # exception the library raises holds what it read, so that text stays inside:
    # the outcome is `refused` and the message names the type of the exception
    # only. The reads before the link checks are made to pass, as the stand-in
    # shows them elsewhere, and the probe files are not looked for in a store.
    with raw_store(sent) as endpoint, ExitStack() as patched:
        product = client(store=None, endpoint_url=endpoint)
        for check in ("_check_object_lock", "_check_versioning", "_check_encryption"):
            patched.enter_context(mock.patch.object(product, check, return_value=(PASSED, "")))
        patched.enter_context(mock.patch.object(product, "_removed", return_value=None))
        outcome, message = product.check_store()
    assert (outcome, message) == (REFUSED, f"{NOT_AN_ANSWER} ({raised})")
    assert "this line is not a status line" not in message


def test_a_url_or_header_urllib_cannot_send_names_its_type_only():
    # `urllib` raises `ValueError` for a URL with no scheme, and its text holds the
    # URL, which is part of a link. The outcome is the same as for an answer that
    # is not HTTP: `refused`, with the type only.
    product = client(store=None)
    with pytest.raises(files.NotAnAnswer) as caught:
        files._send("a link without a scheme", {}, b"")
    assert str(caught.value) == "ValueError"
    with mock.patch.object(product, "upload_link", return_value=("a link without a scheme", {})):
        assert product._upload_probes(["dir/file"], bytes(10), bytes(10)) == (
            REFUSED,
            "the store's answer to an upload through a link is not an HTTP answer (ValueError)",
        )


def test_a_store_that_closes_the_connection_without_an_answer_is_not_reachable():
    # A store that reads an upload through a link and closes the connection without
    # an answer. `http.client` raises `RemoteDisconnected` for it, which is one of
    # its own errors and an `OSError` at the same time. It is a connection error, so
    # the outcome is `not reachable`, not the one for an answer it cannot read.
    # The reads before the link checks are made to pass, as above, and the probe
    # files are not looked for in a store.
    with raw_store(b"") as endpoint, ExitStack() as patched:
        product = client(store=None, endpoint_url=endpoint)
        with pytest.raises(http.client.RemoteDisconnected) as caught:
            files._send(*link(product))
        assert isinstance(caught.value, OSError)
        for check in ("_check_object_lock", "_check_versioning", "_check_encryption"):
            patched.enter_context(mock.patch.object(product, check, return_value=(PASSED, "")))
        patched.enter_context(mock.patch.object(product, "_removed", return_value=None))
        outcome, message = product.check_store()
    assert (outcome, message) == (
        UNREACHABLE,
        "The file store could not be checked: the uploads through a link could not reach the store",
    )


def test_an_ambient_endpoint_is_ignored(tmp_path):
    # The settings page says that ambient `AWS_ENDPOINT_URL*` settings and `~/.aws/config`
    # endpoints are ignored. The config file is the one `AWS_CONFIG_FILE` names here, in
    # both forms the SDK reads.
    config_file = tmp_path / "aws-config"
    config_file.write_text(
        "[profile testing]\nservices = testing-services\n\n"
        "[services testing-services]\ns3 =\n"
        "  endpoint_url = http://198.51.100.7:9000\n\n"
        "[profile global]\nendpoint_url = http://198.51.100.8:9000\n",
        encoding="utf-8",
    )
    # Each source on its own: the address a client without the setting would use.
    sources = (
        ("AWS_ENDPOINT_URL_S3", "testing", {"AWS_ENDPOINT_URL_S3": "203.0.113.6"}),
        ("AWS_ENDPOINT_URL", "testing", {"AWS_ENDPOINT_URL": "203.0.113.5"}),
        ("a service in the config file", "testing", {}),
        ("the profile in the config file", "global", {}),
    )
    try:
        for source, profile, variables in sources:
            environment = {name: f"http://{address}:9000" for name, address in variables.items()}
            environment |= {
                "AWS_CONFIG_FILE": str(config_file),
                "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "no-credentials"),
                "AWS_PROFILE": profile,
            }
            with mock.patch.dict(os.environ, environment):
                # A new session reads the environment and the file as they are now.
                boto3.setup_default_session()
                product = client(store=None)
                plain = boto3.client(
                    "s3",
                    region_name="us-east-1",
                    aws_access_key_id=KEY_ID,
                    aws_secret_access_key=SECRET,
                )
            assert product._client.meta.endpoint_url == "https://s3.amazonaws.com", source
            # Without the client's setting the SDK uses the ambient endpoint.
            assert plain.meta.endpoint_url != "https://s3.amazonaws.com", source
            ambient = [address for name, address in variables.items()]
            ambient += ["198.51.100.7", "198.51.100.8"] if not variables else []
            assert any(address in plain.meta.endpoint_url for address in ambient), source
    finally:
        boto3.setup_default_session()


def test_a_link_is_never_logged_or_shown_in_an_error(store):
    # The settings page says: "A link is for one file only and is never logged."
    product = client(store)
    url, headers, body = link(product)
    download = product.download_link("dir/file")
    # The signature is what makes a link work; it is different for each link. The
    # credential scope in a link's query is plain text in every link and in every
    # signed request, so it is not what is looked for here.
    signatures = [parse_qs(urlsplit(one).query)["X-Amz-Signature"][0] for one in (url, download)]
    assert signatures[0] != signatures[1]
    held: list[str] = []

    class Holding(logging.Handler):
        """Every record, at every level, as it would be written."""

        def emit(self, record: logging.LogRecord) -> None:
            held.append(self.format(record))

    root = logging.getLogger()
    handler = Holding(level=logging.DEBUG)
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        assert answer(url, headers, body) == (200, "")
        messages = []
        for setting in ("error", "unsupported"):
            store.object_lock = setting
            messages.append(product.check_store()[1])
            store.object_lock = False
        store.encryption = None
        messages.append(product.check_store()[1])
        store.encryption = RULES
        assert product.check_store() == (PASSED, "")
        # The hold sees every record: one that holds a link is caught, and is then
        # taken out, as it is the test's own.
        logging.getLogger("nest.probe").debug("a link, to show that the hold sees it: %s", url)
        assert signatures[0] in held[-1]
        del held[-1]
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    # An error that is raised names the store's address only, never the link.
    with socket.socket() as quiet:
        quiet.bind(("127.0.0.1", 0))
        silent = client(store=None, endpoint_url=f"http://127.0.0.1:{quiet.getsockname()[1]}")
        url, headers, body = link(silent)
        with pytest.raises(OSError) as caught:
            files._send(url, headers, body)
    for value in signatures:
        assert value not in "\n".join([*held, *messages])
        assert value not in str(caught.value)
    # The secret access key the links are signed with is in none of them either.
    assert SECRET not in "\n".join([*held, *messages, str(caught.value)])
    assert store.failures == []


@contextmanager
def every_record_at_debug() -> Generator[list[str]]:
    """Every record that reaches the root logger, at every level, while the root
    logger is at DEBUG. The root logger's level is put back at the end."""
    held: list[str] = []

    class Holding(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            held.append(self.format(record))

    root = logging.getLogger()
    handler = Holding(level=logging.DEBUG)
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield held
    finally:
        root.setLevel(level)
        root.removeHandler(handler)


def test_no_debug_record_of_the_sdk_holds_a_link_or_an_answer_during_the_checks(store):
    # Ruling on #549: the SDK's libraries write a link's signature and the bytes of
    # an answer into DEBUG records. The root logger is at DEBUG and the three
    # loggers have no level of their own before the client is made, as that is
    # when the client gives them their level, and the checks run with a hold on
    # every record. The signatures looked for are those of the links made inside
    # the checks, which no test can know before.
    names = ("botocore", "boto3", "urllib3")
    levels = [logging.getLogger(name).level for name in names]
    try:
        for name in names:
            logging.getLogger(name).setLevel(logging.NOTSET)
        with every_record_at_debug() as held:
            product = client(store)
            assert [logging.getLogger(name).level for name in names] == [logging.INFO] * 3
            made: list[str] = []
            real = product.upload_link

            def noting(key: str, **keywords: Any) -> tuple[str, dict[str, str]]:
                url, headers = real(key, **keywords)
                made.append(url)
                return url, headers

            with mock.patch.object(product, "upload_link", noting):
                assert product.check_store() == (PASSED, "")
            signatures = {parse_qs(urlsplit(url).query)["X-Amz-Signature"][0] for url in made}
            # Six links; three are for the same file. A link carries a time in
            # whole seconds, and a link made in another second has a signature
            # of its own, so those three share a signature only when no whole
            # second passes between them: there are four to six signatures.
            assert len(made) == 6 and 4 <= len(signatures) <= 6
            logging.getLogger("nest.probe").debug(
                "a link, to show that the hold sees it: %s", made[0]
            )
            # The hold sees DEBUG records: one that holds a link is caught, and is
            # then taken out, as it is the test's own.
            assert any(value in held[-1] for value in signatures)
            del held[-1]
            text = "\n".join(held)
            for value in signatures:
                assert value not in text, "a signature of a link is in a DEBUG record"
            assert NO_CONFIGURATION not in text, "the bytes of an answer are in a DEBUG record"

            # Without the levels the client sets, the same records hold both: this is
            # what the client keeps from being written.
            for name in names:
                logging.getLogger(name).setLevel(logging.NOTSET)
            made.clear()
            held.clear()
            with mock.patch.object(product, "upload_link", noting):
                assert product.check_store() == (PASSED, "")
            without = "\n".join(held)
            signatures = {parse_qs(urlsplit(url).query)["X-Amz-Signature"][0] for url in made}
            assert any(value in without for value in signatures)
            assert NO_CONFIGURATION in without
    finally:
        for name, was in zip(names, levels, strict=True):
            logging.getLogger(name).setLevel(was)
    assert store.failures == []


def test_a_root_logger_set_to_debug_after_the_client_is_made_does_not_bring_the_records_back(store):
    # Ruling on #549: each logger of the SDK's libraries gets a level of its own,
    # the level in effect when the client is made, here WARNING from the root
    # logger as the product has it. A root logger set to DEBUG afterwards changes
    # what a logger without a level of its own lets through, not these.
    names = ("botocore", "boto3", "urllib3")
    levels = [logging.getLogger(name).level for name in names]
    root = logging.getLogger()
    level = root.level
    try:
        root.setLevel(logging.WARNING)
        for name in names:
            logging.getLogger(name).setLevel(logging.NOTSET)
        product = client(store)
        assert [logging.getLogger(name).level for name in names] == [logging.WARNING] * 3
        with every_record_at_debug() as held:
            product = client(store)
            made: list[str] = []
            real = product.upload_link

            def noting(key: str, **keywords: Any) -> tuple[str, dict[str, str]]:
                url, headers = real(key, **keywords)
                made.append(url)
                return url, headers

            with mock.patch.object(product, "upload_link", noting):
                assert product.check_store() == (PASSED, "")
            signatures = {parse_qs(urlsplit(url).query)["X-Amz-Signature"][0] for url in made}
            # Six links; three are for the same file. A link carries a time in
            # whole seconds, and a link made in another second has a signature
            # of its own, so those three share a signature only when no whole
            # second passes between them: there are four to six signatures.
            assert len(made) == 6 and 4 <= len(signatures) <= 6
            logging.getLogger("nest.probe").debug(
                "a link, to show that the hold sees it: %s", made[0]
            )
            # The hold sees DEBUG records; the one that holds a link is the test's own.
            assert any(value in held[-1] for value in signatures)
            del held[-1]
            text = "\n".join(held)
            for value in signatures:
                assert value not in text, "a signature of a link is in a DEBUG record"
            assert NO_CONFIGURATION not in text, "the bytes of an answer are in a DEBUG record"
    finally:
        root.setLevel(level)
        for name, was in zip(names, levels, strict=True):
            logging.getLogger(name).setLevel(was)
    assert store.failures == []


def test_each_logger_of_the_sdk_gets_the_stricter_of_info_and_its_level_in_effect(store):
    # Ruling on #549: each of the three loggers gets a level of its own, the
    # stricter of INFO and the level in effect when the client is made. One that
    # inherits WARNING keeps WARNING, one that inherits DEBUG gets INFO, and one
    # with a stricter level of its own keeps it. None is set lower than it was.
    names = ("botocore", "boto3", "urllib3")
    levels = [logging.getLogger(name).level for name in names]
    root = logging.getLogger()
    level = root.level
    # The level of the root logger, the level of each logger, the level it keeps.
    cases = [
        (logging.WARNING, logging.NOTSET, logging.WARNING),
        (logging.DEBUG, logging.NOTSET, logging.INFO),
        (logging.WARNING, logging.ERROR, logging.ERROR),
    ]
    try:
        for of_root, own, kept in cases:
            root.setLevel(of_root)
            loggers = [logging.getLogger(name) for name in names]
            for logger in loggers:
                logger.setLevel(own)
            in_effect = [logger.getEffectiveLevel() for logger in loggers]
            client(store)
            after = [logger.level for logger in loggers]
            assert after == [kept] * 3, (of_root, own)
            for was, now in zip(in_effect, after, strict=True):
                assert now >= was and now >= logging.INFO
    finally:
        root.setLevel(level)
        for name, was in zip(names, levels, strict=True):
            logging.getLogger(name).setLevel(was)
    assert store.failures == []


def check_after_uploads(product, change):
    """The outcome of the link checks when the uploads pass and `change` is made
    right after them, so that the removal and the listing after it meet it."""
    uploads = product._upload_probes

    def then(*arguments):
        result = uploads(*arguments)
        change()
        return result

    with mock.patch.object(product, "_upload_probes", then):
        return product._check_links()


def error(status):
    """An error the SDK raises for an answer of that status, with text the store chose."""
    return ClientError(
        {
            "Error": {"Code": "Whatever", "Message": "text the store chose"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "AnOperation",
    )


READS = (
    "get_object_lock_configuration",
    "get_bucket_versioning",
    "get_bucket_encryption",
    "list_object_versions",
    "list_objects_v2",
)
IN_THE_REMOVAL = "the files the check wrote could not be removed ("


@pytest.mark.parametrize(
    "made",
    [
        lambda: botocore.exceptions.HTTPClientError(error="text the store chose"),
        lambda: botocore.exceptions.ConnectionClosedError(endpoint_url="http://127.0.0.1:1"),
        lambda: botocore.exceptions.ReadTimeoutError(
            endpoint_url="http://127.0.0.1:1", error="text the store chose"
        ),
        lambda: botocore.exceptions.ResponseStreamingError(error="text the store chose"),
    ],
    ids=["HTTPClientError", "ConnectionClosedError", "ReadTimeoutError", "ResponseStreamingError"],
)
def test_an_error_of_the_sdk_without_an_answer_is_not_reachable(store, made):
    # Every subclass of the SDK's `HTTPClientError` carries no answer in
    # `response`. Reading a status from it used to raise, out of the checks. The
    # error is a connection error, so the outcome is `not reachable`, in the
    # checks that read the bucket and in the removal, and the message names the
    # type of the error only.
    exc = made()
    assert exc.response is None
    product = client(store)
    named = type(exc).__name__
    expected = {
        call: (
            UNREACHABLE,
            f"The file store could not be checked: {IN_THE_REMOVAL}{named})"
            if call in READS[3:]
            else f"The file store could not be checked: {named}",
        )
        for call in READS
    }
    for call in READS:
        with mock.patch.object(product._client, call, side_effect=exc):
            assert product.check_store() == expected[call], call
    assert store.failures == []


def test_an_answer_cut_short_is_not_reachable():
    # A store that says 100 bytes and sends 10, then closes the connection. The
    # SDK answers `ConnectionClosedError`: an error of its HTTP client.
    sent = b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n0123456789"
    with raw_store(sent) as endpoint:
        product = client(store=None, endpoint_url=endpoint)
        outcome, message = product.check_store()
    # The SDK raises `ConnectionClosedError` for it: an error of its HTTP client,
    # with no answer.
    assert (outcome, message) == (
        UNREACHABLE,
        "The file store could not be checked: ConnectionClosedError",
    )


NOT_REMOVED = "the files the check wrote could not be removed"
LEFT = "the files the check wrote are still in the store after their removal"


def probe_bodies(store):
    """The bodies of what the store holds, when they are probe files only."""
    assert all(v["key"].startswith(f"{files.PROBE_PREFIX}/") for v in store.versions)
    return [v["body"] for v in store.versions]


@pytest.mark.parametrize(
    "answer, expected",
    [
        ("lost", (UNREACHABLE, f"{NOT_REMOVED} (EndpointConnectionError)")),
        ("error", (UNREACHABLE, f"{NOT_REMOVED} (HTTP 503)")),
        ("refused", (REFUSED, f"{NOT_REMOVED} (HTTP 403)")),
        ("unsupported", (REFUSED, f"{NOT_REMOVED} (HTTP 501)")),
    ],
)
def test_a_removal_that_fails_after_the_uploads_gives_the_outcome_of_its_error(
    store, answer, expected
):
    # The uploads pass, and the removal then meets `answer` from the store. The rule
    # is the one of every other call: a connection error and a 5xx answer other than
    # 501 are "not reachable"; a 403 and a 501 are refused.
    product = client(store)
    before = store.versioning, store.auth_error

    def change():
        if answer == "lost":
            store.stop()
        elif answer == "refused":
            # Every request after the uploads is taken as not signed right.
            store.auth_error = lambda *arguments: "AccessDenied"
        else:
            store.versioning = answer

    try:
        outcome = check_after_uploads(product, change)
    finally:
        if answer == "lost":
            store.start()
        store.versioning, store.auth_error = before
    assert outcome == expected
    assert store.failures == []
    # The file the check wrote stays in the store, under the one prefix: a small file. The
    # second probe is refused by the store, as the check needs, so it is not there.
    assert probe_bodies(store) == [bytes(1024)]


@pytest.mark.parametrize(
    "listing, answer, expected",
    [
        ("list_object_versions", 501, (REFUSED, f"{NOT_REMOVED} (HTTP 501)")),
        ("list_objects_v2", 403, (REFUSED, f"{NOT_REMOVED} (HTTP 403)")),
        ("list_objects_v2", 503, (UNREACHABLE, f"{NOT_REMOVED} (HTTP 503)")),
        ("list_objects_v2", "lost", (UNREACHABLE, f"{NOT_REMOVED} (EndpointConnectionError)")),
    ],
)
def test_a_listing_after_the_removal_that_fails_gives_the_outcome_of_its_error(
    store, listing, answer, expected
):
    # The removal is made, and the listing after it fails.
    product = client(store)
    failure = (
        botocore.exceptions.EndpointConnectionError(endpoint_url="http://127.0.0.1:1")
        if answer == "lost"
        else error(answer)
    )
    with mock.patch.object(product._client, listing, side_effect=failure):
        assert product._check_links() == expected
    assert store.failures == []


def test_a_probe_file_that_is_still_in_the_store_after_the_removal_is_refused(store):
    product = client(store)

    def says_it_deletes(key, version_id):
        """Answers the removal and removes nothing."""

    def leaves_a_marker(key, version_id):
        """Answers the removal of a version and leaves a delete marker in its place."""
        kept = [v if v["key"] != key else {**v, "body": None} for v in store.versions]
        store.versions[:] = kept

    for state, delete, body in (
        ("off", says_it_deletes, bytes(1024)),
        ("Suspended", says_it_deletes, bytes(1024)),
        ("Enabled", says_it_deletes, bytes(1024)),
        ("Enabled", leaves_a_marker, None),
    ):
        with mock.patch.object(store, "_delete", delete):
            assert product._check_links() == (REFUSED, LEFT), state
        assert probe_bodies(store) in ([body], [body, body]), state
        store.versions.clear()
    # With the store's own removal, nothing is left with versioning on, off or suspended.
    for state in ("off", "Enabled", "Suspended"):
        store.versioning = state
        assert product._check_links() == (PASSED, ""), state
        assert store.versions == [], state
    assert store.failures == []


def test_a_body_the_sdk_cannot_read_is_refused_by_its_type_alone(store):
    # The SDK's own error for a body it cannot read, made by its parser for bytes
    # that are not XML. Its text holds the bytes of the answer, so it is never shown.
    product = client(store)
    body = b"these bytes are not an answer in XML"
    with pytest.raises(ResponseParserError) as caught:
        RestXMLParser()._parse_xml_string_to_dom(body)
    raised = caught.value
    assert body.decode() in str(raised)
    reads = ("get_object_lock_configuration", "get_bucket_versioning", "get_bucket_encryption")
    for call in reads:
        with mock.patch.object(product._client, call, side_effect=raised):
            assert product.check_store() == (
                REFUSED,
                "The file store is refused: ResponseParserError",
            ), call
    for call in ("list_object_versions", "list_objects_v2"):
        with mock.patch.object(product._client, call, side_effect=raised):
            assert product.check_store() == (
                REFUSED,
                "The file store is refused: the files the check wrote could not be removed (ResponseParserError)",
            ), call
    assert store.failures == []


def test_a_body_that_is_not_xml_on_the_wire(store):
    # A 200 answer whose body is not XML, sent by the store for each read and for
    # the listing in the removal. The SDK does not let its parser error out here:
    # it makes a 500 of the answer and retries it. The store sent no 500, so the
    # outcome is not the one of that status: the answer is one the SDK cannot
    # read, which is `refused`, and the message names the type of the error only.
    product = client(store)
    real_read = store.bucket_answer
    for read in ("object-lock", "versioning", "encryption"):

        def body_that_is_not_xml(name, query, read=read):
            if name == read:
                return 200, "these bytes are not an answer in XML"
            return real_read(name, query)

        with mock.patch.object(store, "bucket_answer", body_that_is_not_xml):
            assert product.check_store() == (
                REFUSED,
                "The file store is refused: ClientError",
            ), read
    with mock.patch.object(
        store, "versions_xml", lambda prefix, key_marker="", version_marker="": "not XML"
    ):
        assert product.check_store() == (
            REFUSED,
            "The file store is refused: the files the check wrote could not be removed (ClientError)",
        )
    assert store.failures == []


def test_several_clients_of_one_s3_client_share_one_note_of_a_made_up_status(store):
    # Ruling on #549: the note of a made-up status is on the event bus of the SDK
    # once, however many clients of the file store are made on one S3 client.
    # Every client registers what the name of the handler is bound to, so the
    # test binds that name to a function that counts its calls. The store answers
    # a body that is not XML; the SDK sets the event for each try of the answer
    # it cannot read. Five clients are counted then, and the count is the one of
    # a single client: the handler is called once for each event. The made-up
    # status is `refused` after that, as with one client.
    calls: list[int] = []
    real = files._note_made_up

    def counting(response: tuple[Any, Any] | None, **keywords: Any) -> None:
        calls.append(1)
        real(response, **keywords)

    refused = (REFUSED, "The file store is refused: ClientError")
    with (
        mock.patch.object(files, "_note_made_up", counting),
        mock.patch.object(store, "bucket_answer", lambda name, query: (200, "not XML")),
    ):
        product = client(store)
        assert product.check_store() == refused
        once = len(calls)
        assert once > 0
        for _ in range(4):
            client(store=None, client=product._client)
        calls.clear()
        assert product.check_store() == refused
        assert len(calls) == once
    assert store.failures == []


@pytest.mark.parametrize("status", [500, 503])
def test_a_5xx_the_store_sent_stays_not_reachable(store, status):
    # The status is read as it came: a 500 or a 503 the store sent is `not reachable`.
    product = client(store)
    real_read = store.bucket_answer

    def sent(name, query):
        if name == "object-lock":
            return status, "<Error><Code>SlowDown</Code></Error>"
        return real_read(name, query)

    with mock.patch.object(store, "bucket_answer", sent):
        assert product.check_store() == (
            UNREACHABLE,
            f"The file store could not be checked: HTTP {status}",
        )
    assert store.failures == []


@pytest.mark.parametrize(
    "code, where",
    [
        ("BadDigest", "bytes whose sha256 is not the one the link signed"),
        ("PreconditionFailed", "the second upload of the file whose sha256 the link signed"),
        ("SignatureDoesNotMatch", "an upload whose signed header was left out"),
    ],
)
def test_a_501_answer_to_any_upload_is_refused(store, code, where):
    # The store says it does not support what a link uses, at the upload of `where`.
    # The other uploads are answered as a good store answers them, so without this
    # rule the check would pass.
    product = client(store)
    store.uploads[code] = 501
    assert product.check_store() == (
        REFUSED,
        "The file store is refused: the store does not support an upload through a link (HTTP 501)",
    )
    assert store.failures == []


@pytest.mark.parametrize(
    "code, upload",
    [
        ("BadDigest", "bytes whose sha256 is not the one the link signed"),
        ("SignatureDoesNotMatch", "an upload whose signed header was left out"),
    ],
)
def test_a_412_to_an_upload_that_is_not_an_overwrite_is_refused(store, code, upload):
    # 412 says that the condition of a request failed. It is the answer to an
    # upload that would overwrite an object, and to no other: to any other it is
    # a wrong answer, although it is a 4xx.
    product = client(store)
    store.uploads[code] = 412
    assert product.check_store() == (
        REFUSED,
        (
            f"The file store is refused: the store answered HTTP 412 to {upload}, "
            "an answer that belongs to a refused overwrite"
        ),
    )
    assert store.failures == []


@pytest.mark.parametrize(
    "where, status",
    [("taken", 302), ("BadDigest", 307), ("SignatureDoesNotMatch", 308)],
)
def test_a_redirect_at_any_upload_is_refused(store, where, status):
    # A store that answers a redirect to an upload through a link, whether it
    # would take it or refuse it. The request is not sent on to another address:
    # a redirect is a wrong answer at every probe.
    product = client(store)
    if where == "taken":
        store.redirect = status
    else:
        store.uploads[where] = status
    assert product.check_store() == (
        REFUSED,
        f"The file store is refused: the store answered an upload through a link with a redirect (HTTP {status})",
    )
    assert store.failures == []


CHANGED_SIGNATURE = (
    "The file store is refused: the store does not check a link's signature: it accepted an "
    "upload whose link's signature was changed"
)
LONGER_BODY = (
    "The file store is refused: the store does not check the size a link was signed for: it "
    "accepted a body longer than its link was signed for"
)


def test_a_store_that_only_looks_for_the_signed_headers_is_refused(store):
    # The stand-in with the comparison of the signature left out: it still asks for
    # every signed header and still checks the checksum. Before the probe of the
    # changed signature, the check passed this store.
    product = client(store)
    store.unchecked.add("signature")
    assert product.check_store() == (REFUSED, CHANGED_SIGNATURE)
    assert store.failures == []


def test_the_probe_of_the_size_sends_the_whole_body_with_its_own_length(store):
    # The link is signed for a file one byte shorter than the body, with the
    # checksum of the whole body, and the length sent is the body's own: so the
    # checksum matches, and only the signed length can refuse the upload. A store
    # that checks signatures refuses it, as the signature covers the length sent.
    product = client(store)
    good = bytes(1024)
    made = []
    real = product.upload_link

    def noting(key, *, size, sha256):
        made.append((key, size, sha256))
        return real(key, size=size, sha256=sha256)

    with mock.patch.object(product, "upload_link", noting):
        assert product.check_store() == (PASSED, "")
    assert made[-1][1:] == (len(good) - 1, hashlib.sha256(good).hexdigest())
    assert [size for _key, size, _sha in made] == [len(good)] * 5 + [len(good) - 1]
    url, headers = real("dir/file", size=len(good) - 1, sha256=hashlib.sha256(good).hexdigest())
    headers["content-length"] = str(len(good))
    assert answer(url, headers, good) == (403, "SignatureDoesNotMatch")
    # The same request to a store that does not compare the signature: nothing else
    # in it is wrong, so the store takes it. On the stand-in that store is refused
    # by the probe of the changed signature first.
    store.unchecked.add("signature")
    assert answer(url, headers, good) == (200, "")
    assert product.check_store() == (REFUSED, CHANGED_SIGNATURE)
    assert store.failures == []


def test_a_store_that_takes_a_body_longer_than_its_link_was_signed_for_is_refused(store):
    # The stand-in cannot be this store: it makes the signature again over the
    # length sent, so it refuses the upload before its length could matter. The
    # store is made here by answering 200 to that one upload, the sixth and last,
    # which the stand-in refuses; every other answer is the stand-in's own.
    product = client(store)
    statuses = []
    real = files._status_of_put

    def taking(link, headers, body):
        status = real(link, headers, body)
        statuses.append(status)
        return 200 if len(statuses) == 6 else status

    with mock.patch.object(files, "_status_of_put", taking):
        assert product.check_store() == (REFUSED, LONGER_BODY)
    assert statuses == [400, 200, 412, 403, 403, 403]
    assert store.failures == []


def test_the_stand_in_with_the_signature_unchecked_still_asks_for_the_signed_headers(store):
    product = client(store)
    url, headers, body = link(product)
    changed = files._changed_signature(url)
    assert changed != url and urlsplit(changed).path == urlsplit(url).path
    assert answer(changed, headers, body) == (403, "SignatureDoesNotMatch")
    store.unchecked.add("signature")
    assert answer(changed, headers, body) == (200, "")
    assert answer(
        changed, {name: value for name, value in headers.items() if name != "if-none-match"}, body
    ) == (
        403,
        "SignatureDoesNotMatch",
    )
    assert answer(changed, headers, bytes(len(body))) == (400, "BadDigest")


def test_a_link_made_while_another_is_signed_is_its_own(store):
    # Two clients of one S3 client, each on a thread of its own. The other link
    # is made after the hook of the first link ran and before the first link is
    # read: that is where its signing can write into the hold of the first call.
    # The SDK adds the signature right after that hook, so the other thread is
    # started around that step of the first link.
    product = client(store)
    other_product = client(store=None, client=product._client)
    bodies = {"dir/first": b"the first body", "dir/other": b"the body of the other file"}
    links: dict[str, tuple[str, dict[str, str]]] = {}
    here = threading.current_thread()
    add_signature = botocore.auth.SigV4Auth.add_auth

    def make_the_other():
        body = bodies["dir/other"]
        links["dir/other"] = other_product.upload_link(
            "dir/other", size=len(body), sha256=hashlib.sha256(body).hexdigest()
        )

    other = threading.Thread(target=make_the_other)

    def adding(self, request):
        if threading.current_thread() is here:
            other.start()
            # The other thread ends inside this call, or waits for the first
            # link to be made: one second is waited for it.
            other.join(timeout=1)
        add_signature(self, request)

    with mock.patch.object(botocore.auth.SigV4Auth, "add_auth", adding):
        body = bodies["dir/first"]
        links["dir/first"] = product.upload_link(
            "dir/first", size=len(body), sha256=hashlib.sha256(body).hexdigest()
        )
    other.join(timeout=10)
    for key, body in bodies.items():
        url, headers = links[key]
        # Each link is for its own key and its own checksum: the stand-in, which
        # makes the signature again and checks the checksum, takes each upload.
        assert urlsplit(url).path.endswith(f"/{key}"), "a call gave the link of another key"
        assert answer(url, headers, body) == (200, ""), key
    assert sorted(store.keys()) == sorted(bodies)
    assert store.failures == []
