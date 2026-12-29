"""The client of the file store (#527) against moto in the test process, and the outcomes of a
check on their own.

What moto can carry here: the calls of the checks that read a bucket's Object Lock
configuration, versioning and encryption rule, the removal of every version, and the
content of a link. What it cannot: the `passed` case of the link checks. moto does
not check the sha256 a link signs and does not check signatures, so those checks end
in `refused` on it. That is shown here as the `refused` case, with the product's
sending function replaced for those checks only: moto catches the `requests` library
and nothing else, so the product's own sender could not reach it. The `passed` case is
shown on the stand-in in `test_file_store_standin.py`, with the product's own sender.

Nothing here reaches a storage service: the store is moto in this process, at an
address on the loopback address of a port on which nothing listens, and the dummy
credentials are made up.
"""

import base64
import hashlib
import os
import socket
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import botocore.exceptions
from botocore.exceptions import ClientError

from nest import files
from nest.files import (
    PASSED,
    REFUSED,
    UNREACHABLE,
    FileBucketClient,
    _status_of_put,
    _why,
)

try:  # moto is a dev dependency; the Controller image's test run has boto3 only.
    import boto3
    import moto
except ImportError:
    boto3 = moto = None
# `requests` is a dev dependency as well, used by one test only; it is imported there.

BUCKET = "nest-files-test"
# The same dummy credentials, named as the product's client and as boto3 name them.
DUMMY = {"access_key_id": "testing", "secret_access_key": "testing-secret-canary"}
BOTO = {
    "aws_access_key_id": DUMMY["access_key_id"],
    "aws_secret_access_key": DUMMY["secret_access_key"],
}
RULE = {"Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class MotoTests(unittest.TestCase):
    """moto in the test process, reached at a port of the loopback address on which
    nothing listens: the test holds the port bound and never listening."""

    def setUp(self):
        if moto is None or boto3 is None:
            self.skipTest("needs moto (a dev dependency)")
        held = socket.socket()
        self.addCleanup(held.close)
        held.bind(("127.0.0.1", 0))
        self.endpoint = f"http://127.0.0.1:{held.getsockname()[1]}"
        # moto answers at this address only while the setting names it.
        setting = mock.patch.dict(os.environ, {"MOTO_S3_CUSTOM_ENDPOINTS": self.endpoint})
        setting.start()
        self.addCleanup(setting.stop)
        mock_aws = moto.mock_aws()
        mock_aws.start()
        self.addCleanup(mock_aws.stop)
        self.s3 = boto3.client("s3", region_name="us-east-1", endpoint_url=self.endpoint, **BOTO)
        self.s3.create_bucket(Bucket=BUCKET)

    def client(self, bucket: str = BUCKET) -> FileBucketClient:
        return FileBucketClient(
            bucket=bucket,
            region="us-east-1",
            endpoint_url=self.endpoint,
            path_style=True,
            link_seconds=900,
            **DUMMY,
        )

    def test_the_store_passes_with_lock_off_versioning_off_and_a_rule(self):
        self.s3.put_bucket_encryption(Bucket=BUCKET, ServerSideEncryptionConfiguration=RULE)
        product = self.client()
        for check in ("_check_object_lock", "_check_versioning", "_check_encryption"):
            self.assertEqual(getattr(product, check)(), (PASSED, ""), check)
        self.assertEqual(product.versioning, "off")
        # The whole ends before the links: the product's own sender cannot
        # reach moto (see the test with the sender on `requests`).
        self.assertEqual(
            product.check_store(),
            (
                UNREACHABLE,
                (
                    "The file store could not be checked: the uploads through a link could not "
                    "reach the store"
                ),
            ),
        )

    def test_versioning_on_or_suspended_passes_and_is_read(self):
        self.s3.put_bucket_encryption(Bucket=BUCKET, ServerSideEncryptionConfiguration=RULE)
        for state in ("Enabled", "Suspended"):
            self.s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": state})
            product = self.client()
            self.assertEqual(product._check_versioning(), (PASSED, ""))
            self.assertEqual(product.versioning, state)

    def test_a_bucket_with_object_lock_on_is_refused(self):
        locked = "nest-files-locked-test"
        self.s3.create_bucket(
            Bucket=locked,
            ObjectLockEnabledForBucket=True,
        )
        self.s3.put_bucket_encryption(Bucket=locked, ServerSideEncryptionConfiguration=RULE)
        self.assertEqual(
            self.client(locked).check_store(),
            (
                REFUSED,
                (
                    "The file store is refused: the bucket has Object Lock on, which keeps objects "
                    "from being deleted"
                ),
            ),
        )

    def test_a_bucket_without_an_encryption_rule_is_refused(self):
        self.assertEqual(
            self.client().check_store(),
            (REFUSED, "The file store is refused: it has no default encryption rule"),
        )

    def test_a_bucket_that_is_not_there_is_not_taken_for_one_without_a_rule(self):
        product = self.client("nest-files-missing-test")
        self.assertEqual(
            product._check_object_lock(),
            (REFUSED, "it did not say whether Object Lock is on (HTTP 404)"),
        )
        self.assertEqual(
            product._check_encryption(),
            (REFUSED, "it did not say whether it has a default encryption rule (HTTP 404)"),
        )

    def test_the_link_checks_refuse_moto_with_a_sender_on_requests(self):
        # Why the sender is replaced, for these checks only: moto catches `requests`
        # and nothing else. The product's own sender would not reach it, and the
        # refusal is in what moto answers, not in who sends.
        # `requests` is a dev dependency too, and only this test uses it: the import
        # is made here, so that the file is loaded where it is not installed.
        try:
            import requests
        except ImportError:
            self.skipTest("needs requests (a dev dependency)")
        self.s3.put_bucket_encryption(Bucket=BUCKET, ServerSideEncryptionConfiguration=RULE)

        def send_on_requests(url: str, headers: dict[str, str], body: bytes) -> int:
            assert urlsplit(url).hostname == "127.0.0.1"
            return requests.put(url, headers=headers, data=body, timeout=20).status_code

        sender = mock.patch.object(files, "_send", send_on_requests)
        sender.start()
        self.addCleanup(sender.stop)
        product = self.client()
        # moto takes bytes whose sha256 is not the one the link signed.
        self.assertEqual(
            product._check_links(),
            (REFUSED, "the store accepted bytes whose sha256 is not the one the link signed"),
        )
        self.assertEqual(
            product.check_store(),
            (
                REFUSED,
                (
                    "The file store is refused: the store accepted bytes whose sha256 is not the "
                    "one the link signed"
                ),
            ),
        )
        listing = self.s3.list_objects_v2(Bucket=BUCKET, Prefix="nest-check/")
        self.assertEqual(listing.get("Contents", []), [])

    def test_with_the_product_s_own_sender_no_upload_reaches_the_store(self):
        # Nothing listens at the address, so the connection is refused: that is
        # `not reachable`, not a wrong answer.
        product = self.client()
        self.assertEqual(
            product._check_links(),
            (UNREACHABLE, "the uploads through a link could not reach the store"),
        )

    def test_a_store_that_cannot_be_reached_is_not_reachable(self):
        held = socket.socket()
        self.addCleanup(held.close)
        held.bind(("127.0.0.1", 0))
        product = FileBucketClient(
            bucket=BUCKET,
            region="us-east-1",
            endpoint_url=f"http://127.0.0.1:{held.getsockname()[1]}",
            path_style=True,
            link_seconds=900,
            **DUMMY,
        )
        outcome, message = product.check_store()
        self.assertEqual(outcome, UNREACHABLE)
        self.assertTrue(message.startswith("The file store could not be checked: "), message)

    def test_removal_takes_every_version(self):
        self.s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        for body in (b"first", b"second"):
            self.s3.put_object(Bucket=BUCKET, Key="user/file", Body=body)
        listing = self.s3.list_object_versions(Bucket=BUCKET, Prefix="user/file")
        self.assertEqual(len(listing["Versions"]), 2)
        self.client().remove(["user/file"])
        listing = self.s3.list_object_versions(Bucket=BUCKET, Prefix="user/file")
        self.assertEqual(
            (listing.get("Versions", []), listing.get("DeleteMarkers", [])),
            ([], []),
        )

    def test_a_removal_reads_every_page_of_the_versions(self):
        # The store answers two entries to a page of the listing of versions.
        with mock.patch.dict(os.environ, {"MOTO_S3_DEFAULT_MAX_KEYS": "2"}):
            product = self.client()
            self.s3.put_bucket_versioning(
                Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
            )
            for number in range(5):
                self.s3.put_object(Bucket=BUCKET, Key="user/file", Body=f"v{number}".encode())
            pages = [
                page
                for page in self.s3.get_paginator("list_object_versions").paginate(
                    Bucket=BUCKET, Prefix="user/file"
                )
            ]
            self.assertEqual([len(page["Versions"]) for page in pages], [2, 2, 1])
            product.remove(["user/file"])
        listing = self.s3.list_object_versions(Bucket=BUCKET, Prefix="user/file")
        self.assertEqual(
            (listing.get("Versions", []), listing.get("DeleteMarkers", [])),
            ([], []),
        )

    def test_a_link_is_signed_for_one_key_size_and_hash_and_no_overwrite(self):
        body = b"the bytes of a file"
        product = self.client()
        url, headers = product.upload_link("dir/file", size=len(body), sha256=sha(body))
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(urlsplit(url).path, f"/{BUCKET}/dir/file")
        self.assertEqual(query["X-Amz-Expires"], ["900"])
        self.assertEqual(
            query["X-Amz-SignedHeaders"][0].split(";"),
            [
                "content-length",
                "host",
                "if-none-match",
                "x-amz-checksum-sha256",
                "x-amz-sdk-checksum-algorithm",
            ],
        )
        self.assertEqual(headers["if-none-match"], "*")
        self.assertEqual(headers["content-length"], str(len(body)))
        self.assertEqual(
            headers["x-amz-checksum-sha256"],
            base64.b64encode(hashlib.sha256(body).digest()).decode(),
        )
        self.assertNotIn("testing-secret-canary", url + repr(headers))
        download = urlsplit(product.download_link("dir/file"))
        self.assertEqual(
            (download.path, parse_qs(download.query)["X-Amz-Expires"]),
            ("/nest-files-test/dir/file", ["900"]),
        )

    def test_a_version_or_an_object_left_after_the_removal_is_refused(self):
        # A store that says it deletes and does not. Each state of versioning is shown
        # with the store's own removal first: nothing is left in either listing.
        left = "the files the check wrote are still in the store after their removal"
        probe = "nest-check/made-by-the-test/probe"

        def says_it_deletes(**call):
            """Answers the removal, with no error named, and removes nothing."""
            return {}

        for state, setting in (
            ("off", None),
            ("on", "Enabled"),
            ("suspended", "Suspended"),
        ):
            with self.subTest(state=state):
                bucket = f"nest-files-{state}"
                self.s3.create_bucket(Bucket=bucket)
                if setting:
                    self.s3.put_bucket_versioning(
                        Bucket=bucket, VersioningConfiguration={"Status": setting}
                    )
                product = self.client(bucket)
                self.s3.put_object(Bucket=bucket, Key=probe, Body=b"probe")
                self.assertIsNone(product._removed([probe]))
                listing = self.s3.list_object_versions(Bucket=bucket, Prefix=probe)
                self.assertEqual(
                    (listing.get("Versions", []), listing.get("DeleteMarkers", [])), ([], [])
                )
                self.s3.put_object(Bucket=bucket, Key=probe, Body=b"probe")
                with (
                    mock.patch.object(product._client, "delete_objects", says_it_deletes),
                    mock.patch.object(product._client, "delete_object", says_it_deletes),
                ):
                    self.assertEqual(product._removed([probe]), (REFUSED, left))
                # What is left is the version of the object, which a bucket without
                # versioning on holds with the version ID `null`; no delete marker is.
                listing = self.s3.list_object_versions(Bucket=bucket, Prefix=probe)
                self.assertEqual(len(listing["Versions"]), 1)
                self.assertEqual(listing.get("DeleteMarkers", []), [])
                objects = self.s3.list_objects_v2(Bucket=bucket, Prefix=probe)
                self.assertEqual([entry["Key"] for entry in objects["Contents"]], [probe])
                product.remove([probe])
                self.assertIsNone(product._removed([probe]))


class OutcomeTests(unittest.TestCase):
    """The three outcomes on statuses and errors alone, with no store."""

    def error(self, status: int) -> ClientError:
        return ClientError(
            {
                "Error": {"Code": "Whatever", "Message": "text the store chose"},
                "ResponseMetadata": {"HTTPStatusCode": status},
            },
            "AnOperation",
        )

    def test_a_501_is_a_wrong_answer_and_other_5xx_answers_are_not_reachable(self):
        self.assertEqual(_why(self.error(501)), REFUSED)
        for status in (500, 502, 503, 504):
            self.assertEqual(_why(self.error(status)), UNREACHABLE, status)
        for status in (400, 403, 404, 412):
            self.assertEqual(_why(self.error(status)), REFUSED, status)

    def test_connection_errors_and_timeouts_are_not_reachable_and_other_errors_are_wrong(self):
        self.assertEqual(
            _why(botocore.exceptions.ConnectTimeoutError(endpoint_url="http://127.0.0.1:1")),
            UNREACHABLE,
        )
        self.assertEqual(
            _why(botocore.exceptions.EndpointConnectionError(endpoint_url="x")), UNREACHABLE
        )
        self.assertEqual(_why(TimeoutError()), UNREACHABLE)
        self.assertEqual(_why(OSError("refused")), UNREACHABLE)
        self.assertEqual(_why(KeyError("Rules")), REFUSED)
        self.assertEqual(_why(self.error(403)), REFUSED)

    def test_an_upload_through_a_link_names_its_status_unless_the_store_is_not_reached(self):
        for status, expected in ((200, 200), (400, 400), (403, 403), (412, 412), (501, 501)):
            with (
                self.subTest(status=status),
                mock.patch.object(files, "_send", return_value=status) as sending,
            ):
                self.assertEqual(_status_of_put("http://127.0.0.1:1/x", {}, b""), expected)
                sending.assert_called_once()
        for answer in (500, 503, OSError("refused")):
            with (
                self.subTest(answer=answer),
                mock.patch.object(
                    files,
                    "_send",
                    side_effect=answer if isinstance(answer, Exception) else None,
                    return_value=answer if not isinstance(answer, Exception) else None,
                ),
            ):
                self.assertIsNone(_status_of_put("http://127.0.0.1:1/x", {}, b""))

    def test_a_message_names_a_status_or_a_type_and_no_text_of_the_store(self):
        self.assertEqual(files._describe(self.error(503)), "HTTP 503")
        self.assertEqual(files._describe(KeyError("Rules")), "KeyError")
        self.assertNotIn("text the store chose", files._describe(self.error(503)))
