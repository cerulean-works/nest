"""The stand-in for the file store is shown to refuse what a store must refuse
(#527). The links are made by the product's client; the requests go over HTTP
to the stand-in on the loopback address with nothing replaced."""

import base64
import hashlib
import socket
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError
from file_store_standin import FileStore

from nest.files import PASSED, REFUSED, UNREACHABLE, FileBucketClient

BUCKET = "nest-files-test"
KEY_ID = "testing"
SECRET = "testing-secret"
RULES = [{"SSEAlgorithm": "AES256"}]


@pytest.fixture
def store():
    with FileStore(bucket=BUCKET, access_key_id=KEY_ID, secret_access_key=SECRET) as held:
        held.encryption = RULES
        yield held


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


def test_a_link_after_its_lifetime_is_refused(store):
    url, headers, body = link(client(store))
    store.now = lambda: datetime.now(UTC) + timedelta(days=2)
    assert answer(url, headers, body) == (403, "AccessDenied")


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
