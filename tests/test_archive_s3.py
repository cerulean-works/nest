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
import stat
import subprocess
import tempfile
import unittest
from datetime import timedelta
from typing import Any, ClassVar, cast
from unittest import mock
from uuid import uuid4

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
from nest.db.archive import ArchivedObject, ArchiveIndex, SweepCopy, SweepJob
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
        config = load_controller_config(
            {**self.S3, "NEST_ARCHIVE_SWEEP": "true", "NEST_RETENTION_DAYS": "30"}
        )
        self.assertEqual((config.archive_sweep, config.retention_days), (True, 30))
        # Retention alone is accepted and has no effect without the sweep.
        alone = load_controller_config({**self.S3, "NEST_RETENTION_DAYS": "30"})
        self.assertEqual((alone.archive_sweep, alone.retention_days), (False, 30))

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
            config = load_controller_config(
                {**self.S3, "NEST_ARCHIVE_SWEEP": "true", "NEST_RETENTION_DAYS": "7"}
            )
            archiver = build_archive(config, mock.Mock(), admission)
            assert archiver is not None and archiver.sweeper is not None
            self.assertEqual(archiver.sweeper.retention, timedelta(days=7))


# The sweep --------------------------------------------------------------------


class _SweepIndex:
    def __init__(self, jobs: list[SweepJob], copies: dict[int, list[SweepCopy]]):
        self.jobs, self.copies = jobs, copies
        self.recorded: dict[int, tuple[int, str | None]] = {}
        self.retention: timedelta | None = None

    def sweep_due(self, platform_id, *, retention, limit):
        self.retention = retention
        return [j for j in self.jobs if j.attempt_id not in self.recorded][:limit]

    def sweep_copies(self, attempt_id):
        return self.copies.get(attempt_id, [])

    def record_sweep(self, attempt_id, *, swept_bytes, refused=None):
        if attempt_id in self.recorded:
            return False
        self.recorded[attempt_id] = (swept_bytes, refused)
        return True


class _SweepBackend:
    """Paths as the real backend names them; deletes answered from a dict."""

    def __init__(self, answers: dict[str, str] | None = None):
        self.answers = answers or {}
        self.deleted: list[tuple[str, int, str]] = []
        real = object.__new__(SlurmBackend)
        real.config = mock.Mock(work_root="/w/jobs", worker_workdir="/w")
        self.archived_file_path = real.archived_file_path

    def delete_verified_file(self, root, relative, *, size, sha256, job_id=None):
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
        self.backend._ssh_bounded = lambda command, limit: subprocess.run(
            ["sh", "-c", command], capture_output=True, check=False
        ).stdout[:limit]
        self.backend._require_session = lambda operation, job_id=None: None
        os.makedirs(os.path.join(self.root, "e", "attempts", "1"))
        self.path = os.path.join(self.root, "e", "attempts", "1", "user.out")
        with open(self.path, "wb") as f:
            f.write(b"the output\n")

    def delete(self, data: bytes = b"the output\n", relative="e/attempts/1/user.out", root=None):
        return self.backend.delete_verified_file(
            root or self.root, relative, size=len(data), sha256=sha(data)
        )

    def test_the_archived_file_is_deleted(self):
        self.assertEqual(self.delete(), "deleted")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.delete(), "missing")

    def test_other_bytes_are_kept(self):
        self.assertEqual(self.delete(b"the OUTPUT\n"), "mismatch digest")
        self.assertEqual(self.delete(b"the output"), "mismatch digest")
        self.assertTrue(os.path.exists(self.path))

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

    def test_an_unresolvable_root_deletes_nothing(self):
        with self.assertRaises(InfrastructureError):
            self.delete(root=os.path.join(self.root, "unmounted"))
        self.assertTrue(os.path.exists(self.path))

    def test_invalid_arguments_are_refused_before_any_command(self):
        self.backend._ssh_bounded = mock.Mock()
        for relative in ("../x", "e/../../x", "e/a b", "/abs"):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                self.delete(relative=relative)
        with self.assertRaises(ValueError):
            self.backend.delete_verified_file(self.root, "e/x", size=1, sha256="nothex")
        self.backend._ssh_bounded.assert_not_called()

    def test_an_unexpected_answer_is_an_error(self):
        self.backend._ssh_bounded = lambda command, limit: b"something else\n"
        with self.assertRaises(InfrastructureError):
            self.delete()


if __name__ == "__main__":
    unittest.main()
