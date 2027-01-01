"""Run search in the Console's HTTP API (#491, #609): the filters and page tokens
of `/api/projects/<id>/executions`, and `/api/executions/lookup` across Projects.

Served by the real auth listener on the Controller's own `ExecutionAccess` and
`RegistryAdmission`, against a real PostgreSQL and the `FakeHpc` login node, with
runs submitted through the real gRPC `SubmitExecution` (as
`test_console_executions.py`). A run of a Project the caller may not list is as
absent as one that does not exist, on both routes and for every caller.

The recorded `gpu_type` and `environment_digest` filters (#609) match the latest
attempt's resolved options and canonical digest, as a row's `resources.gpu_type`
and the detail page's `environment_digest` show them; never measured accounting
hardware, a partition name, or an unrecorded value.
"""

import base64
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime
from typing import Any, cast
from unittest import mock

import cloudpickle
from admin_fixture import owned_project
from test_call_gpu_type import _GpuTypeMixin
from test_call_partition import _PartitionMixin
from test_console_executions import _ConsoleExecutionsBase
from test_registry_admission import OPS, browser
from test_service_execution import _ServiceBase

from nest.admission import RegistryAdmission
from nest.auth import INSECURE_SESSION_COOKIE
from nest.auth.executions_api import LOOKUP_LIMIT
from nest.authz import AllowedProjects, ExecutionAccess, ServiceAccess
from nest.backends.slurm import environment_id
from nest.db import ExecutionRegistry
from nest.db.executions import ListingTimeoutError
from nest.proto import execution_pb2

EMPTY = b'{"matches": []}'
"""What a lookup that finds nothing answers."""
MODULE = "searched"
"""The module of every call a test makes here, as the Controller records it."""
NOT_FOUND = (404, {"error": "not_found"})
WAS = "was"
"""What a search names no run by."""
WAYS = ("job ID", "query by job ID", "Execution ID", "Execution ID prefix", "name", "query by name")
"""The ways a run can be searched for."""
ENVIRONMENT_A = (
    b'[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.10"\n',
    b"version = 1\n",
)
ENVIRONMENT_B = (ENVIRONMENT_A[0], b"version = 1\n# a different lock\n")
DIGEST_A = "sha256:" + environment_id(*ENVIRONMENT_A)
DIGEST_B = "sha256:" + environment_id(*ENVIRONMENT_B)
"""The exact canonical digests the Controller records for two environments."""


def url(query: dict) -> str:
    """`?` and `query`, or nothing for no filter."""
    return "?" + urllib.parse.urlencode(query) if query else ""


def body(raw: bytes) -> dict[str, Any]:
    """The JSON object a route answered."""
    return cast(dict[str, Any], json.loads(raw or b"{}"))


class _SearchBase(_ConsoleExecutionsBase):
    def make_run(
        self,
        user=None,
        name="train_step",
        *,
        job_name="",
        partition="",
        project=None,
        gpu=0,
        gpu_type="",
        environment=None,
    ) -> str:
        """
        A finished run submitted through `SubmitExecution` as `user` (the member
        by default) in `project`, whose call is recorded as `searched.<name>`,
        whose Slurm job name is `job_name`, and which asks for `gpu` GPUs of
        `gpu_type` on `partition`. With `environment` (a `(pyproject, lock)` pair)
        its environment files are staged and recorded.
        """
        token = self.token(user or self.member)
        request = execution_pb2.ExecuteRequest(
            payload=cloudpickle.dumps((lambda: 42, (), {})),
            partition=partition,
            job_name=job_name,
            gpu=gpu,
            gpu_type=gpu_type,
            function=execution_pb2.FunctionName(module=MODULE, qualname=name),
        )
        if environment is not None:
            pyproject, lock = environment
            request.environment.CopyFrom(
                execution_pb2.EnvironmentFiles(pyproject_toml=pyproject, uv_lock=lock)
            )
        status = self.stub.SubmitExecution(
            request,
            timeout=30,
            metadata=self.metadata(token, project, x_nest_idempotency_key=uuid.uuid4().hex),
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

    def listing(self, user=None, project=None, **query) -> tuple[int, dict]:
        """`GET` a Project's executions with `query`, as a browser session of `user`."""
        return self.api("GET", self.path(project=project) + url(query), user or self.member)

    def rows(self, user=None, project=None, **query) -> list[dict]:
        status, answer = self.listing(user, project, **query)
        self.assertEqual(status, 200, answer)
        self.assertIsNone(answer["reason"])
        return answer["executions"]

    def ids(self, user=None, project=None, **query) -> list[str]:
        return [row["execution_id"] for row in self.rows(user, project, **query)]

    def lookup(self, query, user=None) -> tuple[int, dict]:
        """`GET /api/executions/lookup?q=query` as a browser session of `user`."""
        return self.api("GET", "/api/executions/lookup" + url({"q": query}), user or self.member)

    def matches(self, query, user=None) -> list[dict]:
        status, answer = self.lookup(query, user)
        self.assertEqual(status, 200, answer)
        self.assertEqual(list(answer), ["matches"])
        return answer["matches"]

    def job_ids(self, *executions, user=None, project=None) -> dict[str, int]:
        """The Slurm job IDs of `executions`, as their listing shows them."""
        rows = {row["execution_id"]: row for row in self.rows(user, project)}
        return {execution_id: rows[execution_id]["slurm_job_id"] for execution_id in executions}

    def unused_job_id(self) -> int:
        """A job ID no run has on this Platform, which counts them all up from 1000."""
        [row] = self.sql("SELECT max(slurm_job_id) AS top FROM execution_attempts")
        return row["top"] + 1

    def send(self, method, path, *, user=None, bearer=None, body=None) -> tuple[int, bytes]:
        """One request as a browser session (`user`), a bearer token, or nobody."""
        headers = {}
        if user is not None:
            headers["Cookie"] = f"{INSECURE_SESSION_COOKIE}={self.cookie(user)}"
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        data = None
        if method == "POST":
            data = json.dumps(body or {}).encode()
            headers["Content-Type"] = "application/json"
            headers["Origin"] = self.base
        request = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read()

    def legacy_token(self, execution_id) -> str:
        """A `next_page_token` from before #491: a creation time and an Execution ID."""
        execution = ExecutionRegistry(self.db).get(execution_id, project_id=self.project)
        assert execution is not None
        text = f"{execution.created_at.isoformat()} {execution_id}"
        return base64.urlsafe_b64encode(text.encode()).decode()

    def audited_by(self, user) -> int:
        """How many audit events have `user` as actor."""
        return self.sql(
            "SELECT count(*) AS n FROM security_audit_events WHERE actor_user_id = %s", user
        )[0]["n"]

    def _refused(self, query: dict, user=None) -> dict:
        """The `400 invalid_request` answer a listing with `query` gets."""
        status, answer = self.listing(user, **query)
        self.assertEqual((status, answer["error"]), (400, "invalid_request"))
        return answer


class ListingSearchTests(_SearchBase):
    def test_each_filter_narrows_the_listing_and_they_combine(self):
        named = self.make_run(name="train_step", job_name="alpha")
        other = self.make_run(name="score_model", job_name="beta")
        theirs = self.make_run(
            self.outsider, name="outsider_only", job_name="alpha", project=self.other
        )
        job = self.job_ids(named)[named]
        other_job = self.job_ids(other)[other]
        self.assertNotEqual(job, other_job)
        for what, (query, expected) in {
            "job_id": ({"job_id": job}, [named]),
            "q by job ID": ({"q": job}, [named]),
            "q by job name": ({"q": "beta"}, [other]),
            "q by function name": ({"q": "SCORE"}, [other]),
            "name by job name": ({"name": "ALPH"}, [named]),
            "name by function name": ({"name": "train"}, [named]),
            "name no run has": ({"name": WAS}, []),
            "job ID no run had": ({"job_id": self.unused_job_id()}, []),
            "a blank filter": ({"q": "  ", "name": "", "partition": ""}, [other, named]),
            "blank recorded filters": ({"gpu_type": "", "environment_digest": ""}, [other, named]),
        }.items():
            with self.subTest(what=what):
                self.assertEqual(self.ids(**query), expected)
        # A run of another Project is never in this listing, whatever finds it,
        # not even by the job name it shares with one of this Project's.
        self.assertEqual(self.ids(q=theirs), [])
        self.assertEqual(self.ids(name="alpha"), [named])
        # Every filter is combined with the others, and with the states, by AND.
        combined = {"job_id": job, "name": "ph", "q": "alpha", "state": "SUCCEEDED"}
        self.assertEqual(self.ids(**combined), [named])
        for alone in ({"job_id": other_job}, {"name": "beta"}, {"q": "beta"}, {"state": "FAILED"}):
            with self.subTest(alone=alone):
                self.assertEqual(self.ids(**{**combined, **alone}), [])
        # ...and with the time bounds: only a run created inside them is listed.
        between = datetime.now(UTC).isoformat()
        newest = self.make_run(name="newer_work", job_name="beta")
        self.assertEqual(self.ids(q="beta", created_after=between), [newest])
        self.assertEqual(self.ids(q="beta", created_before=between), [other])

    def test_mine_stays_combined_with_the_search_by_and(self):
        mine = self.make_run(self.member, name="train_step", job_name="alpha")
        theirs = self.make_run(self.owner, name="train_step", job_name="alpha")
        for query, expected in (
            ({}, [mine]),
            ({"q": "alpha"}, [mine]),
            ({"q": WAS}, []),
            ({"name": "train"}, [mine]),
            # Another's submitter and `mine` together match nobody's.
            ({"submitter": str(self.owner)}, []),
            ({"submitter": str(self.member)}, [mine]),
        ):
            with self.subTest(query=query):
                self.assertEqual(self.ids(self.member, mine="1", **query), expected)
        self.assertEqual(self.ids(self.owner, mine="1"), [theirs])
        self.assertEqual(self.ids(self.owner, mine="1", q="alpha", name="train"), [theirs])
        # A viewer of the Project has no run of their own to narrow to.
        self.assertEqual(self.ids(self.viewer, mine="1", q="alpha"), [])

    def test_a_row_reports_its_latest_attempt_and_the_one_that_matched(self):
        wanted = self.make_run(name="train_step")
        other = self.make_run(name="score_model")
        job = self.job_ids(wanted)[wanted]
        self.assertNotEqual(job, self.job_ids(other)[other])
        for query in ({"job_id": job}, {"q": job}):
            with self.subTest(query=query):
                [row] = self.rows(**query)
                self.assertEqual(
                    (row["execution_id"], row["attempt"], row["matched_attempt"]), (wanted, 1, 1)
                )
        # No job ID was searched, or another run's: none is reported.
        for query in ({}, {"name": "score"}, {"q": "score"}):
            with self.subTest(query=query):
                row = next(r for r in self.rows(**query) if r["execution_id"] == other)
                self.assertEqual((row["attempt"], row["matched_attempt"]), (1, 0))
        self.assertEqual(
            [(r["execution_id"], r["matched_attempt"]) for r in self.rows()],
            [(other, 0), (wanted, 0)],
        )

    def test_invalid_filters_are_refused_without_being_repeated(self):
        self.make_run(name="train_step")
        long_value = "s" * 201
        # Each refused value, with another of the same shape: the message is
        # fixed, so it repeats neither of them.
        for query, other_value in (
            ({"q": "q" * 201}, "z" * 201),
            ({"q": "a\x00b"}, "z\x00z"),
            ({"name": "n" * 201}, "z" * 201),
            ({"name": "a\x00b"}, "z\x00z"),
            ({"partition": "gpu long"}, "short!"),
            ({"partition": "a,b"}, "c;d"),
            ({"submitter": "me"}, "you"),
            ({"job_id": "abc"}, "xyz"),
            ({"job_id": "1.5"}, "2.5"),
            ({"job_id": "-1"}, "-9"),
            ({"job_id": "0"}, "00"),
            ({"job_id": "+1"}, "+7"),
            ({"job_id": "1e3"}, "2e4"),
            ({"job_id": " "}, "  "),
            ({"gpu_type": "H200"}, "A100"),
            ({"gpu_type": "h200 "}, "h100 "),
            ({"gpu_type": "h" * 33}, "a" * 33),
            ({"gpu_type": "h200' OR '1'='1"}, "a100' OR '1'='1"),
            ({"gpu_type": "h200\x00x"}, "a100\x00x"),
            ({"environment_digest": "sha256:abc"}, "sha256:xyz"),
            ({"environment_digest": DIGEST_A.upper()}, DIGEST_B.upper()),
            ({"environment_digest": DIGEST_A + " "}, DIGEST_B + " "),
            ({"environment_digest": DIGEST_A + "' OR '1'='1"}, DIGEST_B + "' OR '1'='1"),
            ({"environment_digest": DIGEST_A + "\x00"}, DIGEST_B + "\x00"),
        ):
            with self.subTest(query=query):
                refused = self._refused(query)
                again = self._refused({k: other_value for k in query})
                self.assertEqual(refused, again)
                [value] = query.values()
                if len(value) >= 8:
                    self.assertNotIn(value.replace("\x00", ""), refused["message"])
                self.assertNotIn("\x00", refused["message"])
        # Which filter was refused is said; its value is not.
        self.assertIn("name must be at most", self._refused({"name": "z" * 201})["message"])
        self.assertNotIn("z" * 5, self._refused({"name": "z" * 201})["message"])
        self.assertIn("job_id", self._refused({"job_id": "abc"})["message"])
        self.assertIn("submitter", self._refused({"submitter": "me"})["message"])
        self.assertIn("job ID", self._refused({"job_id": "0"})["message"])
        self.assertEqual(
            self._refused({"gpu_type": "H200"})["message"],
            "gpu_type must be a lowercase GPU type name of at most 32 characters",
        )
        self.assertEqual(
            self._refused({"environment_digest": "sha256:abc"})["message"],
            "environment_digest must be sha256: followed by 64 lowercase hexadecimal characters",
        )
        # An invalid filter is refused before the caller is looked at, as the RPC does.
        self.assertEqual(
            self.send("GET", self.path() + "?name=" + long_value, user=self.outsider)[0], 400
        )
        self.assertEqual(
            self.send(
                "GET",
                self.path() + url({"gpu_type": "h200' OR '1'='1"}),
                user=self.outsider,
            )[0],
            400,
        )
        # Nothing that was searched for reached the audit log.
        for value in (
            "q" * 40,
            "n" * 40,
            long_value,
            "h200' OR '1'='1",
            DIGEST_A + "' OR '1'='1",
        ):
            self.assertEqual(
                self.sql(
                    "SELECT 1 AS hit FROM security_audit_events WHERE details::text LIKE %s LIMIT 1",
                    f"%{value}%",
                ),
                [],
            )

    def test_a_session_that_may_not_list_members_names_only_itself_as_submitter(self):
        mine = self.make_run(self.member, name="train_step")
        theirs = self.make_run(self.owner, name="score_model")
        # A browser session may list the members, so it may search by anyone.
        self.assertEqual(self.ids(self.member, submitter=str(self.owner)), [theirs])
        self.assertEqual(self.ids(self.member, submitter=str(self.owner).upper()), [theirs])
        self.assertEqual(self.ids(self.member, submitter=str(self.member)), [mine])
        self.assertEqual(self.ids(self.viewer, submitter=str(uuid.uuid4())), [])
        # A CLI session with `jobs:run` alone may not: only its own User ID.
        for scope, names_others in (("jobs:run", False), ("projects:read", True)):
            bearer = self.token(self.member, scope)
            for submitter in (self.member, self.owner):
                with self.subTest(scope=scope, submitter=submitter):
                    status, raw = self.send(
                        "GET", self.path() + url({"submitter": str(submitter)}), bearer=bearer
                    )
                    allowed = names_others or submitter == self.member
                    if allowed:
                        self.assertEqual(status, 200, raw)
                        expected = {self.member: mine, self.owner: theirs}[submitter]
                        self.assertEqual(
                            [r["execution_id"] for r in body(raw)["executions"]], [expected]
                        )
                    else:
                        self.assertEqual(status, 403, raw)
                        self.assertEqual(body(raw), {"error": "forbidden", "reason": "scope"})
                        self.assertNotIn(str(submitter).encode(), raw)
        # The Project is authorized first: a non-member gets no hint from the rule.
        status, raw = self.send(
            "GET",
            self.path() + url({"submitter": str(self.outsider)}),
            bearer=self.token(self.outsider),
        )
        self.assertEqual((status, body(raw)), NOT_FOUND)
        # The refused rule repeats nobody: no record of the caller's names the
        # submitter they asked for.
        self.assertEqual(
            self.sql(
                "SELECT 1 AS hit FROM security_audit_events "
                "WHERE actor_user_id = %s AND details::text LIKE %s LIMIT 1",
                self.member,
                f"%{self.owner}%",
            ),
            [],
        )


class PageTokenTests(_SearchBase):
    def test_a_page_token_is_honored_only_with_the_filters_that_produced_it(self):
        older = self.make_run(name="train_step", job_name="one-run")
        newer = self.make_run(name="score_model", job_name="two-runs")
        newest = self.make_run(name="unlisted_work", job_name="other")
        # Without a search filter a token lists the rest whatever the states or
        # the time bounds, as before #491.
        first = self.ok("GET", self.path() + "?limit=1", self.member)
        self.assertEqual([r["execution_id"] for r in first["executions"]], [newest])
        token = first["next_page_token"]
        for query in ({}, {"state": "SUCCEEDED"}, {"created_after": "2026-01-01T00:00:00+00:00"}):
            with self.subTest(query=query):
                status, answer = self.listing(self.member, limit=1, page_token=token, **query)
                self.assertEqual(status, 200, answer)
                self.assertEqual([r["execution_id"] for r in answer["executions"]], [newer])
        # It is refused once a search filter is added.
        for added in (
            {"q": "run"},
            {"name": "run"},
            {"job_id": self.job_ids(newer)[newer]},
            {"partition": "dev"},
            {"submitter": str(self.member)},
            {"gpu_type": "h200"},
            {"environment_digest": DIGEST_A},
        ):
            with self.subTest(added=added):
                status, answer = self.listing(self.member, page_token=token, **added)
                self.assertEqual((status, answer["error"]), (400, "invalid_request"))
                self.assertIn("page_token", answer["message"])
        # A searched listing's token is refused without its filter, with another
        # one, and with changed states or time bounds.
        searched = self.ok("GET", self.path() + "?limit=1&name=run", self.member)
        self.assertEqual([r["execution_id"] for r in searched["executions"]], [newer])
        token = searched["next_page_token"]
        for query in (
            {},
            {"name": "other"},
            {"name": "RUN"},
            {"name": "run", "state": "SUCCEEDED"},
            {"name": "run", "created_after": "2026-01-01T00:00:00+00:00"},
        ):
            with self.subTest(query=query):
                status, answer = self.listing(self.member, limit=1, page_token=token, **query)
                self.assertEqual((status, answer["error"]), (400, "invalid_request"))
                self.assertIn("page_token", answer["message"])
        # With the filters it was made for, it lists what follows that page.
        second = self.ok("GET", self.path() + f"?limit=1&page_token={token}&name=run", self.member)
        self.assertEqual([r["execution_id"] for r in second["executions"]], [older])
        self.assertIsNone(second["next_page_token"])
        # `mine` is part of what a searched listing's token was made for.
        mine = self.ok("GET", self.path() + "?limit=1&mine=1&name=run", self.member)
        self.assertTrue(mine["next_page_token"])
        status, answer = self.listing(
            self.member, limit=1, page_token=mine["next_page_token"], name="run"
        )
        self.assertEqual((status, answer["error"]), (400, "invalid_request"))
        second = self.ok(
            "GET",
            self.path() + "?limit=1&mine=1&name=run&page_token=" + mine["next_page_token"],
            self.member,
        )
        self.assertEqual([r["execution_id"] for r in second["executions"]], [older])

    def test_an_old_two_field_page_token_still_lists_the_rest(self):
        older = self.make_run(name="train_step")
        newer = self.make_run(name="score_model")
        self.assertEqual(self.ids(), [newer, older])
        answer = self.ok(
            "GET", self.path() + f"?page_token={self.legacy_token(newer)}", self.member
        )
        self.assertEqual([r["execution_id"] for r in answer["executions"]], [older])
        # No token from before #491 could have been made for a search.
        legacy = self.legacy_token(newer)
        for added in (
            {"q": "train"},
            {"name": "train"},
            {"submitter": str(self.member)},
            {"gpu_type": "h200"},
            {"environment_digest": DIGEST_A},
        ):
            with self.subTest(added=added):
                status, answer = self.listing(self.member, page_token=legacy, **added)
                self.assertEqual((status, answer["error"]), (400, "invalid_request"))
        # Not a token a listing returned, in either form.
        for bad in ("bm90LWEtdG9rZW4=", "eWVzdGVyZGF5IGFiYw==", "yesterday", "MiAwIDIwMjY"):
            with self.subTest(token=bad):
                for query in ({}, {"name": "run"}):
                    status, answer = self.listing(self.member, page_token=bad, **query)
                    self.assertEqual((status, answer["error"]), (400, "invalid_request"))
                    self.assertIn("page_token", answer["message"])


class RankedPagingTests(_SearchBase):
    def test_a_ranked_listing_paged_by_one_returns_every_run_exactly_once(self):
        exact = self.make_run(name="train_step", job_name="exact")
        job = self.job_ids(exact)[exact]
        # Runs whose job name contains the job ID: name matches only.
        older = self.make_run(name="score_model", job_name=f"tag{job}")
        newer = self.make_run(name="unlisted_work", job_name=f"tag{job}")
        self.make_run(name="score_model", job_name="unrelated")
        # Two name matches share one creation time, across a page boundary.
        same = datetime.now(UTC)
        self.sql("ALTER TABLE executions DISABLE TRIGGER executions_identity_immutable")
        self.sql(
            "UPDATE executions SET created_at = %s WHERE execution_id = ANY(%s)",
            same,
            [older, newer],
        )
        self.sql("ALTER TABLE executions ENABLE TRIGGER executions_identity_immutable")
        listed = self.rows(q=job)
        self.assertEqual([r["execution_id"] for r in listed[:1]], [exact])
        self.assertEqual(sorted(r["execution_id"] for r in listed), sorted([exact, older, newer]))
        self.assertEqual([r["matched_attempt"] for r in listed], [1, 0, 0])
        # Each page ends after its last row in the listing's order: the first
        # name match follows the exact match whatever the creation times.
        seen, token = [], ""
        while True:
            answer = self.ok(
                "GET",
                self.path() + url({"limit": 1, "q": job, "page_token": token}),
                self.member,
            )
            self.assertEqual(len(answer["executions"]), 1)
            seen += [r["execution_id"] for r in answer["executions"]]
            token = answer["next_page_token"]
            if token is None:
                break
        # Neither skipped nor repeated, and in the listing's whole order.
        self.assertEqual(seen, [r["execution_id"] for r in listed])
        self.assertEqual(seen[0], exact)
        self.assertEqual(sorted(seen[1:]), sorted([older, newer]))


class PartitionSearchTests(_PartitionMixin, _SearchBase):
    def setUp(self):
        super().setUp()
        self.use_partitions()
        self.entitle("proj", "16gpus")
        self.admission = RegistryAdmission(
            self.db, self.backend, self.profile, self.platform_id, audit=self.audit
        )
        self.stub = self.serve(self.admission)
        self.http.stop()
        self.listen(registry=True)

    def test_a_partition_is_a_name_of_the_latest_attempts(self):
        selected = self.make_run(name="train_step", partition="16gpus")
        default = self.make_run(name="score_model")
        self.assertEqual(len(self.ids()), 2)
        self.assertEqual(self.ids(partition="16gpus"), [selected])
        self.assertEqual(self.ids(partition="cpu"), [])
        self.assertEqual(self.ids(partition="dev"), [default])
        # Not a partition spelled inside another name, nor one mixed with a query
        # only the other run matches.
        self.assertEqual(self.ids(partition="16"), [])
        self.assertEqual(self.ids(partition="16gpus", q="score"), [])


class RecordedSearchTests(_GpuTypeMixin, _SearchBase):
    """The recorded `gpu_type` and `environment_digest` filters (#609)."""

    def setUp(self):
        super().setUp()
        self.use_gpu_types()
        self.entitle("proj", "16gpus")
        for gpu_type in ("h200", "a100"):
            self.grant_gpu_type("proj", "16gpus", gpu_type)
        self.grant_gpu_type("proj", "dev", "h100")
        self.admission = RegistryAdmission(
            self.db, self.backend, self.profile, self.platform_id, audit=self.audit
        )
        self.stub = self.serve(self.admission)
        self.http.stop()
        self.listen(registry=True)

    def attempt_of(self, execution_id, project=None):
        [attempt] = self.registry.attempts(execution_id, project_id=project or self.project)
        return attempt

    def detail(self, execution_id, user=None, project=None):
        return self.ok("GET", self.path(execution_id, project=project), user or self.member)

    def test_gpu_type_and_digest_match_rows_and_detail_and_never_inferred_values(self):
        h200 = self.make_run(
            name="train_step",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        h100 = self.make_run(
            name="score_model",
            gpu=1,
            gpu_type="h100",
            environment=ENVIRONMENT_B,
        )
        a100 = self.make_run(
            name="eval_model",
            partition="16gpus",
            gpu=1,
            gpu_type="a100",
            environment=ENVIRONMENT_A,
        )
        untyped_env = self.make_run(name="untyped_env", environment=ENVIRONMENT_A)
        plain = self.make_run(name="untyped_work")
        self.assertEqual(self.attempt_of(h200).environment_digest, DIGEST_A)
        self.assertEqual(self.attempt_of(h100).environment_digest, DIGEST_B)
        self.assertEqual(self.attempt_of(a100).environment_digest, DIGEST_A)
        self.assertEqual(self.attempt_of(untyped_env).environment_digest, DIGEST_A)
        self.assertIsNone(self.attempt_of(plain).environment_digest)

        # GPU type narrows to the latest attempt's recorded resolved type, the
        # same one the row and the detail show as resources.
        [row] = self.rows(gpu_type="h200")
        self.assertEqual(row["execution_id"], h200)
        self.assertEqual(row["resources"]["gpu_type"], "h200")
        self.assertEqual(self.ids(gpu_type="h100"), [h100])
        self.assertEqual(self.ids(gpu_type="a100"), [a100])
        self.assertEqual(self.ids(gpu_type="l40"), [])
        self.assertEqual(self.ids(gpu_type="dev"), [])  # not a partition name
        self.assertEqual(self.ids(gpu_type="16gpus"), [])
        self.assertEqual(self.ids(gpu_type="untyped_work"), [])
        detail_h200 = self.detail(h200)["attempts"][-1]
        self.assertEqual(detail_h200["resources"]["gpu_type"], "h200")
        self.assertEqual(detail_h200["environment_digest"], DIGEST_A)
        self.assertEqual(
            self.detail(untyped_env)["attempts"][-1]["resources"].get("gpu_type"), None
        )

        # Environment digest is exact and canonical, and each row's detail carries
        # the very digest the filter matched.
        self.assertEqual(set(self.ids(environment_digest=DIGEST_A)), {h200, a100, untyped_env})
        self.assertEqual(self.ids(environment_digest=DIGEST_B), [h100])
        self.assertEqual(self.ids(environment_digest="sha256:" + "0" * 64), [])
        self.assertEqual(
            self._refused({"environment_digest": DIGEST_A.upper()})["message"],
            "environment_digest must be sha256: followed by 64 lowercase hexadecimal characters",
        )
        detail_h100 = self.detail(h100)["attempts"][-1]
        self.assertEqual(detail_h100["environment_digest"], DIGEST_B)
        self.assertEqual(self.detail(untyped_env)["attempts"][-1]["environment_digest"], DIGEST_A)
        self.assertIsNone(self.detail(plain)["attempts"][-1]["environment_digest"])
        # Missing values match no supplied filter, and empty filters list everything.
        self.assertEqual(len(self.ids()), 5)
        self.assertEqual(self.ids(gpu_type="", environment_digest=""), self.ids())
        self.assertNotIn(plain, self.ids(gpu_type="h100", environment_digest=""))

        # Both recorded filters AND together, with partition and every old filter.
        self.assertEqual(self.ids(gpu_type="h200", environment_digest=DIGEST_A), [h200])
        self.assertEqual(self.ids(gpu_type="h100", environment_digest=DIGEST_A), [])
        self.assertEqual(self.ids(gpu_type="h200", environment_digest=DIGEST_B), [])
        self.assertEqual(
            self.ids(gpu_type="h200", environment_digest=DIGEST_A, partition="16gpus"),
            [h200],
        )
        self.assertEqual(
            self.ids(gpu_type="h200", environment_digest=DIGEST_A, partition="dev"), []
        )

        # Measured accounting hardware is never inferred as the recorded type.
        self.sql(
            "UPDATE execution_attempt_accounting SET status = 'recorded', "
            "settled_at = now(), slurm_state = 'COMPLETED', gpu_type = 'h200', "
            "observed_gpu_type = 'h200', observed_inventory_version = 1 "
            "WHERE attempt_id = %s",
            self.attempt_of(plain).id,
        )
        self.assertEqual(
            self.detail(plain)["attempts"][-1]["accounting"]["observed_gpu_type"], "h200"
        )
        self.assertIsNone(self.detail(plain)["attempts"][-1]["resources"].get("gpu_type"))
        self.assertEqual(self.ids(gpu_type="h200"), [h200])
        self.assertEqual(self.ids(gpu_type="h200", environment_digest=DIGEST_A), [h200])

    def test_recorded_filters_combine_with_search_mine_state_time_and_submitter_by_and(self):
        wanted = self.make_run(
            name="train_step",
            job_name="alpha",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        other_type = self.make_run(
            name="train_step",
            job_name="alpha",
            partition="16gpus",
            gpu=1,
            gpu_type="a100",
            environment=ENVIRONMENT_A,
        )
        other_digest = self.make_run(
            name="train_step",
            job_name="alpha",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_B,
        )
        other_name = self.make_run(
            name="score_model",
            job_name="beta",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        other_submitter = self.make_run(
            self.owner,
            "train_step",
            job_name="alpha",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        job = self.job_ids(wanted)[wanted]
        recorded = {"gpu_type": "h200", "environment_digest": DIGEST_A}
        matching = {wanted, other_name, other_submitter}
        self.assertEqual(set(self.ids(**recorded)), matching)
        cases = {
            "q": ({"q": "beta"}, {other_name}),
            "name": ({"name": "TRAIN"}, matching - {other_name}),
            "job_id": ({"job_id": job}, {wanted}),
            "partition": ({"partition": "16gpus"}, matching),
            "other partition": ({"partition": "dev"}, set()),
            "submitter": ({"submitter": str(self.member)}, {wanted, other_name}),
            "state": ({"state": "SUCCEEDED"}, matching),
            "failed state": ({"state": "FAILED"}, set()),
            "mine": ({"mine": "1"}, {wanted, other_name}),
        }
        for what, (extra, expected) in cases.items():
            with self.subTest(what=what):
                self.assertEqual(set(self.ids(**recorded, **extra)), expected)
        self.assertIn(other_type, self.ids(name="train"))
        self.assertIn(other_digest, self.ids(name="train"))
        # Owner's browser session sees every matching run, and mine=1 sees only
        # the owner's own matching run.
        self.assertEqual(set(self.ids(self.owner, mine="1", **recorded)), {other_submitter})
        # Time bounds combine with the recorded filters by AND.
        between = datetime.now(UTC).isoformat()
        newest = self.make_run(
            name="train_step",
            job_name="alpha",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        self.assertEqual(set(self.ids(created_after=between, **recorded)), {newest})
        self.assertEqual(set(self.ids(created_before=between, **recorded)), matching)

    def test_recorded_filters_apply_before_paging_and_bind_page_tokens(self):
        older = self.make_run(
            name="train_step", partition="16gpus", gpu=1, gpu_type="h200", environment=ENVIRONMENT_A
        )
        newer = self.make_run(
            name="score_model",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        mismatch_digest = self.make_run(
            name="unlisted_work",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_B,
        )
        self.make_run(
            name="unlisted_work",
            partition="16gpus",
            gpu=1,
            gpu_type="a100",
            environment=ENVIRONMENT_A,
        )
        recorded = {"gpu_type": "h200", "environment_digest": DIGEST_A}
        self.assertEqual(len(self.ids()), 4)
        self.assertNotEqual(self.ids(limit=1)[0], newer)
        first = self.ok("GET", self.path() + url({"limit": 1, **recorded}), self.member)
        self.assertEqual([r["execution_id"] for r in first["executions"]], [newer])
        token = first["next_page_token"]
        self.assertTrue(token)
        second = self.ok(
            "GET",
            self.path() + url({"limit": 1, "page_token": token, **recorded}),
            self.member,
        )
        self.assertEqual([r["execution_id"] for r in second["executions"]], [older])
        self.assertIsNone(second["next_page_token"])
        self.assertEqual(set(self.ids(**recorded)), {older, newer})
        self.assertIn(mismatch_digest, self.ids())
        # The token is refused when a recorded filter is dropped or changed, or
        # when another filter (including mine) is added.
        for changed in (
            {},
            {"gpu_type": "h200"},
            {"environment_digest": DIGEST_A},
            {"gpu_type": "a100", "environment_digest": DIGEST_A},
            {"gpu_type": "h200", "environment_digest": DIGEST_B},
            {**recorded, "name": "train"},
            {**recorded, "state": "SUCCEEDED"},
            {**recorded, "created_after": "2026-01-01T00:00:00+00:00"},
            {**recorded, "mine": "1"},
        ):
            with self.subTest(changed=changed):
                status, answer = self.listing(self.member, limit=1, page_token=token, **changed)
                self.assertEqual((status, answer["error"]), (400, "invalid_request"))
                self.assertIn("page_token", answer["message"])
        # A token made with mine stays bound to both mine and recorded filters.
        mine = self.ok(
            "GET",
            self.path() + url({"limit": 1, "mine": "1", **recorded}),
            self.member,
        )
        self.assertTrue(mine["next_page_token"])
        self.assertEqual(
            self.ids(
                self.member,
                limit=1,
                page_token=mine["next_page_token"],
                mine="1",
                **recorded,
            ),
            [older],
        )
        # A legacy two-field token cannot stand in for recorded filters.
        legacy = self.legacy_token(newer)
        for added in (
            {"gpu_type": "h200"},
            {"environment_digest": DIGEST_A},
            recorded,
        ):
            with self.subTest(legacy=added):
                status, answer = self.listing(self.member, page_token=legacy, **added)
                self.assertEqual((status, answer["error"]), (400, "invalid_request"))

    def test_recorded_filters_stay_inside_authorized_projects_and_refuse_unauthorized(self):
        mine = self.make_run(
            name="train_step",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        self.entitle("proj", "16gpus", project=self.other)
        self.grant_gpu_type("proj", "16gpus", "h200", project=self.other)
        theirs = self.make_run(
            self.outsider,
            "outsider_only",
            project=self.other,
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        recorded = {"gpu_type": "h200", "environment_digest": DIGEST_A}
        self.assertEqual(self.ids(**recorded), [mine])
        self.assertEqual(self.ids(self.outsider, project=self.other, **recorded), [theirs])
        # Every non-member sees not found, with no matching run in the answer.
        for user in (self.member, self.owner, self.admin, self.viewer):
            with self.subTest(role=user):
                self.assertEqual(self.listing(user, project=self.other, **recorded), NOT_FOUND)
        self.assertEqual(self.listing(self.outsider, **recorded), NOT_FOUND)
        # A removed member can no longer list the Project's matching runs.
        removed = self.identities.create_user(display_name="removed").id
        self.projects.add_member(browser(self.owner), self.project, removed, "member")
        removed_run = self.make_run(
            removed,
            "removed_only",
            partition="16gpus",
            gpu=1,
            gpu_type="h200",
            environment=ENVIRONMENT_A,
        )
        self.projects.remove_member(browser(self.owner), self.project, removed)
        self.assertIn(removed_run, self.ids(**recorded))
        self.assertEqual(self.listing(removed, **recorded), NOT_FOUND)
        # A viewer and the member still see the runs they may list.
        self.assertEqual(self.ids(self.viewer, **recorded), [removed_run, mine])
        # Revoking the Platform grant withdraws the other Project's matches too:
        # its Owner gets the same empty page as a Project with no matches, never
        # the other run or the filter values.
        self.platforms.revoke_project(self.platform_id, self.other, **OPS)
        status, answer = self.listing(self.outsider, project=self.other, **recorded)
        self.assertEqual(status, 200)
        self.assertEqual(
            (answer["reason"], answer["executions"], answer["next_page_token"]),
            ("platform_not_granted", [], None),
        )
        self.assertNotIn(theirs, json.dumps(answer))
        self.assertNotIn(DIGEST_A, json.dumps(answer))
        self.assertIn(mine, self.ids(**recorded))


class _IsolationBase(_SearchBase):
    """
    Three Projects, each with one run: `alpha` (every Project role), `beta` (its
    Owner and one more member) and `gamma`, whose Platform grant is revoked. A
    member `removed` submits to `alpha` and is removed, and `everywhere` belongs
    to all three.
    """

    def setUp(self):
        super().setUp()
        self.removed = self.identities.create_user(display_name="removed").id
        self.gamma_owner = self.identities.create_user(display_name="gamma").id
        self.everywhere = self.identities.create_user(display_name="everywhere").id
        self.projects.add_member(browser(self.owner), self.project, self.everywhere, "member")
        self.projects.add_member(browser(self.owner), self.project, self.removed, "member")
        self.projects.add_member(browser(self.outsider), self.other, self.everywhere, "member")
        self.gamma = owned_project(self.projects, self.gamma_owner, "gamma").id
        # The operator's list of Projects the Controller's Provider accepts (#E07).
        allowed = cast(AllowedProjects, self.access.authorizer.providers)
        allowed.projects = allowed.projects | {self.gamma}
        self.platforms.grant_project(self.platform_id, self.gamma, **OPS)
        self.accounts.link_project(
            self.gamma, self.platform_id, "proj", modes=["A"], default=True, **OPS
        )
        self.projects.add_member(browser(self.gamma_owner), self.gamma, self.everywhere, "viewer")
        self.removed_run = self.make_run(self.removed, name="removed_only", job_name="shared-name")
        self.alpha_run = self.make_run(name="alpha_only", job_name="shared-name")
        self.theirs = self.make_run(
            self.outsider, name="outsider_only", job_name="shared-name", project=self.other
        )
        self.gamma_run = self.make_run(
            self.gamma_owner, name="gamma_only", job_name="shared-name", project=self.gamma
        )
        self.projects.remove_member(browser(self.owner), self.project, self.removed)
        self.platforms.revoke_project(self.platform_id, self.gamma, **OPS)

    def members(self) -> dict[object, set]:
        """Each Project's current members."""
        return {
            self.project: {self.owner, self.admin, self.member, self.viewer, self.everywhere},
            self.other: {self.outsider, self.everywhere},
            self.gamma: {self.gamma_owner, self.everywhere},
        }

    def callers(self) -> dict[str, object]:
        """One caller for each Project role, and for each way of being kept out."""
        return {
            "owner": self.owner,
            "admin": self.admin,
            "member": self.member,
            "viewer": self.viewer,
            "non-member": self.outsider,
            "removed member": self.removed,
            "revoked Project's Owner": self.gamma_owner,
            "member of all three": self.everywhere,
        }

    def lists(self, project, user) -> bool:
        """Whether the list route lists runs of `project` for `user`."""
        return user in self.members()[project] and project != self.gamma

    def runs(self) -> dict[str, dict]:
        """Each run with its Project, its job ID and its function's name."""
        jobs = self.job_of()
        return {
            self.removed_run: {
                "project": self.project,
                "name": "removed_only",
                "job": jobs[self.removed_run],
            },
            self.alpha_run: {
                "project": self.project,
                "name": "alpha_only",
                "job": jobs[self.alpha_run],
            },
            self.theirs: {
                "project": self.other,
                "name": "outsider_only",
                "job": jobs[self.theirs],
            },
            self.gamma_run: {
                "project": self.gamma,
                "name": "gamma_only",
                "job": jobs[self.gamma_run],
            },
        }

    def job_of(self) -> dict[str, int]:
        """Each run's Slurm job ID."""
        jobs = self.job_ids(self.removed_run, self.alpha_run) | self.job_ids(
            self.theirs, user=self.outsider, project=self.other
        )
        # gamma's listing is refused (its Platform grant is revoked), so read it.
        [row] = self.sql(
            "SELECT max(slurm_job_id) AS job FROM execution_attempts WHERE execution_id = %s",
            self.gamma_run,
        )
        jobs[self.gamma_run] = row["job"]
        return jobs

    def looks(self, what: str, facts: dict, run: str, unused: int, *, missing: bool) -> str:
        """What the lookup is asked for, for the value the listing filter `what` names."""
        found = _filter(what, facts["name"], facts["job"], run, unused, missing=missing)
        # A Slurm job ID is asked for the same way; a function's name is no ID,
        # so it is looked for as a word no run's ID holds.
        return str(found.get("q", found.get("job_id", WAS)))


def _filter(what: str, name: str, job: int, run: str, unused: int, *, missing: bool) -> dict:
    """
    The listing filter `what` that finds a run (by its function's `name`, its Slurm
    `job` or its Execution ID), or with `missing` one that finds no run.
    """
    return {
        "job ID": {"job_id": unused if missing else job},
        "query by job ID": {"q": unused if missing else job},
        "Execution ID": {"q": "0" * 32 if missing else run},
        "Execution ID prefix": {"q": "0" * 8 if missing else run[:8]},
        "name": {"name": WAS if missing else name},
        "query by name": {"q": WAS if missing else name},
    }[what]


class IsolationTests(_IsolationBase):
    def test_another_projects_run_is_as_absent_as_one_that_does_not_exist(self):
        runs, unused, members = self.runs(), self.unused_job_id(), self.members()
        for label, user in self.callers().items():
            for run, facts in runs.items():
                listed = self.lists(facts["project"], user)
                for what in WAYS:
                    with self.subTest(caller=label, run=facts["name"], what=what):
                        path = self.path(project=facts["project"])
                        found, absent = (
                            self.send(
                                "GET",
                                path
                                + url(
                                    _filter(
                                        what,
                                        facts["name"],
                                        facts["job"],
                                        run,
                                        unused,
                                        missing=missing,
                                    )
                                ),
                                user=user,
                            )
                            for missing in (False, True)
                        )
                        status, raw = found
                        answer = body(raw)
                        if listed:
                            # Whoever may list the run finds it, and not the missing one.
                            self.assertEqual(
                                (status, [r["execution_id"] for r in answer["executions"]]),
                                (200, [run]),
                            )
                            self.assertEqual(body(absent[1])["executions"], [])
                            continue
                        # Kept out: byte for byte the answer for a run that does not
                        # exist, whatever the caller's standing.
                        self.assertEqual(found, absent)
                        if user in members[facts["project"]]:
                            # A member of a Project the Platform is not granted to.
                            self.assertEqual(answer["reason"], "platform_not_granted")
                            self.assertEqual(answer["executions"], [])
                        else:
                            self.assertEqual((status, answer), NOT_FOUND)
                        # The same two values, looked up across every Project.
                        self.assertEqual(
                            *(
                                self.send(
                                    "GET",
                                    "/api/executions/lookup"
                                    + url(
                                        {"q": self.looks(what, facts, run, unused, missing=missing)}
                                    ),
                                    user=user,
                                )
                                for missing in (False, True)
                            )
                        )

        # The values are the right ones: whoever may list a run finds it, by each
        # way, on both routes.
        for user, project, run in (
            (self.outsider, self.other, self.theirs),
            (self.everywhere, self.other, self.theirs),
            (self.everywhere, self.project, self.alpha_run),
            (self.owner, self.project, self.alpha_run),
            (self.viewer, self.project, self.removed_run),
        ):
            facts = self.runs()[run]
            for what in WAYS:
                with self.subTest(user=user, what=what):
                    found = _filter(what, facts["name"], facts["job"], run, 0, missing=False)
                    self.assertEqual(self.ids(user, project, **found), [run])
                    # A lookup searches IDs, never names.
                    expected = [] if "name" in what else [run]
                    self.assertEqual(
                        [
                            m["execution_id"]
                            for m in self.matches(
                                self.looks(what, facts, run, 0, missing=False), user
                            )
                        ],
                        expected,
                    )
        # The Owner of a Project whose Platform grant was revoked finds none of
        # its runs, though they are still theirs.
        self.assertEqual(
            [
                m["execution_id"]
                for m in self.matches(str(self.job_of()[self.gamma_run]), self.gamma_owner)
            ],
            [],
        )


class LookupTests(_IsolationBase):
    def test_a_run_is_looked_up_if_and_only_if_its_projects_listing_shows_it(self):
        for label, user in self.callers().items():
            for run, facts in self.runs().items():
                for query in (run, run[:8].upper(), str(facts["job"])):
                    with self.subTest(caller=label, run=facts["name"], query=query):
                        found = self.matches(query, user)
                        status, answer = self.listing(user, facts["project"], q=run)
                        listed = status == 200 and [
                            row["execution_id"] for row in answer["executions"]
                        ] == [run]
                        if listed:
                            [match] = found
                            self.assertEqual(match["execution_id"], run)
                            self.assertEqual(match["project_id"], str(facts["project"]))
                        else:
                            self.assertEqual(found, [])
                        self.assertEqual(listed, self.lists(facts["project"], user))

    def test_a_match_shows_only_where_a_run_is_and_what_it_is(self):
        [row] = self.rows(q=self.alpha_run)
        expected = {
            "project_id": str(self.project),
            "project_name": "alpha",
            "execution_id": self.alpha_run,
            "state": "SUCCEEDED",
            "function": {"module": MODULE, "qualname": "alpha_only"},
            "created_at": row["created_at"],
            "attempt": 1,
        }
        # Found by its Slurm job ID: the attempt that matched is reported.
        self.assertEqual(
            self.matches(str(row["slurm_job_id"])), [expected | {"matched_attempt": 1}]
        )
        # By its Execution ID, or the first characters of it: no job ID was
        # searched, so none is reported, though the latest attempt is still named.
        for query in (self.alpha_run, self.alpha_run[:8].upper()):
            with self.subTest(query=query):
                self.assertEqual(self.matches(query), [expected | {"matched_attempt": 0}])
        # Never in a match: who owns it, what it wrote, or how it was resourced.
        raw = self.send(
            "GET", "/api/executions/lookup" + url({"q": self.alpha_run}), user=self.member
        )[1].decode()
        for hidden in ("owner", "mine", "error", "resources", "account", "options", "workdir"):
            self.assertNotIn(hidden, raw)
        self.assertNotIn("member", raw)

    def test_a_query_with_no_id_in_it_finds_nothing_and_is_not_looked_up(self):
        self.make_run(name="train_step")
        with (
            mock.patch.object(
                ExecutionAccess, "listable_projects", side_effect=AssertionError("asked")
            ) as projects,
            mock.patch.object(
                ExecutionRegistry, "find_runs", side_effect=AssertionError("asked")
            ) as found,
        ):
            for query in (None, "", "   ", "train", "alpha_only", "deadbeef run"):
                with self.subTest(query=query):
                    status, raw = self.send(
                        "GET",
                        "/api/executions/lookup" + url({"q": query} if query is not None else {}),
                        user=self.member,
                    )
                    self.assertEqual((status, raw), (200, EMPTY))
            self.assertEqual((projects.call_count, found.call_count), (0, 0))
        # A query that is too long or holds a NUL character is refused.
        for query in ("q" * 201, "a\x00b"):
            with self.subTest(query=query):
                status, raw = self.send(
                    "GET", "/api/executions/lookup" + url({"q": query}), user=self.member
                )
                self.assertEqual(status, 400, raw)
                self.assertEqual(body(raw)["error"], "invalid_request")
                self.assertNotIn(query.strip("\x00")[:20], raw.decode())

    def test_the_lookup_asks_for_at_most_the_newest_ten_runs_and_keeps_their_order(self):
        runs = [self.make_run(name="train_step") for _ in range(LOOKUP_LIMIT + 2)]
        # What the registry answers for a search with many matches, newest first.
        wanted = set(runs)
        listed = [
            row
            for row in self.registry.list_latest(
                self.project, platform_id=self.platform_id, limit=20
            )
            if row.execution.execution_id in wanted
        ]
        self.assertEqual([row.execution.execution_id for row in listed], runs[::-1])
        with mock.patch.object(ExecutionRegistry, "find_runs", return_value=listed) as found:
            answer = self.matches("12345678")
        found.assert_called_once()
        self.assertEqual(found.call_args.kwargs["limit"], LOOKUP_LIMIT)
        self.assertEqual([m["execution_id"] for m in answer], runs[::-1][:LOOKUP_LIMIT])
        # For a real search, each run is found by its own job ID, alone.
        for run in (runs[0], runs[-1]):
            [match] = self.matches(str(self.job_ids(run)[run]))
            self.assertEqual((match["execution_id"], match["matched_attempt"]), (run, 1))
        # A run of a Project the caller may not list is never among the matches.
        self.assertEqual([m["execution_id"] for m in self.matches(self.theirs)], [])

    def test_the_lookup_makes_no_audit_record_for_a_project_it_leaves_out(self):
        for user, query in (
            (self.outsider, self.alpha_run),
            (self.removed, self.alpha_run),
            (self.removed, self.removed_run),
            (self.gamma_owner, self.gamma_run),
            (self.gamma_owner, self.alpha_run),
            (self.everywhere, self.gamma_run),
            (self.member, WAS),
        ):
            with self.subTest(caller=user, query=query):
                self.cookie(user)  # a session of its own is recorded when it is made
                before = self.audited_by(user)
                self.assertEqual(self.matches(query, user), [])
                self.assertEqual(self.audited_by(user), before)
        # Nor for a Project it does list: a lookup is a read, recorded nowhere.
        before = self.audited_by(self.member)
        self.assertEqual(
            [m["execution_id"] for m in self.matches(self.alpha_run)], [self.alpha_run]
        )
        self.assertEqual(self.audited_by(self.member), before)

    def test_a_timeout_is_never_answered_as_no_match(self):
        with mock.patch.object(
            ExecutionRegistry, "find_runs", side_effect=ListingTimeoutError("too long")
        ) as found:
            status, raw = self.send(
                "GET", "/api/executions/lookup" + url({"q": "12345678"}), user=self.member
            )
            self.assertEqual((status, body(raw)["error"]), (503, "listing_timeout"))
            self.assertEqual(found.call_count, 1)
            self.assertIn("start time", body(raw)["message"])
        # The listing says the same of its own timeout, never a partial page.
        with mock.patch.object(
            ExecutionRegistry, "list_latest", side_effect=ListingTimeoutError("too long")
        ) as listed:
            status, answer = self.listing(q="alpha")
            self.assertEqual((status, answer["error"]), (503, "listing_timeout"))
            self.assertEqual(listed.call_count, 1)
        # Nothing is answered in their place, and both are served again.
        self.assertEqual(len(self.matches("12345678")), 0)
        self.assertEqual(self.ids(q="alpha"), [self.alpha_run])


class AuthenticationTests(_SearchBase):
    def test_both_routes_need_a_session_and_refuse_other_tokens(self):
        run = self.make_run(name="train_step")
        job = self.job_ids(run)[run]
        for path in (
            self.path() + url({"q": "train"}),
            self.path() + url({"job_id": job}),
            "/api/executions/lookup" + url({"q": str(job)}),
        ):
            with self.subTest(path=path):
                # Nobody: a session is asked for.
                status, raw = self.send("GET", path)
                self.assertEqual((status, body(raw)), (401, {"error": "unauthenticated"}))
                # A service token this listener does not know.
                status, raw = self.send("GET", path, bearer="nest_svc_" + secrets.token_urlsafe(32))
                self.assertEqual((status, body(raw)), (401, {"error": "unauthenticated"}))
                # A CLI session of a member, as `nest` sends it.
                for scope in ("projects:read", "jobs:run"):
                    status, raw = self.send("GET", path, bearer=self.token(self.member, scope))
                    self.assertEqual(status, 200, raw)
                    self.assertIn(run.encode(), raw)
                # Only `GET`.
                status, raw = self.send("POST", path, user=self.member)
                self.assertEqual(status, 405, raw)


class ServiceAndApiTokenTests(_ServiceBase, _SearchBase):
    def setUp(self):
        super().setUp()
        # The listener with the workload exchange on, as a deployment serving CI has it.
        self.http.server.service_access = ServiceAccess(self.db, self.audit)

    def refused_paths(self, run: str, job: int) -> list[str]:
        return [
            self.path(),
            self.path() + url({"q": "train"}),
            self.path() + url({"job_id": job}),
            self.path() + url({"gpu_type": "h200"}),
            self.path() + url({"environment_digest": DIGEST_A}),
            self.path() + url({"gpu_type": "h200", "environment_digest": DIGEST_A}),
            "/api/executions/lookup" + url({"q": str(job)}),
            "/api/executions/lookup" + url({"q": run}),
        ]

    def test_a_service_token_is_refused_before_any_run_is_read(self):
        run = self.make_run(name="train_step")
        job = self.job_ids(run)[run]
        before = self.audited_by(self.member)
        for path in self.refused_paths(run, job):
            with self.subTest(path=path):
                status, raw = self.send("GET", path, bearer=self.svc)
                self.assertEqual(
                    (status, body(raw)),
                    (403, {"error": "forbidden", "reason": "service_principal"}),
                )
                self.assertNotIn(run.encode(), raw)
        # The refusals are the service API's own, recorded for its principal.
        self.assertEqual(self.audited_by(self.member), before)

    def test_an_api_token_is_refused_before_any_run_is_read(self):
        run = self.make_run(name="train_step")
        job = self.job_ids(run)[run]
        status, raw = self.send(
            "POST",
            "/api/account/api-tokens",
            user=self.owner,
            body={
                "name": "canopy",
                "scopes": ["usage.read"],
                "project_ids": [str(self.project)],
                "expires_in_days": 30,
            },
        )
        self.assertEqual(status, 201, raw)
        value = body(raw)["value"]
        for path in self.refused_paths(run, job):
            with self.subTest(path=path):
                status, raw = self.send("GET", path, bearer=value)
                self.assertEqual(
                    (status, body(raw)), (403, {"error": "forbidden", "reason": "api_token"})
                )
                self.assertNotIn(run.encode(), raw)
        self.assertNotIn(value.encode(), raw)
