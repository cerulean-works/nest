"""The run archive against a real PostgreSQL and the fake login node (#392 a, b;
#431 Phase 1).

Served like `test_execution_logs.py`: the real gRPC `ExecutionService`, with a
local archive store in a temporary directory, the real `RunArchiver` reading the
`FakeHpc` files through the backend, and the real fallback reads. The parts
that need no database are in `test_archive.py`.
"""

import hashlib
import json
import shutil
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from unittest import mock
from uuid import uuid4

import cloudpickle
import grpc
import psycopg
from test_detached import payload
from test_execution_logs import _LogBase, chatty, say
from test_registry_admission import browser

from nest import _logging
from nest.archive import (
    ArchiveError,
    ArchiveReader,
    LocalArchiveStore,
    RunArchiver,
    RunSweeper,
    make_excerpt,
)
from nest.audit import AuditLog
from nest.auth.executions_api import ExecutionConsole
from nest.authz import AccessDeniedError, Principal
from nest.db.archive import ArchiveConflict, ArchivedObject, ArchiveIndex, LeaseLost
from nest.proto import execution_pb2


class _ArchiveBase(_LogBase):
    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.store = LocalArchiveStore(self.root)
        self.index = ArchiveIndex(self.db)

    def enable(self) -> None:
        """Turns the archive's reads on, as the Controller does with a backend set."""
        self.admission.archive = ArchiveReader(self.index, self.store)

    def archiver(self, **kw) -> RunArchiver:
        kw.setdefault("max_stream_bytes", 1024 * 1024)
        kw.setdefault("settle", 0)  # The fake jobs have only just written their files.
        return RunArchiver(
            self.index,
            self.store,
            self.admission.backend,
            self.admission.platform_id,
            interval=0.001,
            batch=50,
            **kw,
        )

    def archived(self, func=lambda: 42, **kw):
        """A finished execution, archived once."""
        execution_id, done = self.finished(func)
        self.assertEqual(self.archiver(**kw).archive(), 1)
        return execution_id, done

    def streams(self):
        return {
            (r["stream"], r["rank"]): r
            for r in self.sql("SELECT * FROM run_log_streams ORDER BY stream, rank")
        }

    def objects(self, kind=None):
        rows = self.sql("SELECT * FROM run_artifacts ORDER BY id")
        return [r for r in rows if kind is None or r["class"] == kind]

    def archive_jobs(self):
        return self.sql("SELECT * FROM run_archive_jobs ORDER BY attempt_id")

    def sources(self):
        return [r["details"].get("source") for r in self.audited_reads()]

    def result_path(self, execution_id) -> Path:
        return Path(self.backend.attempt_dir(execution_id, 1)) / "output.pkl"


class ArchiveOffTests(_ArchiveBase):
    def test_without_an_archive_nothing_changes(self):
        execution_id, done = self.finished(chatty())
        self.assertIsNone(self.admission.archive)
        self.output_path(execution_id).unlink()
        before = len(self.reads())
        log = self.log(execution_id)
        # Missing stays missing: no fallback, no extra read, nothing archived.
        self.assertFalse(log.exists)
        self.assertEqual((log.data, log.source), (b"", ""))
        self.assertEqual(len(self.reads()), before + 1)
        self.assertEqual(self.sources(), ["cluster"])
        for table in ("run_archive_jobs", "run_log_excerpts", "run_artifacts", "run_log_streams"):
            self.assertEqual(self.sql(f"SELECT count(*) AS n FROM {table}")[0]["n"], 0, table)
        # A cluster read answers as before, and names its source.
        self.make_admin()
        worker = self.worker_log(execution_id)
        self.assertEqual(worker.data, self.log_path(done.slurm_job_id).read_bytes())
        self.assertEqual(worker.source, "cluster")
        self.result_path(execution_id).unlink()
        refused = self.refused(lambda: self.result(execution_id))
        self.assertNotEqual(refused.code(), grpc.StatusCode.OK)


class ArchiverTests(_ArchiveBase):
    def test_a_final_run_is_archived_verified_and_left_on_the_cluster(self):
        execution_id, done = self.archived(chatty())
        output = self.output_path(execution_id).read_bytes()
        worker = self.log_path(done.slurm_job_id).read_bytes()
        [job] = self.archive_jobs()
        self.assertEqual((job["status"], job["tries"]), ("archived", 0))
        streams = self.streams()
        for key, data in ((("output", None), output), (("worker", None), worker)):
            with self.subTest(stream=key):
                row = streams[key]
                self.assertEqual(
                    (row["state"], row["size"], row["gap_start"]), ("complete", len(data), None)
                )
                self.assertEqual(row["sha256"], hashlib.sha256(data).hexdigest())
                manifest = json.loads(self.store.get_range(row["manifest_key"], 0, 1 << 20))
                self.assertEqual((manifest["size"], manifest["gap"]), (len(data), None))
                [segment] = manifest["segments"]
                self.assertEqual(self.store.get_range(segment["key"], 0, len(data) + 1), data)
        # Every indexed object verifies against the store.
        for obj in self.objects():
            stored = self.store.head(obj["object_key"])
            assert stored is not None
            self.assertEqual((stored.size, stored.sha256), (obj["size"], obj["sha256"]))
            self.assertIsNotNone(obj["verified_at"])
            self.assertTrue(obj["object_key"].startswith("runs/"))
        [result] = self.objects("result")
        self.assertEqual(
            self.store.get_range(result["object_key"], 0, result["size"]),
            self.result_path(execution_id).read_bytes(),
        )
        # The excerpt holds the output, under 64 KiB; nothing is deleted from the cluster.
        [excerpt] = self.sql("SELECT * FROM run_log_excerpts WHERE stream = 'output'")
        self.assertEqual((excerpt["head"], excerpt["tail"]), (output.decode(), ""))
        for path in (
            self.output_path(execution_id),
            self.log_path(done.slurm_job_id),
            self.result_path(execution_id),
        ):
            self.assertTrue(path.exists(), path)
        # Archived once: the next batch has nothing to do.
        self.assertEqual(self.archiver().archive(), 0)

    def test_the_source_archive_is_kept_and_input_pkl_never(self):
        execution_id, _ = self.archived()
        directory = Path(self.backend.attempt_dir(execution_id, 1))
        keys = self.store.list_prefix("runs")
        self.assertFalse(any("input" in key for key in keys), keys)
        self.assertTrue((directory / "input.pkl").exists())  # Not deleted either.
        source = directory / "source.tar.gz"
        if source.exists():
            [archived] = self.objects("source")
            self.assertEqual(
                self.store.get_range(archived["object_key"], 0, archived["size"]),
                source.read_bytes(),
            )
        else:
            self.assertEqual(self.objects("source"), [])

    def test_a_long_stream_keeps_its_head_and_tail_and_records_the_gap(self):
        execution_id, _ = self.finished()
        cap = 1024 * 1024
        content = bytes(range(256)) * 1024 * 12  # 3 MiB
        self.output_path(execution_id).write_bytes(content)
        self.assertEqual(self.archiver(max_stream_bytes=cap).archive(), 1)
        row = self.streams()[("output", None)]
        gap = (cap // 2, len(content) - cap // 2)
        self.assertEqual(row["state"], "complete_truncated")
        self.assertEqual((row["gap_start"], row["gap_end"], row["size"]), (*gap, len(content)))
        self.assertIsNone(row["sha256"])
        manifest = json.loads(self.store.get_range(row["manifest_key"], 0, 1 << 20))
        self.assertEqual(manifest["gap"], list(gap))
        self.assertEqual([s["offset"] for s in manifest["segments"]], [0, gap[1]])
        [excerpt] = self.sql("SELECT * FROM run_log_excerpts WHERE stream = 'output'")
        self.assertLessEqual(
            len(excerpt["head"].encode()) + len(excerpt["tail"].encode()), 64 * 1024
        )
        # Read back from the archive: the tail, and a read inside the gap starts after it.
        self.enable()
        self.output_path(execution_id).unlink()
        tail = self.log(execution_id, limit=1000)
        self.assertEqual((tail.data, tail.source), (content[-1000:], "archive"))
        inside = self.log(execution_id, offset=gap[0] + 5, limit=10)
        self.assertEqual((inside.offset, inside.data), (gap[1], content[gap[1] : gap[1] + 10]))

    def test_a_missing_file_is_recorded_and_the_run_still_archived(self):
        _, done = self.finished()
        self.log_path(done.slurm_job_id).unlink()
        self.assertEqual(self.archiver().archive(), 1)
        row = self.streams()[("worker", None)]
        self.assertEqual(
            (row["state"], row["reason"], row["manifest_key"]), ("incomplete", "file_missing", None)
        )
        self.assertEqual(self.archive_jobs()[0]["status"], "archived")
        self.assertEqual(self.streams()[("output", None)]["state"], "complete")

    def test_a_failing_store_is_retried_then_failed(self):
        self.finished()
        archiver = self.archiver()
        with mock.patch.object(self.store, "put", side_effect=ArchiveError("disk full")):
            self.assertEqual(archiver.archive(), 1)
            [job] = self.archive_jobs()
            self.assertEqual((job["status"], job["tries"]), ("pending", 1))
            self.assertIn("disk full", job["last_error"])
            # Not due before its backoff; then retried until it fails.
            self.sql("UPDATE run_archive_jobs SET tries = 9, next_attempt_at = now()")
            self.assertEqual(archiver.archive(), 1)
        self.assertEqual(self.archive_jobs()[0]["status"], "failed")
        self.assertEqual(self.objects(), [])
        # The excerpt does not depend on the store.
        self.assertTrue(self.sql("SELECT 1 FROM run_log_excerpts"))

    def test_a_tampered_object_is_never_indexed(self):
        self.finished()
        original = self.store.head

        def wrong(key):
            info = original(key)
            return None if info is None else type(info)(info.key, info.size, "0" * 64)

        with mock.patch.object(self.store, "head", side_effect=wrong):
            self.archiver().archive()
        self.assertEqual(self.objects(), [])
        self.assertEqual(self.archive_jobs()[0]["status"], "pending")


class ProvenanceTests(_ArchiveBase):
    """
    Worker and build logs are written into the attempt's own directory (#431), so
    a Slurm job ID handed out again can never make the archive keep another
    run's log; a log the Controller did not put there is refused.
    """

    def worker_stream(self, execution_id) -> dict:
        [row] = self.sql(
            "SELECT s.state, s.reason, s.attempt_id FROM run_log_streams s "
            "JOIN execution_attempts a ON a.id = s.attempt_id "
            "WHERE a.execution_id = %s AND s.stream = 'worker'",
            execution_id,
        )
        return row

    def run_row(self, execution_id) -> dict:
        [row] = self.sql(
            "SELECT e.status, e.finished_at, a.status AS attempt_status, a.error_kind, "
            "a.finished_at AS ended FROM executions e JOIN execution_attempts a "
            "USING (execution_id) WHERE e.execution_id = %s",
            execution_id,
        )
        return row

    def archived_log(self, attempt_id, stream) -> bytes:
        reader = ArchiveReader(self.index, self.store)
        window = reader.log_window(attempt_id, stream, None, offset=0, limit=1024 * 1024)
        assert window is not None
        return window.data

    def test_the_fence_records_that_both_logs_are_in_the_attempts_own_directory(self):
        execution_id, done = self.finished(say("ours"))
        [attempt] = self.sql("SELECT * FROM execution_attempts")
        self.assertTrue(attempt["worker_log_in_attempt"])
        path = self.log_path(done.slurm_job_id)
        self.assertEqual(path.parent, Path(self.backend.attempt_dir(execution_id, 1)))
        # Nothing is written where a job ID alone names the log.
        self.assertFalse((self.hpc.base / f"worker-{done.slurm_job_id}.out").exists())

    def test_a_reused_job_id_from_another_project_archives_each_runs_own_log(self):
        execution_id, done = self.finished(say("alpha's run"))
        ours = self.log_path(done.slurm_job_id).read_bytes()
        # Slurm hands the same job ID to a later job of another Project.
        (self.hpc.state / "next-job-id").write_text(str(done.slurm_job_id))
        other = self.submit_detached(
            func=say("beta's private run"), token=self.token_outsider, project=self.other
        )
        self.idle()
        reused = self.get(other.execution_id, token=self.token_outsider)
        self.assertEqual(reused.slurm_job_id, done.slurm_job_id)
        self.assertEqual(self.archiver().archive(), 2)
        for e in (execution_id, other.execution_id):
            self.assertEqual(self.worker_stream(e)["state"], "complete")
        self.assertEqual([j["status"] for j in self.archive_jobs()], ["archived", "archived"])
        alpha = self.archived_log(self.worker_stream(execution_id)["attempt_id"], "worker")
        self.assertEqual(alpha, ours)
        self.assertNotIn(b"beta", alpha)

    def test_a_job_id_reused_after_the_claim_cannot_reach_the_archive(self):
        _, done = self.finished(say("claimed"))
        ours = self.log_path(done.slurm_job_id).read_bytes()
        [job] = self.index.claim(self.admission.platform_id, limit=10, lease=timedelta(hours=1))
        # After the claim, a job Nest never recorded gets the same ID and writes its
        # log where the worker script names it by job ID alone.
        self.hpc.write_log_at(
            self.hpc.base / f"worker-{done.slurm_job_id}.out", b"someone else's log\n"
        )
        self.archiver().archive_attempt(job)
        self.assertTrue(self.index.archived(job.attempt_id, job.lease_token))
        self.assertEqual(self.archived_log(job.attempt_id, "worker"), ours)

    def test_a_log_not_in_the_attempts_own_directory_is_refused_and_the_run_untouched(self):
        execution_id, done = self.finished(say("legacy"))
        # As submitted before 0047: by job ID alone in the work directory, where any
        # job Slurm gives that ID later writes too.
        self.sql("UPDATE execution_attempts SET worker_log_in_attempt = false")
        self.hpc.write_log_at(
            self.hpc.base / f"worker-{done.slurm_job_id}.out", b"maybe another run's log\n"
        )
        before = (self.run_row(execution_id), self.get(execution_id).state)
        self.archiver().archive()
        worker = self.worker_stream(execution_id)
        self.assertEqual((worker["state"], worker["reason"]), ("incomplete", "provenance_mismatch"))
        # Nothing of it is kept, not even an excerpt.
        self.assertEqual([o for o in self.objects() if o["stream"] == "worker"], [])
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts WHERE stream = 'worker'"))
        [job] = self.archive_jobs()
        self.assertEqual(job["status"], "failed")
        self.assertIn("provenance_mismatch", job["last_error"])
        # The run's own output is still archived from its own directory.
        self.assertEqual(len([o for o in self.objects("log") if o["stream"] == "output"]), 1)
        # Refusing the archive never changes the run.
        self.assertEqual((self.run_row(execution_id), self.get(execution_id).state), before)
        # A read of the refused worker log answers archive_unavailable, never the bytes.
        self.enable()
        (self.hpc.base / f"worker-{done.slurm_job_id}.out").unlink()
        self.make_admin()
        refused = self.refused(lambda: self.worker_log(execution_id))
        self.assertEqual(refused.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertIn("archive_unavailable", refused.details())

    def test_a_legacy_worker_log_is_refused_unread_even_when_its_file_is_gone(self):
        execution_id, done = self.finished(say("purged"))
        self.sql("UPDATE execution_attempts SET worker_log_in_attempt = false")
        legacy = self.hpc.base / f"worker-{done.slurm_job_id}.out"
        self.assertFalse(legacy.exists())  # Purged, as a site's scratch policy does.
        before = (self.run_row(execution_id), self.get(execution_id).state)
        archiver = self.archiver()
        reads = mock.patch.object(
            self.admission.backend, "read_log_window", wraps=self.admission.backend.read_log_window
        )
        with reads as read:
            archiver.archive()
        # The shared path is never read, and nothing of it is written anywhere.
        self.assertEqual(read.call_count, 0)
        worker = self.worker_stream(execution_id)
        self.assertEqual((worker["state"], worker["reason"]), ("incomplete", "provenance_mismatch"))
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts WHERE stream = 'worker'"))
        self.assertEqual([o for o in self.objects() if o["stream"] == "worker"], [])
        [job] = self.archive_jobs()
        self.assertEqual(job["status"], "failed")
        self.assertIn("provenance_mismatch", job["last_error"])
        # Its own output is still archived, and the run is unchanged.
        self.assertEqual(len([o for o in self.objects("log") if o["stream"] == "output"]), 1)
        self.assertEqual((self.run_row(execution_id), self.get(execution_id).state), before)

    def submit_env(self, name, token=None, project=None) -> str:
        """A finished execution that built its own environment (`name` sets it apart)."""
        request = execution_pb2.ExecuteRequest(payload=payload(say(f"{name} run")))
        request.environment.CopyFrom(
            execution_pb2.EnvironmentFiles(
                pyproject_toml=(
                    f'[project]\nname = "{name}"\nversion = "0"\nrequires-python = ">=3.10"\n'
                ).encode(),
                uv_lock=b"version = 1\n",
            )
        )
        status = self.stub.SubmitExecution(
            request,
            timeout=30,
            metadata=self.metadata(token, project=project, x_nest_idempotency_key=uuid4().hex),
        )
        self.idle()
        self.get(status.execution_id, token=token)
        return status.execution_id

    def build_of(self, execution_id) -> dict:
        [row] = self.sql(
            "SELECT b.attempt_id, b.slurm_job_id, b.environment_id, a.build_log_in_attempt "
            "FROM attempt_environment_builds b "
            "JOIN execution_attempts a ON a.id = b.attempt_id WHERE a.execution_id = %s",
            execution_id,
        )
        return row

    def test_a_reused_build_job_id_from_another_project_archives_each_builds_own_log(self):
        first = self.submit_env("alpha")
        build = self.build_of(first)
        self.assertIsNotNone(build["slurm_job_id"])
        self.assertTrue(build["build_log_in_attempt"])
        build_log = self.hpc.log_file(build["slurm_job_id"], "env")
        self.assertEqual(build_log.parent, Path(self.backend.attempt_dir(first, 1)))
        build_log.write_bytes(b"alpha's build log\n")
        # Slurm hands the build's job ID to another Project's build.
        (self.hpc.state / "next-job-id").write_text(str(build["slurm_job_id"]))
        second = self.submit_env("beta", token=self.token_outsider, project=self.other)
        reused = self.build_of(second)
        self.assertEqual(reused["slurm_job_id"], build["slurm_job_id"])
        self.hpc.log_file(reused["slurm_job_id"], "env").write_bytes(b"beta's private build\n")
        self.assertEqual(self.archiver().archive(), 2)
        rows = self.sql("SELECT state FROM run_log_streams WHERE stream = 'build'")
        self.assertEqual([r["state"] for r in rows], ["complete"] * 2)
        self.assertEqual(self.archived_log(build["attempt_id"], "build"), b"alpha's build log\n")
        self.assertEqual(
            self.archived_log(reused["attempt_id"], "build"), b"beta's private build\n"
        )
        # The Console reads the build log from its attempt's own directory.
        self.make_admin()
        console = ExecutionConsole(self.access, self.admission, None)
        admin = Principal(self.member, "cli", frozenset({"jobs:run"}))
        view = console.build_log(admin, self.project, first, limit=4096)
        self.assertIn("alpha's build log", view.text)

    def test_a_legacy_build_log_is_refused_unread_even_when_its_file_is_gone(self):
        first = self.submit_env("zeta")
        build = self.build_of(first)
        self.sql("UPDATE execution_attempts SET build_log_in_attempt = false")
        self.assertFalse((self.hpc.base / f"env-{build['slurm_job_id']}.out").exists())
        real = self.admission.backend.read_log_window
        kinds: list[str] = []

        def read(job_id, **kw):
            kinds.append(kw.get("job", "worker"))
            return real(job_id, **kw)

        with mock.patch.object(self.admission.backend, "read_log_window", side_effect=read):
            self.archiver().archive()
        self.assertNotIn("environment", kinds)  # The build's shared path is never read.
        [row] = self.sql("SELECT state, reason FROM run_log_streams WHERE stream = 'build'")
        self.assertEqual((row["state"], row["reason"]), ("incomplete", "provenance_mismatch"))
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts WHERE stream = 'build'"))
        self.assertEqual([j["status"] for j in self.archive_jobs()], ["failed"])

    def test_a_build_log_not_in_the_attempts_own_directory_is_refused(self):
        first = self.submit_env("gamma")
        build = self.build_of(first)
        self.sql("UPDATE execution_attempts SET build_log_in_attempt = false")
        self.hpc.write_log_at(
            self.hpc.base / f"env-{build['slurm_job_id']}.out", b"maybe another build\n"
        )
        self.archiver().archive()
        [row] = self.sql("SELECT state, reason FROM run_log_streams WHERE stream = 'build'")
        self.assertEqual((row["state"], row["reason"]), ("incomplete", "provenance_mismatch"))
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts WHERE stream = 'build'"))
        self.assertEqual([j["status"] for j in self.archive_jobs()], ["failed"])


class LeaseTests(_ArchiveBase):
    def test_a_stale_archiver_writes_nothing_once_another_claims_the_attempt(self):
        self.finished(say("leased"))
        stale, fresh = self.archiver(lease=3600), self.archiver(lease=3600)
        [job] = self.index.claim(self.admission.platform_id, limit=10, lease=timedelta(0))
        # The lease ran out at once; another replica claims the attempt.
        [again] = self.index.claim(self.admission.platform_id, limit=10, lease=timedelta(hours=1))
        self.assertNotEqual(job.lease_token, again.lease_token)
        with self.assertRaises(LeaseLost):
            stale.archive_attempt(job)
        self.assertFalse(self.index.archived(job.attempt_id, job.lease_token))
        self.assertIsNone(
            self.index.retry(
                job.attempt_id,
                job.lease_token,
                "stale",
                backoff=timedelta(seconds=1),
                max_backoff=timedelta(seconds=1),
                max_tries=10,
            )
        )
        self.assertEqual(self.objects(), [])
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts"))
        # The current claim archives it, and only once.
        fresh.archive_attempt(again)
        self.assertTrue(self.index.archived(again.attempt_id, again.lease_token))
        self.assertEqual(self.archive_jobs()[0]["status"], "archived")
        self.assertEqual(fresh.archive(), 0)

    def test_an_expired_lease_writes_nothing_even_before_another_claims_it(self):
        self.finished(say("expired"))
        [job] = self.index.claim(self.admission.platform_id, limit=10, lease=timedelta(0))
        # Nobody has claimed it again; the lease has simply run out.
        with self.assertRaises(LeaseLost):
            self.archiver().archive_attempt(job)
        with self.assertRaises(LeaseLost):
            self.index.renew(job.attempt_id, job.lease_token, timedelta(hours=1))
        self.assertFalse(self.index.archived(job.attempt_id, job.lease_token))
        self.assertFalse(self.index.refuse(job.attempt_id, job.lease_token, "late"))
        self.assertIsNone(
            self.index.retry(
                job.attempt_id,
                job.lease_token,
                "late",
                backoff=timedelta(seconds=1),
                max_backoff=timedelta(seconds=1),
                max_tries=10,
            )
        )
        self.assertEqual(self.objects(), [])
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts"))
        self.assertFalse(self.sql("SELECT 1 FROM run_log_streams"))
        [row] = self.archive_jobs()
        self.assertEqual((row["status"], row["tries"]), ("pending", 0))

    def test_a_lease_that_runs_out_during_a_lock_wait_writes_nothing(self):
        self.finished(say("contended"))
        lease = timedelta(seconds=1)
        [job] = self.index.claim(self.admission.platform_id, limit=10, lease=lease)
        a, t = job.attempt_id, job.lease_token
        excerpt = make_excerpt(3, b"abc", b"", 3)
        obj = ArchivedObject("runs/x/0", 3, hashlib.sha256(b"abc").hexdigest())
        writes = {
            "renew": lambda: self.index.renew(a, t, timedelta(hours=1)),
            "archived": lambda: self.index.archived(a, t),
            "refuse": lambda: self.index.refuse(a, t, "late"),
            "retry": lambda: self.index.retry(
                a,
                t,
                "late",
                backoff=timedelta(seconds=1),
                max_backoff=timedelta(seconds=1),
                max_tries=10,
            ),
            "excerpt": lambda: self.index.record_excerpt(a, t, "worker", None, excerpt),
            "object": lambda: self.index.record_object(
                a, t, "log", "worker", None, obj, segment=True
            ),
            "stream": lambda: self.index.record_stream(
                a, t, "worker", None, state="incomplete", reason="file_missing"
            ),
        }
        outcomes: dict[str, object] = {}

        def run(name, write):
            try:
                outcomes[name] = write()
            except LeaseLost:
                outcomes[name] = "lease_lost"

        # Another session holds the row, without changing it, while the lease is
        # live; every write starts then and waits for the lock past the lease's end.
        with psycopg.connect(self.url) as holder:
            holder.execute("SELECT 1 FROM run_archive_jobs WHERE attempt_id = %s FOR UPDATE", (a,))
            threads = [threading.Thread(target=run, args=item) for item in writes.items()]
            for thread in threads:
                thread.start()
            time.sleep(1.5)
            self.assertEqual(outcomes, {})  # All still waiting for the lock.
            holder.rollback()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(
            outcomes,
            {
                "renew": "lease_lost",
                "archived": False,
                "refuse": False,
                "retry": None,
                "excerpt": "lease_lost",
                "object": "lease_lost",
                "stream": "lease_lost",
            },
        )
        self.assertEqual(self.objects(), [])
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts"))
        self.assertFalse(self.sql("SELECT 1 FROM run_log_streams"))
        [row] = self.archive_jobs()
        self.assertEqual((row["status"], row["tries"], row["lease_token"]), ("pending", 0, t))

    def test_two_replicas_never_claim_the_same_attempt(self):
        self.finished()
        first = self.index.claim(self.admission.platform_id, limit=10, lease=timedelta(hours=1))
        second = self.index.claim(self.admission.platform_id, limit=10, lease=timedelta(hours=1))
        self.assertEqual((len(first), second), (1, []))

    def test_a_conflicting_record_is_refused(self):
        self.finished()
        [job] = self.index.claim(self.admission.platform_id, limit=10, lease=timedelta(hours=1))
        segment = ArchivedObject("runs/x/0", 4, "a" * 64, 0)
        self.index.record_object(
            job.attempt_id, job.lease_token, "log", "output", None, segment, segment=True
        )
        self.index.record_object(  # The same object again: kept as it is.
            job.attempt_id, job.lease_token, "log", "output", None, segment, segment=True
        )
        other = ArchivedObject("runs/x/0", 4, "b" * 64, 0)
        with self.assertRaises(ArchiveConflict):
            self.index.record_object(
                job.attempt_id, job.lease_token, "log", "output", None, other, segment=True
            )


class ResultFallbackTests(_ArchiveBase):
    def test_an_archived_result_is_authorized_audited_and_fails_closed(self):
        execution_id, _ = self.archived()
        self.enable()
        self.result_path(execution_id).unlink()
        self.assertEqual(cloudpickle.loads(self.result(execution_id).result), 42)
        [read] = [r for r in self.audited_reads() if r["details"].get("read") == "result"]
        self.assertEqual(read["details"]["source"], "archive")
        # A corrupt archived copy is archive_unavailable, not the cluster's error.
        [obj] = self.objects("result")
        path = Path(self.root) / obj["object_key"]
        path.chmod(0o600)
        path.write_bytes(b"x" * obj["size"])
        refused = self.refused(lambda: self.result(execution_id))
        self.assertEqual(refused.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertIn("archive_unavailable", refused.details())

    def test_access_revoked_before_the_fallback_is_refused_before_the_archive_is_read(self):
        execution_id, _ = self.archived()
        self.enable()
        self.result_path(execution_id).unlink()
        backend = self.admission.backend
        probe = backend.read_artifact_window

        def revoke_then_probe(*args, **kw):
            # Revoked after GetExecutionResult's first check, before the fallback's.
            self.projects.remove_member(browser(self.owner), self.project, self.member)
            return probe(*args, **kw)

        with (
            mock.patch.object(backend, "read_artifact_window", side_effect=revoke_then_probe),
            mock.patch.object(self.store, "get_range", wraps=self.store.get_range) as read,
        ):
            refused = self.refused(lambda: self.result(execution_id))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        read.assert_not_called()
        self.assertEqual(
            [r for r in self.audited_reads() if r["details"].get("source") == "archive"], []
        )


class FallbackReadTests(_ArchiveBase):
    def test_reads_fall_back_to_the_archive_when_the_cluster_copy_is_missing(self):
        execution_id, done = self.archived(chatty())
        self.enable()
        output = self.output_path(execution_id).read_bytes()
        worker = self.log_path(done.slurm_job_id).read_bytes()
        # While the file exists, it is read from the cluster.
        self.assertEqual(self.log(execution_id).source, "cluster")
        self.output_path(execution_id).unlink()
        log = self.log(execution_id)
        self.assertTrue(log.exists)
        self.assertEqual((log.data, log.source, log.terminal), (output, "archive", True))
        self.assertEqual((log.offset, log.next_offset, log.size), (0, len(output), len(output)))
        part = self.log(execution_id, offset=4, limit=5)
        self.assertEqual((part.data, part.offset), (output[4:9], 4))
        # Each read is audited before anything is read: the cluster try, then the archive.
        self.assertEqual(self.sources(), ["cluster", "cluster", "archive", "cluster", "archive"])
        self.log_path(done.slurm_job_id).unlink()
        self.make_admin()
        archived_worker = self.worker_log(execution_id)
        self.assertEqual((archived_worker.data, archived_worker.source), (worker, "archive"))
        # The result too, never unpickled by the Controller.
        self.result_path(execution_id).unlink()
        self.assertEqual(cloudpickle.loads(self.result(execution_id).result), 42)

    def test_the_excerpt_is_the_last_resort_and_is_masked(self):
        secret = f"s3cr3t-{uuid4().hex}"
        _logging.register_secret(secret)
        self.addCleanup(_logging._secrets.discard, secret)
        execution_id, _ = self.archived(say(f"token {secret}"))
        self.enable()
        self.output_path(execution_id).unlink()
        # The archive holds the raw bytes, served as the cluster would serve them.
        self.assertIn(secret.encode(), self.log(execution_id).data)
        self.sql("DELETE FROM run_log_streams WHERE stream = 'output'")
        log = self.log(execution_id)
        self.assertEqual((log.source, log.data), ("excerpt", b"token ***\n"))
        self.assertEqual(self.sources()[-2:], ["cluster", "excerpt"])

    def test_a_missing_file_without_an_archived_copy_stays_missing(self):
        execution_id, _ = self.finished()
        self.enable()
        self.output_path(execution_id).unlink()
        log = self.log(execution_id)
        self.assertEqual((log.exists, log.source), (False, ""))
        self.assertEqual(self.sources(), ["cluster"])

    def test_archived_logs_keep_each_streams_access_rules(self):
        execution_id, _ = self.archived(say("archived and private"))
        self.enable()
        self.output_path(execution_id).unlink()
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        for name, token in {
            "another member": self.token(other),
            "viewer": self.token(viewer),
        }.items():
            with self.subTest(name):
                refused = self.refused(lambda t=token: self.log(execution_id, token=t))
                self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
        refused = self.refused(lambda: self.log(execution_id, token=self.token_outsider))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        # The worker log, archived or not, stays with platform administrators.
        refused = self.refused(lambda: self.worker_log(execution_id))
        self.assertIn("platform_admin_required", refused.details())
        self.assertEqual(self.audited_reads(), [])
        # The submitter and an Owner still read it, now from the archive.
        for token in (self.token_member, self.token(self.owner)):
            self.assertEqual(self.log(execution_id, token=token).source, "archive")

    def test_a_platform_admin_viewer_reads_the_archived_worker_log_but_not_the_output(self):
        execution_id, done = self.archived(say("archived output, not for viewers"))
        self.enable()
        self.output_path(execution_id).unlink()
        self.log_path(done.slurm_job_id).unlink()
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        self.make_admin(viewer)
        worker = self.worker_log(execution_id, token=self.token(viewer))
        self.assertEqual((worker.exists, worker.source), (True, "archive"))
        refused = self.refused(lambda: self.log(execution_id, token=self.token(viewer)))
        self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertNotIn("platform_admin_required", refused.details())

    def test_the_console_falls_back_the_same_way(self):
        execution_id, _ = self.archived(say("console archived line"))
        self.enable()
        self.output_path(execution_id).unlink()
        console = ExecutionConsole(self.access, self.admission, None)
        member = Principal(self.member, "cli", frozenset({"jobs:run"}))
        view = console.log(member, self.project, execution_id, limit=4096)
        self.assertEqual(
            (view.status, view.text, view.source),
            ("available", "console archived line\n", "archive"),
        )
        self.assertEqual(self.sources()[-2:], ["cluster", "archive"])
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        with self.assertRaises(AccessDeniedError):
            console.log(
                Principal(viewer, "cli", frozenset({"jobs:run"})),
                self.project,
                execution_id,
                limit=4096,
            )


class SweepTests(_ArchiveBase):
    """
    The verified sweep (#431 Phase 2, PR B) against PostgreSQL and the fake login
    node: only an archived attempt past its retention is swept, and only the
    cluster files whose archived copy and own bytes both match the index.
    """

    def sweeper(self, days: int = 30) -> RunSweeper:
        return RunSweeper(
            self.index,
            self.store,
            self.admission.backend,
            self.admission.platform_id,
            retention=timedelta(days=days),
            batch=10,
            audit=AuditLog(self.db),
        )

    def age(self, days: int = 31) -> None:
        """Moves every attempt's end and archive back by `days`."""
        self.sql(
            "UPDATE execution_attempts SET updated_at = now() - make_interval(days => %s), "
            "finished_at = CASE WHEN finished_at IS NULL THEN NULL "
            "ELSE now() - make_interval(days => %s) END",
            days,
            days,
        )
        self.sql(
            "UPDATE run_archive_jobs SET archived_at = now() - make_interval(days => %s) "
            "WHERE archived_at IS NOT NULL",
            days,
        )

    def files(self, execution_id, done) -> dict[str, Path]:
        directory = Path(self.backend.attempt_dir(execution_id, 1))
        return {
            "output": self.output_path(execution_id),
            "worker": self.log_path(done.slurm_job_id),
            "result": directory / "output.pkl",
            "source": directory / "source.tar.gz",
            "input": directory / "input.pkl",
        }

    def swept_audits(self):
        return self.sql(
            "SELECT outcome, reason, resource_id, details FROM security_audit_events "
            "WHERE event = 'artifact.swept' ORDER BY id"
        )

    @staticmethod
    def present(files: dict[str, Path]) -> set[str]:
        return {name for name, path in files.items() if path.exists()}

    def test_an_attempt_not_old_enough_is_not_swept(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        before = self.present(files)
        self.assertLessEqual({"output", "worker", "result"}, before)
        self.age(days=29)
        self.assertEqual(self.sweeper(days=30).sweep(), 0)
        self.assertEqual(self.present(files), before)
        [job] = self.archive_jobs()
        self.assertIsNone(job["sweep_status"])

    def test_an_aged_verified_attempt_is_swept_and_read_from_the_archive(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        sizes = {name: files[name].stat().st_size for name in ("output", "worker", "result")}
        output = files["output"].read_bytes()
        kept = self.present(files) & {"source", "input"}
        self.age()
        self.assertEqual(self.sweeper().sweep(), 1)
        for name in ("output", "worker", "result"):
            self.assertFalse(files[name].exists(), name)
        # The source archive and input.pkl, where the run left them, are not this sweep's.
        self.assertEqual(self.present(files), kept)
        [job] = self.archive_jobs()
        self.assertEqual(
            (job["sweep_status"], job["swept_bytes"], job["sweep_error"]),
            ("swept", sum(sizes.values()), None),
        )
        self.assertIsNotNone(job["swept_at"])
        [audit] = self.swept_audits()
        self.assertEqual((audit["outcome"], audit["resource_id"]), ("succeeded", execution_id))
        self.assertEqual(audit["details"]["bytes"], sum(sizes.values()))
        # Swept once: nothing is due again.
        self.assertEqual(self.sweeper().sweep(), 0)
        # Reads fall back to the verified archive.
        self.enable()
        log = self.log(execution_id)
        self.assertEqual((log.data, log.source), (output, "archive"))

    def test_an_unarchived_attempt_is_never_swept_regardless_of_age(self):
        execution_id, done = self.finished(chatty())  # Final, but never archived.
        files = self.files(execution_id, done)
        before = self.present(files)
        self.age(days=3650)
        self.assertEqual(self.sweeper(days=1).sweep(), 0)
        self.assertEqual(self.present(files), before)

    def test_a_failed_archive_is_never_swept_regardless_of_age(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        before = self.present(files)
        self.assertLessEqual({"output", "worker", "result"}, before)
        self.sql(
            "UPDATE run_archive_jobs SET status = 'failed', archived_at = NULL, last_error = 'test'"
        )
        self.age(days=3650)
        self.assertEqual(self.sweeper(days=1).sweep(), 0)
        self.assertEqual(self.present(files), before)

    def test_a_truncated_stream_keeps_its_cluster_file(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        # As a stream longer than the cap: its archived copy is not whole.
        self.sql(
            "UPDATE run_log_streams SET state = 'complete_truncated', gap_start = 0, "
            "gap_end = 0 WHERE stream = 'output'"
        )
        self.age()
        self.assertEqual(self.sweeper().sweep(), 1)
        self.assertTrue(files["output"].exists())
        self.assertFalse(files["worker"].exists())
        [job] = self.archive_jobs()
        self.assertEqual(job["sweep_status"], "swept")

    def test_a_cluster_file_changed_after_archiving_is_kept_and_the_attempt_refused(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        with files["output"].open("ab") as f:
            f.write(b"written after the archive\n")
        self.age()
        self.assertEqual(self.sweeper().sweep(), 1)
        # Refused at the first file: nothing of the attempt is deleted.
        for name in ("output", "worker", "result"):
            self.assertTrue(files[name].exists(), name)
        [job] = self.archive_jobs()
        self.assertEqual(job["sweep_status"], "refused")
        self.assertIn("output: cluster copy mismatch digest", job["sweep_error"])
        [audit] = self.swept_audits()
        self.assertEqual((audit["outcome"], audit["reason"]), ("failed", "copy_mismatch"))
        # Refused for good.
        self.assertEqual(self.sweeper().sweep(), 0)

    def test_an_archived_object_changed_in_the_store_is_refused(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        [segment] = [o for o in self.objects("log") if o["stream"] == "output"]
        path = Path(self.root) / segment["object_key"]
        path.chmod(0o600)
        data = bytearray(path.read_bytes())
        data[0] ^= 0xFF
        path.write_bytes(bytes(data))
        self.age()
        self.sweeper().sweep()
        self.assertTrue(files["output"].exists())
        [job] = self.archive_jobs()
        self.assertEqual(job["sweep_status"], "refused")

    def test_two_controllers_never_sweep_one_attempt_at_once(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        self.age()
        first, second = self.sweeper(), self.sweeper()
        [job] = self.index.claim_sweep(
            self.admission.platform_id, retention=timedelta(days=30), limit=10, lease=first.lease
        )
        # Held by the first: the second finds nothing to do.
        self.assertEqual(second.sweep(), 0)
        self.assertTrue(files["output"].exists())
        self.assertGreater(first.sweep_attempt(job), 0)
        self.assertTrue(self.index.record_sweep(job.attempt_id, job.sweep_token, swept_bytes=1))
        self.assertEqual(second.sweep(), 0)

    def test_a_sweeper_whose_claim_ran_out_deletes_nothing_more(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        self.age()
        sweeper = self.sweeper()
        [stale] = self.index.claim_sweep(
            self.admission.platform_id, retention=timedelta(days=30), limit=10, lease=sweeper.lease
        )
        self.sql("UPDATE run_archive_jobs SET sweep_lease_until = now() - interval '1 second'")
        # Another Controller takes it over.
        [taken] = self.index.claim_sweep(
            self.admission.platform_id, retention=timedelta(days=30), limit=10, lease=sweeper.lease
        )
        self.assertNotEqual(stale.sweep_token, taken.sweep_token)
        with self.assertRaises(LeaseLost):
            sweeper.sweep_attempt(stale)
        for name in ("output", "worker", "result"):
            self.assertTrue(files[name].exists(), name)
        # The stale sweeper can record nothing, not even a refusal.
        self.assertFalse(
            self.index.record_sweep(stale.attempt_id, stale.sweep_token, swept_bytes=0, refused="x")
        )
        self.assertGreater(sweeper.sweep_attempt(taken), 0)
        self.assertTrue(self.index.record_sweep(taken.attempt_id, taken.sweep_token, swept_bytes=1))
        [job] = self.archive_jobs()
        self.assertEqual((job["sweep_status"], job["sweep_token"]), ("swept", None))

    def test_a_sweeper_paused_after_renewing_is_fenced_out_by_a_takeover(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        self.age()
        sweeper = self.sweeper()
        [stale] = self.index.claim_sweep(
            self.admission.platform_id, retention=timedelta(days=30), limit=10, lease=sweeper.lease
        )
        renew = self.index.renew_sweep
        renewals = []

        def renew_then_pause(attempt_id, token, lease):
            renew(attempt_id, token, lease)
            renewals.append(token)
            if len(renewals) != 2:
                return
            # The stale sweeper renewed right before its first deletion, then
            # paused past its lease: another Controller takes the attempt over,
            # fences it and records a refusal before the stale one resumes.
            self.sql("UPDATE run_archive_jobs SET sweep_lease_until = now() - interval '1 second'")
            [taken] = self.index.claim_sweep(
                self.admission.platform_id,
                retention=timedelta(days=30),
                limit=10,
                lease=sweeper.lease,
            )
            self.assertGreater(taken.sweep_generation, stale.sweep_generation)
            root, fence = self.backend.attempt_fence_path(execution_id, 1)
            self.assertEqual(
                self.backend.sweep_fence(root, fence, generation=taken.sweep_generation),
                "fence",
            )
            self.assertTrue(
                self.index.record_sweep(
                    taken.attempt_id, taken.sweep_token, swept_bytes=0, refused="x"
                )
            )

        with (
            mock.patch.object(self.index, "renew_sweep", side_effect=renew_then_pause),
            self.assertRaises(LeaseLost),
        ):
            sweeper.sweep_attempt(stale)
        self.assertEqual(len(renewals), 2)
        # The login node refused the stale deletion: every file is still there.
        for name in ("output", "worker", "result"):
            self.assertTrue(files[name].exists(), name)
        [job] = self.archive_jobs()
        self.assertEqual(job["sweep_status"], "refused")

    def test_a_refusal_ends_the_attempts_sweep_for_every_controller(self):
        execution_id, done = self.archived(chatty())
        files = self.files(execution_id, done)
        self.age()
        sweeper = self.sweeper()
        [job] = self.index.claim_sweep(
            self.admission.platform_id, retention=timedelta(days=30), limit=10, lease=sweeper.lease
        )
        self.assertTrue(
            self.index.record_sweep(job.attempt_id, job.sweep_token, swept_bytes=0, refused="x")
        )
        with self.assertRaises(LeaseLost):
            self.index.renew_sweep(job.attempt_id, job.sweep_token, sweeper.lease)
        self.assertEqual(self.sweeper().sweep(), 0)
        self.assertTrue(files["output"].exists())
