"""Platform-aware durable execution registry (C01).

Every test runs against a real PostgreSQL named by `NEST_TEST_DATABASE_URL` (see
`postgres_fixture`). Restarts are simulated by closing the connection pool and
opening a new one on the same database, so only what was committed survives.
"""

import json
import logging
import re
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from postgres_fixture import PostgresTestCase, connect

from nest import interconnect
from nest.config import load_database_config
from nest.db import (
    EXECUTION_AUTHORITIES,
    AccountNotPermittedError,
    AlreadyFinalError,
    AttemptInFlightError,
    AuthorityPin,
    Database,
    DatabaseError,
    EndpointNotApprovedError,
    ExecutionClosedError,
    ExecutionNotFoundError,
    ExecutionRegistry,
    HPCAccessStore,
    HPCPrincipal,
    IdempotencyConflictError,
    IdentityStore,
    InvalidTransitionError,
    PlatformStore,
    PlatformUnavailableError,
    ProjectStore,
    ResolvedOption,
    SlurmAccountStore,
    load_migrations,
    upgrade,
    verify,
)
from nest.db.executions import (
    ATTEMPT_STATUSES,
    ENVIRONMENT_BUILD_STATES,
    EXECUTION_STATUSES,
)
from nest.db.platforms import endpoint_for

DIGEST = "sha256:" + "ab" * 32
PIN = "SHA256:abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
OPS: dict[str, Any] = {"operator": "ops-test", "reason": "execution registry tests"}
# The owner's own HPC identity: a user_owned attempt (D01) under a verified binding (D02).
USER_OWNED = AuthorityPin("user_owned", 1, 1)
# Columns a raw attempt INSERT needs since 0019 for a controller_owned attempt.
CONTROLLER_PIN_COLUMNS = (
    ", execution_authority, platform_authority_policy_version, project_authority_policy_version"
)
CONTROLLER_PIN_VALUES = ", 'controller_owned', 1, 1"
# An attempt recorded at schema 0014, before bindings existed (no authority pin).
ALICE = HPCPrincipal("alice", 1001, binding_id="binding-1", binding_version=3)


def _interconnect_report(status="PASS", *, finished_at="2026-01-02T03:04:06+00:00"):
    """A raw worker `interconnect.json` summary, as the Controller receives it."""
    if status == interconnect.SKIPPED:
        return {
            "nest_interconnect": interconnect.REPORT_VERSION,
            "status": interconnect.SKIPPED,
            "reason": "CPU-only call",
            "platform_id": "alpha",
            "slurm_job_id": "4242",
            "recorded_at": finished_at,
        }
    reason_code = {
        "PASS": "all_passed",
        "WARN": "ecc_uncorrected",
        "UNSUPPORTED": "no_rdma",
        "INCONCLUSIVE": "ports_unreadable",
    }[status]
    checks = {name: interconnect.PASS for name in interconnect.CHECK_NAMES}
    if status == interconnect.WARN:
        checks["ecc"] = interconnect.WARN
    elif status in (interconnect.UNSUPPORTED, interconnect.INCONCLUSIVE):
        checks["fabric"] = status
    node = {
        "node": 0,
        "status": status,
        "reason": "free-form worker text",
        "reason_code": reason_code,
        "started_at": "2026-01-02T03:04:05+00:00",
        "finished_at": finished_at,
        "devices": [],
        "hcas": [],
        "verbs": {"loaded": False, "devices": [], "error": None},
        "node_gpus": 1,
        "gpu": {
            "requested": 1,
            "visible": ["0"],
            "expected": 1,
            "count": 1,
            "driver": "570.86.15",
            "cuda": "13.2",
            "models": ["NVIDIA H100 80GB HBM3"],
            "names": ["NVIDIA H100 80GB HBM3"],
        },
        "ecc": {
            "readable": True,
            "uncorrected": 1 if status == interconnect.WARN else 0,
            "corrected": 0,
        },
        "xid": {"readable": True, "errors": 0, "codes": []},
        "nvlink": {"readable": True, "links": 1, "active": 1},
        "peermem": {"readable": True, "loaded": True},
        "checks": checks,
        "libraries": {},
        "nccl_env": ["NCCL_DEBUG"],
    }
    return {
        "nest_interconnect": interconnect.REPORT_VERSION,
        "status": status,
        "mode": "warn",
        "reason": "free-form worker summary",
        "reason_code": reason_code,
        "node_count": 1,
        "started_at": "2026-01-02T03:04:05+00:00",
        "finished_at": finished_at,
        "platform_id": "alpha",
        "slurm_job_id": "4242",
        "image_sha256": "ab" * 32,
        "nodes": [node],
    }


class _Base(PostgresTestCase):
    # The schema the test starts at: every packaged migration unless overridden.
    UP_TO: str | None = None

    def setUp(self):
        super().setUp()
        if self.UP_TO is None:
            self.url = self.migrated_database()
        else:
            self.url = self.database()
            migrations = load_migrations()
            migrations = migrations[: [m.label for m in migrations].index(self.UP_TO) + 1]
            with connect(self.url) as conn:
                upgrade(conn, migrations)
        self.db = self.open_database()
        self.registry = ExecutionRegistry(self.db)
        identities = IdentityStore(self.db)
        projects = ProjectStore(self.db)
        self.projects = projects
        self.owner = identities.create_user(display_name="owner").id
        self.other_user = identities.create_user(display_name="other").id
        self.project = projects.create_project("p", created_by_user_id=self.owner).id
        self.other_project = projects.create_project("q", created_by_user_id=self.owner).id
        # Two Platforms of the D07 catalog, both granted to self.project.
        platforms = PlatformStore(self.db)
        self.platforms = platforms
        self.alpha = platforms.create_platform("alpha", "Alpha", **OPS)
        self.beta = platforms.create_platform("beta", "Beta", **OPS)
        a1 = platforms.add_login_node(
            self.alpha.id, "login1.alpha.example", transport_modes=["A"], **OPS
        )
        a2 = platforms.add_login_node(
            self.alpha.id,
            "login2.alpha.example",
            port=2222,
            transport_modes=["A", "B"],
            host_key_pin_ref=PIN,
            **OPS,
        )
        b1 = platforms.add_login_node(
            self.beta.id, "login.beta.example", transport_modes=["B"], host_key_pin_ref=PIN, **OPS
        )
        for platform in (self.alpha, self.beta):
            platforms.grant_project(platform.id, self.project, **OPS)
        # D08 accounts: "proj" on alpha only; "shared" exists on both Platforms.
        accounts = SlurmAccountStore(self.db)
        self.accounts = accounts
        self.account_ids = {}
        for platform, name, modes in (
            (self.alpha, "proj", ["A", "B"]),
            (self.alpha, "shared", ["A", "B"]),
            (self.beta, "shared", ["B"]),
        ):
            registered = accounts.register_account(platform.id, name, **OPS)
            accounts.link_project(self.project, platform.id, name, modes=modes, **OPS)
            self.account_ids[platform.id, name] = registered.id
        # Both authorities permitted for both Projects, and the owner's verified
        # binding to UNIX user "alice" (uid 1001) on each Platform.
        access = HPCAccessStore(self.db)
        self.bindings = {}
        for platform in (self.alpha, self.beta):
            access.set_platform_policy(platform.id, EXECUTION_AUTHORITIES, **OPS)
            for project in (self.project, self.other_project):
                access.set_project_policy(project, platform.id, EXECUTION_AUTHORITIES, **OPS)
            self.bindings[platform.id] = access.attest(
                self.owner,
                platform.id,
                "alice",
                method="operator_attestation",
                evidence_ref="TICKET-1",
                unix_uid=1001,
                **OPS,
            )
        self.A1 = endpoint_for(self.alpha, a1, "A")
        self.A2 = endpoint_for(self.alpha, a2, "B")
        self.B1 = endpoint_for(self.beta, b1, "B")
        self.conn = connect(self.url)
        self.conn.autocommit = True
        self.addCleanup(self.conn.close)

    def open_database(self) -> Database:
        db = Database(
            load_database_config(
                {"NEST_DATABASE_URL": self.url, "NEST_DATABASE_POOL_MAX_SIZE": "4"}
            )
        )
        db.open()
        self.addCleanup(db.close)
        return db

    def register(self, key=None, options=None, project=None):
        return self.registry.register(
            project or self.project,
            self.owner,
            "execution",
            options if options is not None else {"gpu": 1},
            idempotency_key=key,
        )

    def account(self, endpoint, name="proj", origin="explicit"):
        """The `job_fields()` of an account resolution for `name` on the endpoint's Platform."""
        return {
            "account": name,
            "slurm_account_id": self.account_ids.get((endpoint.platform_id, name)),
            "slurm_account_origin": origin,
        }

    def alice(self, endpoint=None):
        """The owner's verified HPC identity on the endpoint's Platform."""
        binding = self.bindings[(endpoint or self.A1).platform_id]
        return HPCPrincipal("alice", 1001, binding_id=str(binding.id), binding_version=1)

    def begin(self, execution_id, endpoint=None, account="proj", **kw):
        endpoint = endpoint or self.A1
        return self.registry.begin_attempt(
            execution_id,
            endpoint=endpoint,
            principal=kw.pop("principal", self.alice(endpoint)),
            authority=kw.pop("authority", USER_OWNED),
            **kw.pop("account_fields", self.account(endpoint, account)),
            options=kw.pop(
                "options",
                {
                    "gpu": ResolvedOption.requested(1, default=0, default_source="platform"),
                    "partition": ResolvedOption.defaulted("gpu", "platform"),
                },
            ),
            source_digest=DIGEST,
            environment_digest=kw.pop("environment_digest", DIGEST),
            runtime_digest=DIGEST,
            **kw,
        )


class RegistrationTests(_Base):
    def test_execution_ids_are_stable_and_scoped_to_their_project(self):
        execution, created = self.register()
        self.assertTrue(created)
        self.assertRegex(execution.execution_id, "^[0-9a-f]{32}$")
        self.assertEqual(execution.status, "pending")
        self.assertEqual(execution.requested_options, {"gpu": 1})
        self.assertEqual(
            self.registry.get(execution.execution_id, project_id=self.project), execution
        )
        # Another Project never sees it, by any read.
        self.assertIsNone(self.registry.get(execution.execution_id, project_id=self.other_project))
        self.assertEqual(
            self.registry.attempts(execution.execution_id, project_id=self.other_project), []
        )
        self.assertEqual(self.registry.list_for_project(self.other_project), [])
        self.assertEqual(self.registry.list_for_project(self.project), [execution])

    def test_duplicate_registration_with_a_key_returns_the_same_execution(self):
        first, created = self.register(key="client-req-1")
        again, created_again = self.register(key="client-req-1")
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(again.execution_id, first.execution_id)
        # The same key in another Project, or by another owner, is a new execution.
        elsewhere, _ = self.register(key="client-req-1", project=self.other_project)
        self.assertNotEqual(elsewhere.execution_id, first.execution_id)
        by_other, _ = self.registry.register(
            self.project, self.other_user, "execution", {"gpu": 1}, idempotency_key="client-req-1"
        )
        self.assertNotEqual(by_other.execution_id, first.execution_id)

    def test_reusing_a_key_for_a_different_request_is_refused(self):
        self.register(key="k", options={"gpu": 1})
        with self.assertRaises(IdempotencyConflictError):
            self.register(key="k", options={"gpu": 2})
        count = self.conn.execute("SELECT count(*) FROM executions").fetchone()
        self.assertEqual(count, (1,))

    def test_concurrent_duplicate_registrations_create_one_execution(self):
        results, errors = [], []
        barrier = threading.Barrier(4)

        def run():
            barrier.wait()
            try:
                results.append(self.register(key="race"))
            except (DatabaseError, IdempotencyConflictError) as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len({execution.execution_id for execution, _ in results}), 1)
        self.assertEqual(sum(created for _, created in results), 1)

    def test_registration_survives_a_controller_restart(self):
        execution, _ = self.register(key="restart")
        attempt = self.begin(execution.execution_id)
        self.db.close()
        restarted = ExecutionRegistry(self.open_database())
        again, created = restarted.register(
            self.project, self.owner, "execution", {"gpu": 1}, idempotency_key="restart"
        )
        self.assertFalse(created)
        self.assertEqual(again.execution_id, execution.execution_id)
        self.assertEqual(again.status, "active")
        live = restarted.live_attempts()
        self.assertEqual([a.id for a in live], [attempt.id])
        self.assertEqual(live[0].options, attempt.options)


class AttemptTests(_Base):
    def test_attempt_is_durable_before_submission_with_its_platform_snapshot(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        # Committed: visible from an unrelated connection before any submission.
        row = self.conn.execute(
            "SELECT status, platform_id, login_node_host, login_node_port, transport_mode, "
            "login_node_id, unix_user, unix_uid, hpc_binding_id, hpc_binding_version, "
            "slurm_account, slurm_account_id, slurm_account_origin "
            "FROM execution_attempts WHERE id = %s",
            (attempt.id,),
        ).fetchone()
        self.assertEqual(
            row,
            (
                "submitting",
                self.alpha.id,
                "login1.alpha.example",
                None,
                "A",
                self.A1.node_id,
                "alice",
                1001,
                str(self.bindings[self.alpha.id].id),
                1,
                "proj",
                self.account_ids[self.alpha.id, "proj"],
                "explicit",
            ),
        )
        self.assertEqual(attempt.attempt_number, 1)
        self.assertEqual(attempt.endpoint, self.A1)
        self.assertEqual(attempt.platform_id, self.alpha.id)
        self.assertEqual(attempt.principal, self.alice())
        self.assertEqual(attempt.authority, USER_OWNED)

    def test_resolved_options_keep_value_and_provenance(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        [loaded] = self.registry.attempts(execution.execution_id, project_id=self.project)
        self.assertEqual(loaded.options, attempt.options)
        self.assertEqual(
            loaded.options["gpu"],
            ResolvedOption(1, "request", default_value=0, default_source="platform"),
        )
        self.assertEqual(
            loaded.options["partition"],
            ResolvedOption("gpu", "default", default_value="gpu", default_source="platform"),
        )
        # History is append-only.
        for statement in (
            "UPDATE execution_attempt_options SET value = '2' WHERE name = 'gpu'",
            "DELETE FROM execution_attempt_options",
        ):
            with (
                self.subTest(statement=statement),
                self.assertRaises(psycopg.errors.IntegrityConstraintViolation),
            ):
                self.conn.execute(statement)
        # A defaulted option must carry its source and equal its default.
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute(
                "INSERT INTO execution_attempt_options (attempt_id, name, value, origin) "
                "VALUES (%s, 'cpu', '4', 'default')",
                (attempt.id,),
            )

    def test_retry_creates_a_new_attempt_on_another_login_node(self):
        execution, _ = self.register()
        first = self.begin(execution.execution_id)
        with self.assertRaises(AttemptInFlightError):
            self.begin(execution.execution_id, endpoint=self.A2)
        self.registry.finish_attempt(first.id, "failed", error_kind="ssh_unreachable")
        failed = self.registry.get(execution.execution_id, project_id=self.project)
        assert failed is not None
        self.assertEqual(failed.status, "failed")
        second = self.begin(execution.execution_id, endpoint=self.A2)
        self.assertEqual(second.attempt_number, 2)
        attempts = self.registry.attempts(execution.execution_id, project_id=self.project)
        self.assertEqual(
            [(a.attempt_number, a.status, a.endpoint.host) for a in attempts],
            [(1, "failed", "login1.alpha.example"), (2, "submitting", "login2.alpha.example")],
        )
        self.assertEqual(attempts[0].error_kind, "ssh_unreachable")

    def test_full_lifecycle_records_slurm_ids_nodes_and_references(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        submitted = self.registry.record_submission(attempt.id, 4242, slurm_state="PENDING")
        self.assertEqual((submitted.status, submitted.slurm_job_id), ("submitted", 4242))
        self.assertIsNotNone(submitted.submitted_at)
        running = self.registry.record_running(attempt.id, ["gpu02", "gpu01", "gpu01"])
        self.assertEqual(running.nodes, ("gpu01", "gpu02"))
        done = self.registry.finish_attempt(
            attempt.id,
            "succeeded",
            slurm_state="COMPLETED",
            output_ref="/w/jobs/x/output.pkl",
            usage_ref="sacct:alpha:4242",
        )
        self.assertEqual(
            (done.status, done.slurm_state, done.output_ref, done.usage_ref),
            ("succeeded", "COMPLETED", "/w/jobs/x/output.pkl", "sacct:alpha:4242"),
        )
        closed = self.registry.get(execution.execution_id, project_id=self.project)
        assert closed is not None
        self.assertEqual(closed.status, "succeeded")
        self.assertIsNotNone(closed.finished_at)
        with self.assertRaises(ExecutionClosedError):
            self.begin(execution.execution_id)
        with self.assertRaises(InvalidTransitionError):
            self.registry.finish_attempt(attempt.id, "failed")
        with self.assertRaises(psycopg.errors.IntegrityConstraintViolation):
            self.conn.execute(
                "UPDATE execution_attempts SET status = 'running' WHERE id = %s", (attempt.id,)
            )

    def test_identity_fields_are_immutable(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.registry.record_submission(attempt.id, 7)
        for statement, params in (
            (
                "UPDATE execution_attempts SET platform_id = %s WHERE id = %s",
                (self.beta.id, attempt.id),
            ),
            ("UPDATE execution_attempts SET slurm_account = 'x' WHERE id = %s", (attempt.id,)),
            ("UPDATE execution_attempts SET unix_user = 'root' WHERE id = %s", (attempt.id,)),
            ("UPDATE execution_attempts SET login_node_host = 'h' WHERE id = %s", (attempt.id,)),
            ("UPDATE execution_attempts SET slurm_job_id = 8 WHERE id = %s", (attempt.id,)),
            ("DELETE FROM execution_attempts WHERE id = %s", (attempt.id,)),
            (
                "UPDATE executions SET project_id = %s WHERE execution_id = %s",
                (self.other_project, execution.execution_id),
            ),
            (
                "UPDATE executions SET owner_user_id = %s WHERE execution_id = %s",
                (self.other_user, execution.execution_id),
            ),
            ("DELETE FROM executions WHERE execution_id = %s", (execution.execution_id,)),
        ):
            with (
                self.subTest(statement=statement),
                self.assertRaises(psycopg.errors.IntegrityConstraintViolation),
            ):
                self.conn.execute(statement, params)

    def test_the_database_allows_only_one_live_attempt(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.conn.execute(
                "INSERT INTO execution_attempts (execution_id, attempt_number, platform_id, "
                "login_node_id, login_node_host, transport_mode, unix_user, "
                "slurm_account_id, slurm_account, slurm_account_origin"
                + CONTROLLER_PIN_COLUMNS
                + ") "
                "VALUES (%s, 2, %s, %s, 'h', 'A', 'alice', %s, 'proj', 'explicit'"
                + CONTROLLER_PIN_VALUES
                + ")",
                (
                    execution.execution_id,
                    self.alpha.id,
                    self.A1.node_id,
                    self.account_ids[self.alpha.id, "proj"],
                ),
            )
        self.assertEqual(len(self.registry.live_attempts()), 1)
        self.assertEqual(self.registry.live_attempts()[0].id, attempt.id)

    def test_concurrent_attempts_for_one_execution_start_one(self):
        execution, _ = self.register()
        results, errors = [], []
        barrier = threading.Barrier(3)

        def run():
            barrier.wait()
            try:
                results.append(self.begin(execution.execution_id))
            except AttemptInFlightError as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(results), len(errors)), (1, 2))

    def test_unknown_execution_and_attempt(self):
        with self.assertRaises(ExecutionNotFoundError):
            self.begin("0" * 32)
        with self.assertRaises(ExecutionNotFoundError):
            self.registry.record_submission(999999, 1)
        with self.assertRaises(ValueError):
            self.begin(
                self.register()[0].execution_id,
                principal=HPCPrincipal("alice", binding_id="b"),
            )
        with self.assertRaises(ValueError):
            self.begin(self.register()[0].execution_id, account="unregistered")


class RecoveryTests(_Base):
    def test_interrupted_before_any_sbatch_is_a_known_failure(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.assertEqual(attempt.sbatch_fence, "armed")
        self.conn.execute(
            "UPDATE execution_attempts SET updated_at = now() - interval '1 hour' WHERE id = %s",
            (attempt.id,),
        )
        [settled] = self.registry.mark_interrupted(timedelta(minutes=5))
        # The fence proves no sbatch was issued: no job can exist, nothing is held.
        self.assertEqual(
            (settled.status, settled.error_kind, settled.slurm_job_id),
            ("failed", "interrupted_before_sbatch", None),
        )
        self.assertIsNotNone(settled.finished_at)
        closed = self.registry.get(execution.execution_id, project_id=self.project)
        assert closed is not None
        self.assertEqual(closed.status, "failed")
        # The Controller that was still working on it may not sbatch any more.
        self.assertFalse(self.registry.pass_sbatch_fence(attempt.id))

    def test_worker_sbatch_time_is_recorded_once_and_only_for_the_worker(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.assertIsNone(self.worker_sbatch_at(attempt.id))
        # An environment build's fence is not the worker's.
        self.assertTrue(self.registry.pass_sbatch_fence(attempt.id))
        self.assertIsNone(self.worker_sbatch_at(attempt.id))
        self.assertTrue(self.registry.pass_sbatch_fence(attempt.id, worker=True))
        first = self.worker_sbatch_at(attempt.id)
        self.assertIsNotNone(first)
        self.assertTrue(self.registry.pass_sbatch_fence(attempt.id, worker=True))
        self.assertEqual(self.worker_sbatch_at(attempt.id), first)

    def worker_sbatch_at(self, attempt_id):
        current = self.registry.get_attempt(attempt_id)
        assert current is not None
        return current.worker_sbatch_at

    def test_interrupted_submissions_become_unknown_and_block_blind_retry(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        # A recent attempt may still be in progress on another Controller.
        self.assertEqual(self.registry.mark_interrupted(timedelta(minutes=5)), [])
        # Its sbatch may have run.
        self.assertTrue(self.registry.pass_sbatch_fence(attempt.id))
        self.conn.execute(
            "UPDATE execution_attempts SET updated_at = now() - interval '1 hour' WHERE id = %s",
            (attempt.id,),
        )
        self.db.close()
        restarted = ExecutionRegistry(self.open_database())
        [interrupted] = restarted.mark_interrupted(timedelta(minutes=5))
        self.assertEqual((interrupted.id, interrupted.status), (attempt.id, "unknown"))
        self.assertEqual(interrupted.error_kind, "controller_interrupted")
        # sbatch may have run: no new attempt until the unknown one is reconciled.
        with self.assertRaises(AttemptInFlightError):
            restarted.begin_attempt(
                execution.execution_id,
                endpoint=self.A2,
                principal=self.alice(),
                **self.account(self.A2),
                options={},
                authority=USER_OWNED,
            )
        # Reconciliation found the job after all.
        found = restarted.record_submission(attempt.id, 99)
        self.assertEqual(found.status, "submitted")
        self.assertEqual([a.id for a in restarted.live_attempts(self.alpha.id)], [attempt.id])
        self.assertEqual(restarted.live_attempts(self.beta.id), [])

    def test_mark_interrupted_needs_a_positive_age(self):
        with self.assertRaises(ValueError):
            self.registry.mark_interrupted(timedelta(0))


class PlatformNamespaceTests(_Base):
    def test_same_account_and_job_id_on_two_platforms_stay_distinct(self):
        a, _ = self.register()
        b, _ = self.register()
        on_alpha = self.begin(a.execution_id, account="shared")
        on_beta = self.begin(b.execution_id, self.B1, account="shared")
        self.registry.record_submission(on_alpha.id, 1000)
        self.registry.record_submission(on_beta.id, 1000)
        self.registry.record_running(on_alpha.id, ["node01"])
        self.registry.record_running(on_beta.id, ["node01"])
        alpha_job = self.registry.find_by_slurm_job(self.alpha.id, 1000, project_id=self.project)
        beta_job = self.registry.find_by_slurm_job(self.beta.id, 1000, project_id=self.project)
        assert alpha_job is not None and beta_job is not None
        self.assertEqual(
            (alpha_job.execution_id, beta_job.execution_id), (a.execution_id, b.execution_id)
        )
        self.assertIsNone(
            self.registry.find_by_slurm_job(uuid.uuid4(), 1000, project_id=self.project)
        )
        self.assertEqual(
            [
                x.id
                for x in self.registry.attempts_for_account(
                    self.alpha.id, "shared", project_id=self.project
                )
            ],
            [on_alpha.id],
        )
        self.assertEqual(
            [
                x.id
                for x in self.registry.attempts_for_account(
                    self.beta.id, "shared", project_id=self.project
                )
            ],
            [on_beta.id],
        )
        self.assertEqual(
            [
                x.id
                for x in self.registry.attempts_on_node(
                    self.alpha.id, "node01", project_id=self.project
                )
            ],
            [on_alpha.id],
        )
        self.assertEqual(
            [
                x.id
                for x in self.registry.attempts_on_node(
                    self.beta.id, "node01", project_id=self.project
                )
            ],
            [on_beta.id],
        )
        self.assertEqual(beta_job.endpoint, self.B1)

    def test_a_reused_slurm_job_id_finds_the_latest_attempt(self):
        old, _ = self.register()
        new, _ = self.register()
        first = self.begin(old.execution_id)
        self.registry.record_submission(first.id, 5)
        self.registry.finish_attempt(first.id, "succeeded")
        second = self.begin(new.execution_id)
        self.registry.record_submission(second.id, 5)
        found = self.registry.find_by_slurm_job(self.alpha.id, 5, project_id=self.project)
        assert found is not None
        self.assertEqual(found.id, second.id)


class PlatformCatalogTests(_Base):
    """Attempts are recorded only on endpoints the D07 catalog still approves."""

    def test_an_ungranted_platform_is_refused(self):
        execution, _ = self.register(project=self.other_project)
        with self.assertRaises(PlatformUnavailableError):
            self.begin(execution.execution_id)
        execution2, _ = self.register()
        self.platforms.revoke_project(self.beta.id, self.project, **OPS)
        with self.assertRaises(PlatformUnavailableError):
            self.begin(execution2.execution_id, self.B1)
        # Nothing was recorded and the execution can still start elsewhere.
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM execution_attempts").fetchone(), (0,)
        )
        self.assertEqual(self.begin(execution2.execution_id).attempt_number, 1)

    def test_a_disabled_platform_is_refused(self):
        execution, _ = self.register()
        self.platforms.set_status(self.beta.id, "disabled", **OPS)
        with self.assertRaises(PlatformUnavailableError):
            self.begin(execution.execution_id, self.B1)

    def test_an_endpoint_that_no_longer_matches_the_registry_is_refused(self):
        execution, _ = self.register()
        for endpoint in (
            replace(self.A1, host="evil.example"),
            replace(self.A2, port=22),
            replace(self.A2, host_key_pin_ref="SHA256:other"),
            replace(self.A1, mode="B", port=22, host_key_pin_ref=PIN),
            replace(self.B1, platform_id=self.alpha.id, platform_slug="alpha"),
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(EndpointNotApprovedError):
                self.begin(execution.execution_id, endpoint)
        self.platforms.update_login_node(self.A1.node_id, status="disabled", **OPS)
        with self.assertRaises(EndpointNotApprovedError):
            self.begin(execution.execution_id)

    def test_history_outlives_a_removed_login_node(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.registry.finish_attempt(attempt.id, "failed")
        self.platforms.remove_login_node(self.A1.node_id, **OPS)
        [kept] = self.registry.attempts(execution.execution_id, project_id=self.project)
        self.assertEqual(kept.endpoint, self.A1)


class AccountRegistryTests(_Base):
    """Attempts charge only D08 accounts linked to the Project for the mode."""

    def test_an_account_of_another_platform_or_unlinked_is_refused(self):
        execution, _ = self.register()
        alpha_shared = self.account_ids[self.alpha.id, "shared"]
        for fields in (
            # The beta "shared" account presented on an alpha endpoint.
            {
                **self.account(self.A1, "shared"),
                "slurm_account_id": self.account_ids[self.beta.id, "shared"],
            },
            # A name that disagrees with the registered account.
            {**self.account(self.A1, "shared"), "account": "proj"},
        ):
            with self.subTest(fields=fields), self.assertRaises(AccountNotPermittedError):
                self.begin(execution.execution_id, account_fields=fields)
        self.accounts.unlink_project(self.project, self.alpha.id, "shared", **OPS)
        with self.assertRaises(AccountNotPermittedError):
            self.begin(execution.execution_id, account="shared")
        self.assertEqual(alpha_shared, self.account_ids[self.alpha.id, "shared"])

    def test_an_account_not_permitted_for_the_mode_is_refused(self):
        execution, _ = self.register()
        self.accounts.link_project(self.project, self.alpha.id, "proj", modes=["B"], **OPS)
        with self.assertRaises(AccountNotPermittedError):
            self.begin(execution.execution_id)  # A1 is Mode A
        self.assertEqual(self.begin(execution.execution_id, self.A2).endpoint.mode, "B")

    def test_a_disabled_account_is_refused(self):
        execution, _ = self.register()
        self.accounts.update_account(self.alpha.id, "proj", status="disabled", **OPS)
        with self.assertRaises(AccountNotPermittedError):
            self.begin(execution.execution_id)

    def test_native_default_needs_mode_b_and_the_projects_permission(self):
        execution, _ = self.register()
        native = {
            "account": None,
            "slurm_account_id": None,
            "slurm_account_origin": "native_default",
        }
        with self.assertRaises(AccountNotPermittedError):
            self.begin(execution.execution_id, self.B1, account_fields=native)
        self.accounts.set_native_default(self.project, self.beta.id, True, **OPS)
        with self.assertRaises(AccountNotPermittedError):
            self.begin(execution.execution_id, self.A1, account_fields=native)
        attempt = self.begin(execution.execution_id, self.B1, account_fields=native)
        self.assertEqual(
            (attempt.slurm_account, attempt.slurm_account_id, attempt.slurm_account_origin),
            (None, None, "native_default"),
        )

    def test_the_database_keeps_the_account_on_the_attempts_platform(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.registry.finish_attempt(attempt.id, "failed")
        insert = (
            "INSERT INTO execution_attempts (execution_id, attempt_number, platform_id, "
            "login_node_id, login_node_host, transport_mode, unix_user, "
            "slurm_account_id, slurm_account, slurm_account_origin" + CONTROLLER_PIN_COLUMNS + ") "
            "VALUES (%s, 2, %s, %s, 'h', 'A', 'alice', %s, %s, 'explicit'"
            + CONTROLLER_PIN_VALUES
            + ")"
        )
        for account_id, name, error in (
            (
                self.account_ids[self.beta.id, "shared"],
                "shared",
                psycopg.errors.ForeignKeyViolation,
            ),
            (self.account_ids[self.alpha.id, "proj"], "shared", psycopg.errors.CheckViolation),
        ):
            with self.subTest(name=name), self.assertRaises(error):
                self.conn.execute(
                    insert,
                    (execution.execution_id, self.alpha.id, self.A1.node_id, account_id, name),
                )
        for column in ("slurm_account_id", "slurm_account_origin"):
            with (
                self.subTest(column=column),
                self.assertRaises(psycopg.errors.IntegrityConstraintViolation),
            ):
                self.conn.execute(
                    f"UPDATE execution_attempts SET {column} = NULL WHERE id = %s", (attempt.id,)
                )


class TenantScopeTests(_Base):
    """Platform-scoped lookups never return another Project's attempts."""

    def test_lookups_by_job_node_and_account_stay_in_their_project(self):
        self.platforms.grant_project(self.alpha.id, self.other_project, **OPS)
        self.accounts.link_project(self.other_project, self.alpha.id, "shared", modes=["A"], **OPS)
        mine, _ = self.register()
        theirs, _ = self.register(project=self.other_project)
        my_attempt = self.begin(mine.execution_id, account="shared")
        their_attempt = self.begin(theirs.execution_id, account="shared")
        # The same Platform, Slurm job ID, node and account in both Projects.
        for attempt in (my_attempt, their_attempt):
            self.registry.record_submission(attempt.id, 777)
            self.registry.record_running(attempt.id, ["cn01"])
        for project, expected in (
            (self.project, my_attempt.id),
            (self.other_project, their_attempt.id),
        ):
            with self.subTest(project=project):
                found = self.registry.find_by_slurm_job(self.alpha.id, 777, project_id=project)
                assert found is not None
                self.assertEqual(found.id, expected)
                self.assertEqual(
                    [
                        a.id
                        for a in self.registry.attempts_on_node(
                            self.alpha.id, "cn01", project_id=project
                        )
                    ],
                    [expected],
                )
                self.assertEqual(
                    [
                        a.id
                        for a in self.registry.attempts_for_account(
                            self.alpha.id, "shared", project_id=project
                        )
                    ],
                    [expected],
                )
        stranger = self.projects.create_project("r", created_by_user_id=self.owner).id
        self.assertIsNone(self.registry.find_by_slurm_job(self.alpha.id, 777, project_id=stranger))
        self.assertEqual(
            self.registry.attempts_on_node(self.alpha.id, "cn01", project_id=stranger), []
        )
        self.assertEqual(
            self.registry.attempts_for_account(self.alpha.id, "shared", project_id=stranger), []
        )
        self.assertEqual(self.registry.get(mine.execution_id, project_id=self.other_project), None)


class StatusListTests(PostgresTestCase):
    def test_the_status_lists_equal_the_checks_in_the_database(self):
        """Read from the catalog of a migrated database, so a later migration counts."""
        with connect(self.migrated_database()) as conn:
            for table, column, listed in (
                ("executions", "status", EXECUTION_STATUSES),
                ("execution_attempts", "status", ATTEMPT_STATUSES),
                ("attempt_environment_builds", "state", ENVIRONMENT_BUILD_STATES),
            ):
                with self.subTest(table=table):
                    # The checks on this column alone; the others tie it to a second one.
                    checks = conn.execute(
                        """
                        SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c
                        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attname = %s
                        WHERE c.contype = 'c' AND c.conrelid = %s::regclass
                            AND c.conkey = ARRAY[a.attnum]
                        """,
                        (column, table),
                    ).fetchall()
                    self.assertEqual(len(checks), 1, checks)
                    self.assertCountEqual(re.findall(r"'([^']*)'", checks[0][0]), listed)


class UpgradePathTests(PostgresTestCase):
    def test_upgrade_from_the_account_registry_keeps_records(self):
        """A populated database at 0012, then D08's 0013, upgrades to 0014."""
        url = self.database()
        labels = [m.label for m in load_migrations()]
        accounts_at = labels.index("0013_slurm_account_registry")
        registry_at = labels.index("0014_execution_registry")
        self.assertEqual(labels[accounts_at - 1], "0012_hpc_platform_catalog")
        self.assertEqual(registry_at, accounts_at + 1)
        migrations = load_migrations()
        with connect(url) as conn:
            upgrade(conn, migrations[:accounts_at])
        db = Database(load_database_config({"NEST_DATABASE_URL": url}))
        db.open()
        self.addCleanup(db.close)
        owner = IdentityStore(db).create_user(display_name="owner").id
        project = ProjectStore(db).create_project("p", created_by_user_id=owner).id
        platforms = PlatformStore(db)
        nano4 = platforms.create_platform("nano4", "Nano 4", **OPS)
        node = platforms.add_login_node(nano4.id, "ln01.example", transport_modes=["A"], **OPS)
        platforms.grant_project(nano4.id, project, **OPS)
        with connect(url) as conn:
            self.assertEqual(
                [m.label for m in upgrade(conn, migrations[: accounts_at + 1])],
                ["0013_slurm_account_registry"],
            )
        accounts = SlurmAccountStore(db)
        chem = accounts.register_account(nano4.id, "chem", **OPS)
        accounts.link_project(project, nano4.id, "chem", modes=["A"], **OPS)
        with connect(url) as conn:
            self.assertEqual(
                [m.label for m in upgrade(conn, migrations[: registry_at + 1])],
                ["0014_execution_registry"],
            )
            verify(conn, migrations[: registry_at + 1])
        # The Platform, grant and account written before 0014 are usable at once.
        registry = ExecutionRegistry(db)
        execution, _ = registry.register(project, owner, "batch", {})
        attempt = registry.begin_attempt(
            execution.execution_id,
            endpoint=endpoint_for(nano4, node, "A"),
            principal=ALICE,
            account="chem",
            slurm_account_id=chem.id,
            slurm_account_origin="project_default",
            options={},
        )
        self.assertEqual((attempt.platform_id, attempt.slurm_account_id), (nano4.id, chem.id))
        self.assertEqual(accounts.get_account(nano4.id, "chem"), chem)


class SlurmIdentityTests(_Base):
    """An attempt Slurm accepted always carries its Slurm job ID."""

    def test_accepted_states_need_a_job_id(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        # Through the registry: refused before any write.
        for call in (
            lambda: self.registry.record_running(attempt.id, ["cn01"]),
            lambda: self.registry.finish_attempt(attempt.id, "succeeded"),
        ):
            with self.assertRaises(InvalidTransitionError):
                call()
        # Directly in SQL: refused by the database, from 'submitting' and from an
        # unreconciled 'unknown' (the only states that may reach these).
        direct = (
            "UPDATE execution_attempts SET status = %s, "
            "finished_at = CASE WHEN %s = 'succeeded' THEN now() END WHERE id = %s"
        )
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute(direct, ("submitted", "submitted", attempt.id))
        unknown_execution, _ = self.register()
        unknown = self.begin(unknown_execution.execution_id)
        self.registry.finish_attempt(unknown.id, "unknown")
        for status in ("submitted", "running", "succeeded"):
            with (
                self.subTest(status=status),
                self.assertRaises(psycopg.errors.CheckViolation),
            ):
                self.conn.execute(direct, (status, status, unknown.id))
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute(
                "UPDATE execution_attempts SET slurm_job_id = 5 WHERE id = %s", (attempt.id,)
            )
        [unchanged] = self.registry.attempts(execution.execution_id, project_id=self.project)
        self.assertEqual((unchanged.status, unchanged.slurm_job_id), ("submitting", None))

    def test_pre_submission_outcomes_may_lack_a_job_id(self):
        for status in ("failed", "unknown"):
            with self.subTest(status=status):
                execution, _ = self.register()
                attempt = self.begin(execution.execution_id)
                done = self.registry.finish_attempt(attempt.id, status, error_kind="ssh")
                self.assertEqual(
                    (done.status, done.slurm_job_id, done.submitted_at), (status, None, None)
                )
        with self.subTest(status="cancelled"):
            execution, _ = self.register()
            attempt = self.begin(execution.execution_id)
            # A submitting attempt is cancelled only on request (migration 0023).
            with self.assertRaises(DatabaseError):
                self.registry.finish_attempt(attempt.id, "cancelled")
            result = self.registry.request_cancel(
                execution.execution_id, project_id=self.project, user_id=None
            )
            done = result.attempt
            assert done is not None
            self.assertEqual(
                (result.outcome, done.status, done.slurm_job_id, done.submitted_at),
                ("cancelled", "cancelled", None, None),
            )

    def test_reconciling_an_unknown_attempt_records_when_its_job_was_learned(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.registry.finish_attempt(attempt.id, "unknown")
        with self.assertRaises(InvalidTransitionError):
            self.registry.finish_attempt(attempt.id, "succeeded")
        done = self.registry.finish_attempt(attempt.id, "succeeded", slurm_job_id=42)
        self.assertEqual((done.status, done.slurm_job_id), ("succeeded", 42))
        self.assertIsNotNone(done.submitted_at)


class TerminalStateTests(_Base):
    """Every terminal path stamps `finished_at`, and a repeated final status is a no-op (#323)."""

    def finished(self, execution_id):
        execution = self.registry.get(execution_id, project_id=self.project)
        assert execution is not None
        [*_, attempt] = self.registry.attempts(execution_id, project_id=self.project)
        return execution, attempt

    def submitted(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.registry.record_submission(attempt.id, 4242, slurm_state="PENDING")
        return execution.execution_id, attempt.id

    def test_every_terminal_path_stamps_finished_at(self):
        def raised():
            eid, aid = self.submitted()
            self.registry.record_running(aid, ["gpu01"])
            self.registry.finish_attempt(
                aid, "failed", slurm_state="COMPLETED", error_kind="application_error"
            )
            return eid, "failed"

        def submission_failed():
            execution, _ = self.register()
            attempt = self.begin(execution.execution_id)
            self.registry.finish_attempt(attempt.id, "failed", error_kind="ssh_unreachable")
            return execution.execution_id, "failed"

        def timed_out():
            eid, aid = self.submitted()
            self.registry.finish_attempt(
                aid, "failed", slurm_state="TIMEOUT", error_kind="slurm_job_failed"
            )
            return eid, "failed"

        def cancelled_by_slurm():
            eid, aid = self.submitted()
            self.registry.finish_attempt(aid, "cancelled", slurm_state="CANCELLED")
            return eid, "cancelled"

        def cancelled_before_sbatch():
            execution, _ = self.register()
            self.begin(execution.execution_id)
            result = self.registry.request_cancel(
                execution.execution_id, project_id=self.project, user_id=self.owner
            )
            self.assertEqual(result.outcome, "cancelled")
            return execution.execution_id, "cancelled"

        def cancelled_after_build():
            execution, _ = self.register()
            attempt = self.begin(execution.execution_id)
            self.assertTrue(self.registry.pass_sbatch_fence(attempt.id))
            self.registry.request_cancel(
                execution.execution_id, project_id=self.project, user_id=self.owner
            )
            self.registry.cancel_before_sbatch(attempt.id, "cancelled after the build")
            return execution.execution_id, "cancelled"

        def interrupted_before_sbatch():
            execution, _ = self.register()
            attempt = self.begin(execution.execution_id)
            self.conn.execute(
                "UPDATE execution_attempts SET updated_at = now() - interval '1 hour' "
                "WHERE id = %s",
                (attempt.id,),
            )
            self.registry.mark_interrupted(timedelta(minutes=5))
            return execution.execution_id, "failed"

        def reconciled_not_submitted():
            execution, _ = self.register()
            attempt = self.begin(execution.execution_id)
            self.registry.finish_attempt(attempt.id, "unknown", error_kind="ssh_lost")
            self.registry.reconcile(attempt.id, evidence="squeue shows no job", not_submitted=True)
            return execution.execution_id, "failed"

        def succeeded():
            eid, aid = self.submitted()
            self.registry.finish_attempt(aid, "succeeded", slurm_state="COMPLETED")
            return eid, "succeeded"

        for path in (
            raised,
            submission_failed,
            timed_out,
            cancelled_by_slurm,
            cancelled_before_sbatch,
            cancelled_after_build,
            interrupted_before_sbatch,
            reconciled_not_submitted,
            succeeded,
        ):
            with self.subTest(path=path.__name__):
                eid, status = path()
                execution, attempt = self.finished(eid)
                self.assertEqual((execution.status, attempt.status), (status, status))
                self.assertIsNotNone(execution.finished_at)
                # Written in the attempt's own transaction, so the times agree.
                self.assertEqual(execution.finished_at, attempt.finished_at)

    def test_each_final_attempt_writes_one_bounded_remote_call_signal(self):
        # #114: the monitor's `remote_call` line, with a cause from fixed values only.
        def signals_of(action):
            with self.assertLogs("nest.signal", "INFO") as logs:
                logging.getLogger("nest.signal").info("marker")
                action()
            return [r.getMessage() for r in logs.records[1:]]

        _, aid = self.submitted()
        self.assertEqual(
            signals_of(
                lambda: self.registry.finish_attempt(
                    aid, "failed", slurm_state="COMPLETED", error_kind="remote_application_error"
                )
            ),
            ["signal remote_call outcome=failed cause=application"],
        )
        # Repeating the final status writes nothing more.
        with self.assertRaises(AlreadyFinalError):
            signals_of(lambda: self.registry.finish_attempt(aid, "failed"))

        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.registry.record_build_submitting(attempt.id, "a" * 64)
        self.registry.record_build_finished(attempt.id, succeeded=False, reason="uv sync failed")
        self.assertEqual(
            signals_of(
                lambda: self.registry.finish_attempt(
                    attempt.id, "failed", error_kind="slurm_job_failed"
                )
            ),
            ["signal remote_call outcome=failed cause=environment_build"],
        )

        _, aid = self.submitted()
        self.assertEqual(
            signals_of(
                lambda: self.registry.finish_attempt(
                    aid, "failed", slurm_state="TIMEOUT", error_kind="slurm_job_failed"
                )
            ),
            ["signal remote_call outcome=failed cause=platform"],
        )
        _, aid = self.submitted()
        self.assertEqual(
            signals_of(
                lambda: self.registry.finish_attempt(aid, "succeeded", slurm_state="COMPLETED")
            ),
            ["signal remote_call outcome=succeeded cause=none"],
        )

        execution, _ = self.register()
        self.begin(execution.execution_id)
        self.assertEqual(
            signals_of(
                lambda: self.registry.request_cancel(
                    execution.execution_id, project_id=self.project, user_id=self.owner
                )
            ),
            ["signal remote_call outcome=cancelled cause=none"],
        )

        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.conn.execute(
            "UPDATE execution_attempts SET updated_at = now() - interval '1 hour' WHERE id = %s",
            (attempt.id,),
        )
        self.assertEqual(
            signals_of(lambda: self.registry.mark_interrupted(timedelta(minutes=5))),
            ["signal remote_call outcome=failed cause=platform"],
        )
        # Not final yet: nothing is written.
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.assertEqual(
            signals_of(lambda: self.registry.finish_attempt(attempt.id, "unknown")), []
        )

    def test_a_retry_clears_finished_at_until_it_finishes(self):
        execution, _ = self.register()
        eid = execution.execution_id
        first = self.begin(eid)
        self.registry.finish_attempt(first.id, "failed", error_kind="ssh_unreachable")
        failed_at = self.finished(eid)[0].finished_at
        self.assertIsNotNone(failed_at)
        second = self.begin(eid, endpoint=self.A2)
        self.assertEqual(self.finished(eid)[0].status, "active")
        self.assertIsNone(self.finished(eid)[0].finished_at)
        self.registry.record_submission(second.id, 77)
        self.registry.finish_attempt(second.id, "succeeded", slurm_state="COMPLETED")
        execution, attempt = self.finished(eid)
        self.assertEqual(execution.status, "succeeded")
        self.assertEqual(execution.finished_at, attempt.finished_at)
        assert failed_at is not None and execution.finished_at is not None
        self.assertGreaterEqual(execution.finished_at, failed_at)

    def test_repeating_the_final_status_changes_nothing(self):
        cases: tuple[tuple[str, dict[str, Any]], ...] = (
            ("succeeded", {"slurm_state": "COMPLETED", "output_ref": "/w/out.pkl"}),
            ("failed", {"slurm_state": "COMPLETED", "error_kind": "application_error"}),
            ("cancelled", {"slurm_state": "CANCELLED"}),
        )
        for final, kwargs in cases:
            with self.subTest(final=final):
                eid, aid = self.submitted()
                self.registry.finish_attempt(aid, final, **kwargs)
                before = self.finished(eid)
                queued = self.conn.execute(
                    "SELECT count(*) FROM execution_attempt_accounting WHERE attempt_id = %s",
                    (aid,),
                ).fetchone()
                # The second path (a status sweep, say) reports the same outcome.
                with self.assertRaises(AlreadyFinalError):
                    self.registry.finish_attempt(
                        aid, final, slurm_state="COMPLETED", error_message="seen again"
                    )
                self.assertEqual(self.finished(eid), before)
                self.assertEqual(
                    self.conn.execute(
                        "SELECT count(*) FROM execution_attempt_accounting WHERE attempt_id = %s",
                        (aid,),
                    ).fetchone(),
                    queued,
                )

    def test_a_repeated_cancellation_before_sbatch_changes_nothing(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.assertTrue(self.registry.pass_sbatch_fence(attempt.id))
        self.registry.request_cancel(
            execution.execution_id, project_id=self.project, user_id=self.owner
        )
        self.registry.cancel_before_sbatch(attempt.id, "cancelled after the build")
        before = self.finished(execution.execution_id)
        with self.assertRaises(AlreadyFinalError):
            self.registry.cancel_before_sbatch(attempt.id, "seen again")
        self.assertEqual(self.finished(execution.execution_id), before)

    def test_a_conflicting_final_status_is_still_refused(self):
        eid, aid = self.submitted()
        self.registry.finish_attempt(aid, "succeeded", slurm_state="COMPLETED")
        before = self.finished(eid)
        for other in ("failed", "cancelled", "unknown"):
            with self.subTest(other=other):
                with self.assertRaises(InvalidTransitionError) as raised:
                    self.registry.finish_attempt(aid, other)
                self.assertNotIsInstance(raised.exception, AlreadyFinalError)
        self.assertEqual(self.finished(eid), before)

    def test_concurrent_settlements_of_one_outcome_write_once(self):
        eid, aid = self.submitted()
        barrier = threading.Barrier(4)
        written, repeated = [], []

        def settle():
            barrier.wait()
            try:
                written.append(
                    self.registry.finish_attempt(aid, "failed", error_kind="application_error")
                )
            except AlreadyFinalError as exc:
                repeated.append(exc)

        threads = [threading.Thread(target=settle) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(written), len(repeated)), (1, 3))
        execution, attempt = self.finished(eid)
        self.assertEqual(execution.finished_at, attempt.finished_at)
        self.assertEqual(attempt.finished_at, written[0].finished_at)

    def test_a_refused_admission_leaves_a_pending_execution_that_holds_nothing(self):
        """
        Registration commits before the attempt, so an attempt refused at admission
        (a limit, a revoked grant) leaves the execution `pending` with no attempt.
        It holds no reservation, never reached Slurm and has no `finished_at`; the
        same idempotency key admits it later, and the schema allows no other move.
        """
        execution, _ = self.register(key="refused-then-retried")
        eid = execution.execution_id
        with self.assertRaises(AccountNotPermittedError):
            # An account ID registered on another Platform than the endpoint's.
            self.begin(
                eid,
                account_fields={
                    **self.account(self.A1, "shared"),
                    "slurm_account_id": self.account_ids[self.beta.id, "shared"],
                },
            )
        self.assertEqual(self.registry.attempts(eid, project_id=self.project), [])
        pending = self.registry.get(eid, project_id=self.project)
        assert pending is not None
        self.assertEqual((pending.status, pending.finished_at), ("pending", None))
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM execution_reservations r "
                "JOIN execution_attempts a ON a.id = r.attempt_id WHERE a.execution_id = %s",
                (eid,),
            ).fetchone(),
            (0,),
        )
        for status in ("failed", "cancelled"):
            with self.subTest(status=status), self.assertRaises(psycopg.errors.IntegrityError):
                self.conn.execute(
                    "UPDATE executions SET status = %s, finished_at = now() "
                    "WHERE execution_id = %s",
                    (status, eid),
                )
        again, created = self.register(key="refused-then-retried")
        self.assertEqual((again.execution_id, created), (eid, False))
        self.assertEqual(self.begin(eid).attempt_number, 1)


class FailedFinishedAtUpgradeTests(_Base):
    """0039 backfills a failed execution's `finished_at` from its latest attempt."""

    UP_TO = "0038_environment_build_log_tail"

    def fail_at_0038(self, attempt_id, eid, hours_ago):
        # As the 0038 registry wrote it: the attempt finished, the execution not.
        with self.conn.transaction():
            self.conn.execute(
                "UPDATE execution_attempts SET status = 'failed', updated_at = now(), "
                "finished_at = now() - make_interval(hours => %s) WHERE id = %s",
                (hours_ago, attempt_id),
            )
            self.conn.execute(
                "UPDATE executions SET status = 'failed' WHERE execution_id = %s", (eid,)
            )

    def test_upgrade_backfills_failed_executions_from_their_latest_attempt(self):
        retried, _ = self.register()
        first = self.begin(retried.execution_id)
        self.fail_at_0038(first.id, retried.execution_id, 3)
        second = self.begin(retried.execution_id, endpoint=self.A2)
        self.fail_at_0038(second.id, retried.execution_id, 1)
        done, _ = self.register()
        ok = self.begin(done.execution_id)
        self.registry.record_submission(ok.id, 5)
        self.registry.finish_attempt(ok.id, "succeeded", slurm_state="COMPLETED")
        live, _ = self.register()
        self.begin(live.execution_id)
        never, _ = self.register()

        def rows():
            rows = self.conn.execute(
                "SELECT execution_id, status, finished_at, updated_at FROM executions"
            ).fetchall()
            return {row[0]: tuple(row[1:]) for row in rows}

        before = rows()
        self.assertIsNone(before[retried.execution_id][1])
        with connect(self.url) as conn:
            # Every later migration applies too; 0039 is the one under test.
            self.assertEqual(
                next(m.label for m in upgrade(conn)), "0039_failed_execution_finished_at"
            )
            verify(conn)
        after = rows()
        latest = self.registry.attempts(retried.execution_id, project_id=self.project)[-1]
        self.assertEqual(
            after[retried.execution_id],
            ("failed", latest.finished_at, before[retried.execution_id][2]),
        )
        for unchanged in (done, live, never):
            self.assertEqual(after[unchanged.execution_id], before[unchanged.execution_id])
        self.assertEqual(len(after), len(before))
        # The tightened check holds from now on.
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute(
                "UPDATE executions SET finished_at = NULL WHERE execution_id = %s",
                (retried.execution_id,),
            )


class ExecutionLifecycleTests(_Base):
    """The database keeps an execution's status consistent with its attempts."""

    def refused(self, statement, params):
        with self.assertRaises(psycopg.errors.IntegrityConstraintViolation):
            self.conn.execute(statement, params)

    def status(self, execution_id):
        execution = self.registry.get(execution_id, project_id=self.project)
        assert execution is not None
        return execution.status, execution.finished_at

    def test_premature_success_is_refused(self):
        execution, _ = self.register()
        eid = execution.execution_id
        mark = "UPDATE executions SET status = %s, finished_at = now() WHERE execution_id = %s"
        # No attempt yet.
        self.refused(mark, ("succeeded", eid))
        attempt = self.begin(eid)
        self.registry.record_submission(attempt.id, 1)
        # An attempt in flight, or one that failed, is not a success.
        self.refused(mark, ("succeeded", eid))
        self.refused(mark, ("cancelled", eid))
        self.registry.finish_attempt(attempt.id, "failed")
        self.refused(mark, ("succeeded", eid))
        self.assertEqual(self.status(eid)[0], "failed")
        # Inserting an execution that claims to be finished is refused too.
        self.refused(
            "INSERT INTO executions (execution_id, project_id, owner_user_id, kind, "
            "request_digest, requested_options, status, finished_at) "
            "VALUES (%s, %s, %s, 'batch', %s, '{}', 'succeeded', now())",
            ("f" * 32, self.project, self.owner, b"\0" * 32),
        )

    def test_a_finished_execution_cannot_be_reopened(self):
        for final in ("succeeded", "cancelled"):
            with self.subTest(final=final):
                execution, _ = self.register()
                eid = execution.execution_id
                attempt = self.begin(eid)
                self.registry.record_submission(attempt.id, 2)
                self.registry.finish_attempt(attempt.id, final)
                before = self.status(eid)
                for status in ("pending", "active", "failed"):
                    self.refused(
                        "UPDATE executions SET status = %s, finished_at = NULL "
                        "WHERE execution_id = %s",
                        (status, eid),
                    )
                self.refused(
                    "UPDATE executions SET finished_at = now() - interval '1 day' "
                    "WHERE execution_id = %s",
                    (eid,),
                )
                self.assertEqual(self.status(eid), before)

    def test_attempt_and_execution_cannot_drift_apart(self):
        execution, _ = self.register()
        eid = execution.execution_id
        attempt = self.begin(eid)
        # An active execution cannot be marked failed while its attempt is in flight.
        self.refused(
            "UPDATE executions SET status = 'failed', finished_at = now() WHERE execution_id = %s",
            (eid,),
        )
        # Nor can an attempt finish without its execution following.
        self.refused(
            "UPDATE execution_attempts SET status = 'failed', finished_at = now() WHERE id = %s",
            (attempt.id,),
        )
        self.assertEqual(self.status(eid)[0], "active")
        # The registry moves both together, and a retry reopens a failed one.
        self.registry.finish_attempt(attempt.id, "failed")
        status, finished_at = self.status(eid)
        self.assertEqual(status, "failed")
        self.assertIsNotNone(finished_at)
        self.assertEqual(self.begin(eid, self.A2).attempt_number, 2)
        self.assertEqual(self.status(eid), ("active", None))


class AbandonedAdmissionTests(_Base):
    """
    A `pending` execution with no attempt is settled `failed` once it is older than
    the grace period (#349); nothing else is touched and no row is deleted.
    """

    GRACE = timedelta(hours=24)

    def age(self, execution_id, hours):
        self.conn.execute(
            "UPDATE executions SET updated_at = now() - make_interval(hours => %s) "
            "WHERE execution_id = %s",
            (hours, execution_id),
        )

    def row(self, execution_id):
        return self.conn.execute(
            "SELECT status, error_kind, finished_at, updated_at FROM executions "
            "WHERE execution_id = %s",
            (execution_id,),
        ).fetchone()

    def count(self):
        row = self.conn.execute(
            "SELECT (SELECT count(*) FROM executions), (SELECT count(*) FROM execution_attempts)"
        ).fetchone()
        assert row is not None
        return tuple(row)

    def test_settled_after_the_grace_period(self):
        execution, _ = self.register(key="abandoned")
        eid = execution.execution_id
        self.age(eid, 25)
        [settled] = self.registry.settle_abandoned(self.GRACE)
        self.assertEqual(
            (settled.execution_id, settled.status, settled.error_kind),
            (eid, "failed", "admission_abandoned"),
        )
        self.assertIsNotNone(settled.finished_at)
        stored = self.registry.get(eid, project_id=self.project)
        self.assertEqual(stored, settled)
        self.assertEqual(self.registry.attempts(eid, project_id=self.project), [])
        # Audited by the 0042 trigger in the settling transaction.
        [event] = self.conn.execute(
            "SELECT outcome, interface, project_id, resource_type, reason, details "
            "FROM security_audit_events WHERE event = 'execution.settled' AND resource_id = %s",
            (eid,),
        ).fetchall()
        self.assertEqual(
            event[:5], ("succeeded", "database", self.project, "execution", "admission_abandoned")
        )
        self.assertEqual((event[5]["kind"], event[5]["grace_seconds"]), ("execution", 86400))

    def test_no_settlement_without_its_audit_record(self):
        execution, _ = self.register()
        eid = execution.execution_id
        self.age(eid, 48)
        # A failing audit write fails the whole settlement, which a later sweep retries.
        self.conn.execute(
            "CREATE FUNCTION test_refuse_audit() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'audit unavailable'; END $$"
        )
        self.conn.execute(
            "CREATE TRIGGER test_refuse_audit BEFORE INSERT ON security_audit_events "
            "FOR EACH ROW EXECUTE FUNCTION test_refuse_audit()"
        )
        with self.assertRaises(DatabaseError):
            self.registry.settle_abandoned(self.GRACE)
        self.assertEqual(self.row(eid)[:3], ("pending", None, None))
        self.conn.execute("DROP TRIGGER test_refuse_audit ON security_audit_events")
        [settled] = self.registry.settle_abandoned(self.GRACE)
        self.assertEqual(settled.execution_id, eid)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM security_audit_events "
                "WHERE event = 'execution.settled' AND resource_id = %s",
                (eid,),
            ).fetchone(),
            (1,),
        )

    def test_untouched_within_the_grace_period(self):
        fresh, _ = self.register()
        recent, _ = self.register()
        self.age(recent.execution_id, 23)
        before = {e: self.row(e) for e in (fresh.execution_id, recent.execution_id)}
        self.assertEqual(self.registry.settle_abandoned(self.GRACE), [])
        self.assertEqual({e: self.row(e) for e in before}, before)

    def test_untouched_with_an_attempt(self):
        active, _ = self.register()
        self.begin(active.execution_id)
        failed, _ = self.register()
        attempt = self.begin(failed.execution_id)
        self.registry.finish_attempt(attempt.id, "failed")
        for execution in (active, failed):
            self.age(execution.execution_id, 24 * 30)
        before = {e.execution_id: self.row(e.execution_id) for e in (active, failed)}
        self.assertEqual(self.registry.settle_abandoned(self.GRACE), [])
        self.assertEqual({e: self.row(e) for e in before}, before)

    def test_idempotent_across_sweeps_and_deletes_nothing(self):
        execution, _ = self.register()
        eid = execution.execution_id
        self.age(eid, 48)
        before = self.count()
        self.assertEqual(len(self.registry.settle_abandoned(self.GRACE)), 1)
        # Even once the settled row is past the grace period again.
        self.age(eid, 48)
        settled = self.row(eid)
        for _ in range(3):
            self.assertEqual(self.registry.settle_abandoned(self.GRACE), [])
        self.assertEqual(self.row(eid), settled)
        self.assertEqual(self.count(), before)

    def test_a_batch_settles_the_oldest_first(self):
        executions = [self.register()[0].execution_id for _ in range(3)]
        for hours, eid in zip((30, 50, 40), executions, strict=True):
            self.age(eid, hours)
        self.registry.ABANDON_BATCH = 2
        first = self.registry.settle_abandoned(self.GRACE)
        self.assertEqual(
            sorted(e.execution_id for e in first), sorted([executions[1], executions[2]])
        )
        [last] = self.registry.settle_abandoned(self.GRACE)
        self.assertEqual(last.execution_id, executions[0])

    def test_a_retry_starts_the_first_attempt_and_clears_the_kind(self):
        execution, _ = self.register(key="came-back")
        eid = execution.execution_id
        self.age(eid, 48)
        self.registry.settle_abandoned(self.GRACE)
        again, created = self.register(key="came-back")
        self.assertEqual((again.execution_id, again.status, created), (eid, "failed", False))
        self.assertEqual(self.begin(eid).attempt_number, 1)
        status, error_kind, finished_at, _ = self.row(eid)
        self.assertEqual((status, error_kind, finished_at), ("active", None, None))
        stored = self.registry.get(eid, project_id=self.project)
        assert stored is not None
        self.assertEqual(
            (stored.status, stored.error_kind, stored.finished_at), ("active", None, None)
        )
        # The revival is audited in the same transaction, once.
        events = self.conn.execute(
            "SELECT outcome, interface, project_id, resource_type, reason, details "
            "FROM security_audit_events WHERE event = 'execution.revived' AND resource_id = %s",
            (eid,),
        ).fetchall()
        self.assertEqual(len(events), 1)
        outcome, interface, project, resource_type, reason, details = events[0]
        self.assertEqual(
            (outcome, interface, project, resource_type, reason),
            ("succeeded", "database", self.project, "execution", "admission_abandoned"),
        )
        self.assertEqual(details["kind"], "execution")
        self.assertIn("settled_at", details)
        # An ordinary retry of a failed execution is not a revival.
        other, _ = self.register()
        failed = self.begin(other.execution_id)
        self.registry.finish_attempt(failed.id, "failed")
        self.begin(other.execution_id, endpoint=self.A2)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM security_audit_events WHERE event = 'execution.revived'"
            ).fetchone(),
            (1,),
        )

    def test_no_revival_without_its_audit_record(self):
        execution, _ = self.register(key="revive-audit")
        eid = execution.execution_id
        self.age(eid, 48)
        self.registry.settle_abandoned(self.GRACE)
        settled = self.row(eid)
        # A failing audit write fails the whole revival: no attempt, nothing changed.
        self.conn.execute(
            "CREATE FUNCTION test_refuse_audit() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'audit unavailable'; END $$"
        )
        self.conn.execute(
            "CREATE TRIGGER test_refuse_audit BEFORE INSERT ON security_audit_events "
            "FOR EACH ROW EXECUTE FUNCTION test_refuse_audit()"
        )
        with self.assertRaises(DatabaseError):
            self.begin(eid)
        self.assertEqual(self.row(eid), settled)
        self.assertEqual(self.registry.attempts(eid, project_id=self.project), [])
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM execution_reservations r JOIN execution_attempts a "
                "ON a.id = r.attempt_id WHERE a.execution_id = %s",
                (eid,),
            ).fetchone(),
            (0,),
        )
        self.conn.execute("DROP TRIGGER test_refuse_audit ON security_audit_events")
        # The retry that follows revives it, audited once.
        self.assertEqual(self.begin(eid).attempt_number, 1)
        self.assertEqual(self.row(eid)[:3], ("active", None, None))
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM security_audit_events "
                "WHERE event = 'execution.revived' AND resource_id = %s",
                (eid,),
            ).fetchone(),
            (1,),
        )

    def test_a_revived_execution_never_keeps_finished_at(self):
        execution, _ = self.register()
        eid = execution.execution_id
        self.age(eid, 48)
        self.registry.settle_abandoned(self.GRACE)
        # active with finished_at is refused (0039), so a writer must clear it.
        with self.assertRaises(psycopg.errors.IntegrityError), self.conn.transaction():
            self.conn.execute(
                "UPDATE executions SET status = 'active' WHERE execution_id = %s", (eid,)
            )
        self.assertEqual(self.row(eid)[:2], ("failed", "admission_abandoned"))

    def test_the_schema_allows_only_this_settlement(self):
        execution, _ = self.register()
        eid = execution.execution_id
        refused = psycopg.errors.IntegrityError
        # Not without the kind (as before 0042), nor any other kind or status.
        for status, kind in (
            ("failed", None),
            ("failed", "interrupted_before_sbatch"),
            ("cancelled", "admission_abandoned"),
            ("pending", "admission_abandoned"),
        ):
            with self.subTest(status=status, kind=kind), self.assertRaises(refused):
                self.conn.execute(
                    "UPDATE executions SET status = %s, error_kind = %s, "
                    "finished_at = CASE WHEN %s = 'pending' THEN NULL ELSE now() END "
                    "WHERE execution_id = %s",
                    (status, kind, status, eid),
                )
        # Not on an execution that has an attempt.
        other, _ = self.register()
        attempt = self.begin(other.execution_id)
        self.registry.finish_attempt(attempt.id, "failed")
        with self.assertRaises(refused):
            self.conn.execute(
                "UPDATE executions SET error_kind = 'admission_abandoned' WHERE execution_id = %s",
                (other.execution_id,),
            )
        self.assertEqual(self.row(eid)[:3], ("pending", None, None))

    def test_needs_a_positive_grace(self):
        with self.assertRaises(ValueError):
            self.registry.settle_abandoned(timedelta(0))


class AbandonedAdmissionConcurrencyTests(_Base):
    """The settle sweep and an admission recording the first attempt never both win."""

    def test_an_admission_in_progress_is_skipped_without_waiting(self):
        execution, _ = self.register()
        eid = execution.execution_id
        self.conn.execute(
            "UPDATE executions SET updated_at = now() - interval '2 days' WHERE execution_id = %s",
            (eid,),
        )
        with connect(self.url) as admitting, admitting.transaction():
            # As begin_attempt does before recording the attempt.
            admitting.execute(
                "SELECT status FROM executions WHERE execution_id = %s FOR UPDATE", (eid,)
            )
            self.assertEqual(self.registry.settle_abandoned(timedelta(hours=24)), [])
        # Once that admission gave up, the next sweep settles it.
        [settled] = self.registry.settle_abandoned(timedelta(hours=24))
        self.assertEqual(settled.execution_id, eid)

    def test_racing_admissions_and_sweeps_leave_consistent_records(self):
        count = 12
        eids = []
        for _ in range(count):
            execution, _ = self.register()
            eids.append(execution.execution_id)
        self.conn.execute(
            "UPDATE executions SET updated_at = now() - interval '2 days' "
            "WHERE execution_id = ANY(%s)",
            (eids,),
        )
        settled: list[str] = []
        admitted: list[str] = []
        errors: list[BaseException] = []
        start = threading.Barrier(count + 3)

        def sweep():
            start.wait()
            try:
                for _ in range(3):
                    settled.extend(
                        e.execution_id for e in self.registry.settle_abandoned(timedelta(hours=24))
                    )
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        def admit(eid):
            start.wait()
            try:
                admitted.append(self.begin(eid).execution_id)
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        threads = [threading.Thread(target=sweep) for _ in range(3)]
        threads += [threading.Thread(target=admit, args=(eid,)) for eid in eids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        # Every admission recorded its attempt (a settled execution is retried), and
        # no execution was settled twice.
        self.assertEqual(sorted(admitted), sorted(eids))
        self.assertEqual(len(settled), len(set(settled)))
        for eid in eids:
            with self.subTest(eid=eid):
                execution = self.registry.get(eid, project_id=self.project)
                assert execution is not None
                [attempt] = self.registry.attempts(eid, project_id=self.project)
                self.assertEqual(
                    (execution.status, execution.error_kind, execution.finished_at),
                    ("active", None, None),
                )
                self.assertEqual(attempt.attempt_number, 1)
        revived = [
            row[0]
            for row in self.conn.execute(
                "SELECT resource_id FROM security_audit_events WHERE event = 'execution.revived'"
            ).fetchall()
        ]
        # Every execution the sweep settled before its admission won is revived, once,
        # and audited as settled once.
        self.assertEqual(sorted(revived), sorted(settled))
        audited = [
            row[0]
            for row in self.conn.execute(
                "SELECT resource_id FROM security_audit_events WHERE event = 'execution.settled'"
            ).fetchall()
        ]
        self.assertEqual(sorted(audited), sorted(settled))


class AbandonedAdmissionUpgradeTests(_Base):
    """0042 changes no existing row: pending executions are settled only by the sweep."""

    UP_TO = "0041_attempt_worker_sbatch_at"

    def test_upgrade_changes_no_row(self):
        stale, _ = self.register()
        live, _ = self.register()
        self.begin(live.execution_id)
        self.conn.execute(
            "UPDATE executions SET updated_at = now() - interval '14 days' "
            "WHERE execution_id = ANY(%s)",
            ([stale.execution_id, live.execution_id],),
        )
        query = "SELECT execution_id, status, finished_at, updated_at FROM executions ORDER BY 1"
        before = self.conn.execute(query).fetchall()
        with connect(self.url) as conn:
            self.assertEqual(next(m.label for m in upgrade(conn)), "0042_abandoned_admission")
            verify(conn)
        self.assertEqual(self.conn.execute(query).fetchall(), before)
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) FROM executions WHERE error_kind IS NOT NULL"
            ).fetchone(),
            (0,),
        )
        [settled] = self.registry.settle_abandoned(timedelta(hours=24))
        self.assertEqual(settled.execution_id, stale.execution_id)


class InterconnectReportTests(_Base):
    """0056 stores a bounded, validated interconnect report once per attempt."""

    def finished_attempt(self, key=None):
        execution, _ = self.register(key=key)
        attempt = self.begin(execution.execution_id)
        self.registry.record_submission(attempt.id, 4242)
        self.registry.finish_attempt(attempt.id, "succeeded", slurm_state="COMPLETED")
        return execution, attempt

    def test_attempt_report_is_unset_until_recorded(self):
        _execution, attempt = self.finished_attempt()
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None
        self.assertIsNone(loaded.interconnect)
        [loaded] = self.registry.attempts(attempt.execution_id, project_id=self.project)
        self.assertIsNone(loaded.interconnect)
        row = self.conn.execute(
            "SELECT interconnect_report, interconnect_status, interconnect_reason, "
            "interconnect_node_count, interconnect_recorded_at "
            "FROM execution_attempts WHERE id = %s",
            (attempt.id,),
        ).fetchone()
        self.assertEqual(row, (None, None, None, None, None))

    def test_record_interconnect_normalizes_and_persists_the_report_once(self):
        _execution, attempt = self.finished_attempt()
        raw = _interconnect_report(finished_at="2026-01-02T03:04:06+00:00")
        before = datetime.now(UTC).replace(microsecond=0)
        self.assertTrue(self.registry.record_interconnect(attempt.id, json.dumps(raw)))
        after = datetime.now(UTC).replace(microsecond=0)
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None and loaded.interconnect is not None
        report = loaded.interconnect
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["reason"], interconnect.REASON_PHRASES["all_passed"])
        self.assertEqual(report["reason_code"], "all_passed")
        self.assertEqual(report["node_count"], 1)
        recorded_at = datetime.fromisoformat(report["recorded_at"])
        self.assertGreaterEqual(recorded_at, before)
        self.assertLessEqual(recorded_at, after)
        self.assertNotEqual(report["recorded_at"], "2026-01-02T03:04:06+00:00")
        self.assertEqual(report["nodes"][0]["gpu"]["models"], ["NVIDIA H100 80GB HBM3"])
        self.assertEqual(report["nodes"][0]["reason"], interconnect.REASON_PHRASES["all_passed"])
        self.assertEqual(report["nodes"][0]["reason_code"], "all_passed")
        self.assertEqual(report["nodes"][0]["nccl_env"], ["NCCL_DEBUG"])
        # The raw free-form worker text was never stored.
        self.assertNotIn("free-form", json.dumps(report))
        [listed] = self.registry.attempts(attempt.execution_id, project_id=self.project)
        self.assertEqual(listed.interconnect, report)
        row = self.conn.execute(
            "SELECT interconnect_status, interconnect_reason, interconnect_node_count, "
            "interconnect_recorded_at, interconnect_report ->> 'status', "
            "interconnect_report ->> 'recorded_at' "
            "FROM execution_attempts WHERE id = %s",
            (attempt.id,),
        ).fetchone()
        assert row is not None
        self.assertEqual(
            row[:4],
            (
                "PASS",
                interconnect.REASON_PHRASES["all_passed"],
                1,
                row[3],
            ),
        )
        self.assertEqual(row[3].isoformat(), report["recorded_at"])
        self.assertEqual(row[4], "PASS")
        self.assertEqual(row[5], report["recorded_at"])
        # A late or repeated report changes nothing, even if it is different.
        self.assertFalse(
            self.registry.record_interconnect(attempt.id, _interconnect_report("WARN"))
        )
        again = self.registry.get_attempt(attempt.id)
        assert again is not None
        self.assertEqual(again.interconnect, report)

    def test_record_interconnect_drops_untrusted_text_without_changing_the_result(self):
        _execution, attempt = self.finished_attempt()
        raw = _interconnect_report("PASS")
        nodes = raw["nodes"][0]
        raw.update(
            mode="/home/alice/private/runtime.sif",
            platform_id="NCCL_DEBUG=INFO",
            slurm_job_id="nvidia-smi: GPU lost",
            image_sha256="/home/alice/private/runtime.sif",
            started_at="NCCL_DEBUG=INFO",
            finished_at="nvidia-smi: GPU lost",
            recorded_at="/home/alice/private/runtime.sif",
        )
        nodes.update(
            started_at="NCCL_DEBUG=INFO",
            finished_at="nvidia-smi: GPU lost",
            devices=["/home/alice/private/runtime.sif"],
            hcas=[
                {
                    "name": "NCCL_DEBUG=INFO",
                    "ports": [
                        {
                            "port": "/home/alice/private/runtime.sif",
                            "state": "nvidia-smi: GPU lost",
                            "link_layer": "NCCL_DEBUG=INFO",
                            "rate": "/home/alice/private/runtime.sif",
                        }
                    ],
                }
            ],
            nccl_env={"NCCL_DEBUG": "CANARY-NCCL-VALUE", "/CANARY-NCCL": "x"},
        )
        nodes["verbs"]["devices"] = ["nvidia-smi: GPU lost"]
        nodes["gpu"].update(
            visible=["/home/alice/private/runtime.sif"],
            driver="NCCL_DEBUG=INFO",
            cuda="nvidia-smi: GPU lost",
            models=["/home/alice/private/runtime.sif", "NVIDIA H100 80GB HBM3"],
            names=["NCCL_DEBUG=INFO"],
        )
        nodes["libraries"] = {
            "libnccl.so.2": {"loaded": True, "version": "/home/alice/private/runtime.sif"},
            "libibverbs.so.1": {
                "loaded": True,
                "providers": ["NCCL_DEBUG=INFO"],
            },
            "/home/alice/private/runtime.sif": {"loaded": True},
        }
        nodes["checks"]["nvidia-smi: GPU lost"] = "PASS"
        nodes["checks"]["ecc"] = "NCCL_DEBUG=INFO"
        self.assertTrue(self.registry.record_interconnect(attempt.id, json.dumps(raw)))
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None and loaded.interconnect is not None
        report = loaded.interconnect
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["reason"], interconnect.REASON_PHRASES["all_passed"])
        self.assertEqual(report["reason_code"], "all_passed")
        self.assertEqual(report["nodes"][0]["status"], "PASS")
        self.assertEqual(report["nodes"][0]["reason_code"], "all_passed")
        self.assertEqual(report["nodes"][0]["gpu"]["models"], ["NVIDIA H100 80GB HBM3"])
        self.assertEqual(report["nodes"][0]["nccl_env"], ["NCCL_DEBUG"])
        self.assertGreater(report["dropped_values"], 0)
        row = self.conn.execute(
            "SELECT interconnect_status, interconnect_reason, interconnect_report::text "
            "FROM execution_attempts WHERE id = %s",
            (attempt.id,),
        ).fetchone()
        assert row is not None
        self.assertEqual(row[:2], ("PASS", interconnect.REASON_PHRASES["all_passed"]))
        stored_text = row[2]
        for canary in (
            "/home/alice/private/runtime.sif",
            "NCCL_DEBUG=INFO",
            "nvidia-smi: GPU lost",
            "CANARY-NCCL-VALUE",
            "/CANARY-NCCL",
        ):
            self.assertNotIn(canary, stored_text)
            self.assertNotIn(canary, json.dumps(report))
        [listed] = self.registry.attempts(attempt.execution_id, project_id=self.project)
        self.assertEqual(listed.interconnect, report)

    def test_record_interconnect_revalidates_and_leaves_invalid_reports_unset(self):
        _execution, attempt = self.finished_attempt()
        with self.assertRaises(interconnect.InvalidInterconnectReport):
            self.registry.record_interconnect(attempt.id, b"{not json")
        with self.assertRaises(interconnect.InvalidInterconnectReport):
            self.registry.record_interconnect(
                attempt.id, _interconnect_report() | {"status": "GREAT"}
            )
        with self.assertRaises(interconnect.InvalidInterconnectReport):
            self.registry.record_interconnect(
                attempt.id, b" " * (interconnect.MAX_REPORT_BYTES + 1)
            )
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None
        self.assertIsNone(loaded.interconnect)
        # Recording a missing attempt is a no-op, not an error.
        self.assertFalse(self.registry.record_interconnect(999999999, _interconnect_report()))

    def test_record_interconnect_accepts_a_skipped_report(self):
        _execution, attempt = self.finished_attempt()
        self.assertTrue(
            self.registry.record_interconnect(attempt.id, _interconnect_report("SKIPPED"))
        )
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None and loaded.interconnect is not None
        self.assertEqual(loaded.interconnect["status"], "SKIPPED")
        self.assertEqual(
            loaded.interconnect["reason"], interconnect.REASON_PHRASES["skipped_cpu_only"]
        )
        self.assertEqual(loaded.interconnect["reason_code"], "skipped_cpu_only")
        self.assertEqual(loaded.interconnect["node_count"], 0)
        self.assertEqual(loaded.interconnect["nodes"], [])

    def test_interconnect_results_lists_newest_first_for_one_platform(self):
        times = [
            ("2026-01-02T03:04:05+00:00", "PASS"),
            ("2026-01-02T03:04:07+00:00", "WARN"),
            ("2026-01-02T03:04:06+00:00", "SKIPPED"),
        ]
        attempts = []
        for recorded_at, status in times:
            _execution, attempt = self.finished_attempt()
            raw = _interconnect_report(status, finished_at="2000-01-01T00:00:00+00:00")
            reason_code = raw.get("reason_code") or "skipped_cpu_only"
            phrase = interconnect.REASON_PHRASES[reason_code]
            self.sql_record(
                attempt.id,
                report=raw,
                status=status,
                reason=phrase,
                node_count=0 if status == "SKIPPED" else 1,
                recorded_at=recorded_at,
            )
            attempts.append((attempt, status, recorded_at, reason_code))
        # A report on another Platform is never included.
        other_execution, _ = self.register(key="other-platform")
        other_attempt = self.begin(other_execution.execution_id, endpoint=self.B1, account="shared")
        self.registry.record_submission(other_attempt.id, 5151)
        self.registry.finish_attempt(other_attempt.id, "succeeded", slurm_state="COMPLETED")
        self.sql_record(
            other_attempt.id,
            report=_interconnect_report("PASS"),
            status="PASS",
            reason=interconnect.REASON_PHRASES["all_passed"],
            node_count=1,
            recorded_at="2026-01-02T03:04:09+00:00",
        )
        # Project names survive deletion; results keep the Project name for history.
        self.projects.delete_project(self.project, actor_user_id=self.owner)
        results = self.registry.interconnect_results(self.alpha.id)
        self.assertEqual(len(results), 3)
        self.assertEqual(
            [result.recorded_at.isoformat() for result in results],
            [
                "2026-01-02T03:04:07+00:00",
                "2026-01-02T03:04:06+00:00",
                "2026-01-02T03:04:05+00:00",
            ],
        )
        by_attempt = {result.attempt_id: result for result in results}
        for attempt, status, recorded_at, reason_code in attempts:
            result = by_attempt[attempt.id]
            self.assertEqual(result.execution_id, attempt.execution_id)
            self.assertEqual(result.project_id, self.project)
            self.assertEqual(result.project_name, "p")
            self.assertEqual(result.attempt, 1)
            self.assertEqual(result.status, status)
            self.assertEqual(result.node_count, 0 if status == "SKIPPED" else 1)
            self.assertEqual(result.reason_code, reason_code)
            self.assertEqual(result.recorded_at.isoformat(), recorded_at)
        self.assertEqual(
            [
                result.status
                for result in self.registry.interconnect_results(self.alpha.id, limit=2)
            ],
            ["WARN", "SKIPPED"],
        )
        self.assertEqual(
            [
                result.status
                for result in self.registry.interconnect_results(self.alpha.id, limit=1)
            ],
            ["WARN"],
        )
        [beta] = self.registry.interconnect_results(self.beta.id)
        self.assertEqual((beta.attempt_id, beta.status), (other_attempt.id, "PASS"))

    def test_record_interconnect_ignores_worker_timestamps_for_collection_time(self):
        _execution, forged = self.finished_attempt()
        raw = _interconnect_report(finished_at="9999-12-31T23:59:59+00:00")
        raw["recorded_at"] = "9999-12-31T23:59:59+00:00"
        before = datetime.now(UTC).replace(microsecond=0)
        self.assertTrue(self.registry.record_interconnect(forged.id, raw))
        after = datetime.now(UTC).replace(microsecond=0)
        loaded = self.registry.get_attempt(forged.id)
        assert loaded is not None and loaded.interconnect is not None
        recorded_at = datetime.fromisoformat(loaded.interconnect["recorded_at"])
        self.assertGreaterEqual(recorded_at, before)
        self.assertLessEqual(recorded_at, after)
        self.assertNotEqual(loaded.interconnect["recorded_at"], "9999-12-31T23:59:59+00:00")
        row = self.conn.execute(
            "SELECT interconnect_recorded_at FROM execution_attempts WHERE id = %s",
            (forged.id,),
        ).fetchone()
        assert row is not None
        self.assertEqual(row[0].isoformat(), loaded.interconnect["recorded_at"])
        self.assertNotEqual(row[0].year, 9999)
        # The admin list orders by the Controller's collection time, not the
        # forged worker timestamp: a report recorded later is listed first even
        # when its worker clock says it happened years earlier.
        _execution, later = self.finished_attempt()
        raw_later = _interconnect_report("WARN", finished_at="2000-01-01T00:00:00+00:00")
        self.sql_record(
            later.id,
            report=raw_later,
            status="WARN",
            reason=interconnect.REASON_PHRASES["ecc_uncorrected"],
            node_count=1,
            recorded_at="2099-01-01T00:00:00+00:00",
        )
        results = self.registry.interconnect_results(self.alpha.id)
        self.assertEqual([result.attempt_id for result in results], [later.id, forged.id])
        self.assertEqual(
            [result.recorded_at.isoformat() for result in results],
            ["2099-01-01T00:00:00+00:00", loaded.interconnect["recorded_at"]],
        )

    def test_interconnect_results_returns_the_constant_phrase_for_a_legacy_stored_phrase(self):
        _execution, attempt = self.finished_attempt()
        phrase = interconnect.REASON_PHRASES["all_passed"]
        legacy = _interconnect_report("PASS")
        for part in (legacy, legacy["nodes"][0]):
            part.pop("reason_code")
            part["reason"] = phrase
        self.sql_record(
            attempt.id,
            report=legacy,
            status="PASS",
            reason=phrase,
            node_count=1,
        )
        [result] = self.registry.interconnect_results(self.alpha.id)
        self.assertEqual((result.status, result.reason_code), ("PASS", "all_passed"))
        # The execution detail API derives the same code and constant phrase.
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None and loaded.interconnect is not None
        self.assertEqual(
            (loaded.interconnect["reason"], loaded.interconnect["reason_code"]),
            (phrase, "all_passed"),
        )
        # A phrase without a known closed code is not exposed as an admin reason.
        _execution, unknown = self.finished_attempt()
        self.sql_record(
            unknown.id,
            report={"status": "PASS", "node_count": 1},
            status="PASS",
            reason="not a constant phrase",
            node_count=1,
        )
        by_id = {
            result.attempt_id: result
            for result in self.registry.interconnect_results(self.alpha.id)
        }
        self.assertIsNone(by_id[unknown.id].reason_code)

    def test_loading_an_attempt_sanitizes_legacy_reports_and_fills_reason_codes(self):
        _execution, attempt = self.finished_attempt()
        legacy = _interconnect_report("WARN")
        legacy["image"] = "/CANARY/IMAGE/path.sif"
        node = legacy["nodes"][0]
        node["hostname"] = "CANARY-HOST"
        node["interfaces"] = ["CANARY-IFACE"]
        node["nvlink"]["topology"] = ["CANARY-TOPO"]
        node["nccl_env"] = {"NCCL_DEBUG": "CANARY-VALUE", "NCCL_IB_HCA": "CANARY-HCA"}
        node.pop("reason_code")
        legacy.pop("reason_code")
        legacy["reason"] = interconnect.REASON_PHRASES["ecc_uncorrected"]
        node["reason"] = interconnect.REASON_PHRASES["ecc_uncorrected"]
        self.sql_record(
            attempt.id,
            report=legacy,
            status="WARN",
            reason=interconnect.REASON_PHRASES["ecc_uncorrected"],
            node_count=1,
        )
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None and loaded.interconnect is not None
        report = loaded.interconnect
        serialized = json.dumps(report)
        for canary in ("CANARY", "hostname", "interfaces", "topology", '"image"'):
            self.assertNotIn(canary, serialized)
        self.assertEqual(report["reason"], interconnect.REASON_PHRASES["ecc_uncorrected"])
        self.assertEqual(report["reason_code"], "ecc_uncorrected")
        self.assertEqual(report["nodes"][0]["reason_code"], "ecc_uncorrected")
        self.assertEqual(report["nodes"][0]["nccl_env"], ["NCCL_DEBUG", "NCCL_IB_HCA"])
        [listed] = self.registry.attempts(attempt.execution_id, project_id=self.project)
        self.assertEqual(listed.interconnect, report)

    def test_interconnect_results_rejects_invalid_limits(self):
        for limit in (0, -1, 101, True, "10", 1.5):
            invalid: Any = limit
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.registry.interconnect_results(self.alpha.id, limit=invalid)

    def sql_record(
        self,
        attempt_id,
        *,
        report: Any,
        status: str,
        reason="x",
        node_count=1,
        recorded_at="2026-01-02T03:04:06+00:00",
    ):
        self.conn.execute(
            "UPDATE execution_attempts SET interconnect_report = %s::jsonb, "
            "interconnect_status = %s, interconnect_reason = %s, "
            "interconnect_node_count = %s, interconnect_recorded_at = %s WHERE id = %s",
            (json.dumps(report), status, reason, node_count, recorded_at, attempt_id),
        )

    def test_database_constraints_require_complete_consistent_results(self):
        _execution, partial = self.finished_attempt()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute(
                "UPDATE execution_attempts SET interconnect_status = 'PASS' WHERE id = %s",
                (partial.id,),
            )
        _execution, shape = self.finished_attempt()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql_record(
                shape.id,
                report=[],
                status="PASS",
                node_count=1,
            )
        _execution, status = self.finished_attempt()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql_record(
                status.id,
                report={"status": "WARN", "node_count": 1},
                status="PASS",
            )
        _execution, nodes = self.finished_attempt()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql_record(
                nodes.id,
                report={"status": "PASS", "node_count": 2},
                status="PASS",
                node_count=1,
            )
        _execution, skipped = self.finished_attempt()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql_record(
                skipped.id,
                report={"status": "SKIPPED", "node_count": 1},
                status="SKIPPED",
                node_count=1,
            )
        _execution, oversized = self.finished_attempt()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.sql_record(
                oversized.id,
                report={"status": "PASS", "node_count": 1, "pad": "x" * (2 * 1024 * 1024)},
                status="PASS",
            )

    def test_recorded_interconnect_result_is_immutable(self):
        _execution, attempt = self.finished_attempt()
        raw = _interconnect_report()
        self.assertTrue(self.registry.record_interconnect(attempt.id, raw))
        for sql in (
            "UPDATE execution_attempts SET interconnect_status = 'WARN' WHERE id = %s",
            "UPDATE execution_attempts SET interconnect_reason = 'other' WHERE id = %s",
            "UPDATE execution_attempts SET interconnect_node_count = 2 WHERE id = %s",
            "UPDATE execution_attempts SET interconnect_recorded_at = now() WHERE id = %s",
            "UPDATE execution_attempts SET interconnect_report = '{}'::jsonb WHERE id = %s",
            "UPDATE execution_attempts SET interconnect_report = NULL WHERE id = %s",
        ):
            with (
                self.subTest(sql=sql),
                self.assertRaises(psycopg.errors.CheckViolation) as caught,
            ):
                self.conn.execute(sql, (attempt.id,))
            self.assertEqual(caught.exception.sqlstate, "23514")
            assert caught.exception.diag is not None
            self.assertEqual(
                caught.exception.diag.constraint_name,
                "execution_attempts_interconnect_immutable",
            )
        # Other columns stay writable once the report is stored.
        self.conn.execute(
            "UPDATE execution_attempts SET updated_at = now() WHERE id = %s", (attempt.id,)
        )
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None and loaded.interconnect is not None
        self.assertEqual(loaded.interconnect["status"], "PASS")


class InterconnectUpgradeTests(_Base):
    """0056 is additive: old attempts stay unset and are never backfilled."""

    UP_TO = "0055_ended_session_cleanup"

    def test_upgrade_adds_nullable_columns_without_changing_existing_rows(self):
        execution, _ = self.register()
        attempt = self.begin(execution.execution_id)
        self.registry.record_submission(attempt.id, 4242)
        self.registry.finish_attempt(attempt.id, "succeeded", slurm_state="COMPLETED")
        query = "SELECT id, execution_id, status, slurm_job_id, updated_at FROM execution_attempts ORDER BY id"
        before = self.conn.execute(query).fetchall()
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None
        self.assertIsNone(loaded.interconnect)
        with connect(self.url) as conn:
            self.assertEqual(next(m.label for m in upgrade(conn)), "0056_attempt_interconnect")
            verify(conn)
        self.assertEqual(self.conn.execute(query).fetchall(), before)
        row = self.conn.execute(
            "SELECT interconnect_report, interconnect_status, interconnect_reason, "
            "interconnect_node_count, interconnect_recorded_at "
            "FROM execution_attempts WHERE id = %s",
            (attempt.id,),
        ).fetchone()
        self.assertEqual(row, (None, None, None, None, None))
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None
        self.assertIsNone(loaded.interconnect)
        self.assertEqual(self.registry.interconnect_results(self.alpha.id), [])
        # Only new results are recorded, after the upgrade.
        self.assertTrue(self.registry.record_interconnect(attempt.id, _interconnect_report()))
        loaded = self.registry.get_attempt(attempt.id)
        assert loaded is not None and loaded.interconnect is not None
        self.assertEqual(loaded.interconnect["status"], "PASS")
