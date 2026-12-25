"""Searching a Project's runs through `ListExecutions` (#491).

Served like `test_list_executions.py`: the real gRPC `ExecutionService` with
session authentication, `RegistryAdmission` and a `DetachedRunner`, against a real
PostgreSQL and the `FakeHpc` login node. A search narrows the listing and never
widens it: it reads Nest's own records only, so it asks Slurm nothing.
"""

import base64
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import mock

import cloudpickle
import grpc
from test_call_partition import _PartitionMixin
from test_list_executions import _ListBase
from test_registry_admission import browser
from test_service_execution import _ServiceBase

from nest.admission import RegistryAdmission
from nest.db import ExecutionRegistry
from nest.db.executions import ListingTimeoutError
from nest.detached import execution_summary
from nest.errors import REQUEST_FEATURES
from nest.proto import execution_pb2

INVALID_ARGUMENT = grpc.StatusCode.INVALID_ARGUMENT
MODULE = "searched"
"""The module of every call a test makes here, as the Controller records it."""


class _SearchBase(_ListBase):
    def make_run(
        self,
        name="train_step",
        *,
        partition="",
        job_name="",
        token=None,
        project=None,
        **extra,
    ):
        """
        A finished run submitted through `SubmitExecution` as `token`, whose call
        is recorded as `searched.<name>` and whose Slurm job name is `job_name`.
        """
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})),
            partition=partition,
            job_name=job_name,
            function=execution_pb2.FunctionName(module=MODULE, qualname=name),
        )
        status = self.stub.SubmitExecution(
            request,
            timeout=30,
            metadata=self.metadata(
                token, project, x_nest_idempotency_key=uuid.uuid4().hex, **extra
            ),
        )
        self.idle()
        # The registry records the outcome only once a status read asked Slurm.
        final = self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=status.execution_id),
            timeout=30,
            metadata=self.metadata(token, project),
        )
        self.assertEqual(final.state, "SUCCEEDED")
        return status.execution_id

    def slurm_job_ids(self, token=None) -> dict[str, int]:
        """Every listed run's Execution ID by its Slurm job ID."""
        return {
            row.status.execution_id: row.status.slurm_job_id
            for row in self.listing(token=token)
            if row.status.slurm_job_id
        }

    def unused_job_id(self) -> int:
        return max(self.slurm_job_ids().values()) + 1

    def refusal(self, code, call) -> grpc.Call:
        """The status of a refused call, which must have ended with `code`."""
        error = super().refused(call)
        self.assertEqual(error.code(), code)
        return error

    def all_pages(self, **fields) -> list[str]:
        """Every run a listing answers with `limit=1`, one page at a time, in order."""
        ids, token = [], ""
        while True:
            answer = self.answer(limit=1, page_token=token, **fields)
            ids += self.ids(answer.executions)
            token = answer.next_page_token
            if not token:
                return ids

    def legacy_token(self, execution_id) -> str:
        """A `next_page_token` from before #491: a creation time and an Execution ID."""
        execution = self.registry.get(execution_id, project_id=self.project)
        assert execution is not None
        text = f"{execution.created_at.isoformat()} {execution_id}"
        return base64.urlsafe_b64encode(text.encode()).decode()


class SearchListingTests(_SearchBase):
    def test_the_controller_lists_the_run_search_capability(self):
        features = self.stub.GetCapabilities(
            execution_pb2.CapabilitiesRequest(), timeout=30, metadata=self.metadata()
        ).features
        self.assertIn("execution_search", features)
        self.assertEqual(
            REQUEST_FEATURES["execution_search"],
            ("run search filters", "a Nest Controller with run search"),
        )

    def test_a_query_finds_a_run_by_job_id_execution_id_or_name(self):
        wanted = self.make_run("train_step", job_name="alpha")
        other = self.make_run("score_model", job_name="beta")
        job = self.slurm_job_ids()[wanted]
        self.assertNotEqual(job, 0)
        lookups = {
            "Slurm job ID": (str(job), [wanted]),
            "Execution ID prefix, either case": (wanted[:8].upper(), [wanted]),
            "full Execution ID": (wanted, [wanted]),
            "function name": ("TRAIN_S", [wanted]),
            "Slurm job name": ("beta", [other]),
            "nothing matches": ("nowhere", []),
        }
        for what, (query, expected) in lookups.items():
            with self.subTest(what=what):
                self.assertEqual(self.ids(self.listing(query=query)), expected)
        # Blank is no filter; a query's wildcards are literal.
        self.assertEqual(len(self.listing(query="   ")), 2)
        self.assertEqual(self.ids(self.listing(query="lph")), [wanted])
        self.assertEqual(list(self.listing(query="a%")), [])

    def test_each_search_filter_narrows_the_listing_and_they_combine(self):
        named = self.make_run("train_step", job_name="alpha")
        other = self.make_run("score_model", job_name="beta")
        job = self.slurm_job_ids()[named]
        cases = {
            "Slurm job ID": ({"slurm_job_id": job}, [named]),
            "free text by job name": ({"query": "beta"}, [other]),
            "name": ({"name": "ALPH"}, [named]),
            "function's name": ({"name": "SCORE"}, [other]),
            "a job ID no run had": ({"slurm_job_id": self.unused_job_id()}, []),
            "a name no run has": ({"name": "neither"}, []),
        }
        for what, (fields, expected) in cases.items():
            with self.subTest(what=what):
                self.assertEqual(self.ids(self.listing(**fields)), expected)
        # Every filter is combined with the others and with the states by AND:
        # each one alone keeps the other run out, all of them admit the one.
        combined = {"slurm_job_id": job, "name": "ph", "query": "alpha", "states": ["SUCCEEDED"]}
        self.assertEqual(self.ids(self.listing(**combined)), [named])
        for alone in (
            {"slurm_job_id": self.slurm_job_ids()[other]},
            {"name": "beta"},
            {"query": "beta"},
            {"states": ["FAILED"]},
        ):
            with self.subTest(alone=alone):
                self.assertEqual(list(self.listing(**{**combined, **alone})), [])
        # ...and with the time bounds.
        between = datetime.now(UTC)
        self.make_run("unlisted_work")
        bounds = {
            "created_after": between.isoformat(),
            "created_before": (between + timedelta(days=1)).isoformat(),
        }
        latest = self.ids(self.listing(query="unlisted"))
        self.assertEqual(len(latest), 1)
        self.assertEqual(self.ids(self.listing(query="unlisted", **bounds)), latest)
        self.assertEqual(
            list(self.listing(query="alpha", created_after=bounds["created_after"])), []
        )
        self.assertEqual(
            self.ids(self.listing(query="alpha", created_before=bounds["created_after"])), [named]
        )

    def test_matched_attempt_names_the_attempt_whose_job_id_was_searched(self):
        wanted = self.make_run("train_step")
        job = self.slurm_job_ids()[wanted]
        for fields in ({"slurm_job_id": job}, {"query": str(job)}):
            with self.subTest(fields=fields):
                [row] = self.listing(**fields)
                self.assertEqual((row.status.execution_id, row.matched_attempt), (wanted, 1))
        # No job ID was searched: none is reported.
        for fields in ({}, {"name": "train"}, {"query": "train"}, {"slurm_job_id": 0}):
            with self.subTest(fields=fields):
                [row] = self.listing(**fields)
                self.assertEqual((row.status.execution_id, row.matched_attempt), (wanted, 0))
        # The status shows the latest attempt; the row says which attempt matched.
        [listed] = self.registry.list_latest(self.project, platform_id=self.platform_id, limit=10)
        retried = replace(
            listed, attempt=replace(listed.attempt, attempt_number=3), matched_attempt=2
        )
        summary = execution_summary(retried, owners_visible=True, output=True)
        self.assertEqual((summary.status.attempt, summary.matched_attempt), (3, 2))

    def test_a_page_token_is_honored_only_with_the_filters_that_produced_it(self):
        older = self.make_run("train_step", job_name="one-run")
        newer = self.make_run("score_model", job_name="two-runs")
        newest = self.make_run("unlisted_work", job_name="other")
        # Without a search filter a token lists the rest whatever the states or
        # the time bounds, as before #491.
        token = self.answer(limit=1).next_page_token
        self.assertEqual(self.ids(self.answer(limit=1).executions), [newest])
        for fields in (
            {},
            {"states": ["SUCCEEDED"]},
            {"created_after": "2026-01-01T00:00:00+00:00"},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(
                    self.ids(self.listing(limit=1, page_token=token, **fields)), [newer]
                )
        # It is refused once a search filter is added.
        for added in (
            {"query": "run"},
            {"name": "run"},
            {"slurm_job_id": self.slurm_job_ids()[newer]},
            {"submitter": str(self.member)},
        ):
            with self.subTest(added=added):
                self.refusal(
                    INVALID_ARGUMENT,
                    lambda added=added: self.listing(page_token=token, **added),
                )
        # A searched listing's token is refused without its filter, with another
        # one, and with changed states or time bounds.
        searched = self.answer(limit=1, name="run").next_page_token
        self.assertEqual(self.ids(self.answer(limit=1, name="run").executions), [newer])
        for fields in (
            {},
            {"name": "other"},
            {"name": "run", "states": ["SUCCEEDED"]},
            {"name": "run", "created_after": "2026-01-01T00:00:00+00:00"},
        ):
            with self.subTest(fields=fields):
                self.refusal(
                    INVALID_ARGUMENT,
                    lambda fields=fields: self.listing(page_token=searched, **fields),
                )
        # With the filters it was made for, it lists what follows that page.
        self.assertEqual(self.ids(self.listing(limit=1, page_token=searched, name="run")), [older])
        self.assertEqual(self.answer(limit=1, page_token=searched, name="run").next_page_token, "")

    def test_an_old_two_field_page_token_still_lists_the_rest(self):
        older = self.make_run("train_step")
        newer = self.make_run("score_model")
        self.assertEqual(self.ids(self.listing()), [newer, older])
        legacy = self.legacy_token(newer)
        self.assertEqual(self.ids(self.listing(page_token=legacy)), [older])
        # No token from before #491 could have been made for a search.
        for fields in ({"query": "train"}, {"name": "train"}, {"submitter": str(self.member)}):
            with self.subTest(fields=fields):
                self.refusal(
                    INVALID_ARGUMENT,
                    lambda fields=fields: self.listing(page_token=legacy, **fields),
                )

    def test_another_projects_run_is_as_absent_as_one_that_does_not_exist(self):
        theirs = self.make_run(
            "outsider_only",
            job_name="shared-name",
            token=self.token_outsider,
            project=self.other,
        )
        mine = self.make_run("train_step", job_name="shared-name")
        rows = self.listing(token=self.token_outsider, project=self.other)
        jobs = {row.status.execution_id: row.status.slurm_job_id for row in rows}
        job = jobs[theirs]
        # A job ID no run has on this Platform, which counts them all up from 1000.
        unused = max([*jobs.values(), *self.slurm_job_ids().values()]) + 1
        absent = {
            "job ID": ({"slurm_job_id": job}, {"slurm_job_id": unused}),
            "query by job ID": ({"query": str(job)}, {"query": str(unused)}),
            "Execution ID": ({"query": theirs}, {"query": "0" * 32}),
            "Execution ID prefix": ({"query": theirs[:8]}, {"query": "0" * 8}),
            "recorded call name": ({"name": "outsider_only"}, {"name": "nowhere"}),
            "query by name": ({"query": "outsider"}, {"query": "nowhere"}),
        }
        # The outsider finds their own run by each value: they are the right ones.
        for fields, _ in absent.values():
            with self.subTest(own=fields):
                self.assertEqual(
                    self.ids(self.listing(token=self.token_outsider, project=self.other, **fields)),
                    [theirs],
                )
        admin = self.identities.create_user(display_name="admin").id
        self.projects.add_member(browser(self.owner), self.project, admin, "admin")
        viewer = self.identities.create_user(display_name="viewer").id
        self.projects.add_member(browser(self.owner), self.project, viewer, "viewer")
        sessions = {
            "owner": self.token(self.owner),
            "admin": self.token(admin),
            "member": self.token_member,
            "viewer": self.token(viewer),
        }
        for role, token in sessions.items():
            with self.subTest(role=role):
                self.assertEqual(self.ids(self.listing(token=token)), [mine])
                for what, (present, missing) in absent.items():
                    with self.subTest(what=what):
                        found, not_found = (
                            self.answer(token=token, **present),
                            self.answer(token=token, **missing),
                        )
                        self.assertEqual(
                            (self.ids(found.executions), found.next_page_token),
                            (self.ids(not_found.executions), not_found.next_page_token),
                        )
                        self.assertEqual(list(found.executions), [])
                # A name this Project's run shares with the other Project's is no leak.
                self.assertEqual(self.ids(self.listing(token=token, name="shared-name")), [mine])

    def test_a_session_that_may_not_list_members_searches_its_own_runs_only(self):
        mine = self.make_run("train_step")  # the member's session, scope jobs:run
        theirs = self.make_run("score_model", token=self.token(self.owner))
        # Own User ID, in either case: IDs are compared as UUIDs.
        self.assertEqual(self.ids(self.listing(submitter=str(self.member))), [mine])
        self.assertEqual(self.ids(self.listing(submitter=str(self.member).upper())), [mine])
        self.assertEqual(self.ids(self.listing(query="score", submitter=str(self.member))), [])
        for other in (self.owner, uuid.uuid4()):
            with self.subTest(submitter=other):
                error = self.refusal(
                    grpc.StatusCode.PERMISSION_DENIED,
                    lambda other=other: self.listing(submitter=str(other)),
                )
                self.assertNotIn(str(other), error.details())
        # The Project is authorized first: a non-member gets no hint from it.
        self.refusal(
            grpc.StatusCode.NOT_FOUND,
            lambda: self.listing(token=self.token_outsider, submitter=str(self.outsider)),
        )
        # A session that may list the members may search by any submitter.
        reader = self.token(self.owner, scope="projects:read")
        self.assertEqual(self.ids(self.listing(token=reader, submitter=str(self.owner))), [theirs])
        self.assertEqual(self.ids(self.listing(token=reader, submitter=str(self.member))), [mine])

    def test_invalid_search_values_are_refused_without_being_repeated(self):
        self.make_run("train_step")
        cases = {
            "query too long": {"query": "q" * 201},
            "name too long": {"name": "n" * 201},
            "query with NUL": {"query": "a\x00b"},
            "name with NUL": {"name": "a\x00b"},
            "partition with a blank": {"partition": "gpu long"},
            "partition with a comma": {"partition": "a,b"},
            "submitter that is not a User ID": {"submitter": "me"},
            "negative job ID": {"slurm_job_id": -1},
        }
        for what, fields in cases.items():
            with self.subTest(what=what):
                error = self.refusal(INVALID_ARGUMENT, lambda fields=fields: self.listing(**fields))
                for value in fields.values():
                    self.assertNotIn(str(value).replace("\x00", ""), error.details())
                self.assertNotIn("\x00", error.details())
        # Which filter was refused is said; its value is not.
        error = self.refusal(INVALID_ARGUMENT, lambda: self.listing(name="n" * 201))
        self.assertIn("name must be at most", error.details())
        self.assertNotIn("n" * 5, error.details())
        self.assertEqual(
            error.details(),
            self.refusal(INVALID_ARGUMENT, lambda: self.listing(name="z" * 201)).details(),
        )
        self.assertIn(
            "submitter",
            self.refusal(INVALID_ARGUMENT, lambda: self.listing(submitter="me")).details(),
        )

    def test_a_listing_that_reads_too_long_is_deadline_exceeded(self):
        self.make_run("train_step")
        with mock.patch.object(
            ExecutionRegistry, "list_latest", side_effect=ListingTimeoutError("too long")
        ) as listed:
            for fields in ({}, {"query": "train"}, {"name": "train"}):
                with self.subTest(fields=fields):
                    error = self.refusal(
                        grpc.StatusCode.DEADLINE_EXCEEDED,
                        lambda fields=fields: self.answer(**fields),
                    )
                    self.assertIn("created_after", error.details())
        self.assertEqual(listed.call_count, 3)
        # Nothing is answered in its place, and the listing itself is served again.
        self.assertEqual(len(self.listing()), 1)


class RankedPagingTests(_SearchBase):
    def test_a_ranked_listing_paged_by_one_returns_every_run_exactly_once(self):
        exact = self.make_run("train_step", job_name="exact")
        job = self.slurm_job_ids()[exact]
        # Runs whose job name contains the job ID: name matches only.
        older = self.make_run("score_model", job_name=f"tag{job}")
        newer = self.make_run("unlisted_work", job_name=f"tag{job}")
        self.make_run("score_model", job_name="unrelated")
        # Two name matches share one creation time, across a page boundary.
        same = datetime.now(UTC)
        self.sql("ALTER TABLE executions DISABLE TRIGGER executions_identity_immutable")
        self.sql(
            "UPDATE executions SET created_at = %s WHERE execution_id = ANY(%s)",
            same,
            [older, newer],
        )
        self.sql("ALTER TABLE executions ENABLE TRIGGER executions_identity_immutable")
        listed = self.listing(query=str(job))
        self.assertEqual([row.status.execution_id for row in listed[:1]], [exact])
        self.assertEqual(sorted(self.ids(listed)), sorted([exact, older, newer]))
        self.assertEqual([row.matched_attempt for row in listed], [1, 0, 0])
        by_id = sorted([older, newer], reverse=True)
        expected = [exact] + by_id
        paged = self.all_pages(query=str(job))
        self.assertEqual(paged, expected)
        self.assertEqual(len(set(paged)), 3)
        # Each page ends after its last row in the listing's order: the first
        # name match follows the exact match whatever the creation times.
        self.assertEqual(self.ids(self.answer(limit=1, query=str(job)).executions), [exact])


class PartitionSearchTests(_PartitionMixin, _SearchBase):
    def setUp(self):
        super().setUp()
        self.use_partitions()
        self.entitle("proj", "16gpus")
        self.admission = RegistryAdmission(
            self.db, self.backend, self.profile, self.platform_id, audit=self.audit
        )
        self.stub = self.serve(self.admission)

    def test_a_partition_is_a_name_of_the_latest_attempts(self):
        selected = self.make_run("train_step", partition="16gpus")
        default = self.make_run("score_model")
        self.assertEqual(len(self.listing()), 2)
        self.assertEqual(self.ids(self.listing(partition="16gpus")), [selected])
        self.assertEqual(list(self.listing(partition="cpu")), [])
        # Not a partition spelled inside another name, nor one mixed with a query
        # only the other run matches.
        self.assertEqual(list(self.listing(partition="16")), [])
        self.assertEqual(list(self.listing(partition="16gpus", query="score")), [])
        recorded = self.sql(
            "SELECT o.value #>> '{}' AS partition FROM execution_attempts a "
            "JOIN execution_attempt_options o ON o.attempt_id = a.id AND o.name = 'partition' "
            "ORDER BY a.id"
        )
        self.assertEqual([r["partition"] for r in recorded], ["16gpus", "dev"])
        self.assertEqual(self.ids(self.listing(partition="dev")), [default])


class ServiceSearchTests(_ServiceBase):
    def listing(self, token=None, **fields):
        return self.stub.ListExecutions(
            execution_pb2.ListExecutionsRequest(**fields),
            timeout=30,
            metadata=self.metadata(token),
        )

    def ids(self, rows) -> list[str]:
        return [row.status.execution_id for row in rows]

    def test_a_service_principal_finds_only_its_own_runs(self):
        own = self.submit_ci().execution_id
        self.idle()
        member = self.submit_detached().execution_id
        self.idle()
        jobs = {
            row.status.execution_id: row.status.slurm_job_id for row in self.listing().executions
        }
        unused = max(jobs.values()) + 1
        # What finds the member's run finds nothing for the service principal: the
        # same answer as a job ID no run had.
        for fields in ({"slurm_job_id": jobs[member]}, {"query": str(jobs[member])}):
            with self.subTest(fields=fields):
                self.assertEqual(
                    self.listing(token=self.svc, **fields),
                    self.listing(token=self.svc, slurm_job_id=unused),
                )
        self.assertEqual(len(self.listing(token=self.svc).executions), 1)
        [row] = self.listing(token=self.svc, slurm_job_id=jobs[own]).executions
        self.assertEqual((row.status.execution_id, row.matched_attempt), (own, 1))
        [row] = self.listing(token=self.svc, query=str(jobs[own])).executions
        self.assertEqual((row.status.execution_id, row.matched_attempt), (own, 1))
