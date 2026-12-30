"""The S3 run archive backend, its settings and the verified sweep (#431 Phase 2,
PR B). No database: the S3 store runs against moto in-process with dummy
credentials, the sweep against fakes and, for the login node's delete, a real
shell. The sweep against PostgreSQL and the fake login node is in
`test_run_archive.py`.
"""

import base64
import hashlib
import io
import os
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from typing import Any, ClassVar, cast
from unittest import mock
from uuid import uuid4

from nest import _logging
from nest.archive import (
    SEGMENT_BYTES,
    ArchiveError,
    LocalArchiveStore,
    RunSweeper,
    S3ArchiveStore,
)
from nest.backends.slurm import SlurmBackend
from nest.config import ConfigError, load_controller_config
from nest.controller import build_archive
from nest.db.archive import ArchivedObject, ArchiveIndex, LeaseLost, SweepCopy, SweepJob
from nest.errors import InfrastructureError

try:  # moto is a dev dependency; the Controller image's test run has boto3 only.
    import boto3
    import moto
except ImportError:
    boto3 = moto = None

BUCKET = "nest-archive-test"
DUMMY = {"access_key_id": "testing", "secret_access_key": "testing-secret-canary"}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Moto(unittest.TestCase):
    """An in-process moto S3 with dummy credentials and one bucket."""

    def setUp(self):
        if moto is None or boto3 is None:
            self.skipTest("needs moto (a dev dependency)")
        mock_aws = moto.mock_aws()
        mock_aws.start()
        self.addCleanup(mock_aws.stop)
        self.client = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id=DUMMY["access_key_id"],
            aws_secret_access_key=DUMMY["secret_access_key"],
        )
        self.client.create_bucket(Bucket=BUCKET)

    def store(self, **kw) -> S3ArchiveStore:
        return S3ArchiveStore(
            bucket=BUCKET,
            region="us-east-1",
            access_key_id=DUMMY["access_key_id"],
            secret_access_key=DUMMY["secret_access_key"],
            **kw,
        )


class S3StoreTests(_Moto):
    def test_put_head_read_and_list(self):
        store = self.store()
        data = b"line one\nline two\n"
        info = store.put(
            "runs/p/e/1/logs/worker/0", io.BytesIO(data), size=len(data), sha256=sha(data)
        )
        self.assertEqual((info.size, info.sha256), (len(data), sha(data)))
        head = store.head("runs/p/e/1/logs/worker/0")
        assert head is not None
        self.assertEqual((head.size, head.sha256), (len(data), sha(data)))
        self.assertEqual(store.get_range("runs/p/e/1/logs/worker/0", 5, 3), b"one")
        self.assertEqual(store.get_range("runs/p/e/1/logs/worker/0", len(data), 10), b"")
        self.assertEqual(store.get_range("runs/p/e/1/logs/worker/0", 0, 0), b"")
        self.assertEqual(store.list_prefix("runs/p"), ["runs/p/e/1/logs/worker/0"])
        self.assertIsNone(store.head("runs/p/e/1/logs/worker/missing"))
        with self.assertRaisesRegex(ArchiveError, "missing"):
            store.get_range("runs/p/e/1/logs/worker/missing", 0, 1)
        # Sent with its sha256, which a store that supports checksums verifies.
        meta = self.client.head_object(
            Bucket=BUCKET, Key="runs/p/e/1/logs/worker/0", ChecksumMode="ENABLED"
        )
        self.assertEqual(
            meta["ChecksumSHA256"], base64.b64encode(hashlib.sha256(data).digest()).decode()
        )

    def test_a_prefix_keeps_keys_inside_it(self):
        store = self.store(prefix="main/archive")
        store.put("runs/a", io.BytesIO(b"x"), size=1, sha256=sha(b"x"))
        self.client.head_object(Bucket=BUCKET, Key="main/archive/runs/a")
        self.assertEqual(store.list_prefix("runs"), ["runs/a"])

    def test_bytes_that_do_not_match_their_declaration_are_never_sent(self):
        store = self.store()
        for data, size, digest in (
            (b"abc", 3, sha(b"abd")),
            (b"abcd", 3, sha(b"abc")),
            (b"ab", 3, sha(b"ab")),
        ):
            with self.subTest(data=data, size=size), self.assertRaises(ArchiveError):
                store.put("k/x", io.BytesIO(data), size=size, sha256=digest)
        self.assertNotIn("Contents", self.client.list_objects_v2(Bucket=BUCKET))

    def test_an_object_once_written_is_never_changed(self):
        store = self.store()
        store.put("k/x", io.BytesIO(b"one"), size=3, sha256=sha(b"one"))
        # The same bytes again are accepted; other bytes under the key are not.
        store.put("k/x", io.BytesIO(b"one"), size=3, sha256=sha(b"one"))
        with self.assertRaisesRegex(ArchiveError, "other content"):
            store.put("k/x", io.BytesIO(b"two"), size=3, sha256=sha(b"two"))
        self.assertEqual(store.get_range("k/x", 0, 10), b"one")

    def test_a_concurrent_writer_that_won_is_checked_not_overwritten(self):
        store = self.store()
        real_head = store.head
        calls = []

        def head_after_a_race(key):
            # The first look finds nothing; another writer puts the key just after.
            calls.append(key)
            if len(calls) == 1:
                self.client.put_object(Bucket=BUCKET, Key=key, Body=b"two")
                return None
            return real_head(key)

        with (
            mock.patch.object(store, "head", side_effect=head_after_a_race),
            self.assertRaisesRegex(ArchiveError, "other content"),
        ):
            store.put("k/x", io.BytesIO(b"one"), size=3, sha256=sha(b"one"))
        self.assertEqual(store.get_range("k/x", 0, 10), b"two")

    def test_verification_rereads_and_refuses_a_disagreeing_store_checksum(self):
        store = self.store()
        # Stored with a checksum that is not of its bytes: the store's word is not taken.
        wrong = base64.b64encode(hashlib.sha256(b"other").digest()).decode()
        self.client.put_object(
            Bucket=BUCKET, Key="k/x", Body=b"data", ChecksumAlgorithm="SHA256", ChecksumSHA256=wrong
        )
        with self.assertRaisesRegex(ArchiveError, "checksum"):
            store.head("k/x")
        # Without a checksum, the bytes read back decide.
        self.client.put_object(Bucket=BUCKET, Key="k/y", Body=b"data")
        info = store.head("k/y")
        assert info is not None
        self.assertEqual(info.sha256, sha(b"data"))

    def test_a_composite_or_malformed_store_checksum_is_refused(self):
        store = self.store()
        self.client.put_object(Bucket=BUCKET, Key="k/x", Body=b"data")
        good = base64.b64encode(hashlib.sha256(b"data").digest()).decode()
        for reported in (
            f"{good}-2",
            "bogus-1",
            "not base64!",
            base64.b64encode(b"short").decode(),
        ):
            with self.subTest(reported=reported):
                real = store._client.head_object

                def head(**kw):
                    return {**real(**kw), "ChecksumSHA256": reported}  # noqa: B023

                with (
                    mock.patch.object(store._client, "head_object", side_effect=head),
                    self.assertRaisesRegex(ArchiveError, "checksum"),
                ):
                    store.head("k/x")

    def test_an_unknown_error_code_from_the_endpoint_is_not_echoed(self):
        from botocore.exceptions import ClientError

        store = self.store()
        error = ClientError(
            {"Error": {"Code": "testing-secret-canary", "Message": "testing-secret-canary"}},
            "GetObject",
        )
        with (
            mock.patch.object(store._client, "get_object", side_effect=error),
            self.assertRaises(ArchiveError) as caught,
        ):
            store.get_range("k/x", 0, 1)
        self.assertNotIn("testing-secret-canary", str(caught.exception))
        self.assertIn("unknown", str(caught.exception))

    def test_errors_name_the_s3_code_never_the_credentials(self):
        store = self.store()
        store._client.delete_bucket(Bucket=BUCKET)
        for action in (
            lambda: store.put("k/x", io.BytesIO(b"x"), size=1, sha256=sha(b"x")),
            lambda: store.get_range("k/x", 0, 1),
            lambda: store.list_prefix("k"),
        ):
            with self.assertRaises(ArchiveError) as caught:
                action()
            self.assertNotIn(DUMMY["secret_access_key"], str(caught.exception))
            self.assertIn("NoSuchBucket", str(caught.exception))

    def test_invalid_keys_are_refused(self):
        store = self.store()
        for key in ("../x", "/abs", "a//b", ".hidden/x", "a/.b"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                store.put(key, io.BytesIO(b"x"), size=1, sha256=sha(b"x"))

    def test_an_ambient_endpoint_is_ignored(self):
        with mock.patch.dict(
            os.environ,
            {
                "AWS_ENDPOINT_URL": "http://203.0.113.5:9000",
                "AWS_ENDPOINT_URL_S3": "http://203.0.113.5:9000",
            },
        ):
            store = S3ArchiveStore(
                bucket=BUCKET, region="us-east-1", access_key_id="a", secret_access_key="b"
            )
        self.assertNotIn("203.0.113.5", store._client.meta.endpoint_url)

    def test_the_extra_is_needed(self):
        with (
            mock.patch.dict("sys.modules", {"botocore.exceptions": None}),
            self.assertRaisesRegex(ArchiveError, r"cerulean-nest\[s3\]"),
        ):
            self.store()


class SettingsTests(unittest.TestCase):
    BASE: ClassVar[dict[str, str]] = {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/w",
        "NEST_SLURM_SSH_USER": "op",
        "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
        "NEST_CONTROLLER_BIND": "127.0.0.1:50051",
    }
    S3: ClassVar[dict[str, str]] = {
        **BASE,
        "NEST_ARCHIVE_BACKEND": "s3",
        "NEST_ARCHIVE_S3_BUCKET": BUCKET,
        "NEST_ARCHIVE_S3_REGION": "us-east-1",
        "NEST_ARCHIVE_S3_ENDPOINT": "https://s3.example.test",
        "NEST_ARCHIVE_S3_PATH_STYLE": "true",
        "NEST_ARCHIVE_S3_ACCESS_KEY_ID": "testing",
        "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY": "testing-secret-canary",
    }

    def problems(self, settings) -> str:
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(settings)
        return str(caught.exception)

    def local(self) -> dict[str, str]:
        directory = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, directory)
        return {**self.BASE, "NEST_ARCHIVE_BACKEND": "local", "NEST_ARCHIVE_LOCAL_DIR": directory}

    def test_s3_starts_without_the_unsafe_override(self):
        config = load_controller_config(self.S3)
        self.assertEqual(config.archive_backend, "s3")
        s3 = config.archive_s3
        assert s3 is not None
        self.assertEqual(
            (s3.bucket, s3.region, s3.endpoint_url, s3.path_style, s3.access_key_id),
            (BUCKET, "us-east-1", "https://s3.example.test", True, "testing"),
        )
        self.assertEqual(s3.secret_access_key.reveal(), "testing-secret-canary")
        # The secret never shows in the summary or the repr.
        self.assertNotIn("testing-secret-canary", repr(config.summary()))
        self.assertNotIn("testing-secret-canary", repr(config))
        self.assertFalse(config.archive_sweep)

    def test_local_is_refused_without_the_unsafe_override(self):
        local = self.local()
        problems = self.problems(local)
        self.assertIn("NEST_ARCHIVE_BACKEND=local", problems)
        self.assertIn("NEST_ARCHIVE_ALLOW_UNSAFE=1", problems)
        allowed = load_controller_config({**local, "NEST_ARCHIVE_ALLOW_UNSAFE": "1"})
        self.assertEqual(allowed.archive_backend, "local")

    def test_the_secret_key_can_come_from_a_private_file(self):
        handle, path = tempfile.mkstemp()
        self.addCleanup(os.unlink, path)
        os.write(handle, b"file-secret-canary\n")
        os.close(handle)
        os.chmod(path, stat.S_IRUSR)
        settings = {**self.S3, "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE": path}
        del settings["NEST_ARCHIVE_S3_SECRET_ACCESS_KEY"]
        s3 = load_controller_config(settings).archive_s3
        assert s3 is not None
        self.assertEqual(s3.secret_access_key.reveal(), "file-secret-canary")

    FILES: ClassVar[dict[str, str]] = {
        **BASE,
        "NEST_FILES_BACKEND": "s3",
        "NEST_FILES_S3_ENCRYPTION_AT_REST": "true",
        "NEST_FILES_S3_BUCKET": "nest-files-test",
        "NEST_FILES_S3_REGION": "us-east-1",
        "NEST_FILES_S3_ACCESS_KEY_ID": "files",
    }

    def test_the_log_filter_knows_the_secret_key_of_both_stores(self):
        archive = {k: v for k, v in self.S3.items() if "SECRET" not in k}
        for base, name in (
            (archive, "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY"),
            (self.FILES, "NEST_FILES_S3_SECRET_ACCESS_KEY"),
        ):
            for form in ("direct", "file"):
                with (
                    self.subTest(name=name, form=form),
                    mock.patch.object(_logging, "_secrets", set()),
                    tempfile.NamedTemporaryFile() as file,
                ):
                    key = f"key-{uuid4().hex}"
                    file.write(f"{key}\n".encode())
                    file.flush()
                    given = {name: key} if form == "direct" else {f"{name}_FILE": file.name}
                    if base is self.FILES:
                        # Refused until file transfer is complete, and for nothing else.
                        self.assertEqual(self.problems(base | given).count("NEST_FILES_"), 1)
                    else:
                        load_controller_config(base | given)
                    self.assertEqual(_logging.redact(f"key {key}."), "key ***.")

    def test_invalid_s3_settings_are_refused_without_showing_the_secret(self):
        without = dict(self.S3)
        del without["NEST_ARCHIVE_S3_SECRET_ACCESS_KEY"]
        for settings, message in (
            ({**self.S3, "NEST_ARCHIVE_S3_BUCKET": ""}, "needs NEST_ARCHIVE_S3_BUCKET"),
            ({**self.S3, "NEST_ARCHIVE_S3_BUCKET": "Bad_Bucket"}, "not a valid bucket"),
            ({**self.S3, "NEST_ARCHIVE_S3_REGION": ""}, "needs NEST_ARCHIVE_S3_REGION"),
            ({**self.S3, "NEST_ARCHIVE_S3_ENDPOINT": "http://s3.example.test"}, "https://"),
            ({**self.S3, "NEST_ARCHIVE_S3_ENDPOINT": "https://u:p@s3.example.test"}, "https://"),
            ({**self.S3, "NEST_ARCHIVE_S3_ENDPOINT": "https://s3.example.test/x"}, "https://"),
            ({**self.S3, "NEST_ARCHIVE_S3_PREFIX": "../x"}, "NEST_ARCHIVE_S3_PREFIX"),
            (without, "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY"),
            ({**self.BASE, "NEST_ARCHIVE_S3_BUCKET": BUCKET}, "needs NEST_ARCHIVE_BACKEND=s3"),
            (
                {**self.S3, "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE": "/nonexistent"},
                "Set only one of",
            ),
        ):
            with self.subTest(message=message):
                problems = self.problems(settings)
                self.assertIn(message, problems)
                self.assertNotIn("testing-secret-canary", problems)

    def test_the_secret_key_is_refused_in_the_config_file(self):
        from nest import config_file

        values, problems = config_file.parse_file(
            {"archive": {"s3": {"secret_access_key": "testing-secret-canary"}}}
        )
        self.assertNotIn("NEST_ARCHIVE_S3_SECRET_ACCESS_KEY", values)
        self.assertTrue(problems)
        self.assertNotIn("testing-secret-canary", " ".join(problems))

    def test_http_is_allowed_only_to_loopback(self):
        config = load_controller_config(
            {**self.S3, "NEST_ARCHIVE_S3_ENDPOINT": "http://127.0.0.1:9000"}
        )
        assert config.archive_s3 is not None
        self.assertEqual(config.archive_s3.endpoint_url, "http://127.0.0.1:9000")

    def test_the_sweep_is_off_by_default_and_needs_retention(self):
        self.assertFalse(load_controller_config(self.S3).archive_sweep)
        problems = self.problems({**self.S3, "NEST_ARCHIVE_SWEEP": "true"})
        self.assertIn("NEST_ARCHIVE_SWEEP needs NEST_RETENTION_DAYS", problems)
        config = load_controller_config({**self.S3, **self.SWEEP, "NEST_RETENTION_DAYS": "30"})
        self.assertEqual((config.archive_sweep, config.retention_days), (True, 30))
        # Retention alone is accepted and has no effect without the sweep.
        alone = load_controller_config({**self.S3, "NEST_RETENTION_DAYS": "30"})
        self.assertEqual((alone.archive_sweep, alone.retention_days), (False, 30))

    SWEEP: ClassVar[dict[str, str]] = {
        "NEST_ARCHIVE_SWEEP": "true",
        "NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE": "true",
    }

    def test_the_sweep_is_refused_without_its_own_unsafe_override(self):
        enabled = {"NEST_ARCHIVE_SWEEP": "true", "NEST_RETENTION_DAYS": "30"}
        for base in (self.S3, {**self.local(), "NEST_ARCHIVE_ALLOW_UNSAFE": "true"}):
            with self.subTest(backend=base["NEST_ARCHIVE_BACKEND"]):
                # The backend's override does not cover the sweep.
                for override in ({}, {"NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE": "false"}):
                    problems = self.problems({**base, **enabled, **override})
                    self.assertIn("NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE=1", problems)
                config = load_controller_config(
                    {**base, **enabled, "NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE": "true"}
                )
                self.assertTrue(config.archive_sweep)
        # The override alone turns nothing on.
        alone = load_controller_config({**self.S3, "NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE": "true"})
        self.assertFalse(alone.archive_sweep)

    def test_invalid_retention_and_sweep_settings_are_refused(self):
        for settings, message in (
            ({**self.S3, "NEST_RETENTION_DAYS": "0"}, "NEST_RETENTION_DAYS must be"),
            ({**self.S3, "NEST_RETENTION_DAYS": "-1"}, "NEST_RETENTION_DAYS must be"),
            ({**self.S3, "NEST_RETENTION_DAYS": "1.5"}, "NEST_RETENTION_DAYS must be"),
            ({**self.S3, "NEST_RETENTION_DAYS": "36501"}, "NEST_RETENTION_DAYS must be"),
            ({**self.S3, "NEST_ARCHIVE_SWEEP": "maybe"}, "NEST_ARCHIVE_SWEEP"),
            (
                {**self.BASE, "NEST_ARCHIVE_SWEEP": "true", "NEST_RETENTION_DAYS": "30"},
                "NEST_ARCHIVE_SWEEP needs a run archive",
            ),
        ):
            with self.subTest(settings=settings.get("NEST_RETENTION_DAYS"), message=message):
                self.assertIn(message, self.problems(settings))

    def test_the_work_directory_charset_is_checked_at_startup(self):
        for workdir in (
            "/scratch/nest+1",
            "/home/u@x/nest",
            "/a/~/b",
            "/a//b",
            "/a/../b",
            "/a/./b",
        ):
            with self.subTest(workdir=workdir):
                problems = self.problems({**self.BASE, "NEST_SLURM_WORKDIR": workdir})
                self.assertIn("NEST_SLURM_WORKDIR may use only", problems)
        for workdir in ("/", "/w/", "/scratch/nest-1/run_2.x"):
            with self.subTest(workdir=workdir):
                load_controller_config({**self.BASE, "NEST_SLURM_WORKDIR": workdir})

    @unittest.skipIf(moto is None, "needs moto (a dev dependency)")
    def test_build_archive_makes_the_s3_store_and_the_sweeper_only_when_enabled(self):
        assert moto is not None
        with moto.mock_aws():
            admission = mock.Mock(archive=None, platform_id=uuid4())
            archiver = build_archive(load_controller_config(self.S3), mock.Mock(), admission)
            assert archiver is not None
            self.assertIsInstance(archiver.store, S3ArchiveStore)
            self.assertIsNone(archiver.sweeper)
            config = load_controller_config({**self.S3, **self.SWEEP, "NEST_RETENTION_DAYS": "7"})
            archiver = build_archive(config, mock.Mock(), admission)
            assert archiver is not None and archiver.sweeper is not None
            self.assertEqual(archiver.sweeper.retention, timedelta(days=7))


# The sweep --------------------------------------------------------------------


class _SweepIndex:
    def __init__(self, jobs: list[SweepJob], copies: dict[int, list[SweepCopy]]):
        self.jobs, self.copies = jobs, copies
        self.recorded: dict[int, tuple[int, str | None]] = {}
        self.retention: timedelta | None = None
        self.lost: set[int] = set()
        self.renewals = 0

    def claim_sweep(self, platform_id, *, retention, limit, lease):
        self.retention = retention
        return [j for j in self.jobs if j.attempt_id not in self.recorded][:limit]

    def renew_sweep(self, attempt_id, token, lease):
        self.renewals += 1
        if attempt_id in self.lost:
            raise LeaseLost("lost")

    def sweep_copies(self, attempt_id):
        return self.copies.get(attempt_id, [])

    def record_sweep(self, attempt_id, token, *, swept_bytes, refused=None):
        if attempt_id in self.recorded or attempt_id in self.lost:
            return False
        self.recorded[attempt_id] = (swept_bytes, refused)
        return True


class _SweepBackend:
    """Paths as the real backend names them; deletes answered from a dict."""

    def __init__(self, answers: dict[str, str] | None = None):
        self.answers = answers or {}
        self.deleted: list[tuple[str, int, str]] = []
        self.fenced: list[tuple[str, int]] = []
        real = object.__new__(SlurmBackend)
        real.config = mock.Mock(work_root="/w/jobs", worker_workdir="/w")
        self.archived_file_path = real.archived_file_path
        self.attempt_fence_path = real.attempt_fence_path

    def sweep_fence(self, root, fence, *, generation, job_id=None):
        self.fenced.append((fence, generation))
        return self.answers.get(fence, "fence")

    def delete_verified_file(self, root, relative, *, fence, generation, size, sha256, job_id=None):
        assert relative.startswith(fence + "/") and (fence, generation) in self.fenced
        self.deleted.append((relative, size, sha256))
        return self.answers.get(relative, "deleted")


def _job(attempt_id=1, **kw) -> SweepJob:
    fields: dict[str, Any] = {
        "attempt_id": attempt_id,
        "execution_id": "a" * 32,
        "attempt_number": 1,
        "slurm_job_id": 101,
        "build_job_id": None,
        "worker_log_in_attempt": True,
        "build_log_in_attempt": False,
        "sweep_token": uuid4(),
        "sweep_generation": 1,
    }
    return SweepJob(**{**fields, **kw})


class SweeperTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.store = LocalArchiveStore(self.root)

    def put(self, key: str, data: bytes, offset: int = 0) -> ArchivedObject:
        self.store.put(key, io.BytesIO(data), size=len(data), sha256=sha(data))
        return ArchivedObject(key, len(data), sha(data), offset)

    def log(self, stream: str, data: bytes, rank=None, parts=1) -> SweepCopy:
        cut = len(data) // parts if parts > 1 else len(data)
        objects, offset = [], 0
        for i in range(parts):
            chunk = data[offset:] if i == parts - 1 else data[offset : offset + cut]
            objects.append(self.put(f"runs/p/e/1/logs/{stream}/{offset}", chunk, offset))
            offset += len(chunk)
        return SweepCopy("log", stream, rank, len(data), sha(data), tuple(objects))

    def sweeper(self, index, backend, audit=None) -> RunSweeper:
        return RunSweeper(
            cast(ArchiveIndex, index),
            self.store,
            cast(SlurmBackend, backend),
            uuid4(),
            retention=timedelta(days=30),
            batch=10,
            audit=audit,
        )

    def test_verified_copies_are_deleted_and_recorded(self):
        output, worker = b"out\n" * 10, b"worker log\n"
        result = self.put("runs/p/e/1/result/output.pkl", b"pickle")
        copies = [
            self.log("output", output, parts=3),
            self.log("worker", worker),
            SweepCopy("result", None, None, 6, sha(b"pickle"), (result,)),
        ]
        index, backend, audit = _SweepIndex([_job()], {1: copies}), _SweepBackend(), mock.Mock()
        self.assertEqual(self.sweeper(index, backend, audit).sweep(), 1)
        e = "a" * 32
        self.assertEqual(
            backend.deleted,
            [
                (f"{e}/attempts/1/user.out", len(output), sha(output)),
                (f"{e}/attempts/1/worker-101.out", len(worker), sha(worker)),
                (f"{e}/attempts/1/output.pkl", 6, sha(b"pickle")),
            ],
        )
        self.assertEqual(index.recorded, {1: (len(output) + len(worker) + 6, None)})
        self.assertEqual(index.retention, timedelta(days=30))
        audit.record.assert_called_once()
        self.assertEqual(audit.record.call_args.args, ("artifact.swept", "succeeded"))
        self.assertEqual(audit.record.call_args.kwargs["details"]["bytes"], index.recorded[1][0])

    def test_an_archived_copy_that_does_not_match_refuses_the_attempt(self):
        good = self.log("output", b"output\n")
        bad = self.log("worker", b"worker\n")
        # The stored bytes are not what was recorded: nothing more is deleted.
        tampered = SweepCopy("log", "worker", None, bad.size, sha(b"WORKER\n"), bad.objects)
        index, backend, audit = (
            _SweepIndex([_job()], {1: [good, tampered]}),
            _SweepBackend(),
            mock.Mock(),
        )
        self.sweeper(index, backend, audit).sweep()
        self.assertEqual([d[0].rsplit("/", 1)[1] for d in backend.deleted], ["user.out"])
        swept, refused = index.recorded[1]
        self.assertEqual(swept, 7)
        assert refused is not None
        self.assertIn("worker", refused)
        self.assertEqual(audit.record.call_args.args, ("artifact.swept", "failed"))
        self.assertEqual(audit.record.call_args.kwargs["reason"], "copy_mismatch")

    def test_objects_that_do_not_cover_the_file_refuse_it(self):
        data = b"0123456789"
        first = self.put("runs/x/0", data[:4], 0)
        last = self.put("runs/x/6", data[6:], 6)  # Bytes 4-5 were never archived.
        copy = SweepCopy("log", "output", None, len(data), sha(data), (first, last))
        index, backend = _SweepIndex([_job()], {1: [copy]}), _SweepBackend()
        self.sweeper(index, backend).sweep()
        self.assertEqual(backend.deleted, [])
        self.assertIn("do not cover", index.recorded[1][1] or "")

    def test_a_store_object_changed_after_indexing_is_refused(self):
        copy = self.log("output", b"original bytes\n")
        path = os.path.join(self.root, copy.objects[0].object_key)
        os.chmod(path, 0o600)
        with open(path, "r+b") as f:
            f.write(b"O")  # Same size, other bytes.
        index, backend = _SweepIndex([_job()], {1: [copy]}), _SweepBackend()
        self.sweeper(index, backend).sweep()
        self.assertEqual(backend.deleted, [])
        self.assertIn("sha256", index.recorded[1][1] or "")

    def test_a_cluster_file_that_does_not_match_refuses_the_attempt(self):
        copies = [self.log("output", b"output\n"), self.log("worker", b"worker\n")]
        e = "a" * 32
        backend = _SweepBackend({f"{e}/attempts/1/user.out": "mismatch digest"})
        index = _SweepIndex([_job()], {1: copies})
        self.sweeper(index, backend).sweep()
        # The worker log is never reached.
        self.assertEqual(len(backend.deleted), 1)
        self.assertEqual(index.recorded[1], (0, "output: cluster copy mismatch digest"))

    def test_a_file_that_vanished_or_was_unreadable_is_retried_not_refused(self):
        e = "a" * 32
        for answer in ("mismatch gone", "mismatch unreadable", "mismatch fence"):
            with self.subTest(answer=answer):
                backend = _SweepBackend({f"{e}/attempts/1/user.out": answer})
                index = _SweepIndex([_job()], {1: [self.log("output", b"output\n")]})
                self.sweeper(index, backend).sweep()
                self.assertEqual(index.recorded, {})

    def test_a_missing_cluster_file_counts_as_gone(self):
        e = "a" * 32
        backend = _SweepBackend({f"{e}/attempts/1/user.out": "missing"})
        index = _SweepIndex([_job()], {1: [self.log("output", b"output\n")]})
        self.sweeper(index, backend).sweep()
        self.assertEqual(index.recorded[1], (0, None))

    def test_an_unreachable_store_or_login_node_deletes_nothing_and_retries(self):
        copy = self.log("output", b"output\n")
        index = _SweepIndex([_job()], {1: [copy]})
        backend = _SweepBackend()
        with mock.patch.object(self.store, "get_range", side_effect=ArchiveError("down")):
            self.sweeper(index, backend).sweep()
        self.assertEqual((backend.deleted, index.recorded), ([], {}))
        backend.delete_verified_file = mock.Mock(side_effect=InfrastructureError("ssh"))
        self.sweeper(index, backend).sweep()
        self.assertEqual(index.recorded, {})
        # Still due: a later batch sweeps it.
        backend = _SweepBackend()
        self.sweeper(index, backend).sweep()
        self.assertEqual(index.recorded, {1: (7, None)})

    def test_only_files_in_the_attempts_own_directory_are_swept(self):
        copies = [self.log("worker", b"worker\n"), self.log("build", b"build\n")]
        # Neither log was written into the attempt's directory.
        job = _job(worker_log_in_attempt=False, build_log_in_attempt=False, build_job_id=7)
        index, backend = _SweepIndex([job], {1: copies}), _SweepBackend()
        self.sweeper(index, backend).sweep()
        self.assertEqual((backend.deleted, index.recorded), ([], {1: (0, None)}))
        job = _job(attempt_id=2, build_log_in_attempt=True, build_job_id=7)
        index, backend = _SweepIndex([job], {2: copies}), _SweepBackend()
        self.sweeper(index, backend).sweep()
        e = "a" * 32
        self.assertEqual(
            [d[0] for d in backend.deleted],
            [f"{e}/attempts/1/worker-101.out", f"{e}/attempts/1/env-7.out"],
        )

    def test_a_lost_claim_deletes_nothing_more_and_records_nothing(self):
        copies = [self.log("output", b"output\n"), self.log("worker", b"worker\n")]
        index, backend = _SweepIndex([_job()], {1: copies}), _SweepBackend()
        index.lost.add(1)  # Another Controller took the attempt over.
        self.sweeper(index, backend).sweep()
        self.assertEqual((backend.deleted, index.recorded), ([], {}))
        self.assertEqual(index.renewals, 1)

    def test_the_claim_is_renewed_before_every_deletion(self):
        copies = [self.log("output", b"output\n"), self.log("worker", b"worker\n")]
        index, backend = _SweepIndex([_job()], {1: copies}), _SweepBackend()
        self.sweeper(index, backend).sweep()
        # Once before fencing the attempt, then before each deletion.
        self.assertEqual((index.renewals, len(backend.deleted)), (3, 2))

    def test_the_attempt_is_fenced_before_anything_is_deleted(self):
        copies = [self.log("output", b"output\n")]
        e = "a" * 32
        for answer, recorded in (
            ("fenced", {}),  # A newer claim fenced it: this one is lost.
            # An unusable fence fences nothing out: retried, never settled.
            ("mismatch fence", {}),
            ("mismatch path", {1: (0, "attempt directory mismatch path")}),
        ):
            with self.subTest(answer=answer):
                index = _SweepIndex([_job(sweep_generation=4)], {1: copies})
                backend = _SweepBackend({f"{e}/attempts/1": answer})
                self.sweeper(index, backend).sweep()
                self.assertEqual(backend.fenced, [(f"{e}/attempts/1", 4)])
                self.assertEqual((backend.deleted, index.recorded), ([], recorded))

    def test_a_deletion_fenced_by_a_newer_claim_records_nothing(self):
        copies = [self.log("output", b"output\n"), self.log("worker", b"worker\n")]
        e = "a" * 32
        index = _SweepIndex([_job()], {1: copies})
        backend = _SweepBackend({f"{e}/attempts/1/user.out": "fenced"})
        self.sweeper(index, backend).sweep()
        self.assertEqual((len(backend.deleted), index.recorded), (1, {}))

    def test_ranks_map_to_their_own_files(self):
        copy = self.log("output", b"rank output\n", rank=3)
        index, backend = _SweepIndex([_job()], {1: [copy]}), _SweepBackend()
        self.sweeper(index, backend).sweep()
        self.assertEqual(backend.deleted[0][0], f"{'a' * 32}/attempts/1/ranks/3/user.out")

    def test_large_objects_are_read_back_in_bounded_chunks(self):
        data = os.urandom(SEGMENT_BYTES + 10)
        copy = SweepCopy(
            "result",
            None,
            None,
            len(data),
            sha(data),
            (self.put("runs/p/e/1/result/output.pkl", data),),
        )
        index, backend = _SweepIndex([_job()], {1: [copy]}), _SweepBackend()
        reads = []
        real = self.store.get_range

        def counting(key, offset, length):
            reads.append(length)
            return real(key, offset, length)

        with mock.patch.object(self.store, "get_range", side_effect=counting):
            self.sweeper(index, backend).sweep()
        self.assertEqual(index.recorded[1], (len(data), None))
        self.assertLessEqual(max(reads), SEGMENT_BYTES)

    def test_it_needs_a_positive_retention(self):
        for retention in (timedelta(0), timedelta(days=-1)):
            with self.assertRaises(ValueError):
                RunSweeper(
                    cast(ArchiveIndex, _SweepIndex([], {})),
                    self.store,
                    cast(SlurmBackend, _SweepBackend()),
                    uuid4(),
                    retention=retention,
                    batch=1,
                )


class DeleteVerifiedFileTests(unittest.TestCase):
    """The login node's half of the sweep, run by a real shell."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.backend = object.__new__(SlurmBackend)
        self.env = None  # The remote shell's environment; a stand-in is put first on its PATH.
        self.backend._ssh_bounded = lambda command, limit: subprocess.run(
            ["sh", "-c", command],
            capture_output=True,
            check=False,
            env=self.env,
            timeout=60,
        ).stdout[:limit]
        self.plain = self.backend._ssh_bounded
        self.backend._require_session = lambda operation, job_id=None: None
        os.makedirs(os.path.join(self.root, "e", "attempts", "1"))
        self.path = os.path.join(self.root, "e", "attempts", "1", "user.out")
        with open(self.path, "wb") as f:
            f.write(b"the output\n")

    def delete(
        self,
        data: bytes = b"the output\n",
        relative="e/attempts/1/user.out",
        root=None,
        generation=1,
    ):
        return self.backend.delete_verified_file(
            root or self.root,
            relative,
            fence="e/attempts/1",
            generation=generation,
            size=len(data),
            sha256=sha(data),
        )

    @property
    def attempt(self) -> str:
        return os.path.join(self.root, "e", "attempts", "1")

    def quarantines(self, prefix: str = ".nest-sweep-") -> list[str]:
        """The names below `prefix` in the attempt's directory, sorted."""
        return sorted(n for n in os.listdir(self.attempt) if n.startswith(prefix))

    def test_the_archived_file_is_deleted(self):
        self.assertEqual(self.delete(), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.quarantines(), [])
        self.assertEqual(self.delete(), "missing")

    def test_the_mark_is_made_only_where_nothing_is(self):
        # The check of `t` has passed (nothing was there) and `t` is made
        # with `set -C`. This fails if `: > "$qd/t"` returns in place of that:
        # the file put under the name after the check is emptied then. The
        # stand-in for `rm` copies what is under the name `t` before the real
        # `rm` takes it, since the sweep removes the name afterwards.
        self.interrupt()
        self.race("nest-sweep-verified", 'printf "not ours" > "$qd/t"')
        self.keep_mark()
        self.assertEqual(self.delete(), "deleted")
        seen = os.path.join(self.attempt, ".nest-sweep-user.out.AbCd1234", "t.seen")
        with open(seen, "rb") as f:
            self.assertEqual(f.read(), b"not ours")

    def test_a_dangling_link_put_under_the_mark_stops_the_sweep(self):
        # A name can appear under `t` between the check of the mark and the
        # line that makes it. With a dangling link there, nothing is under the
        # name (`test -e` is false), so the line that makes the mark runs, and
        # `set -C` refuses to make the mark through the link. The sweep stops
        # there: it answers no `deleted`, the file keeps its bytes in the
        # private directory, and nothing is made at the link's target, which
        # is outside the private directory.
        # This fails without `set -C` in that line: a file is then made at
        # the link's target. It fails when the failure of that line is
        # ignored: the sweep answers `deleted` then, with no mark made.
        target = os.path.join(self.root, "elsewhere", "target")
        os.mkdir(os.path.dirname(target))
        self.interrupt()
        self.race("nest-sweep-verified", f'ln -s {shlex.quote(target)} "$qd/t"')
        with self.assertRaises(InfrastructureError):
            self.delete()
        self.assertFalse(os.path.lexists(self.path))
        inside = os.path.join(self.attempt, ".nest-sweep-user.out.AbCd1234")
        self.assertTrue(os.path.islink(os.path.join(inside, "t")))
        self.assertEqual(os.readlink(os.path.join(inside, "t")), target)
        with open(os.path.join(inside, "f"), "rb") as f:
            self.assertEqual(f.read(), b"the output\n")
        self.assertFalse(os.path.lexists(target))

    def test_a_deletion_removes_the_emptied_name_and_the_mark_by_name(self):
        # Stated behaviour, an accepted window: the emptied name `f` and the
        # mark `t` are removed by name after the truncation, and no command
        # takes a name away only while it is still the inode that was checked.
        # The stand-in for `rm` puts other bytes under both names between the
        # sweep's last check and its removal, as a process running as the HPC
        # identity could. Those bytes are removed, and with them the names:
        # what is removed unverified is a file put under a name inside the
        # private directory. The emptied inode, moved by the stand-in, is left
        # under another name, and the directory with it.
        self.swap_rm()
        self.assertEqual(self.delete(), "deleted")
        self.assertFalse(os.path.exists(self.path))
        (left,) = self.quarantines()
        inside = os.path.join(self.attempt, left)
        self.assertEqual(sorted(os.listdir(inside)), ["f.original", "t.original"])
        for name in ("f.original", "t.original"):
            path = os.path.join(inside, name)
            self.assertTrue(os.path.isfile(path) and not os.path.islink(path))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"", name)

    def test_the_recovery_of_an_emptied_quarantine_removes_its_names(self):
        # Stated behaviour, the same accepted window on the other path: a
        # marked and emptied quarantine has `f` and `t` removed by name after
        # the check that `f` is empty. The stand-in's bytes are removed and
        # the emptied inode is left under another name.
        self.emptied()
        self.swap_rm()
        self.assertEqual(self.delete(), "deleted")
        inside = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234")
        self.assertEqual(sorted(os.listdir(inside)), ["f.original", "t.original"])
        for name in ("f.original", "t.original"):
            with open(os.path.join(inside, name), "rb") as f:
                self.assertEqual(f.read(), b"", name)

    def test_a_file_written_at_the_old_name_after_a_deletion_is_swept_like_any_other(self):
        # A deletion leaves no directory, so the next file at the old name is
        # swept as the first was.
        self.assertEqual(self.delete(), "deleted")
        with open(self.path, "wb") as f:
            f.write(b"written later\n")
        self.assertEqual(self.delete(b"written later\n"), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.quarantines(), [])

    def test_other_bytes_are_kept(self):
        self.assertEqual(self.delete(b"the OUTPUT\n"), "mismatch digest")
        self.assertEqual(self.delete(b"the output"), "mismatch digest")
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"the output\n")
        self.assertEqual(self.quarantines(), [])

    def test_a_symbolic_link_is_never_followed_or_removed(self):
        target = os.path.join(self.root, "elsewhere")
        os.rename(self.path, target)
        os.symlink(target, self.path)
        self.assertEqual(self.delete(), "mismatch not-a-file")
        self.assertTrue(os.path.islink(self.path) and os.path.exists(target))
        # A linked directory above the file is refused too.
        os.unlink(self.path)
        os.rename(target, self.path)
        os.rename(os.path.join(self.root, "e"), os.path.join(self.root, "real"))
        os.symlink(os.path.join(self.root, "real"), os.path.join(self.root, "e"))
        self.assertEqual(self.delete(), "mismatch path")
        self.assertTrue(
            os.path.exists(os.path.join(self.root, "real", "attempts", "1", "user.out"))
        )

    def test_a_directory_is_not_a_file(self):
        os.unlink(self.path)
        os.mkdir(self.path)
        self.assertEqual(self.delete(), "mismatch not-a-file")
        self.assertTrue(os.path.isdir(self.path))

    def test_an_unresolvable_root_deletes_nothing(self):
        with self.assertRaises(InfrastructureError):
            self.delete(root=os.path.join(self.root, "unmounted"))
        self.assertTrue(os.path.exists(self.path))

    def test_invalid_arguments_are_refused_before_any_command(self):
        self.backend._ssh_bounded = mock.Mock()
        for relative in ("../x", "e/../../x", "e/a b", "/abs", "e/x", "e/attempts/1/.hidden"):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                self.delete(relative=relative)
        for kwargs in ({"sha256": "nothex"}, {"generation": 0}, {"fence": "../e"}):
            arguments: dict[str, Any] = {
                "fence": "e/attempts/1",
                "generation": 1,
                "size": 1,
                "sha256": "0" * 64,
                **kwargs,
            }
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                self.backend.delete_verified_file(self.root, "e/attempts/1/x", **arguments)
        self.backend._ssh_bounded.assert_not_called()

    def race(self, marker: str, step: str) -> None:
        """Runs `step` in the remote shell at `marker`, as a racing process would."""
        real = self.backend._ssh_bounded

        def run(command, limit):
            assert f": {marker};" in command
            return real(command.replace(f": {marker};", f"{step};"), limit)

        self.backend._ssh_bounded = run

    def drop(self, text: str) -> None:
        """Stops the remote shell just before `text`, as if the connection dropped there."""

        def run(command, limit):
            assert text in command
            return self.plain(command.replace(text, f"exit 1; {text}"), limit)

        self.backend._ssh_bounded = run

    def empty_directory(self, name: str = ".nest-sweep-user.out.aBcD1234") -> str:
        """An empty directory of the shape `mktemp -d` leaves beside the intact file."""
        path = os.path.join(self.attempt, name)
        os.mkdir(path, 0o700)
        return path

    def assert_empty_directories(self, *paths: str) -> None:
        for path in paths:
            self.assertTrue(os.path.isdir(path) and not os.path.islink(path), path)
            self.assertEqual(os.listdir(path), [])

    def test_a_try_that_stopped_between_mktemp_and_the_rename_does_not_refuse_the_next(self):
        # The try stops after `mktemp -d` and before the rename: an empty directory
        # of the shape `mktemp` leaves beside the intact file. Nothing says that
        # Nest made it, so it is left there; it is no quarantine.
        self.drop('mv -- "$n" "$qd/f"')
        with self.assertRaises(InfrastructureError):
            self.delete(generation=1)
        self.backend._ssh_bounded = self.plain
        (leftover,) = self.quarantines(".nest-sweep-user.out.")
        # The shape `mktemp -d "./${p}XXXXXXXX"` leaves: eight characters.
        self.assertEqual(len(leftover), len(".nest-sweep-user.out.") + 8)
        self.assert_empty_directories(os.path.join(self.attempt, leftover))
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"the output\n")
        # The next claim (a newer generation) goes on and deletes the file.
        self.assertEqual(self.delete(generation=2), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.quarantines(), [leftover])
        self.assert_empty_directories(os.path.join(self.attempt, leftover))
        self.assertEqual(self.delete(generation=2), "missing")
        self.assertEqual(self.quarantines(), [leftover])

    def test_a_retry_that_stopped_the_same_way_is_also_retried(self):
        leftovers = []
        for generation in (1, 2):
            self.drop('mv -- "$n" "$qd/f"')
            with self.assertRaises(InfrastructureError):
                self.delete(generation=generation)
            self.backend._ssh_bounded = self.plain
            (made,) = set(self.quarantines(".nest-sweep-user.out.")) - set(leftovers)
            leftovers.append(made)
        self.assertEqual(len(leftovers), 2)
        self.assertEqual(self.delete(generation=3), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.quarantines(), sorted(leftovers))
        self.assert_empty_directories(*(os.path.join(self.attempt, n) for n in leftovers))

    def test_a_stopped_try_with_a_file_that_does_not_match_still_restores_it(self):
        self.drop('mv -- "$n" "$qd/f"')
        with self.assertRaises(InfrastructureError):
            self.delete()
        self.backend._ssh_bounded = self.plain
        self.assertEqual(self.delete(b"the OUTPUT\n"), "mismatch digest")
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"the output\n")
        (leftover,) = self.quarantines(".nest-sweep-user.out.")
        self.assertEqual(self.quarantines(), [leftover])
        self.assert_empty_directories(os.path.join(self.attempt, leftover))

    def test_empty_directories_beside_the_file_are_left_alone_and_do_not_refuse_it(self):
        # Made by anything that runs as the HPC identity, for its own use: a name of
        # the shape `mktemp` leaves does not say who made the directory.
        paths = [
            self.empty_directory(name)
            for name in (
                ".nest-sweep-user.out.aBcD1234",
                ".nest-sweep-user.out.EfGh5678",
                ".nest-sweep-user.out.other-name",
            )
        ]
        self.assertEqual(self.delete(), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assert_empty_directories(*paths)
        self.assertEqual(self.delete(), "missing")
        self.assert_empty_directories(*paths)

    def test_a_directory_beside_the_file_that_holds_a_file_still_refuses(self):
        directory = self.empty_directory()
        kept = os.path.join(directory, "keep")
        with open(kept, "wb") as f:
            f.write(b"not ours")
        self.assertEqual(self.delete(), "mismatch quarantine-busy")
        self.assertTrue(os.path.isfile(self.path))
        with open(kept, "rb") as f:
            self.assertEqual(f.read(), b"not ours")

    def test_a_directory_beside_the_file_that_holds_the_marker_still_refuses(self):
        directory = self.empty_directory()
        with open(os.path.join(directory, "t"), "wb"):
            pass
        self.assertEqual(self.delete(), "mismatch quarantine-busy")
        self.assertEqual(os.listdir(directory), ["t"])
        self.assertTrue(os.path.isfile(self.path))

    @unittest.skipIf(os.geteuid() == 0, "root lists any directory")
    def test_a_directory_whose_content_cannot_be_read_still_refuses(self):
        # Whether it holds anything is unknown, so it counts as holding something.
        directory = self.empty_directory()
        with open(os.path.join(directory, "keep"), "wb"):
            pass
        os.chmod(directory, 0)
        self.addCleanup(os.chmod, directory, 0o700)
        self.assertEqual(self.delete(), "mismatch quarantine-busy")
        self.assertTrue(os.path.isfile(self.path))

    def test_a_directory_with_an_entry_named_with_newlines_only_still_refuses(self):
        # The name of an entry cannot make the directory look empty.
        for name in ("\n", "\n\n", "a\nb"):
            with open(self.path, "wb") as f:
                f.write(b"the output\n")
            directory = self.empty_directory()
            entry = os.path.join(directory, name)
            try:
                with open(entry, "wb"):
                    pass
                with self.subTest(length=len(name)):
                    self.assertEqual(self.delete(), "mismatch quarantine-busy", repr(name))
                    self.assertTrue(os.path.isfile(self.path))
            finally:
                if os.path.lexists(entry):
                    os.unlink(entry)
                os.rmdir(directory)

    KILLED_LS = """#!/bin/sh
# Stands in for `ls` in the sweep's listing and ends its own process only.
# `$$` here is the shell that runs this script. The sweep's shell started it,
# and the test started the sweep's shell. No other process is named.
kill -s KILL "$$"
# Not reached unless the signal did not end the script.
echo "stand-in for ls is still running"
exit 99
"""
    """A stand-in for `ls` that is killed. It ends its own shell and no other process."""

    LISTINGS_THAT_DO_NOT_LIST: ClassVar[dict[str, str]] = {
        "fails before printing": "exit 2",
        "prints what an error prints and fails": 'echo "ls: cannot read" >&2; exit 2',
        "lists, then fails": 'command -p ls -A -- "$@"; exit 2',
        "is killed": KILLED_LS,
    }
    """Stand-ins for `ls`, in the text of their script. The first three exit or print only."""

    def stand_in(self, text: str) -> str:
        """Puts a stand-in for `ls`, a script with this text, first on the remote
        shell's PATH. Returns the script's path."""
        tools = os.path.join(self.root, "tools")
        if os.path.isdir(tools):
            os.unlink(os.path.join(tools, "ls"))
            os.rmdir(tools)
        os.mkdir(tools)
        ls = os.path.join(tools, "ls")
        with open(ls, "w") as f:
            f.write(text if text.startswith("#!") else f"#!/bin/sh\n{text}\n")
        os.chmod(ls, 0o755)
        self.env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
        return ls

    def tool(self, name: str, text: str) -> str:
        """Puts a stand-in script with this text, first on the remote shell's
        PATH. Returns the script's path."""
        tools = os.path.join(self.root, "tools")
        os.makedirs(tools, exist_ok=True)
        path = os.path.join(tools, name)
        with open(path, "w") as f:
            f.write(text if text.startswith("#!") else f"#!/bin/sh\n{text}\n")
        os.chmod(path, 0o755)
        self.env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
        return path

    def swap_rm(self) -> None:
        """Puts a stand-in for `rm` first on the remote shell's PATH. Before the
        real `rm` takes a quarantined name, the stand-in moves what is under
        that name away and puts other bytes there, as a process running as the
        HPC identity could between the sweep's last check of the name and its
        removal. It renames and writes files inside the test's directory only."""
        self.tool(
            "rm",
            f"""
for name in "$@"; do
	case $name in
	*.nest-sweep-*/f|*.nest-sweep-*/t)
		mv -- "$name" "$name.original" 2>/dev/null && printf UNVERIFIED > "$name";;
	esac
done
exec {shlex.quote(shutil.which("rm") or "rm")} "$@"
""",
        )

    def keep_mark(self) -> None:
        """Puts a stand-in for `rm` first on the remote shell's PATH. Before the
        real `rm` takes the name `t`, the stand-in copies what is under that
        name to `t.seen` beside it. It reads and writes files inside the
        test's directory only."""
        self.tool(
            "rm",
            'for name in "$@"; do case $name in */t) cp -- "$name" "$name.seen";; esac; done\n'
            f'exec {shlex.quote(shutil.which("rm") or "rm")} "$@"',
        )

    def bytes_under(self, path: str) -> set[bytes]:
        """The bytes of every file below `path`."""
        found: set[bytes] = set()
        for directory, _, names in os.walk(path):
            for name in names:
                with open(os.path.join(directory, name), "rb") as f:
                    found.add(f.read())
        return found

    def emptied(self, mark: bytes = b"") -> str:
        """The old name is gone and one directory of the quarantine shape holds
        an empty `f` and a mark `t`: what a sweep leaves after it truncated a
        file, when `mark` is empty."""
        os.unlink(self.path)
        quarantine = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234")
        os.mkdir(quarantine, 0o700)
        for name in ("f", "t"):
            with open(os.path.join(quarantine, name), "wb") as f:
                f.write(mark if name == "t" else b"")
        return quarantine

    def test_the_stand_in_that_is_killed_ends_its_own_shell_and_prints_nothing(self):
        ls = self.stand_in(self.KILLED_LS)
        # Started here by the test and by nothing else: its end is read back.
        ended = subprocess.run(["sh", ls], capture_output=True, check=False)
        self.assertEqual(ended.returncode, -signal.SIGKILL)
        self.assertEqual((ended.stdout, ended.stderr), (b"", b""))

    def test_a_directory_holding_a_file_refuses_however_the_listing_ends(self):
        # What the sweep reads is the listing's output and whether it ended
        # well. Each stand-in here leaves at least one of the two wrong.
        for how, script in self.LISTINGS_THAT_DO_NOT_LIST.items():
            with self.subTest(ls=how):
                directory = self.empty_directory()
                kept = os.path.join(directory, "keep")
                with open(kept, "wb") as f:
                    f.write(b"not ours")
                self.stand_in(script)
                self.assertEqual(self.delete(), "mismatch quarantine-busy", how)
                self.assertTrue(os.path.isfile(self.path), how)
                with open(kept, "rb") as f:
                    self.assertEqual(f.read(), b"not ours")
                os.unlink(kept)
                os.rmdir(directory)

    def test_a_stopped_try_with_its_file_quarantined_is_finished_however_the_listing_ends(self):
        # A listing that does not say empty must not make a quarantined file
        # look absent.
        for how, script in self.LISTINGS_THAT_DO_NOT_LIST.items():
            with self.subTest(ls=how):
                os.unlink(self.path)
                quarantine = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234")
                os.mkdir(quarantine)
                with open(os.path.join(quarantine, "f"), "wb") as f:
                    f.write(b"the output\n")
                self.stand_in(script)
                self.assertEqual(self.delete(), "deleted", how)
                self.assertFalse(os.path.lexists(self.path), how)
                self.assertEqual(self.quarantines(), [], how)
                with open(self.path, "wb") as f:
                    f.write(b"the output\n")

    def test_with_the_file_absent_an_empty_directory_beside_it_is_passed_over_and_stays(self):
        # On `dev` this directory counted as a quarantine: its empty self was
        # removed and the answer was `missing`. It is no quarantine, so it is
        # not touched, and the answer is still `missing`.
        os.unlink(self.path)
        directory = self.empty_directory()
        self.assertEqual(self.delete(), "missing")
        self.assert_empty_directories(directory)
        self.assertEqual(self.quarantines(), [os.path.basename(directory)])

    def test_with_the_file_absent_a_directory_beside_it_that_holds_something_stays(self):
        # Nothing there is a quarantined file, so nothing is finished or restored.
        for made in ("keep", "the marker t"):
            with self.subTest(made=made):
                os.unlink(self.path)
                directory = self.empty_directory()
                with open(os.path.join(directory, made), "wb") as f:
                    f.write(b"not ours")
                self.assertEqual(self.delete(), "missing", made)
                self.assertEqual(os.listdir(directory), [made], made)
                os.unlink(os.path.join(directory, made))
                os.rmdir(directory)
                with open(self.path, "wb") as f:
                    f.write(b"the output\n")

    def test_with_the_file_absent_a_directory_beside_it_holding_a_file_named_t_is_left_as_it_is(
        self,
    ):
        # The directory is known by its name's shape only, so a file named `t` in
        # it is not shown to be Nest's mark: neither is removed. On `dev` the
        # branch for a quarantined file that is not there removed `t` and then
        # the empty directory, so this fails there; it fails again if `rm -f --
        # "$qd/t"` returns to that branch of `delete_verified_file`.
        os.unlink(self.path)
        directory = self.empty_directory()
        marker = os.path.join(directory, "t")
        with open(marker, "wb") as f:
            f.write(b"not ours")
        self.assertEqual(self.delete(), "missing")
        self.assertEqual(os.listdir(directory), ["t"])
        with open(marker, "rb") as f:
            self.assertEqual(f.read(), b"not ours")
        os.unlink(marker)
        os.rmdir(directory)

    def test_with_the_file_absent_a_directory_beside_it_holding_t_and_other_files_keeps_them(self):
        # The same with other files beside `t`: nothing there is removed. This
        # fails if that branch removes the file named `t`, as the code of `dev`
        # did.
        os.unlink(self.path)
        directory = self.empty_directory()
        for made in ("t", "keep"):
            with open(os.path.join(directory, made), "wb") as f:
                f.write(b"not ours")
        self.assertEqual(self.delete(), "missing")
        # A directory's listing has no order that holds on every file system.
        self.assertCountEqual(os.listdir(directory), ["keep", "t"])
        for made in ("t", "keep"):
            with open(os.path.join(directory, made), "rb") as f:
                self.assertEqual(f.read(), b"not ours")
            os.unlink(os.path.join(directory, made))
        os.rmdir(directory)

    def test_a_file_named_t_that_is_not_an_empty_regular_file_is_not_nests_mark(self):
        # Nest's mark is an empty regular file. Anything else under that name
        # makes the sweep refuse the run, and nothing in the directory is
        # touched. This fails without the check before the marked branch and
        # the resume path: the marked branch then removes `t` and `f`, and the
        # resume path truncates `t` before it removes it.
        elsewhere = os.path.join(self.root, "elsewhere")
        with open(elsewhere, "wb"):
            pass
        cases = [
            ("holds bytes", False, b""),
            ("holds bytes, beside another file", True, b""),
            ("is a directory", False, b""),
            ("is a link to an empty file", False, b""),
            ("holds bytes, and `f` holds the archived bytes", False, b"the output\n"),
        ]
        for how, kept_too, held in cases:
            with self.subTest(t=how):
                # Each case starts from the file at its old name and no
                # directory beside it, whatever the case before left.
                quarantine = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234")
                if os.path.lexists(quarantine):
                    shutil.rmtree(quarantine)
                if os.path.lexists(self.path):
                    os.unlink(self.path)
                os.mkdir(quarantine)
                with open(os.path.join(quarantine, "f"), "wb") as f:
                    f.write(held)
                mark = os.path.join(quarantine, "t")
                if how == "is a directory":
                    os.mkdir(mark)
                    with open(os.path.join(mark, "x"), "wb") as f:
                        f.write(b"x")
                elif how == "is a link to an empty file":
                    os.symlink(elsewhere, mark)
                else:
                    with open(mark, "wb") as f:
                        f.write(b"not ours")
                if kept_too:
                    with open(os.path.join(quarantine, "keep"), "wb") as f:
                        f.write(b"kept")
                self.assertEqual(self.delete(), "mismatch quarantine-busy", how)
                self.assertEqual(
                    sorted(os.listdir(quarantine)),
                    ["f", "keep", "t"] if kept_too else ["f", "t"],
                    how,
                )
                with open(os.path.join(quarantine, "f"), "rb") as f:
                    self.assertEqual(f.read(), held, how)
                if how == "is a directory":
                    self.assertEqual(os.listdir(mark), ["x"], how)
                elif how == "is a link to an empty file":
                    self.assertTrue(os.path.islink(mark), how)
                else:
                    with open(mark, "rb") as f:
                        self.assertEqual(f.read(), b"not ours", how)
                # The file is back at its old name for the next case.
                with open(self.path, "wb") as f:
                    f.write(b"the output\n")

    def assert_a_t_that_is_not_nests_mark_refuses(self, made):
        """A quarantine directory with an empty `f` and a `t` made by `made`.

        The file is not at its old name, so the sweep reaches the check of the
        mark. The answer is `mismatch quarantine-busy` and nothing changes."""
        quarantine = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234")
        os.mkdir(quarantine)
        with open(os.path.join(quarantine, "f"), "wb"):
            pass
        mark = os.path.join(quarantine, "t")
        made(mark)
        os.unlink(self.path)
        self.assertEqual(self.delete(), "mismatch quarantine-busy")
        self.assertEqual(sorted(os.listdir(quarantine)), ["f", "t"])

    def assert_elsewhere_is_an_empty_file(self, elsewhere):
        self.assertTrue(os.path.isfile(elsewhere) and not os.path.islink(elsewhere))
        with open(elsewhere, "rb") as f:
            self.assertEqual(f.read(), b"")

    def test_a_file_named_t_linked_to_another_file_is_not_nests_mark(self):
        # Nest's mark is an empty regular file with a link count of exactly 1,
        # read without following links. This fails without the link count in
        # the guard.
        elsewhere = os.path.join(self.root, "elsewhere")
        with open(elsewhere, "wb"):
            pass

        def link(mark):
            os.link(elsewhere, mark)

        self.assert_a_t_that_is_not_nests_mark_refuses(link)
        # The other name of that file is still there and is still empty.
        self.assert_elsewhere_is_an_empty_file(elsewhere)
        mark = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234", "t")
        self.assertTrue(os.path.samefile(elsewhere, mark))
        self.assertEqual(os.stat(mark).st_nlink, 2)

    def test_a_file_named_t_that_is_a_fifo_is_not_nests_mark(self):
        # This fails without `test -f` in the guard.

        self.assert_a_t_that_is_not_nests_mark_refuses(os.mkfifo)
        mark = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234", "t")
        self.assertTrue(stat.S_ISFIFO(os.lstat(mark).st_mode))

    def test_a_file_named_t_that_is_a_dangling_link_is_not_nests_mark(self):
        # A dangling link fails `test -f` too, so this fails only when `test -f`
        # and `! test -L` are both dropped from the guard. Dropping `! test -L`
        # alone fails the earlier test, whose link is to an empty file.

        def link(mark):
            os.symlink(os.path.join(self.root, "not-there"), mark)

        self.assert_a_t_that_is_not_nests_mark_refuses(link)
        mark = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234", "t")
        self.assertTrue(stat.S_ISLNK(os.lstat(mark).st_mode))
        self.assertFalse(os.path.exists(mark))

    def test_a_directory_holding_only_a_dotfile_a_subdirectory_or_a_dangling_link_refuses(self):
        for made in ("dotfile", "subdirectory", "dangling link"):
            with self.subTest(made=made):
                directory = self.empty_directory()
                entry = os.path.join(
                    directory,
                    {"dotfile": ".x", "subdirectory": "d", "dangling link": "nowhere"}[made],
                )
                if made == "dotfile":
                    with open(entry, "wb"):
                        pass
                elif made == "subdirectory":
                    os.mkdir(entry)
                else:
                    os.symlink(os.path.join(self.root, "not-there"), entry)
                self.assertEqual(self.delete(), "mismatch quarantine-busy", made)
                self.assertTrue(os.path.isfile(self.path), made)
                os.rmdir(entry) if made == "subdirectory" else os.unlink(entry)
                os.rmdir(directory)

    def test_a_link_of_that_shape_is_left_alone(self):
        elsewhere = os.path.join(self.root, "elsewhere")
        os.makedirs(elsewhere)
        with open(os.path.join(elsewhere, "keep"), "wb") as f:
            f.write(b"not ours")
        link = os.path.join(self.attempt, ".nest-sweep-user.out.aBcD1234")
        os.symlink(elsewhere, link)
        self.assertEqual(self.delete(), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(os.readlink(link), elsewhere)
        with open(os.path.join(elsewhere, "keep"), "rb") as f:
            self.assertEqual(f.read(), b"not ours")

    def test_a_file_put_at_the_old_name_after_the_rename_is_kept(self):
        self.race("nest-sweep-quarantined", f"printf other > {self.path}")
        self.assertEqual(self.delete(), "deleted")
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"other")
        self.assertEqual(self.quarantines(), [])

    def test_a_quarantined_file_replaced_before_its_check_is_kept(self):
        self.race("nest-sweep-quarantined", 'rm -f -- "$q"; printf other > "$q"')
        self.assertEqual(self.delete(), "mismatch digest")
        # Restored under its own name, not deleted.
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"other")
        self.assertEqual(self.quarantines(), [])

    def test_a_quarantined_file_replaced_after_its_check_is_not_what_is_destroyed(self):
        # lkw50197's reproduction: after the check, the verified file is renamed
        # away and unverified bytes take its quarantine name.
        self.race("nest-sweep-verified", 'mv -- "$q" "$q.original"; printf UNVERIFIED > "$q"')
        self.assertEqual(self.delete(), "deleted")
        (quarantine,) = self.quarantines()
        kept = os.path.join(self.attempt, quarantine)
        # The checked inode lost its bytes; the replacement is untouched.
        with open(os.path.join(kept, "f.original"), "rb") as f:
            self.assertEqual(f.read(), b"")
        with open(os.path.join(kept, "f"), "rb") as f:
            self.assertEqual(f.read(), b"UNVERIFIED")

    def test_a_restore_puts_the_file_back_before_the_quarantined_name_is_removed(self):
        # Stated behaviour, an accepted window: the restore removes the
        # quarantined name by name after the link-back. By then the file is
        # back under its old name, so what the removal can take is a file put
        # under the quarantined name inside the private directory. Here that
        # is the stand-in's file: it is removed, and nothing of the user's is.
        self.swap_rm()
        self.assertEqual(self.delete(b"the OUTPUT\n"), "mismatch digest")
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"the output\n")
        self.assertNotIn(b"UNVERIFIED", self.bytes_under(self.root))

    def test_a_restore_never_enters_a_directory_that_took_the_old_name(self):
        self.race("nest-sweep-quarantined", f"mkdir {self.path}")
        self.assertEqual(self.delete(b"the OUTPUT\n"), "mismatch digest")
        self.assertEqual(os.listdir(self.path), [])
        (quarantine,) = self.quarantines()
        with open(os.path.join(self.attempt, quarantine, "f"), "rb") as f:
            self.assertEqual(f.read(), b"the output\n")

    def test_a_restore_never_replaces_a_file_that_took_the_old_name(self):
        self.race("nest-sweep-quarantined", f"printf newer > {self.path}")
        self.assertEqual(self.delete(b"the OUTPUT\n"), "mismatch digest")
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"newer")
        # The original stays in its quarantine directory for an operator.
        (quarantine,) = self.quarantines()
        with open(os.path.join(self.attempt, quarantine, "f"), "rb") as f:
            self.assertEqual(f.read(), b"the output\n")
        # And a later sweep refuses rather than pick between them.
        self.assertEqual(self.delete(b"newer"), "mismatch quarantine-busy")

    def test_a_directory_swapped_above_the_file_after_the_check_is_not_followed(self):
        # After the check, the attempt's directory is renamed away and a link to
        # another directory with a file of the same name is put in its place.
        other = os.path.join(self.root, "other")
        os.makedirs(other)
        with open(os.path.join(other, "user.out"), "wb") as f:
            f.write(b"the output\n")
        attempts = os.path.join(self.root, "e", "attempts")
        self.race(
            "nest-sweep-verified",
            f"mv {attempts}/1 {attempts}/moved && ln -s {other} {attempts}/1",
        )
        self.assertEqual(self.delete(), "deleted")
        # The checked file, in the pinned directory, is gone; the other is untouched.
        moved = os.listdir(os.path.join(attempts, "moved"))
        self.assertFalse([n for n in moved if n.startswith(".nest-sweep-") or n == "user.out"])
        self.assertTrue(os.path.exists(os.path.join(other, "user.out")))

    def interrupt(self) -> str:
        """Leaves the file quarantined, as if the connection dropped after the rename."""
        quarantine = os.path.join(self.attempt, ".nest-sweep-user.out.AbCd1234")
        os.mkdir(quarantine)
        os.rename(self.path, os.path.join(quarantine, "f"))
        return quarantine

    def test_an_interrupted_sweep_is_finished_or_restored_by_the_next(self):
        # The restore is not changed by the branch that answers `missing` when
        # the quarantined file is not there: this fails if that branch is taken
        # while `$qd/f` is there, or if a quarantined file that does not match
        # is no longer put back under its old name.
        self.interrupt()
        self.assertEqual(self.delete(b"the OUTPUT\n"), "mismatch digest")
        self.assertTrue(os.path.exists(self.path))  # Restored.
        self.assertEqual(self.quarantines(), [])
        self.interrupt()
        self.assertEqual(self.delete(), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.quarantines(), [])

    def test_an_empty_quarantine_directory_is_left_alone(self):
        # The file is gone and an empty directory of the quarantine's shape is left:
        # nothing says that Nest made it, so it is left there.
        quarantine = self.interrupt()
        os.unlink(os.path.join(quarantine, "f"))
        self.assert_empty_directories(quarantine)
        self.assertEqual(self.delete(), "missing")
        self.assert_empty_directories(quarantine)

    def test_more_than_one_quarantine_is_refused(self):
        first = self.interrupt()
        second = first.replace("AbCd1234", "EfGh5678")
        os.mkdir(second)
        with open(os.path.join(second, "keep"), "wb") as f:
            f.write(b"not ours")
        self.assertEqual(self.delete(), "mismatch quarantine-busy")
        self.assertTrue(os.path.exists(os.path.join(first, "f")))
        self.assertTrue(os.path.exists(os.path.join(second, "keep")))

    def test_a_file_beside_a_leftover_quarantine_keeps_both(self):
        quarantine = self.interrupt()
        with open(self.path, "wb") as f:
            f.write(b"the output\n")
        self.assertEqual(self.delete(), "mismatch quarantine-busy")
        self.assertTrue(os.path.exists(self.path) and os.path.exists(f"{quarantine}/f"))

    def test_a_sweep_interrupted_after_destroying_never_restores_an_empty_file(self):
        real = self.backend._ssh_bounded
        self.race("nest-sweep-truncated", "exit 1")  # The connection drops here.
        with self.assertRaises(InfrastructureError):
            self.delete()
        self.assertFalse(os.path.exists(self.path))
        self.backend._ssh_bounded = real
        self.assertEqual(self.delete(), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.quarantines(), [])

    def test_a_sweep_interrupted_before_destroying_is_finished_by_the_next(self):
        real = self.backend._ssh_bounded
        self.race("nest-sweep-marked", "exit 1")
        with self.assertRaises(InfrastructureError):
            self.delete()
        self.backend._ssh_bounded = real
        # Not destroyed yet: checked again, then deleted.
        self.assertEqual(self.delete(b"the OUTPUT\n"), "mismatch digest")
        # A marked quarantine is never put back, even when it does not match.
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(len(self.quarantines()), 1)
        self.assertEqual(self.delete(), "deleted")
        self.assertEqual(self.quarantines(), [])

    def test_a_file_with_another_hard_link_is_kept(self):
        elsewhere = os.path.join(self.root, "elsewhere.out")
        os.link(self.path, elsewhere)
        self.assertEqual(self.delete(), "mismatch linked")
        for path in (self.path, elsewhere):
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"the output\n")
        self.assertEqual(self.quarantines(), [])

    @unittest.skipIf(os.geteuid() == 0, "root writes read-only files")
    def test_a_read_only_file_is_restored_and_refused(self):
        os.chmod(self.path, 0o444)
        self.assertEqual(self.delete(), "mismatch read-only")
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"the output\n")
        self.assertEqual(self.quarantines(), [])

    def fence(self, generation: int) -> str:
        return self.backend.sweep_fence(self.root, "e/attempts/1", generation=generation)

    def test_an_older_generation_is_fenced_out(self):
        self.assertEqual(self.fence(2), "fence")
        with open(os.path.join(self.attempt, ".nest-sweep.fence")) as f:
            self.assertEqual(f.read(), "2\n")
        self.assertEqual(self.fence(1), "fenced")
        self.assertEqual(self.delete(generation=1), "fenced")
        self.assertTrue(os.path.exists(self.path))
        # The same or a newer generation goes ahead.
        self.assertEqual(self.fence(2), "fence")
        self.assertEqual(self.delete(generation=3), "deleted")
        self.assertEqual(self.fence(2), "fenced")

    def test_a_fence_that_cannot_be_trusted_is_refused(self):
        mark = os.path.join(self.attempt, ".nest-sweep.fence")
        with open(mark, "w") as f:
            f.write("not a number\n")
        self.assertEqual(self.fence(1), "mismatch fence")
        self.assertEqual(self.delete(), "mismatch fence")
        os.unlink(mark)
        os.symlink(os.path.join(self.root, "elsewhere"), mark)
        self.assertEqual(self.delete(), "mismatch fence")
        self.assertTrue(os.path.exists(self.path))

    def test_a_missing_attempt_directory_is_missing(self):
        __import__("shutil").rmtree(self.attempt)
        self.assertEqual(self.fence(1), "missing")
        self.assertEqual(self.delete(), "missing")

    def test_the_lock_serializes_remote_steps(self):
        # While another step holds the lock, a sweep waits for it; the fence
        # written meanwhile makes it refuse the older generation.
        lock = os.path.join(self.attempt, ".nest-sweep.lock")
        fence = os.path.join(self.attempt, ".nest-sweep.fence")
        ready = os.path.join(self.root, "holder-ready")
        release = os.path.join(self.root, "holder-release")
        reached = os.path.join(self.root, "delete-flock")
        holder = subprocess.Popen(
            [
                "flock",
                "-s",
                lock,
                "sh",
                "-c",
                (
                    f": > {shlex.quote(ready)}\n"
                    f"while [ ! -e {shlex.quote(release)} ]; do sleep 0.02; done"
                ),
            ],
            cwd=self.attempt,
            start_new_session=True,
        )

        def release_holder():
            with open(release, "w"):
                pass

        def stop_holder():
            release_holder()
            try:
                holder.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(holder.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                holder.wait(timeout=5)

        self.addCleanup(stop_holder)
        deadline = time.monotonic() + 30
        while not os.path.exists(ready) and holder.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNone(
            holder.poll(),
            f"lock holder exited with status {holder.poll()} before it was released",
        )
        self.assertTrue(
            os.path.exists(ready),
            ("lock holder did not become ready", os.path.exists(ready)),
        )
        real_flock = shutil.which("flock")
        assert real_flock is not None
        script = f'printf x > {shlex.quote(reached)}\nexec {shlex.quote(real_flock)} "$@"'
        self.tool("flock", script)
        result: list[object] = []

        def run_delete():
            try:
                result.append(self.delete(generation=1))
            except Exception as error:  # noqa: BLE001 - reported to the assertion
                result.append(error)

        thread = threading.Thread(target=run_delete, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while not os.path.exists(reached) and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNone(holder.poll(), "lock holder exited before it was released")
            self.assertTrue(
                os.path.exists(reached),
                ("delete did not reach flock", thread.is_alive(), result),
            )
            thread.join(timeout=0.5)
            self.assertIsNone(holder.poll(), "lock holder exited before it was released")
            self.assertTrue(
                thread.is_alive(),
                ("delete completed while the lock was held", result),
            )
            with open(fence, "w") as f:
                f.write("2\n")
            self.assertIsNone(holder.poll(), "lock holder exited before it was released")
            self.assertTrue(
                thread.is_alive(),
                ("delete completed after the fence was written while the lock was held", result),
            )
        finally:
            release_holder()
            thread.join(timeout=90)
        self.assertFalse(thread.is_alive(), "delete did not finish after the lock was released")
        self.assertEqual(result, ["fenced"])
        with open(fence) as f:
            self.assertEqual(f.read(), "2\n")
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), b"the output\n")

    def test_an_unexpected_answer_is_an_error(self):
        self.backend._ssh_bounded = lambda command, limit: b"something else\n"
        with self.assertRaises(InfrastructureError):
            self.delete()


if __name__ == "__main__":
    unittest.main()
