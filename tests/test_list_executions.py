"""Listing a Project's executions with their stage (`ListExecutions`).

Served like `test_detached.py`: the real gRPC `ExecutionService` with session
authentication, `RegistryAdmission` and a `DetachedRunner`, against a real
PostgreSQL and the `FakeHpc` login node. A listing reads the registry only, so the
tests check that it asks Slurm nothing, lists exactly what `GetExecution` lets the
caller read, and reports a stage only from the attempt's durable records.
"""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import cloudpickle
import grpc
from psycopg import connect
from test_detached import _DetachedBase
from test_registry_admission import browser
from test_service_execution import OPS, _ServiceBase

from nest.admission import RegistryAdmission
from nest.backends.slurm import SlurmBackend
from nest.db.accounting import AttemptAccounting
from nest.detached import attempt_statuses, execution_status, preparation_stage
from nest.proto import execution_pb2


class _ListBase(_DetachedBase):
    def answer(self, token=None, project=None, **fields):
        return self.stub.ListExecutions(
            execution_pb2.ListExecutionsRequest(**fields),
            timeout=30,
            metadata=self.metadata(token, project),
        )

    def listing(self, token=None, project=None, **fields):
        return self.answer(token, project, **fields).executions

    def ids(self, rows) -> list[str]:
        return [row.status.execution_id for row in rows]

    def owned_by(self, row) -> tuple[str, str, str]:
        return (row.owner_kind, row.owner_user_id, row.owner_name)

    def slurm_queries(self) -> int:
        return len(self.hpc.calls("squeue")) + len(self.hpc.calls("sacct"))


class ListingTests(_ListBase):
    def test_every_member_lists_the_projects_executions_newest_first(self):
        self.hpc.hold_jobs("RUNNING")
        first = self.submit_detached()
        self.idle()
        second = self.submit_detached(token=self.token(self.owner))
        self.idle()
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        for token in (self.token_member, self.token(viewer, scope="projects:read")):
            rows = self.listing(token=token)
            self.assertEqual(self.ids(rows), [second.execution_id, first.execution_id])
        newest, oldest = self.listing(token=self.token(viewer, scope="projects:read"))
        self.assertEqual((newest.owner_user_id, newest.owner_name), (str(self.owner), "owner"))
        self.assertEqual(
            (oldest.owner_kind, oldest.owner_user_id, oldest.owner_name),
            ("user", str(self.member), "member"),
        )
        self.assertEqual(
            (oldest.kind, oldest.gpu, oldest.nodes, oldest.stage), ("execution", 0, 0, "")
        )
        self.assertEqual(oldest.status.platform, "nano")
        self.assertNotEqual(oldest.status.slurm_job_id, 0)

    def test_owners_show_only_to_sessions_that_may_list_members(self):
        self.submit_detached()
        self.idle()
        # jobs:run reads runs but not the member list: the owner stays anonymous.
        [row] = self.listing()
        self.assertEqual(self.owned_by(row), ("", "", ""))
        reader = self.token(self.owner, scope="projects:read")
        [row] = self.listing(token=reader)
        self.assertEqual(self.owned_by(row), ("user", str(self.member), "member"))
        # A former member is no longer named, as the member list no longer names them.
        self.projects.remove_member(browser(self.owner), self.project, self.member)
        [row] = self.listing(token=reader)
        self.assertEqual(self.owned_by(row), ("user", "", ""))

    def test_a_deleted_owner_is_not_named(self):
        self.submit_detached()
        self.idle()
        # A deleted User keeps a membership row; the listing still names nobody.
        self.identities.delete_user(self.member)
        [row] = self.listing(token=self.token(self.owner, scope="projects:read"))
        self.assertEqual(self.owned_by(row), ("user", "", ""))

    def test_a_listing_reads_the_registry_and_never_asks_slurm(self):
        self.hpc.hold_jobs("RUNNING")
        status = self.submit_detached()
        self.idle()
        asked = self.slurm_queries()
        [row] = self.listing()
        # Recorded at sbatch; only a status read asks Slurm and records RUNNING.
        self.assertEqual((row.status.state, row.status.evidence), ("QUEUED", "recorded"))
        self.assertFalse(row.status.exit_code_known)
        self.assertEqual(self.slurm_queries(), asked)
        self.assertEqual(self.get(status.execution_id).state, "RUNNING")
        [row] = self.listing()
        self.assertEqual(row.status.state, "RUNNING")

    def test_outsiders_never_see_the_project(self):
        self.submit_detached()
        self.idle()
        refused = self.refused(lambda: self.listing(token=self.token_outsider))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        # Their own Project lists nothing of it.
        self.assertEqual(list(self.listing(token=self.token_outsider, project=self.other)), [])
        unknown = self.refused(lambda: self.listing(project=uuid.uuid4()))
        self.assertEqual(unknown.code(), grpc.StatusCode.NOT_FOUND)

    def test_states_limit_and_created_after_filter_the_list(self):
        self.hpc.hold_jobs("RUNNING")
        older = self.submit_detached()
        self.idle()
        self.get(older.execution_id)  # Records RUNNING.
        between = datetime.now(UTC)
        newer = self.submit_detached()
        self.idle()
        self.assertEqual(self.ids(self.listing(states=["RUNNING"])), [older.execution_id])
        self.assertEqual(
            self.ids(self.listing(states=["QUEUED", "RUNNING"])), self.ids(self.listing())
        )
        self.assertEqual(list(self.listing(states=["SUCCEEDED"])), [])
        self.assertEqual(self.ids(self.listing(limit=1)), [newer.execution_id])
        self.assertEqual(self.answer(limit=2).next_page_token, "")
        before = self.listing(created_before=self.listing()[0].status.created_at)
        self.assertEqual(self.ids(before), [older.execution_id])
        later = self.listing(created_after=between.isoformat())
        self.assertEqual(self.ids(later), [newer.execution_id])
        future = (between + timedelta(days=1)).isoformat()
        self.assertEqual(list(self.listing(created_after=future)), [])

    def test_invalid_requests_are_refused(self):
        cases = {
            "unknown state": {"states": ["DONE"]},
            "limit too large": {"limit": 201},
            "negative limit": {"limit": -1},
            "not a time": {"created_after": "yesterday"},
            "no offset": {"created_after": "2026-12-08T12:00:00"},
            "upper bound not a time": {"created_before": "tomorrow"},
            "page token not base64": {"page_token": "yesterday"},
            "page token of something else": {"page_token": "eWVzdGVyZGF5IGFiYw=="},
        }
        for name, fields in cases.items():
            with self.subTest(name):
                refused = self.refused(lambda fields=fields: self.listing(**fields))
                self.assertEqual(refused.code(), grpc.StatusCode.INVALID_ARGUMENT)
                # The caller's value is never echoed back.
                for value in ("DONE", "yesterday"):
                    self.assertNotIn(value, refused.details())
        no_project = self.refused(
            lambda: self.stub.ListExecutions(
                execution_pb2.ListExecutionsRequest(),
                timeout=30,
                metadata=[("authorization", f"Bearer {self.token_member}")],
            )
        )
        self.assertEqual(no_project.code(), grpc.StatusCode.INVALID_ARGUMENT)

    def test_pages_neither_skip_nor_repeat_executions_created_at_one_instant(self):
        submitted = []
        for _ in range(5):
            submitted.append(self.submit_detached().execution_id)
            self.idle()
        # Creation times are not unique: three executions share one, across a page.
        self.sql("ALTER TABLE executions DISABLE TRIGGER executions_identity_immutable")
        self.sql(
            "UPDATE executions SET created_at = %s WHERE execution_id = ANY(%s)",
            datetime.now(UTC),
            submitted[1:4],
        )
        self.sql("ALTER TABLE executions ENABLE TRIGGER executions_identity_immutable")
        paged, token = [], ""
        for _ in range(len(submitted)):
            answer = self.answer(limit=2, page_token=token)
            paged += self.ids(answer.executions)
            token = answer.next_page_token
            if not token:
                break
        self.assertEqual(token, "")
        self.assertEqual(paged, self.ids(self.listing()))
        self.assertEqual(sorted(paged), sorted(submitted))

    def test_a_listing_that_reads_too_long_is_cut_off(self):
        self.submit_detached()
        self.idle()
        # A lock held elsewhere stalls the read past its 10 seconds.
        with connect(self.url) as holder:
            holder.execute("LOCK TABLE executions IN ACCESS EXCLUSIVE MODE")
            refused = self.refused(lambda: self.listing())
        self.assertEqual(refused.code(), grpc.StatusCode.DEADLINE_EXCEEDED)
        self.assertIn("created_after", refused.details())
        self.assertEqual(len(self.listing()), 1)

    def test_a_viewer_lists_executions_but_never_reads_their_output(self):
        # A listing makes every ID findable; results and logs are sensitive
        # artifacts, so a viewer still reads none of them.
        self.submit_detached()
        self.idle()
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        token = self.token(viewer, scope="projects:read")
        [row] = self.listing(token=token)
        self.assertEqual(row.owner_user_id, str(self.member))
        execution_id = row.status.execution_id
        self.assertEqual(self.get(execution_id, token=token).state, "SUCCEEDED")
        reads = {
            "result": lambda: self.result(execution_id, token=token),
            "log": lambda: self.stub.GetExecutionLog(
                execution_pb2.ExecutionLogRequest(execution_id=execution_id),
                timeout=30,
                metadata=self.metadata(token),
            ),
        }
        for name, read in reads.items():
            with self.subTest(name):
                refused = self.refused(read)
                self.assertEqual(refused.code(), grpc.StatusCode.PERMISSION_DENIED)
        # The owner of the execution still reads it.
        self.assertEqual(cloudpickle.loads(self.result(execution_id).result), 42)

    def test_unadmitted_and_other_platform_executions_are_not_listed(self):
        # Registered, but admission never recorded an attempt: nothing was reserved.
        self.registry.register(self.project, self.member, "execution", {"gpu": 0, "cpu": 0})
        self.assertEqual(list(self.listing()), [])
        self.submit_detached()
        self.idle()
        self.assertEqual(len(self.listing()), 1)
        elsewhere = self.registry.list_latest(self.project, platform_id=uuid.uuid4(), limit=10)
        self.assertEqual(elsewhere, [])


class StageTests(_ListBase):
    def test_the_stage_follows_the_attempts_durable_records(self):
        status = self.submit_detached()
        self.idle()
        [attempt] = self.registry.attempts(status.execution_id, project_id=self.project)
        cases = {
            ("execution", "submitting", None, "armed"): "preparing",
            ("execution", "submitting", None, "passed"): "environment_build",
            ("execution", "submitting", 4, "passed"): "staging",
            ("execution", "submitting", 4, "armed"): "staging",
            ("batch", "submitting", None, "armed"): "preparing",
            ("batch", "submitting", None, "passed"): "submitting",
            # Recorded before the fence existed: nothing is known, nothing is guessed.
            ("execution", "submitting", None, None): "",
            ("batch", "submitting", None, None): "",
            ("execution", "submitted", 4, "passed"): "",
            ("execution", "running", 4, "passed"): "",
            ("execution", "unknown", None, "passed"): "",
            ("execution", "failed", None, "armed"): "",
        }
        for (kind, state, protocol, fence), expected in cases.items():
            with self.subTest(kind=kind, state=state, protocol=protocol, fence=fence):
                seen = replace(attempt, status=state, worker_protocol=protocol, sbatch_fence=fence)
                self.assertEqual(preparation_stage(kind, seen), expected)

    def test_a_preparing_execution_is_listed_with_its_stage(self):
        pinned = self.gate(RegistryAdmission, "pin_worker_protocol")
        submitted = self.gate(SlurmBackend, "submit")
        status = self.submit_detached()
        self.assertTrue(pinned.reached.wait(30))
        [row] = self.listing()
        self.assertEqual((row.status.state, row.stage), ("PREPARING", "preparing"))
        # GetExecution reports the same stage, for the SDK's progress (#289).
        seen = self.get(status.execution_id)
        self.assertEqual((seen.state, seen.stage), ("PREPARING", "preparing"))
        pinned.release.set()
        self.assertTrue(submitted.reached.wait(30))
        [row] = self.listing()
        self.assertEqual((row.status.state, row.stage), ("PREPARING", "staging"))
        self.assertEqual(self.get(status.execution_id).stage, "staging")
        submitted.release.set()
        self.idle()
        [row] = self.listing()
        self.assertEqual(row.status.execution_id, status.execution_id)
        self.assertEqual(row.stage, "")
        self.assertEqual(self.get(status.execution_id).stage, "")
        self.assertEqual(self.ids(self.listing(states=["PREPARING"])), [])

    def test_get_execution_sends_stage_and_accounting_side_by_side(self):
        # Fields 22 (#271) and 23 (#289) on one answer, each decoded as itself.
        status = self.submit_detached()
        self.idle()
        [attempt] = self.registry.attempts(status.execution_id, project_id=self.project)
        execution = self.registry.get(status.execution_id, project_id=self.project)
        assert execution is not None
        accounting = AttemptAccounting(
            status="recorded", enqueued_at=datetime.now(UTC), slurm_state="COMPLETED"
        )
        preparing = replace(attempt, status="submitting", worker_protocol=4, sbatch_fence="passed")
        sent = execution_status(execution, preparing, "recorded", accounting=accounting)
        seen = execution_pb2.ExecutionStatus.FromString(sent.SerializeToString())
        self.assertEqual(seen.stage, "staging")
        self.assertEqual(
            (seen.accounting.status, seen.accounting.slurm_state), ("recorded", "COMPLETED")
        )

    def test_states_map_to_attempt_statuses(self):
        self.assertEqual(attempt_statuses(["PREPARING"]), ["submitting"])
        self.assertEqual(attempt_statuses(["QUEUED", "RUNNING"]), ["submitted", "running"])
        self.assertEqual(attempt_statuses([]), [])
        with self.assertRaises(ValueError):
            attempt_statuses(["queued"])


class ServiceListingTests(_ServiceBase):
    def log(self, execution_id, token=None):
        return self.stub.GetExecutionLog(
            execution_pb2.ExecutionLogRequest(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(token),
        )

    def listing(self, token=None, project=None):
        return self.stub.ListExecutions(
            execution_pb2.ListExecutionsRequest(),
            timeout=30,
            metadata=self.metadata(token, project),
        ).executions

    def test_a_service_principal_lists_only_what_it_submitted(self):
        own = self.submit_ci()
        self.idle()
        members = self.submit_detached()
        self.idle()
        [row] = self.listing(token=self.svc)
        self.assertEqual(row.status.execution_id, own.execution_id)
        self.assertEqual((row.owner_kind, row.owner_user_id, row.owner_name), ("service", "", ""))
        # A member sees both.
        listed = {r.status.execution_id for r in self.listing()}
        self.assertEqual(listed, {own.execution_id, members.execution_id})
        # Nor may it read the member's by ID, its output included.
        for call in (self.get, self.result, self.log):
            with self.subTest(rpc=call.__name__):
                refused = self.refused(lambda call=call: call(members.execution_id, token=self.svc))
                self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)

    def test_without_run_read_the_project_is_not_found(self):
        self.submit_ci()
        self.idle()
        refused = self.refused(lambda: self.listing(token=self.svc, project=self.other))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        self.principals.revoke_grant(self.grant.id, **OPS)
        self.principals.grant(
            self.principal.id, self.project, ["run.submit"], platform_id=self.platform_id, **OPS
        )
        refused = self.refused(lambda: self.listing(token=self.svc))
        self.assertEqual(refused.code(), grpc.StatusCode.NOT_FOUND)
        refusals = [(r["outcome"], r["reason"]) for r in self.audit_rows("run.read")]
        self.assertEqual(refusals, [("denied", "capability")] * 2)
