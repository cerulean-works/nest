"""The run archive against a real PostgreSQL and the fake login node (#392 a, b;
#431 Phase 1).

Served like `test_execution_logs.py`: the real gRPC `ExecutionService`, with a
local archive store in a temporary directory, the real `RunArchiver` reading the
`FakeHpc` files through the backend, and the real fallback reads. The parts
that need no database are in `test_archive.py`.
"""

import hashlib
import json
import os
import shutil
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest import mock
from uuid import uuid4

import cloudpickle
import grpc
from test_detached import payload
from test_execution_logs import _LogBase, chatty, say
from test_registry_admission import browser

from nest import _logging
from nest.archive import (
    ArchiveError,
    ArchiveReader,
    LocalArchiveStore,
    ProvenanceRefused,
    RunArchiver,
)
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
            self.assertTrue(obj["object_key"].startswith(("runs/", "builds/")))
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
    def test_a_reused_job_id_from_another_project_is_refused(self):
        execution_id, done = self.finished(say("alpha's run"))
        # Slurm hands the same job ID to a later job of another Project, whose
        # worker log replaces this one under the same name.
        (self.hpc.state / "next-job-id").write_text(str(done.slurm_job_id))
        other = self.submit_detached(
            func=say("beta's private run"), token=self.token_outsider, project=self.other
        )
        self.idle()
        reused = self.get(other.execution_id, token=self.token_outsider)
        self.assertEqual(reused.slurm_job_id, done.slurm_job_id)
        self.assertEqual(self.archiver().archive(), 2)
        streams = self.sql(
            "SELECT a.execution_id, s.stream, s.state, s.reason FROM run_log_streams s "
            "JOIN execution_attempts a ON a.id = s.attempt_id WHERE s.stream = 'worker'"
        )
        self.assertEqual(
            sorted((r["execution_id"], r["state"], r["reason"]) for r in streams),
            sorted(
                (e, "incomplete", "provenance_mismatch") for e in (execution_id, other.execution_id)
            ),
        )
        # Nothing of either worker log is kept, not even an excerpt.
        self.assertEqual([o for o in self.objects() if o["stream"] == "worker"], [])
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts WHERE stream = 'worker'"))
        jobs = self.archive_jobs()
        self.assertEqual([j["status"] for j in jobs], ["failed", "failed"])
        self.assertTrue(all("provenance_mismatch" in j["last_error"] for j in jobs))
        # Each run's own output is archived from its own directory.
        self.assertEqual(len([o for o in self.objects("log") if o["stream"] == "output"]), 2)
        # A read of the refused worker log answers archive_unavailable, never the bytes.
        self.enable()
        self.log_path(done.slurm_job_id).unlink()
        self.make_admin()
        refused = self.refused(lambda: self.worker_log(execution_id))
        self.assertEqual(refused.code(), grpc.StatusCode.UNAVAILABLE)
        self.assertIn("archive_unavailable", refused.details())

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
            "SELECT b.slurm_job_id, b.environment_id FROM attempt_environment_builds b "
            "JOIN execution_attempts a ON a.id = b.attempt_id WHERE a.execution_id = %s",
            execution_id,
        )
        return row

    def test_a_reused_build_job_id_from_another_project_is_refused(self):
        first = self.submit_env("alpha")
        build = self.build_of(first)
        self.assertIsNotNone(build["slurm_job_id"])
        # Slurm hands the build's job ID to another Project's build of another
        # environment, whose build log replaces this one under the same name.
        (self.hpc.state / "next-job-id").write_text(str(build["slurm_job_id"]))
        second = self.submit_env("beta", token=self.token_outsider, project=self.other)
        reused = self.build_of(second)
        self.assertEqual(reused["slurm_job_id"], build["slurm_job_id"])
        self.assertNotEqual(reused["environment_id"], build["environment_id"])
        build_log = self.hpc.base / f"env-{build['slurm_job_id']}.out"
        build_log.write_bytes(b"beta's private build log\n")
        self.assertEqual(self.archiver().archive(), 2)
        rows = self.sql("SELECT state, reason FROM run_log_streams WHERE stream = 'build'")
        self.assertEqual(
            [(r["state"], r["reason"]) for r in rows], [("incomplete", "provenance_mismatch")] * 2
        )
        self.assertEqual([o for o in self.objects() if o["object_key"].startswith("builds/")], [])
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts WHERE stream = 'build'"))
        self.assertEqual([j["status"] for j in self.archive_jobs()], ["failed", "failed"])
        # A platform admin's read of it from the archive answers archive_unavailable.
        self.enable()
        build_log.unlink()
        self.make_admin()
        console = ExecutionConsole(self.access, self.admission, None)
        admin = Principal(self.member, "cli", frozenset({"jobs:run"}))
        with self.assertRaises(ArchiveError):
            console.build_log(admin, self.project, first, limit=4096)

    def run_row(self, execution_id) -> dict:
        [row] = self.sql(
            "SELECT e.state, e.finished_at, a.status, a.error_kind, a.finished_at AS ended "
            "FROM executions e JOIN execution_attempts a USING (execution_id) "
            "WHERE e.execution_id = %s",
            execution_id,
        )
        return row

    def test_an_untracked_reused_job_id_is_refused_and_the_run_is_untouched(self):
        execution_id, done = self.finished(say("our run"))
        before = (self.run_row(execution_id), self.get(execution_id).state)
        # A job Nest never recorded got the same ID and wrote its own log there,
        # inside our job's time: only the header tells it apart.
        self.hpc.write_log(
            done.slurm_job_id,
            f"Nest worker job_id={done.slurm_job_id} execution_id={'f' * 32} request_id=none "
            "environment_id=none\nsomeone else's log\n".encode(),
        )
        self.archiver().archive()
        worker = self.streams()[("worker", None)]
        self.assertEqual((worker["state"], worker["reason"]), ("incomplete", "provenance_mismatch"))
        self.assertEqual([o for o in self.objects() if o["stream"] == "worker"], [])
        self.assertEqual(self.archive_jobs()[0]["status"], "failed")
        # Refusing the archive never changes the run.
        self.assertEqual((self.run_row(execution_id), self.get(execution_id).state), before)

    def test_a_worker_log_without_its_header_is_refused(self):
        _, done = self.finished(say("headerless"))
        self.hpc.write_log(done.slurm_job_id, b"a log from before the header\n")
        self.archiver().archive()
        worker = self.streams()[("worker", None)]
        self.assertEqual((worker["state"], worker["reason"]), ("incomplete", "provenance_mismatch"))

    def test_a_job_id_reused_after_the_claim_is_refused(self):
        _, done = self.finished(say("claimed"))
        [job] = self.index.claim(self.admission.platform_id, limit=10, lease=timedelta(hours=1))
        # Slurm reuses the ID after the claim, before the log is read.
        self.hpc.write_log(
            done.slurm_job_id,
            f"Nest worker job_id={done.slurm_job_id} execution_id={'e' * 32} request_id=none "
            "environment_id=none\nArtifact directory: jobs/eeee/attempts/1\n".encode(),
        )
        with self.assertRaises(ProvenanceRefused):
            self.archiver().archive_attempt(job)
        worker = self.streams()[("worker", None)]
        self.assertEqual((worker["state"], worker["reason"]), ("incomplete", "provenance_mismatch"))
        self.assertFalse(self.sql("SELECT 1 FROM run_log_excerpts WHERE stream = 'worker'"))

    def test_a_build_log_is_archived_only_with_its_own_header(self):
        execution_id = self.submit_env("delta")
        build = self.build_of(execution_id)
        build_log = self.hpc.base / f"env-{build['slurm_job_id']}.out"
        header = (
            f"Nest environment build job_id={build['slurm_job_id']} "
            f"environment_id={build['environment_id']}\n"
        )
        build_log.write_bytes(header.encode() + b"resolving\nbuilt\n")
        self.archiver().archive()
        self.assertEqual(self.streams()[("build", None)]["state"], "complete")
        self.assertEqual(self.archive_jobs()[0]["status"], "archived")
        # The same build's log without its header is refused.
        other = self.submit_env("epsilon")
        missing = self.hpc.base / f"env-{self.build_of(other)['slurm_job_id']}.out"
        missing.write_bytes(b"resolving\nbuilt\n")
        self.archiver().archive()
        [row] = self.sql(
            "SELECT s.state, s.reason FROM run_log_streams s JOIN execution_attempts a "
            "ON a.id = s.attempt_id WHERE a.execution_id = %s AND s.stream = 'build'",
            other,
        )
        self.assertEqual((row["state"], row["reason"]), ("incomplete", "provenance_mismatch"))

    def test_a_worker_log_written_outside_its_jobs_time_is_refused(self):
        _, done = self.finished(say("old log"))
        stale = time.time() - 10 * 86400  # Before the job was submitted.
        os.utime(self.log_path(done.slurm_job_id), (stale, stale))
        self.archiver().archive()
        self.assertEqual(
            (self.streams()[("worker", None)]["state"], self.streams()[("worker", None)]["reason"]),
            ("incomplete", "provenance_mismatch"),
        )
        self.assertEqual(self.archive_jobs()[0]["status"], "failed")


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
        [row] = self.archive_jobs()
        self.assertEqual((row["status"], row["tries"]), ("pending", 0))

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
