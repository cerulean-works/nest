"""The calls the Controller makes itself to the file store (#527, PR 4a): it
writes a page of a manifest, reads it, and lists the files of a set. The
requests go over HTTP to the stand-in on the loopback address."""

import hashlib
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta

import pytest
from file_store_standin import FileStore

from nest import files
from nest.files import FileBucketClient, StoreFailed

BUCKET = "nest-files-test"
KEY_ID = "testing"
SECRET = "testing-secret"


@pytest.fixture
def store():
    with FileStore(bucket=BUCKET, access_key_id=KEY_ID, secret_access_key=SECRET) as held:
        yield held


def client(store):
    return FileBucketClient(
        bucket=BUCKET,
        region="us-east-1",
        access_key_id=KEY_ID,
        secret_access_key=SECRET,
        endpoint_url=store.endpoint_url,
        path_style=True,
        link_seconds=900,
    )


def sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


PAGE = b'{"files": [{"path": "a.txt", "sha256": "' + b"0" * 64 + b'", "size": 10}], "page": 0}'


def test_an_object_written_by_the_controller_is_read_as_it_was_sent(store):
    made = client(store)
    assert made.put("sets/one/pages/0-abc", PAGE, sha256=sha256(PAGE)) is True
    assert made.get("sets/one/pages/0-abc") == PAGE
    assert [(v["key"], v["body"]) for v in store.versions] == [("sets/one/pages/0-abc", PAGE)]


def test_an_object_at_a_key_already_is_not_replaced(store):
    made = client(store)
    assert made.put("sets/one/files/000000", b"first", sha256=sha256(b"first")) is True
    # "Don't overwrite" is refused by the store; the call answers that it was not written.
    assert made.put("sets/one/files/000000", b"other", sha256=sha256(b"other")) is False
    assert made.get("sets/one/files/000000") == b"first"


def test_bytes_that_are_not_the_sha256_sent_are_refused_by_the_store(store):
    made = client(store)
    with pytest.raises(StoreFailed) as failed:
        made.put("sets/one/pages/0-abc", PAGE, sha256=sha256(b"not the page"))
    assert (str(failed.value), failed.value.status) == ("HTTP 400", 400)
    assert store.versions == []


def test_the_objects_of_a_prefix_are_listed_in_order_over_every_page(store):
    """The pages are small here, where a service holds a thousand keys; the client
    reads every page and answers the keys in the order of the store."""
    made = client(store)
    store.objects_page = 2
    for place in range(5):
        made.put(f"sets/one/files/{place:06d}", bytes(place + 1), sha256=sha256(bytes(place + 1)))
    made.put("sets/one/pages/0-abc", PAGE, sha256=sha256(PAGE))
    made.put("sets/two/files/000000", b"x", sha256=sha256(b"x"))
    assert made.list_objects("sets/one/files/") == [
        (f"sets/one/files/{place:06d}", place + 1) for place in range(5)
    ]
    assert made.list_objects("sets/") == [
        (f"sets/one/files/{place:06d}", place + 1) for place in range(5)
    ] + [("sets/one/pages/0-abc", len(PAGE)), ("sets/two/files/000000", 1)]
    assert made.list_objects("sets/three/") == []


def test_the_listing_starts_after_a_key_and_ends_before_one(store):
    """`start_after` is asked of the store, on every page of the listing;
    `stop_at` ends the listing before that key, and the pages of the store that
    come after it are not asked for. Each is checked before any request: it
    must start with the prefix."""
    made = client(store)
    store.objects_page = 2
    keys = []
    for place in range(6):
        key = f"sets/one/files/{place:06d}"
        keys.append((key, place + 1))
        made.put(key, bytes(place + 1), sha256=sha256(bytes(place + 1)))
    store.listings.clear()
    assert made.list_objects("sets/one/files/", start_after=keys[0][0]) == keys[1:]
    assert store.listings == [("sets/one/files/", "sets/one/files/000000")] * 3
    store.listings.clear()
    assert made.list_objects("sets/one/files/", stop_at=keys[3][0]) == keys[:3]
    # Two pages of two keys each: the key that ends the range is in the second.
    assert len(store.listings) == 2
    both = made.list_objects("sets/one/files/", start_after=keys[1][0], stop_at=keys[4][0])
    assert both == keys[2:4]
    store.listings.clear()
    assert made.list_objects("sets/one/files/", stop_at=keys[0][0]) == []
    assert len(store.listings) == 1
    asked = len(store.listings)
    for bound in ("sets/one/files", "sets/two/files/000000"):
        for bounds in ({"start_after": bound}, {"stop_at": bound}):
            with pytest.raises(ValueError, match="starts with the prefix"):
                made.list_objects("sets/one/files/", **bounds)
    assert len(store.listings) == asked


def test_a_key_whose_newest_version_is_a_delete_marker_is_not_listed(store):
    store.versioning = "Enabled"
    made = client(store)
    made.put("sets/one/files/000000", b"first", sha256=sha256(b"first"))
    store._delete("sets/one/files/000000", None)
    made.put("sets/one/files/000001", b"next", sha256=sha256(b"next"))
    assert made.list_objects("sets/one/") == [("sets/one/files/000001", 4)]


def test_a_key_that_is_not_a_key_is_refused_before_any_request(store):
    made = client(store)
    for bad in ("/sets/one", "sets//one", "sets/one/", "../one", "sets/one//"):
        with pytest.raises(ValueError):
            made.get(bad)
        with pytest.raises(ValueError):
            made.put(bad, b"x", sha256=sha256(b"x"))
    with pytest.raises(ValueError):
        made.list_objects("sets//one")
    assert store.failures == [] and store.versions == []


def test_a_read_and_a_listing_of_a_store_that_refuses_say_the_status_alone(store):
    """The text of the error names the status and nothing of the store: no bucket
    name, no key, no link, and nothing the store chose to send."""
    made = client(store)
    made.put("sets/one/pages/0-abc", PAGE, sha256=sha256(PAGE))
    for status in (403, 503):
        store.refusal = status
        with pytest.raises(StoreFailed) as refused:
            made.get("sets/one/pages/0-abc")
        with pytest.raises(StoreFailed) as not_listed:
            made.list_objects("sets/one/")
        with pytest.raises(StoreFailed) as not_written:
            made.put("sets/one/pages/1-def", PAGE, sha256=sha256(PAGE))
        for failed in (refused, not_listed, not_written):
            assert (str(failed.value), failed.value.status) == (f"HTTP {status}", status)
    store.refusal = None
    assert made.get("sets/one/pages/0-abc") == PAGE


def test_a_download_link_reads_one_key_and_its_signature_is_checked(store):
    """The stand-in makes the signature of a link for a read again, as it does for
    an upload: a link whose signature was changed is refused, a link reads its key
    only, and a link past its time is refused."""
    made = client(store)
    made.put("sets/one/files/000000", b"a file", sha256=sha256(b"a file"))
    link = made.download_link("sets/one/files/000000")
    with urllib.request.urlopen(link, timeout=30) as answer:
        assert answer.read() == b"a file"
    with pytest.raises(urllib.error.HTTPError) as changed:
        urllib.request.urlopen(files._changed_signature(link), timeout=30)
    assert changed.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as absent:
        urllib.request.urlopen(made.download_link("sets/one/files/000001"), timeout=30)
    assert absent.value.code == 404
    store.now = lambda: datetime.now(UTC) + timedelta(days=1)
    with pytest.raises(urllib.error.HTTPError) as late:
        urllib.request.urlopen(link, timeout=30)
    assert late.value.code == 403
