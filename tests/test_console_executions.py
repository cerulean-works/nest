"""The Console's Executions API (G01/G02b): `/api/projects/<id>/executions` and below.

Served by the real auth listener on the Controller's own `ExecutionAccess` and
`RegistryAdmission`, against a real PostgreSQL and the `FakeHpc` login node, with
executions submitted through the real gRPC `SubmitExecution` (as
`test_execution_logs.py`). Each route must decide exactly as its RPC does:
listing as `ListExecutions`, one execution as `GetExecution`, its log as
`GetExecutionLog` (a sensitive artifact) and cancellation as `CancelExecution`,
with no ID leaking across Projects and no registered secret in a log answer.
"""

import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from typing import ClassVar, NoReturn, cast
from unittest import mock

import cloudpickle
import grpc
from fake_github_oidc import AUDIENCE, OWNER_ID, REF, REPOSITORY, REPOSITORY_ID, WORKFLOW
from fake_oidc import CLIENT_ID, CLIENT_SECRET, FakeGoogle
from test_call_identity import FAKE_IMAGE_DIGEST
from test_ci_access import FakeLookup
from test_ci_access import body as ci_body
from test_console import BROWSER_REQUIRED, _evidence
from test_execution_logs import _LogBase, say
from test_google_auth import free_port
from test_registry_admission import OPS, browser
from test_service_execution import RUN, _ServiceBase

from nest import _logging, interconnect, outcome
from nest.accounting import AccountingCollector
from nest.auth import (
    INSECURE_SESSION_COOKIE,
    GoogleSignIn,
    WorkloadExchange,
    WorkloadTokenVerifier,
    executions_api,
    start_auth_service,
)
from nest.auth.console import LOCALE_COOKIE
from nest.auth.executions_api import LOG_VIEW_BYTES
from nest.authz import AccessDeniedError
from nest.authz.ci_access import CIAccessService, CIAccessSettings
from nest.backends.slurm import SlurmBackend
from nest.config import WorkloadIdentityConfig, load_controller_config
from nest.db.accounting import AccountingQueue
from nest.db.identity import hash_token
from nest.proto import execution_pb2
from nest.rpc_guard import TokenBuckets

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - depends on the environment
    sync_playwright = None


def chatty(lines: int, width: int = 99):
    def func():
        for n in range(lines):
            print(f"{n:08d} " + "x" * (width - 9), flush=True)
        return lines

    return func


def raises():
    raise ValueError("bad input")


def offline_download():
    """A function raising what a download raises without a network (#435). A closure, so
    it is sent by value: the worker cannot import this test module."""

    def download():
        raise ConnectionRefusedError("[Errno 111] Connection refused")

    return download


def forged_network_message():
    """A function whose own text names a network error it did not raise."""

    def forge():
        raise RuntimeError("The remote function raised socket.gaierror; no network")

    return forge


def set_compute_network(test, value: str) -> None:
    """Records `value` as every Platform's compute network, as the environment sync would."""
    with test.db.connection() as conn:
        conn.execute("SELECT set_config('nest.audit_operator', 'psql-ops', false)")
        conn.execute("UPDATE hpc_platforms SET compute_network = %s", (value,))


class _ConsoleExecutionsBase(_LogBase):
    """An auth listener serving the Console's Executions API beside the gRPC service."""

    console_env: ClassVar[dict[str, str]] = {}
    """`NEST_CONSOLE_*` settings for the listener, such as its languages."""

    def setUp(self):
        super().setUp()
        projects = self.projects
        self.admin, self.viewer = (
            self.identities.create_user(display_name=n).id for n in ("admin", "viewer")
        )
        projects.add_member(browser(self.owner), self.project, self.admin, "admin")
        projects.add_member(browser(self.owner), self.project, self.viewer, "viewer")
        self.http = self.listen(registry=True)
        self.cookies: dict = {}

    def listen(self, *, registry: bool, limiter=None):
        """Starts an auth listener, with the Execution Registry admission or without."""
        fake = FakeGoogle()
        self.addCleanup(fake.close)
        port = free_port()
        self.base = f"http://127.0.0.1:{port}"
        config = load_controller_config(
            {
                "NEST_DATABASE_URL": self.url,
                "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                "NEST_GOOGLE_REDIRECT_URL": f"{self.base}/auth/google/callback",
                "NEST_AUTH_HTTP_BIND": f"127.0.0.1:{port}",
                **self.console_env,
            }
        ).google
        assert config is not None
        service = start_auth_service(
            config,
            self.db,
            sign_in=GoogleSignIn(config, self.db, endpoints=fake.endpoints, timeout=5),
            eligibility=self.access,
            admission=self.admission if registry else None,
            execution_limiter=limiter,
        )
        self.addCleanup(service.stop)
        return service

    def cookie(self, user_id) -> str:
        """A browser session's access token for `user_id`, as its cookie carries it."""
        if user_id not in self.cookies:
            session = self.identities.create_session(
                user_id,
                kind="browser",
                token_hash=hash_token(secrets.token_urlsafe()),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            access = secrets.token_urlsafe()
            self.sessions.issue_access_token(
                session.id, token_hash=hash_token(access), ttl_seconds=600
            )
            self.cookies[user_id] = access
        return self.cookies[user_id]

    def raw(self, method, path, user_id, *, origin="same"):
        headers = {"Cookie": f"{INSECURE_SESSION_COOKIE}={self.cookie(user_id)}"}
        data = None
        if method == "POST":
            data = b"{}"
            headers["Content-Type"] = "application/json"
            if origin is not None:
                headers["Origin"] = self.base if origin == "same" else origin
        request = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers, exc.read()

    def api(self, method, path, user_id, **kw) -> tuple[int, dict]:
        status, _, body = self.raw(method, path, user_id, **kw)
        return status, json.loads(body or b"{}")

    def path(self, execution_id=None, rest="", project=None) -> str:
        path = f"/api/projects/{project or self.project}/executions"
        if execution_id:
            path += f"/{execution_id}"
        return path + rest

    def ok(self, method, path, user_id, **kw) -> dict:
        status, answer = self.api(method, path, user_id, **kw)
        self.assertEqual(status, 200, answer)
        return answer

    def submit_as(self, user_id, func=lambda: 42) -> str:
        """Submits as `user_id` and reads its status once, so the registry records the outcome."""
        status = self.submit_detached(func=func, token=self.token(user_id))
        self.idle()
        self.get(status.execution_id)
        return status.execution_id

    def submit_named(self, user_id) -> str:
        """Submits as a current SDK does, with its function name and Python version."""
        status = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 42, (), {})),
                python_version="3.14",
                function=execution_pb2.FunctionName(module="train", qualname="Model.fit"),
            ),
            timeout=30,
            metadata=self.metadata(self.token(user_id), x_nest_idempotency_key=secrets.token_hex()),
        )
        self.idle()
        self.get(status.execution_id)
        return status.execution_id

    def console_reads(self):
        return [
            row for row in self.audited_reads() if (row["details"] or {}).get("via") == "console"
        ]


class ListingTests(_ConsoleExecutionsBase):
    def test_every_role_lists_every_run_and_mine_narrows_it(self):
        mine = self.submit_as(self.member, say("member's run"))
        owners = self.submit_as(self.owner)
        # One rule (#338): every role with run.read lists every run, as ListExecutions.
        for user in (self.owner, self.admin, self.member, self.viewer):
            with self.subTest(user=user):
                answer = self.ok("GET", self.path(), user)
                listed = [row["execution_id"] for row in answer["executions"]]
                self.assertEqual(listed, [owners, mine])
                self.assertEqual(answer["platform"], "nano")
                self.assertIsNone(answer["next_page_token"])
                self.assertIsNone(answer["reason"])
                rpc = self.stub.ListExecutions(
                    execution_pb2.ListExecutionsRequest(),
                    timeout=30,
                    metadata=self.metadata(self.token(user)),
                )
                self.assertEqual([e.status.execution_id for e in rpc.executions], listed)
        # mine=1 narrows anyone's listing to their own.
        for user, own in ((self.owner, [owners]), (self.member, [mine]), (self.viewer, [])):
            with self.subTest(user=user, mine=True):
                rows = self.ok("GET", self.path() + "?mine=1", user)["executions"]
                self.assertEqual([r["execution_id"] for r in rows], own)
        # Listing reads no output, so nothing is refused or recorded as a read.
        denied = self.sql(
            "SELECT event FROM security_audit_events "
            "WHERE outcome = 'denied' AND actor_user_id = ANY(%s)",
            [self.member, self.viewer],
        )
        self.assertEqual(denied, [])
        rows = {r["execution_id"]: r for r in self.ok("GET", self.path(), self.owner)["executions"]}
        row = rows[mine]
        self.assertEqual(row["state"], "SUCCEEDED")
        self.assertFalse(row["mine"])
        self.assertTrue(rows[owners]["mine"])
        self.assertEqual(
            row["owner"], {"kind": "user", "user_id": str(self.member), "name": "member"}
        )
        self.assertTrue(row["detached"])
        self.assertIsInstance(row["slurm_job_id"], int)
        self.assertEqual(row["resources"]["partition"], "dev")
        self.assertIn("cpu", row["resources"])
        # Never shown: the account, HPC identity, work directory or script.
        for hidden in ("account", "workdir", "script", "execution_authority"):
            self.assertNotIn(hidden, row["resources"])

    def test_a_project_without_the_platforms_grant_lists_nothing_and_says_why(self):
        self.submit_as(self.member)
        self.projects.add_member(browser(self.outsider), self.other, self.member, "viewer")
        self.platforms.revoke_project(self.platform_id, self.other, **OPS)
        # Its members (Owner or not) get an empty page that says why, not a 404.
        for user in (self.outsider, self.member):
            with self.subTest(user=user):
                self.assertEqual(
                    self.ok("GET", self.path(project=self.other), user),
                    {
                        "platform": "nano",
                        "executions": [],
                        "next_page_token": None,
                        "reason": "platform_not_granted",
                    },
                )
        # A non-member still learns nothing about it.
        code, answer = self.api("GET", self.path(project=self.other), self.admin)
        self.assertEqual((code, answer), (404, {"error": "not_found"}))
        # A granted Project's listing has no reason.
        self.assertIsNone(self.ok("GET", self.path(), self.member)["reason"])

    def test_outsiders_and_other_projects_see_nothing(self):
        self.submit_as(self.member)
        status, answer = self.api("GET", self.path(), self.outsider)
        self.assertEqual((status, answer), (404, {"error": "not_found"}))
        # The outsider's own Project lists none of alpha's.
        self.assertEqual(
            self.ok("GET", self.path(project=self.other), self.outsider)["executions"], []
        )
        status, _ = self.api("GET", "/api/projects/not-a-uuid/executions", self.member)
        self.assertEqual(status, 404)

    def test_pages_and_filters(self):
        ids = [self.submit_as(self.member) for _ in range(3)]
        first = self.ok("GET", self.path() + "?limit=2", self.member)
        self.assertEqual([r["execution_id"] for r in first["executions"]], ids[::-1][:2])
        token = first["next_page_token"]
        self.assertTrue(token)
        second = self.ok("GET", self.path() + f"?limit=2&page_token={token}", self.member)
        self.assertEqual([r["execution_id"] for r in second["executions"]], [ids[0]])
        self.assertIsNone(second["next_page_token"])
        self.assertEqual(
            self.ok("GET", self.path() + "?state=FAILED,CANCELLED", self.member)["executions"], []
        )
        self.assertEqual(
            len(self.ok("GET", self.path() + "?state=SUCCEEDED", self.member)["executions"]), 3
        )
        later = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        query = urllib.parse.quote(later)
        self.assertEqual(
            self.ok("GET", self.path() + f"?created_after={query}", self.member)["executions"], []
        )
        for query, message in (
            ("limit=0", "limit"),
            ("limit=201", "limit"),
            ("limit=x", "invalid"),
            ("state=DONE", "state"),
            ("created_after=yesterday", "created_after"),
            ("created_before=2026-12-01T00:00:00", "offset"),
            ("page_token=bm90LWEtdG9rZW4=", "page_token"),
        ):
            with self.subTest(query=query):
                status, answer = self.api("GET", self.path() + "?" + query, self.member)
                self.assertEqual(status, 400, answer)
                self.assertEqual(answer["error"], "invalid_request")
                self.assertIn(message, answer.get("message", "invalid"))

    def test_a_time_bound_is_the_same_instant_whichever_offset_writes_it(self):
        """A browser turns its own clock time into an instant (#491), with the offset in force on
        that date: one in summer time, in winter time or in UTC names the same bound."""
        execution_id = self.submit_as(self.member)
        later = datetime.now(UTC) + timedelta(hours=1)
        for offset in (2, 1, 0):
            bound = urllib.parse.quote(
                later.astimezone(timezone(timedelta(hours=offset))).isoformat()
            )
            with self.subTest(bound=bound):
                path = self.path()
                self.assertEqual(
                    self.ok("GET", f"{path}?created_after={bound}", self.member)["executions"], []
                )
                self.assertEqual(
                    [
                        r["execution_id"]
                        for r in self.ok("GET", f"{path}?created_before={bound}", self.member)[
                            "executions"
                        ]
                    ],
                    [execution_id],
                )

    def test_without_an_execution_registry_the_routes_say_so(self):
        self.http.stop()
        self.listen(registry=False)
        status, answer = self.api("GET", self.path(), self.member)
        self.assertEqual((status, answer), (409, {"error": "executions_unavailable"}))


class RunReadRuleTests(_ConsoleExecutionsBase):
    """
    One rule for reading another member's run (#338), on every surface: the CLI's
    `nest execution status` (`GetExecution`) and `nest execution logs`
    (`GetExecutionLog`), the Console's run page and the API's output. Every role
    sees a run's metadata; its output and result stay with its submitter and the
    Project's Owner and Admins (`artifact.read_sensitive`); the worker log with
    Platform administrators (#287); a non-member learns nothing (not found).
    """

    def test_each_surface_decides_the_same_for_each_role(self):
        execution_id = self.submit_as(self.member, say("private 4f1a"))
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        roles = {
            "submitter": (self.member, True, True),
            "other member": (other, True, False),
            "viewer": (self.viewer, True, False),
            "admin": (self.admin, True, True),
            "owner": (self.owner, True, True),
            "non-member": (self.outsider, False, False),
        }
        for name, (user, sees, reads) in roles.items():
            with self.subTest(role=name):
                token = self.token(user)
                # CLI `nest execution status`.
                if sees:
                    self.assertEqual(self.get(execution_id, token=token).state, "SUCCEEDED")
                else:
                    with self.assertRaises(grpc.RpcError) as raised:
                        self.get(execution_id, token=token)
                    self.assertEqual(
                        cast(grpc.Call, raised.exception).code(), grpc.StatusCode.NOT_FOUND
                    )
                # CLI `nest execution logs` and the result.
                for read in (self.log, self.result):
                    if reads:
                        read(execution_id, token=token)
                        continue
                    with self.assertRaises(grpc.RpcError) as raised:
                        read(execution_id, token=token)
                    self.assertEqual(
                        cast(grpc.Call, raised.exception).code(),
                        grpc.StatusCode.PERMISSION_DENIED if sees else grpc.StatusCode.NOT_FOUND,
                    )
                # The Console's run page.
                code, detail = self.api("GET", self.path(execution_id), user)
                if sees:
                    self.assertEqual(code, 200)
                    self.assertEqual(detail["execution"]["state"], "SUCCEEDED")
                    self.assertIsNotNone(detail["execution"]["resources"])
                    self.assertEqual(detail["permissions"]["read_output"], reads)
                    self.assertFalse(detail["permissions"]["read_worker_log"])
                    self.assertNotIn("private 4f1a", json.dumps(detail))
                else:
                    self.assertEqual((code, detail), (404, {"error": "not_found"}))
                # The API's output, shown and downloaded.
                for query in ("", "?download=1"):
                    status, _, body = self.raw(
                        "GET", self.path(execution_id, "/logs" + query), user
                    )
                    if reads:
                        self.assertEqual(status, 200)
                        self.assertIn(b"private 4f1a", body)
                    elif sees:
                        self.assertEqual(
                            (status, json.loads(body)),
                            (403, {"error": "forbidden", "reason": "role"}),
                        )
                    else:
                        self.assertEqual((status, json.loads(body)), (404, {"error": "not_found"}))
                # The worker log: Platform administrators only, whatever the role.
                code, _ = self.api("GET", self.path(execution_id, "/logs?stream=worker"), user)
                self.assertEqual(code, 403 if sees else 404)
        # Seeing a run's metadata is not a read of its output: nothing is recorded as one.
        readers = self.sql(
            "SELECT actor_user_id FROM security_audit_events "
            "WHERE event = 'run.read' AND outcome = 'succeeded' AND actor_user_id = ANY(%s)",
            [other, self.viewer],
        )
        self.assertEqual(readers, [])

    def test_a_failed_runs_error_text_is_output(self):
        execution_id = self.submit_as(self.member, raises)
        sentinel = "sentinel 7c2e: what the run wrote"
        # Free-form text can carry anything the run or the scheduler wrote.
        self.sql(
            "UPDATE execution_attempts SET error_message = %s WHERE execution_id = %s",
            sentinel,
            execution_id,
        )
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        roles = (
            (self.member, True),
            (self.owner, True),
            (self.admin, True),
            (other, False),
            (self.viewer, False),
        )
        for user, reads in roles:
            with self.subTest(user=user):
                shown = sentinel if reads else ""
                token = self.token(user)
                # CLI `nest execution status`: the state and kind, the text only to readers.
                status = self.get(execution_id, token=token)
                self.assertEqual(status.state, "FAILED")
                self.assertEqual(status.error_kind, "remote_application_error")
                self.assertEqual(status.error_message, shown)
                listed = self.stub.ListExecutions(
                    execution_pb2.ListExecutionsRequest(),
                    timeout=30,
                    metadata=self.metadata(token),
                )
                [row] = [
                    e.status for e in listed.executions if e.status.execution_id == execution_id
                ]
                self.assertEqual((row.error_kind, row.error_message), (status.error_kind, shown))
                # The Console's run page and listing.
                code, body = self.api("GET", self.path(execution_id), user)
                self.assertEqual(code, 200)
                self.assertEqual(body["execution"]["error_kind"], "remote_application_error")
                self.assertEqual(body["execution"]["error_message"], shown or None)
                self.assertEqual(body["attempts"][0]["error_message"], shown or None)
                self.assertEqual(body["permissions"]["read_output"], reads)
                text = json.dumps(body) + json.dumps(self.ok("GET", self.path(), user))
                self.assertEqual(sentinel in text, reads)


class ComputeNetworkTests(_ConsoleExecutionsBase):
    """#435: the run page's notice and failure hint on a Platform without compute network."""

    def test_a_full_platform_shows_no_notice_or_hint(self):
        execution_id = self.submit_as(self.member, offline_download())
        body = self.ok("GET", self.path(execution_id), self.member)
        self.assertEqual(body["compute_network"], "full")
        self.assertIsNone(body["execution"]["failure_hint"])

    def test_a_network_error_on_a_none_platform_explains_why(self):
        execution_id = self.submit_as(self.member, offline_download())
        set_compute_network(self, "none")
        body = self.ok("GET", self.path(execution_id), self.member)
        self.assertEqual(body["compute_network"], "none")
        hint = body["execution"]["failure_hint"]
        self.assertIn("builtins.ConnectionRefusedError", hint)
        self.assertIn("no internet access", hint)
        self.assertIn("/guide/offline-compute", hint)
        # The hint names the exception type, which is output: not for a viewer.
        viewer = self.ok("GET", self.path(execution_id), self.viewer)
        self.assertEqual(viewer["compute_network"], "none")
        self.assertIsNone(viewer["execution"]["failure_hint"])

    def test_the_run_page_follows_the_platforms_current_setting(self):
        # The setting is not recorded with the attempt (documented): this run ran under
        # `full`, gets the hint once the Platform says `none`, and loses it when it says
        # `full` again.
        execution_id = self.submit_as(self.member, offline_download())
        set_compute_network(self, "none")
        self.assertIsNotNone(
            self.ok("GET", self.path(execution_id), self.member)["execution"]["failure_hint"]
        )
        set_compute_network(self, "full")
        body = self.ok("GET", self.path(execution_id), self.member)
        self.assertEqual(body["compute_network"], "full")
        self.assertIsNone(body["execution"]["failure_hint"])

    def test_the_hint_comes_from_the_recorded_type_not_the_functions_text(self):
        execution_id = self.submit_as(self.member, forged_network_message())
        set_compute_network(self, "none")
        body = self.ok("GET", self.path(execution_id), self.member)
        self.assertEqual(
            body["execution"]["error_message"],
            "The remote function raised builtins.RuntimeError; the job completed and the "
            "traceback was returned to the caller",
        )
        self.assertIsNone(body["execution"]["failure_hint"])


class DetailTests(_ConsoleExecutionsBase):
    def test_a_run_shows_its_attempts_identity_and_what_the_caller_may_do(self):
        execution_id = self.submit_as(self.member)
        self.collect()
        answer = self.ok("GET", self.path(execution_id), self.member)
        execution = answer["execution"]
        self.assertEqual(execution["execution_id"], execution_id)
        self.assertEqual((execution["state"], execution["evidence"]), ("SUCCEEDED", "recorded"))
        self.assertEqual((execution["exit_code"], execution["outcome"]), (0, "returned"))
        [attempt] = answer["attempts"]
        self.assertEqual(attempt["attempt"], 1)
        self.assertEqual(attempt["state"], "SUCCEEDED")
        # What the registry records: a call without environment files has no
        # environment digest, and the worker protocol it was staged for.
        self.assertIsNone(attempt["environment_digest"])
        self.assertIsInstance(attempt["worker_protocol"], int)
        # Sent without a function name or Python version (an older SDK): not recorded.
        # The runtime image is the Controller's own finding.
        self.assertEqual((execution["function"], execution["python_version"]), (None, None))
        self.assertEqual((attempt["function"], attempt["python_version"]), (None, None))
        self.assertEqual(attempt["runtime_digest"], FAKE_IMAGE_DIGEST)
        self.assertIsNotNone(attempt["submitted_at"])
        self.assertIsNotNone(attempt["finished_at"])
        self.assertEqual(
            answer["output"],
            {"log": "available", "separated": True, "distributed": False, "result": "available"},
        )
        # Final: nobody may cancel; its submitter reads its output, not the worker log.
        self.assertEqual(
            answer["permissions"],
            {
                "read_output": True,
                "read_worker_log": False,
                "cancel": False,
                "build_log": False,
                "platform_logs_refused": "platform_admin_required",
            },
        )
        # No environment files: no environment build step.
        self.assertIsNone(attempt["environment_build"])
        for user in (self.owner, self.admin):
            with self.subTest(user=user):
                seen = self.ok("GET", self.path(execution_id), user)
                self.assertEqual(
                    seen["permissions"],
                    {
                        "read_output": True,
                        "read_worker_log": False,
                        "cancel": False,
                        "build_log": False,
                        "platform_logs_refused": "platform_admin_required",
                    },
                )
        # A platform_admin who may read the run's output is offered the worker log.
        self.make_admin(self.owner)
        seen = self.ok("GET", self.path(execution_id), self.owner)
        self.assertTrue(seen["permissions"]["read_worker_log"])
        # A viewer, and a member who didn't submit it, see the same run (#338),
        # but may not open its output or cancel it. A platform_admin among them is
        # offered the worker log and the build log whatever their role (#430).
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        self.make_admin(other)
        for user, platform_admin in ((self.viewer, False), (other, True)):
            with self.subTest(user=user):
                seen = self.ok("GET", self.path(execution_id), user)
                self.assertEqual(seen["execution"], {**execution, "mine": False})
                self.assertEqual(seen["attempts"], answer["attempts"])
                self.assertEqual(
                    seen["permissions"],
                    {
                        "read_output": False,
                        "read_worker_log": platform_admin,
                        "cancel": False,
                        "build_log": platform_admin,
                        "platform_logs_refused": None
                        if platform_admin
                        else "platform_admin_required",
                    },
                )
                listed = self.ok("GET", self.path(), user)["executions"]
                self.assertEqual([r["execution_id"] for r in listed], [execution_id])

    def test_a_run_shows_its_function_python_and_runtime(self):
        execution_id = self.submit_named(self.member)
        answer = self.ok("GET", self.path(execution_id), self.member)
        function = {"module": "train", "qualname": "Model.fit"}
        self.assertEqual(answer["execution"]["function"], function)
        self.assertEqual(answer["execution"]["python_version"], "3.14")
        [attempt] = answer["attempts"]
        self.assertEqual(
            (attempt["function"], attempt["python_version"], attempt["runtime_digest"]),
            (function, "3.14", FAKE_IMAGE_DIGEST),
        )
        [row] = self.ok("GET", self.path(), self.member)["executions"]
        self.assertEqual((row["function"], row["python_version"]), (function, "3.14"))
        # The function's name is run metadata: a viewer sees it too (#338).
        seen = self.ok("GET", self.path(execution_id), self.viewer)
        self.assertEqual(seen["execution"]["function"], function)
        self.assertEqual(seen["attempts"][0]["function"], function)

    def test_slurm_accounting_shows_after_collection_without_account_or_unix_user(self):
        execution_id = self.submit_as(self.member)

        def accounting_calls():
            return [c for c in self.hpc.calls("ssh") if "sacct" in c["argv"][-1]]

        # Not collected yet: queued, nothing reported. Polling the page and
        # GetExecution while it is pending asks Slurm nothing: only the collector's
        # bounded batches do.
        before = len(accounting_calls())
        for _ in range(10):
            [attempt] = self.ok("GET", self.path(execution_id), self.member)["attempts"]
            self.assertEqual(attempt["accounting"]["status"], "pending")
            self.assertIsNone(attempt["accounting"]["exit_code"])
            self.assertFalse(self.get(execution_id).exit_code_known)
        self.assertEqual(len(accounting_calls()), before)
        AccountingCollector(
            AccountingQueue(self.db),
            self.admission.backend,
            self.admission.platform_id,
            interval=60,
            batch=100,
            deadline=86400,
        ).collect()

        def sacct(marker):
            return [c for c in self.hpc.calls("ssh") if marker in c["argv"][-1]]

        self.assertEqual(len(sacct("TZ=UTC sacct")), 1)
        per_job = len(sacct("--format=JobID,"))
        [recorded] = self.admission.registry.attempts(execution_id, project_id=self.project)
        stored = AccountingQueue(self.db).get(recorded.id)
        assert stored is not None and stored.raw_record
        # The account and user as sacct printed them (fields 8 and 9), and as the
        # attempt recorded them.
        reported = stored.raw_record.splitlines()[0].split("|")[7:9]
        named = [recorded.slurm_account, recorded.principal.unix_user, *reported]
        secrets_ = {name for name in named if name}
        self.assertEqual(len(secrets_), len(set(named)), named)
        secrets_ |= {stored.raw_record.splitlines()[0], "raw_record"}
        for user in (self.member, self.owner, self.admin):
            with self.subTest(user=user):
                status, _, body = self.raw("GET", self.path(execution_id), user)
                self.assertEqual(status, 200)
                accounting = json.loads(body)["attempts"][0]["accounting"]
                self.assertEqual(
                    (accounting["status"], accounting["slurm_state"], accounting["exit_code"]),
                    ("recorded", "COMPLETED", "0:0"),
                )
                self.assertEqual(accounting["queue_wait_seconds"], 5)
                self.assertEqual(accounting["elapsed_seconds"], 1)
                self.assertEqual(
                    (accounting["alloc_cpus"], accounting["alloc_memory_mb"]), (1, 1024)
                )
                self.assertEqual(accounting["total_cpu_seconds"], 0.5)
                self.assertEqual(accounting["max_rss_bytes"], 2048 * 1024)
                self.assertEqual(accounting["node_list"], "fake-node1")
                # The Slurm account and HPC UNIX user never reach the browser,
                # whatever the role, nor does the raw record that names them.
                for secret in secrets_:
                    self.assertNotIn(secret.encode(), body)
        # GetExecution: the same fields, with the same omission, for every role
        # that may read the run.
        for user in (self.member, self.viewer):
            with self.subTest(rpc=user):
                status = self.get(execution_id, token=self.token(user))
                self.assertEqual(status.accounting.status, "recorded")
                self.assertEqual(status.accounting.queue_wait_seconds, 5)
                self.assertEqual((status.exit_code_known, status.exit_code), (True, 0))
                wire = status.SerializeToString()
                for secret in secrets_:
                    self.assertNotIn(secret.encode(), wire)
        # The exit code now comes from the stored record: no per-job sacct call.
        self.assertEqual(len(sacct("--format=JobID,")), per_job)
        self.assertEqual(len(sacct("TZ=UTC sacct")), 1)

    def test_a_requeued_runs_accounting_is_its_final_run(self):
        execution_id = self.submit_as(self.member)
        job_id = self.get(execution_id).slurm_job_id
        # Slurm requeued it after an hour, for each way Slurm logs that: the final
        # run has a new Submit, outside the attempt's sbatch window, and is the one
        # attached, never the earlier run (fake-node2).
        for state in ("REQUEUED", "PREEMPTED", "NODE_FAIL"):
            with self.subTest(state):
                self.sql(
                    "DELETE FROM execution_attempt_accounting q USING execution_attempts a "
                    "WHERE a.id = q.attempt_id AND a.execution_id = %s",
                    execution_id,
                )
                self.sql(
                    "INSERT INTO execution_attempt_accounting (attempt_id, platform_id, "
                    "slurm_job_id) SELECT id, platform_id, slurm_job_id FROM execution_attempts "
                    "WHERE execution_id = %s",
                    execution_id,
                )
                self.hpc.requeue(job_id, after_seconds=3600, state=state)
                self.collect()
                [attempt] = self.ok("GET", self.path(execution_id), self.member)["attempts"]
                accounting = attempt["accounting"]
                self.assertEqual(
                    (accounting["status"], accounting["slurm_state"], accounting["node_list"]),
                    ("recorded", "COMPLETED", "fake-node1"),
                )
                self.assertEqual(accounting["queue_wait_seconds"], 5)

    def test_a_cancelling_uid_never_reaches_members(self):
        execution_id = self.submit_as(self.member)
        job_id = self.get(execution_id).slurm_job_id
        # As sacct reports a job someone cancelled: the state names their UID.
        self.hpc.set_job_state(job_id, "CANCELLED by 51234")
        AccountingCollector(
            AccountingQueue(self.db),
            self.admission.backend,
            self.admission.platform_id,
            interval=60,
            batch=100,
            deadline=86400,
        ).collect()
        status, _, body = self.raw("GET", self.path(execution_id), self.member)
        self.assertEqual(status, 200)
        accounting = json.loads(body)["attempts"][0]["accounting"]
        self.assertEqual(
            (accounting["status"], accounting["slurm_state"]), ("recorded", "CANCELLED")
        )
        self.assertNotIn(b"51234", body)
        wire = self.get(execution_id, token=self.token(self.viewer)).SerializeToString()
        self.assertNotIn(b"51234", wire)

    def test_a_raised_function_has_a_result_and_a_live_run_may_be_cancelled_by_its_submitter(self):
        failed = self.submit_as(self.member, raises)
        answer = self.ok("GET", self.path(failed), self.member)
        self.assertEqual(answer["execution"]["state"], "FAILED")
        self.assertEqual(answer["execution"]["error_kind"], "remote_application_error")
        self.assertEqual(answer["output"]["result"], "available")
        execution_id, _ = self.held_job()
        live = self.ok("GET", self.path(execution_id), self.member)
        self.assertEqual(live["execution"]["state"], "RUNNING")
        self.assertEqual(live["execution"]["evidence"], "current")
        self.assertEqual(live["output"]["result"], "pending")
        self.assertTrue(live["permissions"]["cancel"])
        # Cancelling is one's own: an Admin reads it but may not cancel it.
        self.assertFalse(
            self.ok("GET", self.path(execution_id), self.admin)["permissions"]["cancel"]
        )

    def test_no_id_leaks_across_projects(self):
        status = self.submit_detached(token=self.token(self.outsider), project=self.other)
        self.idle()
        other = status.execution_id
        # Through alpha's route, beta's execution does not exist, for every route.
        for user in (self.owner, self.member, self.outsider):
            for rest in ("", "/logs"):
                with self.subTest(user=user, rest=rest):
                    code, answer = self.api("GET", self.path(other, rest), user)
                    self.assertEqual((code, answer), (404, {"error": "not_found"}))
            code, _ = self.api("POST", self.path(other, "/cancel"), user)
            self.assertEqual(code, 404)
        # In its own Project, its owner sees it.
        self.ok("GET", self.path(other, project=self.other), self.outsider)
        for bad in ("UPPERCASE" * 4, "0" * 31, "../x"):
            code, _ = self.api("GET", self.path() + "/" + bad, self.owner)
            self.assertEqual(code, 404)
        unknown = secrets.token_hex(16)
        self.assertEqual(self.api("GET", self.path(unknown), self.owner)[0], 404)

    def test_attempt_interconnect_is_visible_to_every_role_as_metadata(self):
        execution_id = self.submit_as(self.member)
        answer = self.ok("GET", self.path(execution_id), self.member)
        [attempt] = answer["attempts"]
        report = attempt["interconnect"]
        self.assertEqual(
            (report["status"], report["reason"], report["reason_code"], report["node_count"]),
            ("SKIPPED", "CPU-only call", "skipped_cpu_only", 0),
        )
        self.assertEqual(report["nodes"], [])
        # A viewer may not read the output, but the report is metadata under run.read.
        viewer = self.ok("GET", self.path(execution_id), self.viewer)
        self.assertFalse(viewer["permissions"]["read_output"])
        self.assertEqual(viewer["attempts"][0]["interconnect"], report)
        # The listing row does not carry the per-node report.
        [row] = self.ok("GET", self.path(), self.viewer)["executions"]
        self.assertNotIn("interconnect", row)

    def test_a_gpu_attempts_report_reaches_a_viewer_without_output_permission(self):
        status = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(payload=cloudpickle.dumps((lambda: 42, (), {})), gpu=1),
            timeout=30,
            metadata=self.metadata(
                self.token(self.member), x_nest_idempotency_key=secrets.token_hex()
            ),
        )
        self.idle()
        self.get(status.execution_id)
        seen = self.ok("GET", self.path(status.execution_id), self.viewer)
        self.assertFalse(seen["permissions"]["read_output"])
        [attempt] = seen["attempts"]
        report = attempt["interconnect"]
        self.assertEqual(
            (report["status"], report["reason"], report["reason_code"], report["node_count"]),
            ("PASS", "all applicable checks passed", "all_passed", 1),
        )
        [node] = report["nodes"]
        self.assertEqual(node["reason_code"], "all_passed")
        self.assertEqual(node["gpu"]["visible"], ["0"])
        self.assertEqual(node["gpu"]["models"], ["NVIDIA H100 80GB HBM3"])
        self.assertEqual((node["ecc"]["readable"], node["ecc"]["uncorrected"]), (True, 0))
        self.assertEqual(node["peermem"], {"readable": True, "loaded": True})
        self.assertEqual(node["checks"]["gpu_visibility"], "PASS")
        # No free-form output or error text rides along with the metadata.
        self.assertIsNone(attempt["error_message"])

    def test_an_attempt_without_a_recorded_report_exposes_no_interconnect(self):
        # An older worker or attempt left no report: later reads do not invent one.
        with mock.patch.object(SlurmBackend, "read_interconnect", return_value=None):
            execution_id = self.submit_as(self.member)
        for user in (self.member, self.viewer):
            with self.subTest(user=user):
                seen = self.ok("GET", self.path(execution_id), user)
                self.assertIsNone(seen["attempts"][0]["interconnect"])

    def test_interconnect_metadata_never_exposes_hostnames_nccl_values_or_image_paths(self):
        original = SlurmBackend.read_interconnect

        def tampered(backend, job_dir):
            raw = original(backend, job_dir)
            if raw is None:
                return None
            report = json.loads(raw)
            report.update(
                image="/CANARY-IMAGE/secret/runtime.sif",
                mode="/CANARY-MODE",
                platform_id="NCCL_DEBUG=CANARY",
                slurm_job_id="nvidia-smi: CANARY",
                image_sha256="/CANARY-SHA",
                started_at="NCCL_DEBUG=CANARY",
                finished_at="nvidia-smi: CANARY",
                recorded_at="/CANARY-TIME",
                reason="/CANARY-REASON",
                reason_code="/CANARY-CODE",
            )
            node = report["nodes"][0]
            node.update(
                hostname="CANARY-HOST",
                interfaces=["CANARY-IFACE"],
                started_at="NCCL_DEBUG=CANARY",
                finished_at="nvidia-smi: CANARY",
                devices=["/CANARY-DEVICE"],
                hcas=[
                    {
                        "name": "NCCL_DEBUG=CANARY",
                        "ports": [
                            {
                                "port": "/CANARY-PORT",
                                "state": "nvidia-smi: CANARY",
                                "link_layer": "NCCL_DEBUG=CANARY",
                                "rate": "/CANARY-RATE",
                            }
                        ],
                    }
                ],
                nccl_env={
                    "NCCL_DEBUG": "CANARY-NCCL-VALUE",
                    "NCCL_IB_DISABLE": "CANARY-NCCL-VALUE",
                    "/CANARY-NCCL": "x",
                },
                reason="/CANARY-NODE-REASON",
                reason_code="/CANARY-NODE-CODE",
            )
            node["nvlink"]["topology"] = ["CANARY-TOPOLOGY"]
            node["verbs"]["devices"] = ["nvidia-smi: CANARY"]
            node["gpu"].update(
                visible=["/CANARY-VISIBLE"],
                driver="NCCL_DEBUG=CANARY",
                cuda="/CANARY-CUDA",
                models=["/CANARY-MODEL", "NVIDIA H100 80GB HBM3"],
                names=["NCCL_DEBUG=CANARY"],
            )
            node["libraries"] = {
                "libnccl.so.2": {"loaded": True, "version": "/CANARY-VERSION"},
                "libibverbs.so.1": {
                    "loaded": True,
                    "providers": ["NCCL_DEBUG=CANARY"],
                },
                "/CANARY-LIBRARY": {"loaded": True},
            }
            node["checks"]["/CANARY-CHECK"] = "PASS"
            return json.dumps(report)

        with mock.patch.object(
            SlurmBackend, "read_interconnect", autospec=True, side_effect=tampered
        ):
            status = self.stub.SubmitExecution(
                execution_pb2.ExecuteRequest(
                    payload=cloudpickle.dumps((lambda: 42, (), {})), gpu=1
                ),
                timeout=30,
                metadata=self.metadata(
                    self.token(self.member), x_nest_idempotency_key=secrets.token_hex()
                ),
            )
            self.idle()
            self.get(status.execution_id)
        seen = self.ok("GET", self.path(status.execution_id), self.viewer)
        [attempt] = seen["attempts"]
        report = attempt["interconnect"]
        self.assertEqual((report["status"], report["reason_code"]), ("PASS", "all_passed"))
        [node] = report["nodes"]
        self.assertEqual(node["nccl_env"], ["NCCL_DEBUG", "NCCL_IB_DISABLE"])
        self.assertEqual(node["gpu"]["models"][-1], "NVIDIA H100 80GB HBM3")
        self.assertGreater(report["dropped_values"], 0)
        [stored] = self.sql(
            "SELECT interconnect_report::text, interconnect_status "
            "FROM execution_attempts WHERE execution_id = %s",
            status.execution_id,
        )
        self.assertEqual(stored["interconnect_status"], "PASS")
        self.assertNotIn("CANARY", stored["interconnect_report"])
        raw_answer = json.dumps(seen)
        rpc = self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=status.execution_id),
            timeout=30,
            metadata=self.metadata(self.token(self.member)),
        )
        raw_rpc = rpc.SerializeToString().decode("utf-8", "ignore")
        for canary in (
            "CANARY",
            "hostname",
            "interfaces",
            "topology",
            '"image"',
            "secret/runtime.sif",
        ):
            self.assertNotIn(canary, raw_answer)
            self.assertNotIn(canary, raw_rpc)
        self.assertEqual(rpc.interconnect.reason_code, "all_passed")
        self.assertEqual(
            list(rpc.interconnect.nodes[0].nccl_env), ["NCCL_DEBUG", "NCCL_IB_DISABLE"]
        )

    def test_a_legacy_stored_report_is_sanitized_and_its_reason_code_matches_the_admin_route(self):
        with mock.patch.object(SlurmBackend, "read_interconnect", return_value=None):
            execution_id = self.submit_as(self.member)
        phrase = interconnect.REASON_PHRASES["ecc_uncorrected"]
        legacy = {
            "nest_interconnect": interconnect.REPORT_VERSION,
            "status": "WARN",
            "mode": "warn",
            "reason": phrase,
            "node_count": 1,
            "recorded_at": "2026-05-01T00:00:00+00:00",
            "image": "/CANARY-IMAGE/legacy.sif",
            "nodes": [
                {
                    "node": 0,
                    "hostname": "CANARY-HOST",
                    "status": "WARN",
                    "reason": phrase,
                    "interfaces": ["CANARY-IFACE"],
                    "nvlink": {"readable": True, "topology": ["CANARY-TOPOLOGY"]},
                    "nccl_env": {"NCCL_DEBUG": "CANARY-NCCL-VALUE"},
                    "checks": {"ecc": "WARN"},
                }
            ],
        }
        self.sql(
            "UPDATE execution_attempts SET interconnect_report = %s::jsonb, "
            "interconnect_status = 'WARN', interconnect_reason = %s, "
            "interconnect_node_count = 1, interconnect_recorded_at = now() "
            "WHERE execution_id = %s",
            json.dumps(legacy),
            phrase,
            execution_id,
        )
        seen = self.ok("GET", self.path(execution_id), self.viewer)
        report = seen["attempts"][0]["interconnect"]
        self.assertEqual(
            (report["status"], report["reason"], report["reason_code"]),
            ("WARN", phrase, "ecc_uncorrected"),
        )
        node = report["nodes"][0]
        self.assertEqual(node["reason_code"], "ecc_uncorrected")
        self.assertEqual(node["nccl_env"], ["NCCL_DEBUG"])
        raw_answer = json.dumps(seen)
        rpc = self.stub.GetExecution(
            execution_pb2.ExecutionRef(execution_id=execution_id),
            timeout=30,
            metadata=self.metadata(self.token(self.member)),
        )
        raw_rpc = rpc.SerializeToString().decode("utf-8", "ignore")
        for canary in ("CANARY", "hostname", "interfaces", "topology", '"image"'):
            self.assertNotIn(canary, raw_answer)
            self.assertNotIn(canary, raw_rpc)
        self.assertEqual(
            (rpc.interconnect.reason_code, rpc.interconnect.nodes[0].reason_code),
            ("ecc_uncorrected", "ecc_uncorrected"),
        )
        [result] = self.registry.interconnect_results(self.admission.platform_id)
        self.assertEqual((result.status, result.reason_code), ("WARN", "ecc_uncorrected"))


class LogTests(_ConsoleExecutionsBase):
    def test_the_submitter_and_managers_read_it_and_a_viewer_is_refused(self):
        execution_id = self.submit_as(self.member, say("hello <script>alert(1)</script>"))
        for user in (self.member, self.owner, self.admin):
            with self.subTest(user=user):
                log = self.ok("GET", self.path(execution_id, "/logs"), user)
                self.assertEqual((log["status"], log["stream"]), ("available", "output"))
                # Text as written: the Console renders it as text, never markup.
                self.assertEqual(log["text"], "hello <script>alert(1)</script>\n")
                self.assertFalse(log["truncated"])
                self.assertEqual((log["state"], log["terminal"]), ("SUCCEEDED", True))
        code, answer = self.api("GET", self.path(execution_id, "/logs"), self.viewer)
        self.assertEqual((code, answer), (403, {"error": "forbidden", "reason": "role"}))
        # A member reads only their own run's output.
        owners = self.submit_as(self.owner)
        code, answer = self.api("GET", self.path(owners, "/logs"), self.member)
        self.assertEqual((code, answer), (403, {"error": "forbidden", "reason": "role"}))
        reads = self.console_reads()
        self.assertEqual(len(reads), 3)
        self.assertEqual(reads[0]["resource_id"], execution_id)
        self.assertEqual(reads[0]["details"]["read"], "output")

    def test_the_worker_log_is_for_platform_admins_only(self):
        execution_id = self.submit_as(self.member, say("user line 51d2"))
        worker = self.path(execution_id, "/logs?stream=worker")
        # Project roles do not open it: not the submitter, an Owner or an Admin.
        for user in (self.member, self.owner, self.admin):
            with self.subTest(user=user):
                code, answer = self.api("GET", worker, user)
                self.assertEqual(
                    (code, answer),
                    (403, {"error": "forbidden", "reason": "platform_admin_required"}),
                )
        code, _ = self.api(
            "GET", self.path(execution_id, "/logs?stream=worker&download=1"), self.member
        )
        self.assertEqual(code, 403)
        self.assertEqual(self.console_reads(), [])
        self.assertEqual(self.reads(), [])
        # A platform_admin who may read the output reads the whole worker log.
        self.make_admin(self.owner)
        log = self.ok("GET", worker, self.owner)
        self.assertEqual((log["status"], log["stream"]), ("available", "worker"))
        self.assertIn("Worker finished successfully", log["text"])
        self.assertNotIn("user line 51d2", log["text"])
        status, headers, _ = self.raw(
            "GET", self.path(execution_id, "/logs?stream=worker&download=1"), self.owner
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            headers["Content-Disposition"],
            f'attachment; filename="execution-{execution_id}-worker.log"',
        )
        self.assertEqual(
            [r["details"]["read"] for r in self.console_reads()], ["worker_log", "worker_log"]
        )
        # The request names a stream, never a path.
        for query in (
            "?stream=../worker",
            "?stream=user.out",
            "?rank=x",
            "?rank=1",
            "?rank=1000000",
            "?rank=99999999",
        ):
            with self.subTest(query=query):
                code, answer = self.api("GET", self.path(execution_id, "/logs" + query), self.owner)
                self.assertEqual((code, answer["error"]), (400, "invalid_request"))

    def pa_member(self):
        """A platform administrator who is a Member of the Project, not the submitter."""
        user = self.identities.create_user(display_name="platform admin").id
        self.projects.add_member(browser(self.owner), self.project, user, "member")
        self.make_admin(user)
        return user

    def test_platform_admins_read_the_worker_and_build_logs_whatever_their_role(self):
        # #430: the worker log and the build log need the platform role and any
        # Project role; the output needs the submitter or a Project admin.
        execution_id = self.submit_as(self.member, say("user line 7c1e"))
        pa_member = self.pa_member()
        self.make_admin(self.viewer)
        self.make_admin(self.outsider)
        routes = {
            "output": self.path(execution_id, "/logs?stream=output"),
            "worker": self.path(execution_id, "/logs?stream=worker"),
            "build": self.path(execution_id, "/build-log"),
        }
        role = (403, {"error": "forbidden", "reason": "role"})
        admin_required = (403, {"error": "forbidden", "reason": "platform_admin_required"})
        hidden = (404, {"error": "not_found"})
        cases = {
            "platform admin, member": (pa_member, {"output": role}),
            "platform admin, viewer": (self.viewer, {"output": role}),
            "platform admin, no role": (
                self.outsider,
                {"output": hidden, "worker": hidden, "build": hidden},
            ),
            "project admin": (self.admin, {"worker": admin_required, "build": admin_required}),
            "submitter": (self.member, {"worker": admin_required, "build": admin_required}),
        }
        for name, (user, refused) in cases.items():
            for stream, path in routes.items():
                with self.subTest(principal=name, stream=stream):
                    code, answer = self.api("GET", path, user)
                    if stream in refused:
                        self.assertEqual((code, answer), refused[stream])
                    else:
                        self.assertEqual(code, 200, answer)
                        self.assertEqual(answer["stream"], "build" if stream == "build" else stream)
            with self.subTest(principal=name, page="detail"):
                code, detail = self.api("GET", self.path(execution_id), user)
                if name == "platform admin, no role":
                    self.assertEqual((code, detail), hidden)
                    continue
                self.assertEqual(code, 200)
                # The run page offers exactly what the routes allow.
                self.assertEqual(
                    {k: detail["permissions"][k] for k in ("read_output", "read_worker_log")},
                    {
                        "read_output": "output" not in refused,
                        "read_worker_log": "worker" not in refused,
                    },
                )
                self.assertEqual(detail["permissions"]["build_log"], "build" not in refused)
                # A tab left out says which permission is missing, as its route would.
                self.assertEqual(
                    detail["permissions"]["platform_logs_refused"],
                    "platform_admin_required" if "worker" in refused else None,
                )
        # Every platform-admin read is audited, saying when only the platform role allowed it.
        reads = [
            (r["actor_user_id"], r["details"]["read"], r["details"].get("platform_admin_only"))
            for r in self.sql(
                "SELECT actor_user_id, details FROM security_audit_events "
                "WHERE event = 'run.read' AND outcome = 'succeeded' ORDER BY id"
            )
            if (r["details"] or {}).get("via") == "console" and r["details"]["read"] != "output"
        ]
        self.assertEqual(
            reads,
            [
                (pa_member, "worker_log", True),
                (pa_member, "build_log", True),
                (self.viewer, "worker_log", True),
                (self.viewer, "build_log", True),
            ],
        )
        # A refused read is recorded with the missing permission.
        denied = self.sql(
            "SELECT reason, details FROM security_audit_events WHERE outcome = 'denied' "
            "AND event = 'artifact.read_sensitive' AND actor_user_id = %s ORDER BY id",
            self.admin,
        )
        self.assertEqual(
            [(d["reason"], d["details"]["read"]) for d in denied],
            [("platform_admin_required", "worker_log"), ("platform_admin_required", "build_log")],
        )
        # A Project admin who is also a platform admin reads both, by their role too.
        self.make_admin(self.admin)
        self.ok("GET", routes["worker"], self.admin)
        self.assertFalse(self.console_reads()[-1]["details"]["platform_admin_only"])
        # A platform administrator outside the Project gets nothing through their own either.
        code, _ = self.api(
            "GET", self.path(execution_id, "/logs?stream=worker", project=self.other), self.outsider
        )
        self.assertEqual(code, 404)

    def test_revoking_the_session_or_the_platform_role_closes_the_worker_log(self):
        execution_id = self.submit_as(self.member, say("user line 7c1e"))
        worker = self.path(execution_id, "/logs?stream=worker")
        self.make_admin(self.owner)
        self.ok("GET", worker, self.owner)
        self.identities.revoke_user_sessions(self.owner)
        code, _ = self.api("GET", worker, self.owner)
        self.assertEqual(code, 401)
        # Revoking the role closes it at once for a still-valid session.
        self.cookies.pop(self.owner)
        self.ok("GET", worker, self.owner)
        self.identities.revoke_platform_role(self.owner, "platform_admin")
        code, answer = self.api("GET", worker, self.owner)
        self.assertEqual(
            (code, answer), (403, {"error": "forbidden", "reason": "platform_admin_required"})
        )
        self.assertEqual(len(self.console_reads()), 2)
        # A platform admin whose account is no longer active reads nothing, whatever
        # their session: the role is read with the User's status on every check.
        self.make_admin(self.admin)
        record = self.admission.registry.execution_owner(execution_id)
        self.access.authorize_platform_log(
            browser(self.admin), record, execution_id, read="worker_log"
        )
        self.sql(
            "UPDATE users SET status = 'disabled', disabled_at = now() WHERE id = %s", self.admin
        )
        with self.assertRaises(AccessDeniedError):
            self.access.authorize_platform_log(
                browser(self.admin), record, execution_id, read="worker_log"
            )

    def test_registered_secrets_are_masked_in_the_worker_log(self):
        canary = "nest-canary-" + secrets.token_hex(12)
        _logging.register_secret(canary)
        self.addCleanup(_logging._secrets.discard, canary)
        execution_id = self.submit_as(self.member)
        job_id = self.get(execution_id).slurm_job_id
        self.log_path(job_id).write_text(f"platform line\ntoken={canary} done\n")
        self.make_admin(self.owner)
        log = self.ok("GET", self.path(execution_id, "/logs?stream=worker"), self.owner)
        self.assertNotIn(canary, log["text"])
        self.assertIn("token=*** done", log["text"])
        status, _, body = self.raw(
            "GET", self.path(execution_id, "/logs?stream=worker&download=1"), self.owner
        )
        self.assertEqual(status, 200)
        self.assertNotIn(canary.encode(), body)

    def test_a_run_from_before_separate_output_says_so(self):
        self.hpc.use_legacy_checkout()
        script = self.hpc.base / "project" / "scripts" / "worker.sbatch"
        script.write_text(
            script.read_text().replace(
                f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}", "# nest-worker-protocol: 4"
            )
        )
        execution_id = self.submit_as(self.member, say("old output"))
        self.hpc.write_log(self.get(execution_id).slurm_job_id, b"old output\n")
        detail = self.ok("GET", self.path(execution_id), self.member)
        self.assertFalse(detail["output"]["separated"])
        log = self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.assertEqual((log["status"], log["text"]), ("not_separated", ""))
        code, answer = self.api("GET", self.path(execution_id, "/logs?download=1"), self.member)
        self.assertEqual(
            (code, answer), (404, {"error": "log_unavailable", "status": "not_separated"})
        )
        self.make_admin()
        log = self.ok("GET", self.path(execution_id, "/logs?stream=worker"), self.member)
        self.assertEqual(log["text"], "old output\n")
        # That worker log holds the output, so a platform admin who may not read
        # the output doesn't read it either (#430): `role`, and the tab says why.
        self.make_admin(self.viewer)
        code, answer = self.api("GET", self.path(execution_id, "/logs?stream=worker"), self.viewer)
        self.assertEqual((code, answer), (403, {"error": "forbidden", "reason": "role"}))
        permissions = self.ok("GET", self.path(execution_id), self.viewer)["permissions"]
        self.assertEqual(
            (
                permissions["read_worker_log"],
                permissions["build_log"],
                permissions["platform_logs_refused"],
            ),
            (False, True, "role"),
        )
        self.ok("GET", self.path(execution_id, "/build-log"), self.viewer)
        [denied] = self.sql(
            "SELECT reason, details FROM security_audit_events WHERE outcome = 'denied' "
            "AND event = 'artifact.read_sensitive' AND actor_user_id = %s",
            self.viewer,
        )
        self.assertEqual(
            (denied["reason"], denied["details"]["read"], denied["details"]["holds_output"]),
            ("role", "worker_log", True),
        )

    def test_a_protocol_6_worker_log_is_behind_the_outputs_permission(self):
        # #430 review: a v0.1.0b1 (protocol 6) worker logged raised exceptions whole.
        self.hpc.use_legacy_checkout()
        script = self.hpc.base / "project" / "scripts" / "worker.sbatch"
        script.write_text(
            script.read_text().replace(
                f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}", "# nest-worker-protocol: 6"
            )
        )
        execution_id = self.submit_as(self.member, say("fine"))
        self.hpc.write_log(self.get(execution_id).slurm_job_id, b"ValueError: PRIVATE-6c0d\n")
        worker = self.path(execution_id, "/logs?stream=worker")
        self.make_admin(self.viewer)
        self.make_admin(self.admin)
        code, answer = self.api("GET", worker, self.viewer)
        self.assertEqual((code, answer), (403, {"error": "forbidden", "reason": "role"}))
        permissions = self.ok("GET", self.path(execution_id), self.viewer)["permissions"]
        self.assertEqual(
            (permissions["read_worker_log"], permissions["platform_logs_refused"]),
            (False, "role"),
        )
        # A platform admin who may read the output (a Project admin) reads it.
        self.assertIn("PRIVATE-6c0d", self.ok("GET", worker, self.admin)["text"])
        # A run of the current worker opens to the platform-admin viewer.
        script.write_text(
            script.read_text().replace(
                "# nest-worker-protocol: 6", f"# nest-worker-protocol: {outcome.SCRIPT_PROTOCOL}"
            )
        )
        current = self.submit_as(self.member, say("fine"))
        self.ok("GET", self.path(current, "/logs?stream=worker"), self.viewer)

    def test_registered_secrets_are_masked(self):
        canary = "nest-canary-" + secrets.token_hex(12)
        _logging.register_secret(canary)
        self.addCleanup(_logging._secrets.discard, canary)
        execution_id = self.submit_as(self.member, say(f"token={canary} done"))
        log = self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.assertNotIn(canary, log["text"])
        self.assertIn("token=*** done", log["text"])
        status, _, body = self.raw("GET", self.path(execution_id, "/logs?download=1"), self.member)
        self.assertEqual(status, 200)
        self.assertNotIn(canary.encode(), body)

    def test_a_multiline_key_is_masked_line_by_line_even_when_the_window_cuts_it(self):
        key = "\n".join(
            ["-----BEGIN OPENSSH " + "PRIVATE KEY-----"]
            + [secrets.token_urlsafe(48) for _ in range(6)]
            + ["-----END OPENSSH " + "PRIVATE KEY-----"]
        )
        _logging.register_secret(key)
        lines = [line for line in key.splitlines() if len(line) >= 8]
        self.addCleanup(lambda: [_logging._secrets.discard(x) for x in (key, *lines)])
        execution_id = self.submit_as(self.member)
        # The key straddles the start of the shown window: its first lines are cut off.
        filler = b"f" * (LOG_VIEW_BYTES - 120) + b"\n"
        self.output_path(execution_id).write_bytes(
            b"x" * 4096 + b"\n" + key.encode() + b"\n" + filler
        )
        for path in (self.path(execution_id, "/logs"), self.path(execution_id, "/logs?download=1")):
            with self.subTest(path=path):
                status, _, body = self.raw("GET", path, self.member)
                self.assertEqual(status, 200)
                for line in key.splitlines()[1:-1]:
                    self.assertNotIn(line.encode(), body)
                    # Nor a part of one long enough to matter.
                    self.assertNotIn(line[8:].encode(), body)

    def test_a_live_logs_unfinished_last_line_waits_for_the_next_read(self):
        execution_id, _ = self.held_job()
        canary = "nest-canary-" + secrets.token_hex(12)
        _logging.register_secret(canary)
        self.addCleanup(_logging._secrets.discard, canary)
        # The job is mid-write: half of the secret, no newline yet.
        output = self.output_path(execution_id)
        output.write_bytes(b"epoch 1\ntoken=" + canary[:16].encode())
        log = self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.assertEqual((log["text"], log["terminal"]), ("epoch 1\n", False))
        output.write_bytes(f"epoch 1\ntoken={canary}\n".encode())
        log = self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.assertEqual(log["text"], "epoch 1\ntoken=***\n")

    def test_a_long_log_is_cut_at_a_line_and_offered_as_a_download(self):
        execution_id = self.submit_as(self.member, chatty(4000))  # 400,000 bytes printed
        written = self.output_path(execution_id).read_bytes()
        size = len(written)
        self.assertGreaterEqual(size, 400_000)
        log = self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.assertTrue(log["truncated"])
        self.assertEqual(log["size"], size)
        self.assertLessEqual(len(log["text"]), LOG_VIEW_BYTES)
        # Starts at a whole line, and the offset says where.
        self.assertEqual(written[log["offset"] - 1 : log["offset"]], b"\n")
        self.assertEqual(log["text"].encode(), written[log["offset"] :])
        status, headers, body = self.raw(
            "GET", self.path(execution_id, "/logs?download=1"), self.member
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(
            headers["Content-Disposition"],
            f'attachment; filename="execution-{execution_id}-output.log"',
        )
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(body, written)
        # Past the download cap: a note says what was left out.
        self.output_path(execution_id).write_bytes(
            b"line\n" * (SlurmBackend.MAX_LOG_BYTES // 5 + 10)
        )
        status, _, body = self.raw("GET", self.path(execution_id, "/logs?download=1"), self.member)
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"[Nest: the first "))

    def test_missing_unwritten_unstarted_and_unreachable_logs_are_told_apart(self):
        execution_id = self.submit_as(self.member)
        self.output_path(execution_id).unlink()
        log = self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.assertEqual((log["status"], log["text"]), ("missing", ""))
        code, answer = self.api("GET", self.path(execution_id, "/logs?download=1"), self.member)
        self.assertEqual((code, answer["error"]), (404, "log_unavailable"))

        running, _ = self.held_job()
        log = self.ok("GET", self.path(running, "/logs"), self.member)
        self.assertEqual((log["status"], log["state"]), ("not_yet_written", "RUNNING"))

        self.hpc.drop_ssh("tail -c")
        code, answer = self.api("GET", self.path(running, "/logs"), self.member)
        self.assertEqual((code, answer["error"]), (503, "hpc_unreachable"))

    def test_no_slurm_job_yet_means_not_started(self):
        gate = self.gate(SlurmBackend, "submit")
        status = self.submit_detached()
        self.assertTrue(gate.reached.wait(30))
        log = self.ok("GET", self.path(status.execution_id, "/logs"), self.member)
        self.assertEqual((log["status"], log["state"]), ("not_started", "PREPARING"))
        gate.release.set()
        self.idle()


class RateLimitTests(_ConsoleExecutionsBase):
    def test_routes_that_reach_the_hpc_system_share_the_users_rate_limit(self):
        execution_id = self.submit_as(self.member)
        self.http.stop()
        # 6 calls a minute: a burst of 5, then one every 10 seconds. The clock stands still.
        buckets = TokenBuckets(6, clock=lambda: 1000.0)
        self.listen(registry=True, limiter=buckets)
        reads = mock.patch.object(
            SlurmBackend,
            "read_output_window",
            autospec=True,
            side_effect=SlurmBackend.read_output_window,
        )
        counted = reads.start()
        self.addCleanup(reads.stop)
        for _ in range(4):
            self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.ok("GET", self.path(execution_id), self.member)
        status, headers, body = self.raw("GET", self.path(execution_id, "/logs"), self.member)
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(body)["error"], "rate_limited")
        self.assertEqual(headers["Retry-After"], "10")
        self.assertEqual(counted.call_count, 4)  # The refused read never reached SSH.
        for path, method in (
            (self.path(execution_id), "GET"),
            (self.path(execution_id, "/cancel"), "POST"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.api(method, path, self.member)[0], 429)
        # Another User has their own budget; the listing reaches no HPC and isn't counted.
        self.ok("GET", self.path(execution_id), self.owner)
        self.ok("GET", self.path(), self.member)
        # The budget is the RPCs' too: the same buckets refuse this User there.
        self.assertIsNotNone(buckets.allow(str(self.member)))


class CancelTests(_ConsoleExecutionsBase):
    def test_the_submitter_cancels_and_others_are_refused(self):
        execution_id, job_id = self.held_job()
        for user, reason in ((self.admin, "not_own_run"), (self.viewer, "role")):
            with self.subTest(user=user):
                code, answer = self.api("POST", self.path(execution_id, "/cancel"), user)
                self.assertEqual((code, answer), (403, {"error": "forbidden", "reason": reason}))
        # A change must come from Nest's own pages.
        code, _ = self.api(
            "POST", self.path(execution_id, "/cancel"), self.member, origin="https://evil.example"
        )
        self.assertEqual(code, 403)
        code, _ = self.api("GET", self.path(execution_id, "/cancel"), self.member)
        self.assertEqual(code, 405)
        self.assertEqual(self.hpc.calls("scancel"), [])
        answer = self.ok("POST", self.path(execution_id, "/cancel"), self.member)
        self.assertEqual(answer["outcome"], "CANCEL_REQUESTED")
        self.assertTrue(answer["signalled"])
        self.assertFalse(answer["terminal"])
        self.assertEqual(len(self.hpc.calls("scancel")), 1)
        # Repeated: nothing more is sent beyond what CancelExecution would send.
        again = self.ok("POST", self.path(execution_id, "/cancel"), self.member)
        self.assertEqual(again["outcome"], "CANCEL_REQUESTED")
        self.hpc.set_job_state(job_id, "CANCELLED")
        seen = self.ok("GET", self.path(execution_id), self.member)
        self.assertEqual(seen["execution"]["state"], "CANCELLED")
        self.assertTrue(seen["execution"]["cancel_requested"])
        final = self.ok("POST", self.path(execution_id, "/cancel"), self.member)
        self.assertEqual(final["outcome"], "ALREADY_FINAL")
        events = self.sql(
            "SELECT outcome, actor_user_id FROM security_audit_events "
            "WHERE event = 'run.cancel' ORDER BY id"
        )
        self.assertIn(
            ("succeeded", self.member), [(e["outcome"], e["actor_user_id"]) for e in events]
        )


class _ExecutionsBrowserBase(_ConsoleExecutionsBase):
    """The Executions pages in Chromium, signed in by session cookie. Skipped without
    Playwright unless `NEST_TEST_BROWSER_REQUIRED=1`, like `test_console`."""

    def setUp(self):
        if sync_playwright is None:
            self.unavailable("playwright is not installed")
        super().setUp()
        manager = sync_playwright().start()
        self.addCleanup(manager.stop)
        try:
            chromium = manager.chromium.launch(
                executable_path=os.environ.get("NEST_TEST_CHROMIUM") or None
            )
        except PlaywrightError as exc:
            self.unavailable(f"Chromium cannot be launched: {exc}")
        self.addCleanup(chromium.close)
        self.chromium = chromium
        self.problems: list[str] = []
        self.requests: list[str] = []
        self.page = self.open_as(self.member)

    def unavailable(self, message: str) -> NoReturn:
        if BROWSER_REQUIRED:
            self.fail(f"NEST_TEST_BROWSER_REQUIRED=1 but {message}")
        self.skipTest(message)

    def open_as(self, user_id, **options):
        context = self.chromium.new_context(**options)
        self.addCleanup(context.close)
        context.add_cookies(
            [{"name": INSECURE_SESSION_COOKIE, "value": self.cookie(user_id), "url": self.base}]
        )
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.on(
            "console",
            lambda m: (
                self.problems.append(m.text)
                if m.type in ("error", "warning")
                and not m.text.startswith("Failed to load resource: the server responded")
                else None
            ),
        )
        page.on("pageerror", lambda e: self.problems.append(str(e)))
        # The Console asks with its own dialogs; a browser `confirm()` would be a regression.
        page.on("dialog", self.browser_dialog)
        page.on("request", lambda r: self.requests.append(r.url.removeprefix(self.base)))
        return page

    def posted_cancels(self) -> list[str]:
        return [r for r in self.requests if r.endswith("/cancel")]

    def browser_dialog(self, dialog) -> None:
        self.problems.append(f"dialog: {dialog.message}")
        dialog.dismiss()

    def go(self, route: str, heading: str, page=None):
        page = page or self.page
        page.goto(f"{self.base}/console#{route}")
        page.get_by_role("heading", name=heading, level=1).wait_for()
        return page

    def listing(self, page=None):
        return self.go(f"/projects/{self.project}/executions", "Executions", page)

    def detail(self, execution_id, page=None):
        return self.go(
            f"/projects/{self.project}/executions/{execution_id}",
            f"Execution {execution_id[:12]}",
            page,
        )

    def pick(self, label: str, option: str, page=None):
        """Chooses an option in one of the listing's filter menus, which is closed again."""
        page = page or self.page
        page.get_by_label(label).click()
        page.get_by_role("option", name=option, exact=True).click()
        # Several states can be chosen at once, so the menu stays open after a choice.
        page.keyboard.press("Escape")

    def shoot(self, name: str, page=None):
        page = page or self.page
        for label, width in (("desktop", 1440), ("laptop", 1024), ("mobile", 390)):
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_timeout(200)
            page.screenshot(path=os.path.join(_evidence(), f"{name}-{label}.png"), full_page=True)
            # The page column never scrolls sideways (#285): a wide table scrolls in its own box.
            overflow = page.evaluate(
                "Math.max(...[document.documentElement, document.getElementById('main')]"
                ".map((e) => e.scrollWidth - e.clientWidth))"
            )
            self.assertLessEqual(overflow, 0, f"{name} scrolls sideways at {width} px")
            # Nor does the document grow below the window: only the page's own pane scrolls.
            below = page.evaluate("document.documentElement.scrollHeight - window.innerHeight")
            self.assertLessEqual(below, 0, f"{name} stretches the document at {width} px")
        page.set_viewport_size({"width": 1280, "height": 900})


class ExecutionsBrowserTests(_ExecutionsBrowserBase):
    def test_the_run_page_says_when_compute_nodes_have_no_internet(self):
        """#435: the notice on a run of a `none` Platform, and the failure's hint."""
        execution_id = self.submit_as(self.member, offline_download())
        self.detail(execution_id)
        self.assertEqual(self.page.get_by_test_id("compute-network-notice").count(), 0)
        set_compute_network(self, "none")
        self.page.reload()
        notice = self.page.get_by_test_id("compute-network-notice")
        notice.wait_for()
        self.assertEqual(
            notice.inner_text(), "Compute nodes on this Platform have no internet access."
        )
        hint = self.page.get_by_test_id("failure-hint")
        self.assertIn("builtins.ConnectionRefusedError, a network error", hint.inner_text())
        self.assertEqual(self.problems, [])

    def test_the_submitter_lists_filters_and_reads_their_run(self):
        xss = "<img src=x onerror=alert(1)><script>alert(2)</script>"
        mine = self.submit_as(self.member, say(f"hello {xss}"))
        theirs = self.submit_as(self.owner)
        # The Owner lists both runs and narrows them to their own.
        owner = self.open_as(self.owner)
        self.listing(owner)
        listed = owner.get_by_role("table", name="Executions")
        listed.get_by_role("link", name=mine[:12]).wait_for()
        self.assertEqual(listed.get_by_role("row").count(), 3)  # the header and two runs
        toggle = owner.get_by_role("button", name="Only mine")
        self.assertEqual(toggle.get_attribute("aria-pressed"), "false")
        toggle.click()
        # Waited for: the page may not have applied a click or a key press when it returns.
        owner.get_by_role("button", name="Only mine", pressed=True).wait_for()
        listed.get_by_role("link", name=mine[:12]).wait_for(state="detached")
        listed.get_by_role("link", name=theirs[:12]).wait_for()
        # The member lists every run too (#338), and narrows them to their own.
        self.listing()
        table = self.page.get_by_role("table", name="Executions")
        table.get_by_role("link", name=theirs[:12]).wait_for()
        self.assertEqual(table.get_by_role("row").count(), 3)
        mine_only = self.page.get_by_role("button", name="Only mine")
        mine_only.focus()
        self.page.keyboard.press("Space")
        self.page.get_by_role("button", name="Only mine", pressed=True).wait_for()
        table.get_by_role("link", name=theirs[:12]).wait_for(state="detached")
        self.assertEqual(table.get_by_role("row").count(), 2)
        self.page.keyboard.press("Enter")
        self.page.get_by_role("button", name="Only mine", pressed=False).wait_for()
        table.get_by_role("link", name=theirs[:12]).wait_for()
        self.assertEqual(table.get_by_role("row").count(), 3)
        pages = self.page.get_by_role("group", name="Project pages")
        self.assertEqual(
            pages.get_by_role("link", name="Executions").get_attribute("aria-current"), "page"
        )
        self.pick("State", "Failed")
        table.get_by_text("No Executions match these filters").wait_for()
        # Chosen again, Failed is no longer a filter: every state is listed.
        self.pick("State", "Failed")
        table.get_by_role("link", name=mine[:12]).wait_for()
        table.get_by_role("link", name=mine[:12]).click()
        self.page.get_by_role("heading", name=f"Execution {mine[:12]}", level=1).wait_for()
        log = self.page.get_by_label("Function output")
        log.wait_for()
        # The markup is shown as text and never runs.
        self.assertIn(f"hello {xss}", log.inner_text())
        self.assertEqual(self.page.locator("pre img, pre script").count(), 0)
        summary = self.page.get_by_label("Execution summary").inner_text()
        self.assertIn("Succeeded", summary)
        self.assertIn("Detached call (.submit())", summary)
        self.page.get_by_text(f'nest.Execution.attach("{mine}").result()').wait_for()
        download = self.page.get_by_role("link", name="Download output")
        self.assertEqual(
            download.get_attribute("href"),
            f"/api/projects/{self.project}/executions/{mine}/logs?stream=output&download=1",
        )
        # Only a Platform administrator is offered the worker log.
        self.assertEqual(self.page.get_by_role("tab", name="Worker log").count(), 0)
        self.assertEqual(self.page.get_by_role("button", name="Cancel run").count(), 0)
        self.shoot("executions-detail")
        self.listing()
        self.shoot("executions-list")
        self.assertEqual(self.problems, [])

    def rows(self, page, *changes: dict) -> list[str]:
        """Lists the one real run once per change, each edited, under an ID of its own."""
        execution_id = self.submit_as(self.member)
        ids = [f"{n}{execution_id[1:]}" for n in range(len(changes))]

        def answer(route):
            response = route.fetch()
            body = response.json()
            [run] = body["executions"]
            body["executions"] = [
                {**run, "execution_id": i, **change} for i, change in zip(ids, changes, strict=True)
            ]
            route.fulfill(response=response, json=body)

        page.route("**/executions?*", answer)
        return ids

    def test_the_list_says_why_a_run_failed_and_what_is_not_recorded(self):
        ids = self.rows(
            self.page,
            {"state": "FAILED", "error_kind": "WORKER_LOST"},
            {"state": "UNKNOWN", "slurm_job_id": None, "resources": {}},
        )
        self.listing()
        table = self.page.get_by_role("table", name="Executions")
        failed, unknown = (
            table.get_by_role("row").filter(has=self.page.get_by_role("link", name=i[:12]))
            for i in ids
        )
        # Columns: execution, state, accepted, duration, submitter, resources, Slurm job.
        # The reason is text, which a screen reader reads without a pointer's hint.
        self.assertIn("(WORKER_LOST)", failed.get_by_role("cell").nth(1).text_content() or "")
        # An unknown run stays unknown, and no job or resources are made up for it.
        self.assertEqual(
            (unknown.get_by_role("cell").nth(1).text_content() or "").strip(), "Unknown"
        )
        self.assertEqual(unknown.get_by_role("cell").nth(5).inner_text().strip(), "—")
        self.assertEqual(unknown.get_by_role("cell").nth(6).inner_text().strip(), "—")
        # On a phone the state and its reason are still there, and the keyboard opens the run.
        self.page.set_viewport_size({"width": 390, "height": 844})
        table.get_by_role("columnheader", name="Slurm job").wait_for(state="detached")
        state = failed.get_by_role("cell").nth(1)
        self.assertIn("Failed", state.inner_text())
        self.assertIn("(WORKER_LOST)", state.text_content() or "")
        link = failed.get_by_role("link", name=ids[0][:12])
        link.focus()
        self.page.keyboard.press("Enter")
        self.page.wait_for_url(f"**/executions/{ids[0]}")

    def test_the_list_is_usable_beside_the_sidebar_at_each_width(self):
        ids = self.rows(
            self.page,
            {
                "function": {"module": "train", "qualname": "Trainer.fit_with_a_long_name" * 3},
                "state": "RUNNING",
                "cancel_requested": True,
                "slurm_job_id": 123456789,
                "resources": {"gpus": 8, "gpu_type": "h100", "partition": "a-long-partition-name"},
            },
            {},
        )
        page = self.page
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        self.listing()
        table = page.get_by_role("table", name="Executions")
        rows = table.get_by_role("row")
        for width in (1280, 1440, 1920):
            page.set_viewport_size({"width": width, "height": 900})
            for sidebar in ("open", "closed"):
                with self.subTest(width=width, sidebar=sidebar):
                    if sidebar == "closed":
                        page.get_by_role("button", name="Hide sidebar").click()
                    else:
                        page.get_by_role("button", name="Hide sidebar").wait_for()
                    page.wait_for_timeout(200)
                    self.assertEqual(table.get_by_role("columnheader").count(), 7)
                    # Every column fits: the table has nothing to scroll to, and the cells that
                    # don't truncate (accepted, duration, Slurm job) show their whole value.
                    self.assertLessEqual(
                        table.evaluate(
                            "t => t.parentElement.scrollWidth - t.parentElement.clientWidth"
                        ),
                        0,
                    )
                    for column in (2, 3, 6):
                        cell = rows.nth(1).get_by_role("cell").nth(column)
                        self.assertLessEqual(
                            cell.evaluate("c => c.scrollWidth - c.clientWidth"), 0, column
                        )
                    # The copy button sits over the row's link: it copies and opens nothing.
                    page.get_by_role("button", name=f"Copy execution ID {ids[0]}").click()
                    self.assertEqual(page.evaluate("navigator.clipboard.readText()"), ids[0])
                    self.assertTrue(page.url.endswith("/executions"), page.url)
                    # The rest of the row opens the run.
                    box = rows.nth(1).get_by_role("cell").nth(5).bounding_box()
                    assert box is not None
                    page.mouse.click(box["x"] + 20, box["y"] + box["height"] / 2)
                    page.wait_for_url(f"**/executions/{ids[0]}")
                    page.go_back()
                    table.wait_for()
                    if sidebar == "closed":
                        page.get_by_role("button", name="Show sidebar").first.click()

    def test_narrow_rows_tell_same_named_runs_apart(self):
        """#495: on a phone each row says when it ran and its job or ID, uncut, photographed as
        `495-<language>-<theme>-<width>.png`."""
        long = "Trainer.fit_with_a_really_long_function_name_that_has_to_wrap" * 2
        at = "2026-12-01T10:05:00.000Z"
        fit = {"module": "train", "qualname": "Trainer.fit"}

        def change(**kw):
            return {"created_at": at, **kw}

        changes = [
            change(function={"module": "train", "qualname": long}, slurm_job_id=123456789),
            change(function=fit, slurm_job_id=234567890),
            change(function=fit, slurm_job_id=None),
            change(function=fit, slurm_job_id=345678901, attempt=2, matched_attempt=1),
            change(function=fit, slurm_job_id=456789012, state="RUNNING", cancel_requested=True),
            change(function=None, resources={}, slurm_job_id=None),
        ]
        names = [long, "Trainer.fit", "Trainer.fit", "Trainer.fit", "Trainer.fit", ""]
        ids = self.rows(self.page, *changes)
        labels = [f"{name} {i[:12]}".strip() for name, i in zip(names, ids, strict=True)]
        page = self.page
        words = {
            "en": ("Executions", "Accepted", "Slurm job", "Matched attempt 1 of 2"),
            "zh-TW": ("執行紀錄", "受理時間", "Slurm 作業", "符合的是第 1 次嘗試（最新為第 2 次）"),
        }
        overflow_js = """r => [...r.querySelectorAll('*')].filter((e) =>
            !e.classList.contains('sr-only') && !e.hasAttribute('data-row-open') &&
            e.scrollWidth > e.clientWidth).map((e) => e.outerHTML.slice(0, 100))"""

        def check_wide(rows):
            for i, label in zip(ids, labels, strict=True):
                row = rows[i]
                cell = row.get_by_role("cell").first
                self.assertEqual(cell.locator("time").count(), 0)
                link = row.get_by_role("link")
                self.assertEqual(link.get_attribute("aria-label"), label)
                box = row.bounding_box()
                assert box is not None
                self.assertEqual(box["height"], 32)
            return {i: rows[i].get_by_role("cell").nth(2).inner_text().strip() for i in ids}

        def check_narrow(rows, accepted, job_word, matched_word, width):
            for i, label, name, opts in zip(ids, labels, names, changes, strict=True):
                row = rows[i]
                time_el = row.get_by_role("cell").first.locator("time")
                self.assertEqual(time_el.get_attribute("datetime"), at)
                shown = time_el.inner_text().strip()
                self.assertEqual(shown, accepted[i])
                job = "" if opts["slurm_job_id"] is None else f"{job_word} {opts['slurm_job_id']}"
                second = job or (i[:12] if name else "")
                items = time_el.evaluate(
                    "t => [...t.parentElement.children].map((c) => c.innerText.trim())"
                )
                self.assertEqual(items, [shown] + ([second] if second else []))
                if not job and name:
                    self.assertIn(
                        "font-mono", time_el.evaluate("t => t.nextElementSibling.className")
                    )
                matched = matched_word if opts.get("matched_attempt") else ""
                expected = ", ".join(p for p in (label, shown, job, matched) if p)
                links = row.get_by_role("link")
                self.assertEqual(links.count(), 1)
                self.assertEqual(links.get_attribute("aria-label"), expected)
                self.assertEqual(page.get_by_role("link", name=expected, exact=True).count(), 1)
                self.assertEqual(row.evaluate(overflow_js), [], f"{language} {width} {i}")
                self.assertEqual(row.evaluate(spill_js), [], f"{language} {width} {i}")

        # Nothing spills out of its row: the kit's rows are a fixed height unless overridden.
        spill_js = """r => { const box = r.getBoundingClientRect();
            return [...r.querySelectorAll('span, time, button')].filter((e) => {
              const b = e.getBoundingClientRect();
              return b.height > 0 && !e.closest('.sr-only') && (b.top < box.top || b.bottom > box.bottom);
            }).map((e) => e.outerHTML.slice(0, 100)) }"""
        backgrounds = {}
        for language, (title, accepted_word, job_word, matched_word) in words.items():
            for theme in ("light", "dark"):
                for name, value in ((LOCALE_COOKIE, language), ("nest-theme", theme)):
                    page.context.add_cookies([{"name": name, "value": value, "url": self.base}])
                self.go(f"/projects/{self.project}/executions", title)
                page.wait_for_function(
                    "([l, t]) => document.documentElement.lang === l && document.documentElement.classList.contains('dark') === (t === 'dark')",
                    arg=[language, theme],
                )
                backgrounds[language, theme] = page.evaluate(
                    "getComputedStyle(document.body).backgroundColor"
                )
                table = page.get_by_role("table", name=title)
                table.wait_for()
                rows = {
                    i: table.get_by_role("row").filter(has=page.locator(f'a[href$="/{i}"]'))
                    for i in ids
                }
                for i in ids:
                    rows[i].get_by_role("link").wait_for()
                accepted = {}
                for width in (1280, 320, 360, 390):
                    page.set_viewport_size({"width": width, "height": 1300})
                    header = table.get_by_role("columnheader", name=accepted_word)
                    header.wait_for(state="visible" if width >= 480 else "detached")
                    if theme == "light" and width >= 480:
                        accepted = check_wide(rows)
                    elif theme == "light":
                        check_narrow(rows, accepted, job_word, matched_word, width)
                        overflow = table.evaluate(
                            "t => Math.max(t.parentElement.scrollWidth - t.parentElement.clientWidth,"
                            " ...[document.documentElement, document.getElementById('main')]"
                            ".map((e) => e.scrollWidth - e.clientWidth))"
                        )
                        self.assertLessEqual(overflow, 0, f"{language} {width}")
                    page.wait_for_timeout(200)
                    shot = os.path.join(_evidence(), f"495-{language}-{theme}-{width}.png")
                    page.screenshot(path=shot, full_page=True)
                if theme == "light":
                    # At the switch, and just under it, each run's time shows exactly once.
                    wrapper = page.locator("[aria-busy]")
                    margin = 390 - wrapper.evaluate("e => e.clientWidth")
                    for width in (479, 480):
                        page.set_viewport_size({"width": width + margin, "height": 1300})
                        header = table.get_by_role("columnheader", name=accepted_word)
                        header.wait_for(state="visible" if width >= 480 else "detached")
                        self.assertEqual(wrapper.evaluate("e => e.clientWidth"), width)
                        for i in ids:
                            self.assertEqual(rows[i].locator("time").count(), 1, f"{width} {i}")
                    # The row's one link still opens the run.
                    rows[ids[0]].get_by_role("link").focus()
                    page.keyboard.press("Enter")
                    page.wait_for_url(f"**/executions/{ids[0]}")
                    page.go_back()
                    table.wait_for()
        for language in words:
            self.assertNotEqual(backgrounds[language, "light"], backgrounds[language, "dark"])
        self.assertEqual(self.problems, [])

    def test_a_late_answer_for_the_last_filter_never_replaces_the_newest(self):
        execution_id = self.submit_as(self.member)
        self.listing()
        table = self.page.get_by_role("table", name="Executions")
        held = []
        self.page.route("**/executions?*state=FAILED*", lambda route: held.append(route))
        self.pick("State", "Failed")
        # The newest filter's answer lands first; only then does the older one. Several states
        # can be chosen at once, so Failed is chosen again to leave Succeeded alone.
        with self.page.expect_event(
            "requestfinished", lambda request: "state=SUCCEEDED" in request.url
        ):
            self.pick("State", "Failed")
            self.pick("State", "Succeeded")
        self.page.wait_for_timeout(500)
        self.assertEqual(len(held), 1)
        with self.page.expect_event(
            "requestfinished", lambda request: "state=FAILED" in request.url
        ):
            held[0].fulfill(
                json={"platform": "nano", "executions": [], "next_page_token": None, "reason": None}
            )
        self.page.wait_for_timeout(500)  # the page has had time to act on it
        self.page.get_by_text("1 shown, filtered by succeeded").wait_for()
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertEqual(self.problems, [])

    def test_a_run_shows_what_it_ran_and_an_older_run_says_not_recorded(self):
        named = self.submit_named(self.member)
        older = self.submit_as(self.member)
        # As a run from before 0030 reads: nothing recorded, the runtime digest too.
        self.sql("ALTER TABLE execution_attempts DISABLE TRIGGER execution_attempts_runtime_digest")
        try:
            self.sql(
                "UPDATE execution_attempts a SET runtime_digest = NULL FROM executions e "
                "WHERE e.execution_id = a.execution_id AND e.execution_id = %s",
                older,
            )
        finally:
            self.sql(
                "ALTER TABLE execution_attempts ENABLE TRIGGER execution_attempts_runtime_digest"
            )
        self.detail(named)
        summary = self.page.get_by_label("Execution summary").inner_text()
        self.assertIn("Model.fit", summary)
        self.assertIn("train", summary)
        self.assertIn("3.14", summary)
        identity = self.page.get_by_role("region", name="Environment and runtime")
        identity.get_by_text(FAKE_IMAGE_DIGEST).wait_for()
        self.shoot("executions-detail-identity")
        self.detail(older)
        summary = self.page.get_by_label("Execution summary").inner_text()
        self.assertEqual(summary.count("Not recorded"), 2)  # function and Python
        identity = self.page.get_by_role("region", name="Environment and runtime")
        self.assertIn("Not recorded", identity.inner_text())
        self.listing()
        table = self.page.get_by_role("table", name="Executions")
        table.get_by_text("Model.fit").wait_for()
        self.assertEqual(self.problems, [])

    def test_a_finished_run_shows_its_slurm_accounting_once_collected(self):
        execution_id = self.submit_as(self.member)
        self.detail(execution_id)
        section = self.page.get_by_role("region", name="Slurm accounting")
        section.get_by_text("Waiting for Slurm’s accounting record").wait_for()
        AccountingCollector(
            AccountingQueue(self.db),
            self.admission.backend,
            self.admission.platform_id,
            interval=60,
            batch=100,
            deadline=86400,
        ).collect()
        self.detail(execution_id)
        section = self.page.get_by_role("region", name="Slurm accounting")
        section.get_by_text("fake-node1").wait_for()
        text = section.inner_text()
        for shown in ("Queue wait", "5 s", "Run time", "1 s", "0:0", "COMPLETED", "1 allocated"):
            self.assertIn(shown, text)
        self.assertIn("1.0 GiB allocated · 2.0 MiB peak", text)
        self.shoot("executions-detail-accounting")
        self.assertEqual(self.problems, [])

    def test_a_viewer_and_another_member_see_the_run_but_not_its_output(self):
        execution_id = self.submit_as(self.member, say("private 0b7d"))
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        for user in (self.viewer, other):
            with self.subTest(user=user):
                page = self.open_as(user)
                self.go(f"/projects/{self.project}", "Members", page)
                pages = page.get_by_role("group", name="Project pages")
                pages.get_by_role("link", name="Executions").click()
                page.get_by_role("heading", name="Executions", level=1).wait_for()
                table = page.get_by_role("table", name="Executions")
                table.get_by_role("link", name=execution_id[:12]).click()
                page.get_by_role(
                    "heading", name=f"Execution {execution_id[:12]}", level=1
                ).wait_for()
                self.assertIn("Succeeded", page.get_by_label("Execution summary").inner_text())
                page.get_by_text(
                    "Output is visible to the submitter and Project admins."
                ).wait_for()
                self.assertEqual(page.get_by_label("Function output").count(), 0)
                self.assertEqual(page.get_by_role("button", name="Cancel run").count(), 0)
                self.assertNotIn("private 0b7d", page.content())
        self.shoot("executions-detail-other-member", page)
        self.assertFalse(any("/logs" in r for r in self.requests))
        self.assertEqual(self.problems, [])

    def test_a_project_without_the_platforms_grant_explains_its_empty_executions(self):
        self.platforms.revoke_project(self.platform_id, self.other, **OPS)
        page = self.open_as(self.outsider)
        page.goto(f"{self.base}/console#/projects/{self.other}/executions")
        page.get_by_role("heading", name="Executions", level=1).wait_for()
        page.get_by_role("heading", name="Not set up to run here").wait_for()
        self.assertIn("nano", page.get_by_text("isn’t granted").inner_text())
        self.shoot("executions-not-granted", page)
        # Revoked while the list is open: the next filter read says so too.
        self.listing()
        self.page.get_by_role("heading", name="No Executions yet").wait_for()
        self.platforms.revoke_project(self.platform_id, self.project, **OPS)
        self.pick("State", "Failed")
        self.page.get_by_role("heading", name="Not set up to run here").wait_for()
        self.assertEqual(self.problems, [])

    def test_managers_read_any_runs_log_and_outsiders_see_nothing(self):
        execution_id = self.submit_as(self.member, say("for the admins"))
        for user in (self.owner, self.admin):
            with self.subTest(user=user):
                page = self.open_as(user)
                self.detail(execution_id, page)
                self.assertIn("for the admins", page.get_by_label("Function output").inner_text())
                self.assertEqual(page.get_by_role("button", name="Cancel run").count(), 0)
        page = self.open_as(self.outsider)
        page.goto(f"{self.base}/console#/projects/{self.project}/executions/{execution_id}")
        page.get_by_role("heading", name="Project not available", level=1).wait_for()
        self.assertEqual(self.problems, [])

    def test_a_platform_admin_switches_between_the_output_and_the_worker_log(self):
        execution_id = self.submit_as(self.member, say("printed by the function"))
        self.make_admin(self.owner)
        page = self.open_as(self.owner)
        self.detail(execution_id, page)
        tabs = page.get_by_role("tablist", name="Logs")
        self.assertEqual(
            tabs.get_by_role("tab", name="Output").get_attribute("aria-selected"), "true"
        )
        output = page.get_by_label("Function output").inner_text()
        self.assertIn("printed by the function", output)
        self.assertNotIn("Worker finished successfully", output)
        tabs.get_by_role("tab", name="Worker log").click()
        worker = page.get_by_label("Worker log")
        worker.wait_for()
        self.assertIn("Worker finished successfully", worker.inner_text())
        self.assertNotIn("printed by the function", worker.inner_text())
        self.assertEqual(
            page.get_by_role("link", name="Download worker log").get_attribute("href"),
            f"/api/projects/{self.project}/executions/{execution_id}/logs?stream=worker&download=1",
        )
        self.shoot("executions-detail-worker-log", page)
        self.assertEqual(self.problems, [])

    def test_the_log_tabs_follow_the_platform_role_whatever_the_project_role(self):
        # #430: the four principals of the issue, on the run page.
        execution_id = self.submit_as(self.member, say("printed by the function"))
        pa_member = self.identities.create_user(display_name="platform admin").id
        self.projects.add_member(browser(self.owner), self.project, pa_member, "member")
        self.make_admin(pa_member)
        self.make_admin(self.outsider)
        notice = "Output is visible to the submitter and Project admins."
        # A platform admin who is a Member: both log tabs, and the output withheld.
        page = self.open_as(pa_member)
        self.detail(execution_id, page)
        tabs = page.get_by_role("tablist", name="Logs")
        tabs.get_by_role("tab", name="Worker log").wait_for()
        self.assertEqual(tabs.get_by_role("tab", name="Environment build log").count(), 1)
        page.get_by_text(notice).wait_for()
        self.assertEqual(page.get_by_label("Function output").count(), 0)
        tabs.get_by_role("tab", name="Worker log").click()
        worker = page.get_by_label("Worker log")
        worker.wait_for()
        self.assertIn("Worker finished successfully", worker.inner_text())
        output = f"{self.path(execution_id)}/logs?stream=output"
        self.assertNotIn(output, self.requests)
        self.assertEqual(page.get_by_test_id("platform-logs-note").count(), 0)
        self.shoot("executions-detail-platform-admin-member", page)
        # The submitter and a Project admin: the output, and no log tabs.
        for user in (self.member, self.admin):
            with self.subTest(user=user):
                page = self.open_as(user)
                self.detail(execution_id, page)
                page.get_by_label("Function output").wait_for()
                self.assertEqual(page.get_by_role("tablist", name="Logs").count(), 0)
                self.assertEqual(page.get_by_role("tab", name="Worker log").count(), 0)
                self.assertEqual(page.get_by_role("tab", name="Environment build log").count(), 0)
                # Never hidden silently: the page names the missing permission.
                page.get_by_text(
                    "The Worker log and Environment build log need the Platform administrator "
                    "role, with a role in this Project or support access."
                ).wait_for()
        # A platform admin with no Project role: the run isn't available at all.
        page = self.open_as(self.outsider)
        page.goto(f"{self.base}/console#/projects/{self.project}/executions/{execution_id}")
        page.get_by_role("heading", name="Project not available", level=1).wait_for()
        self.assertEqual(page.get_by_role("tab", name="Worker log").count(), 0)
        self.assertEqual(self.problems, [])

    def test_an_empty_project_says_how_runs_appear(self):
        self.listing()
        self.page.get_by_role("heading", name="No Executions yet").wait_for()
        self.shoot("executions-empty")
        self.assertEqual(self.problems, [])

    def test_a_long_log_is_truncated_with_a_notice(self):
        execution_id = self.submit_as(self.member, chatty(4000))
        self.detail(execution_id)
        self.page.get_by_text("Showing the last").wait_for()
        text = self.page.get_by_label("Function output").inner_text()
        self.assertRegex(text[:9], r"^\d{8} $")
        self.assertLessEqual(len(text), LOG_VIEW_BYTES)
        self.assertEqual(self.problems, [])

    def test_a_refused_refresh_keeps_the_run_and_its_polling(self):
        execution_id, _ = self.held_job()
        self.detail(execution_id)
        route = f"**/api/projects/{self.project}/executions/{execution_id}"
        self.page.route(
            route,
            lambda r: r.fulfill(
                status=429,
                headers={"Retry-After": "10"},
                content_type="application/json",
                body=json.dumps({"error": "rate_limited", "limit": "user", "retry_after": 10}),
            ),
        )
        self.page.get_by_role("button", name="Refresh").click()
        self.page.get_by_text("Too many requests for now").wait_for()
        # The run last read stays, with its actions.
        self.assertIn("Running", self.page.get_by_label("Execution summary").inner_text())
        self.page.get_by_role("button", name="Cancel run").wait_for()
        self.page.unroute(route)
        self.page.get_by_role("button", name="Refresh").click()
        self.page.get_by_text("Too many requests for now").wait_for(state="detached")
        self.assertEqual(self.problems, [])

    def test_a_refresh_that_finds_access_gone_shows_the_run_as_gone(self):
        execution_id, _ = self.held_job()
        self.detail(execution_id)
        # Removed from the Project meanwhile: the run is not found, like any other.
        self.page.route(
            f"**/api/projects/{self.project}/executions/{execution_id}",
            lambda r: r.fulfill(
                status=404, content_type="application/json", body=json.dumps({"error": "not_found"})
            ),
        )
        self.page.get_by_role("button", name="Refresh").click()
        self.page.get_by_role("heading", name="Project not available", level=1).wait_for()
        self.assertEqual(self.page.get_by_label("Execution summary").count(), 0)
        self.assertEqual(self.page.get_by_role("button", name="Cancel run").count(), 0)
        self.assertEqual(self.problems, [])

    def test_opening_another_run_in_the_same_tab_shows_that_run(self):
        second = self.submit_as(self.member, say("the second run"))
        first, _ = self.held_job()
        self.detail(first)
        self.page.get_by_role("button", name="Refresh").click()  # a run read in place
        self.page.get_by_role("button", name="Cancel run").wait_for()
        self.page.evaluate(f"location.hash = '#/projects/{self.project}/executions/{second}'")
        self.page.get_by_role("heading", name=f"Execution {second[:12]}", level=1).wait_for()
        summary = self.page.get_by_label("Execution summary")
        summary.get_by_text(second).wait_for()
        self.assertIn("Succeeded", summary.inner_text())
        self.assertEqual(self.page.get_by_role("button", name="Cancel run").count(), 0)
        self.assertIn("the second run", self.page.get_by_label("Function output").inner_text())
        self.assertEqual(self.problems, [])

    def test_a_late_answer_for_the_last_run_never_shows_in_the_next(self):
        second = self.submit_as(self.member, say("the second run"))
        first, _ = self.held_job()
        self.detail(first)
        held = []
        route = f"**/api/projects/{self.project}/executions/{first}"
        self.page.route(route, lambda r: held.append(r))  # answered only when released
        self.page.get_by_role("button", name="Refresh").click()
        for _ in range(50):
            if held:
                break
            self.page.wait_for_timeout(100)
        self.assertEqual(len(held), 1)
        self.page.evaluate(f"location.hash = '#/projects/{self.project}/executions/{second}'")
        self.page.get_by_role("heading", name=f"Execution {second[:12]}", level=1).wait_for()
        # The first run's answer arrives now, after the second run is shown.
        held[0].continue_()
        self.page.wait_for_timeout(500)
        summary = self.page.get_by_label("Execution summary")
        self.assertIn(second, summary.inner_text())
        self.assertNotIn(first, summary.inner_text())
        self.assertIn("Succeeded", summary.inner_text())
        self.assertEqual(self.page.get_by_role("button", name="Cancel run").count(), 0)
        self.assertEqual(self.problems, [])

    def test_leaving_a_run_with_the_cancel_dialog_open_cancels_nothing(self):
        second = self.submit_as(self.member, say("the second run"))
        first, _ = self.held_job()
        self.detail(first)
        self.page.get_by_role("button", name="Cancel run").click()
        self.page.get_by_role("alertdialog").get_by_text("Cancel this run?").wait_for()
        self.page.evaluate(f"location.hash = '#/projects/{self.project}/executions/{second}'")
        self.page.get_by_role("heading", name=f"Execution {second[:12]}", level=1).wait_for()
        self.assertEqual(self.page.get_by_role("alertdialog").count(), 0)
        self.assertEqual(self.hpc.calls("scancel"), [])
        self.assertEqual(self.posted_cancels(), [])
        self.assertEqual(self.problems, [])

    def test_the_submitter_cancels_a_running_run(self):
        execution_id, _ = self.held_job()
        self.detail(execution_id)
        self.assertIn("Running", self.page.get_by_label("Execution summary").inner_text())
        self.page.get_by_text("The job hasn’t written any output yet.").wait_for()
        self.page.get_by_role("button", name="Cancel run").click()
        dialog = self.page.get_by_role("alertdialog")
        dialog.get_by_text("Cancel this run?").wait_for()
        self.shoot("executions-cancel")
        dialog.get_by_role("button", name="Cancel run").click()
        dialog.wait_for(state="detached")
        self.page.locator("[data-sonner-toast]").get_by_text("Cancellation requested.").wait_for()
        self.assertEqual(len(self.hpc.calls("scancel")), 1)
        # FakeHpc's scancel ends the job at once: the page shows the state Slurm reports.
        self.page.get_by_label("Execution summary").get_by_text("Cancelled", exact=True).wait_for()
        self.assertEqual(self.problems, [])


class ExecutionsFilterBrowserTests(_ExecutionsBrowserBase):
    """#491: the listing's filters for a custom time range, a submitter and a partition."""

    def local_time(self, hours: float = 0, page=None) -> str:
        """A time `hours` from now, as a `datetime-local` field takes it, in the browser's zone."""
        return (page or self.page).evaluate(
            "(hours) => {"
            "const d = new Date(Date.now() + hours * 3_600_000);"
            "const pad = (n) => String(n).padStart(2, '0');"
            "return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`"
            "+ `T${pad(d.getHours())}:${pad(d.getMinutes())}`; }",
            hours,
        )

    def listing_reads(self) -> list[str]:
        """The listing's reads since the test began, newest last."""
        return [
            r for r in self.requests if r.startswith(f"/api/projects/{self.project}/executions?")
        ]

    def within_phone_width(self, *names: str) -> None:
        """At 390 px, each named control lies whole across the width, so each can be reached."""
        for name in names:
            with self.subTest(control=name):
                box = self.page.get_by_label(name, exact=True).bounding_box()
                self.assertIsNotNone(box, name)
                self.assertGreaterEqual(box["x"], 0)
                self.assertLessEqual(box["x"] + box["width"], 390)

    def test_a_custom_range_lists_the_runs_nest_accepted_between_its_bounds(self):
        execution_id = self.submit_as(self.member)
        self.listing()
        page = self.page
        table = page.get_by_role("table", name="Executions")
        start, end = page.get_by_label("Start"), page.get_by_label("End")
        self.pick("Accepted", "Custom")
        start.wait_for()
        end.wait_for()
        # Either bound may be left alone: the start alone lists what Nest accepted since it.
        start.fill(self.local_time(-1))
        page.wait_for_url(re.compile("range=custom&from="))
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertIn("created_after=", self.listing_reads()[-1])
        self.assertNotIn("created_before=", self.listing_reads()[-1])
        end.fill(self.local_time(1))
        page.wait_for_url(re.compile("&to="))
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        read = self.listing_reads()[-1]
        self.assertIn("created_after=", read)
        self.assertIn("created_before=", read)
        self.assertIn(
            "filtered by accepted ", page.get_by_text("1 shown, filtered by").inner_text()
        )
        # The bounds are this browser's own times: the page says which zone, and of what.
        zone = page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
        self.assertEqual(
            page.locator("#executions-range-note").inner_text(),
            f"Times are when Nest accepted the run, in {zone}.",
        )
        # A run Nest accepted after the range ended is left out.
        start.fill(self.local_time(-3))
        end.fill(self.local_time(-2))
        table.get_by_text("No Executions match these filters").wait_for()
        self.assertNotIn(execution_id[:12], table.inner_text())
        bounds = (start.input_value(), end.input_value())
        # The range is kept in the address, so it is there again after a reload.
        page.reload()
        table.get_by_text("No Executions match these filters").wait_for()
        self.assertEqual((start.input_value(), end.input_value()), bounds)
        self.assertIn("created_before=", self.listing_reads()[-1])
        self.shoot("executions-custom-range")
        self.assertEqual(self.problems, [])

    def test_a_shared_range_in_the_repeated_hour_is_asked_for_exactly_until_edited(self):
        # 06:30Z on 1 November 2026 is the second 01:30 in New York, and 05:30Z the first.
        first, second = "2026-11-01T05:30:00.000Z", "2026-11-01T06:30:00.000Z"
        link = f"/projects/{self.project}/executions?range=custom&from={second}"

        def with_more(route):
            # A further page to ask for, without the fifty runs that would make one.
            answer = route.fetch()
            route.fulfill(response=answer, json={**answer.json(), "next_page_token": "more"})

        def asked(url: str) -> dict[str, str]:
            return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))

        def read(page, action) -> dict[str, str]:
            with page.expect_request(lambda r: "/executions?" in r.url) as request:
                action()
            return asked(request.value.url)

        for zone, field in (("America/New_York", "01:30"), ("Asia/Taipei", "14:30")):
            with self.subTest(zone=zone):
                page = self.open_as(self.member, timezone_id=zone)
                page.route("**/executions?*", with_more)
                loaded = read(page, partial(self.go, link, "Executions", page))
                self.assertEqual(loaded["created_after"], second)
                start = page.get_by_label("Start", exact=True)
                self.assertEqual(start.input_value(), f"2026-11-01T{field}")
                self.assertEqual(read(page, page.reload)["created_after"], second)
                more = read(page, page.get_by_role("button", name="Show more").click)
                self.assertEqual((more["created_after"], more["page_token"]), (second, "more"))

        page = self.open_as(self.member, timezone_id="America/New_York")
        self.go(
            f"{link}&to={second}".replace(f"from={second}", f"from={first}"), "Executions", page
        )
        start = page.get_by_label("Start", exact=True)
        end = page.get_by_label("End", exact=True)
        self.assertEqual(start.input_value(), end.input_value())
        # Editing one bound leaves the other the instant the link named.
        changed = read(page, lambda: start.fill("2026-11-01T00:30"))
        self.assertEqual(
            (changed["created_after"], changed["created_before"]),
            ("2026-11-01T04:30:00.000Z", second),
        )
        self.go(link + "&to=2026-11-02T00:00:00.000Z", "Executions", page)
        changed = read(page, lambda: end.fill("2026-11-01T02:30"))
        self.assertEqual(
            (changed["created_after"], changed["created_before"]),
            (second, "2026-11-01T07:30:00.000Z"),
        )
        self.assertEqual(self.problems, [])

    def test_a_link_with_a_garbage_start_reads_nothing_until_it_is_cleared(self):
        execution_id = self.submit_as(self.member)
        route = f"/projects/{self.project}/executions"
        reads = len(self.listing_reads())
        page = self.go(f"{route}?range=custom&from=garbage", "Executions")
        bad = page.get_by_text("The start isn’t a time that can be searched.")
        bad.wait_for()
        page.wait_for_timeout(600)
        self.assertEqual(len(self.listing_reads()), reads)
        self.assertEqual(page.get_by_role("table", name="Executions").count(), 0)
        page.get_by_role("button", name="Clear the invalid filters").click()
        bad.wait_for(state="detached")
        table = page.get_by_role("table", name="Executions")
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertEqual(self.problems, [])

    def test_a_time_typed_beside_a_preset_range_makes_the_range_custom(self):
        self.submit_as(self.member)
        route = f"/projects/{self.project}/executions?range=24&from=2026-01-01T00:00:00.000Z"
        page = self.go(route, "Executions")
        bad = page.get_by_text("The address gives a start time that this range can’t use.")
        bad.wait_for()
        page.get_by_label("Start", exact=True).fill(self.local_time(-2))
        page.wait_for_url(re.compile("range=custom&from="))
        bad.wait_for(state="detached")
        self.assertEqual(self.problems, [])

    def corrected(self, link: str, said: str, action, expected: dict[str, str], run: str):
        """Opens `link`, then makes `action` put its unusable filter right."""
        page = self.page
        self.go(f"/projects/{self.project}/executions?{link}", "Executions")
        bad = page.get_by_text(said)
        bad.wait_for()
        page.wait_for_timeout(600)
        reads = len(self.listing_reads())
        action()
        bad.wait_for(state="detached")
        page.get_by_role("link", name=run[:12]).wait_for()
        page.wait_for_timeout(600)
        [asked] = self.listing_reads()[reads:]
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(asked).query))
        query.pop("limit")
        query.pop("created_after", None)
        self.assertEqual(query, expected)

    def test_choosing_or_typing_a_usable_value_replaces_the_one_a_link_named(self):
        run = self.submit_as(self.member)
        page = self.page
        member = str(self.member)

        def toggle_mine():
            page.get_by_role("button", name="Only mine").click()

        def typed(label: str, value: str):
            return lambda: page.get_by_label(label, exact=True).fill(value)

        for link, said, action, expected in (
            (
                "state=BOGUS",
                "a state that doesn’t exist",
                partial(self.pick, "State", "Succeeded"),
                {"state": "SUCCEEDED"},
            ),
            (
                "range=foo",
                "a time range that doesn’t exist",
                partial(self.pick, "Accepted", "Last 24 hours"),
                {},
            ),
            (
                "range=foo",
                "a time range that doesn’t exist",
                partial(self.pick, "Accepted", "Custom"),
                {},
            ),
            # The menu already reads "Any time": choosing that very option puts it right too.
            (
                "range=foo",
                "a time range that doesn’t exist",
                partial(self.pick, "Accepted", "Any time"),
                {},
            ),
            # A bound under a preset, put right by choosing the preset the menu already shows.
            (
                "range=24&from=2026-01-01T00%3A00%3A00.000Z",
                "a start time that this range can’t use",
                partial(self.pick, "Accepted", "Last 24 hours"),
                {},
            ),
            (
                "submitter=ann",
                "The submitter isn’t a user ID",
                partial(self.pick, "Submitter", "Any submitter"),
                {},
            ),
            ("mine=yes", "for “Only mine”", toggle_mine, {"mine": "1"}),
            (
                "submitter=ann",
                "The submitter isn’t a user ID.",
                partial(self.pick, "Submitter", "member"),
                {"submitter": member},
            ),
            (
                "partition=a%20b",
                "The partition isn’t a partition name.",
                typed("Partition", "dev"),
                {"partition": "dev"},
            ),
            (
                "q=" + "a" * 201,
                "The search term is too long",
                typed("Search executions", run[:12]),
                {"q": run[:12]},
            ),
        ):
            with self.subTest(link=link[:40], expected=expected):
                self.corrected(link, said, action, expected, run)
        self.assertEqual(self.problems, [])

    def test_a_bad_value_typed_in_the_page_is_put_right_by_typing_again(self):
        run = self.submit_as(self.member)
        self.listing()
        page = self.page
        table = page.get_by_role("table", name="Executions")
        for label, wrong, said, right in (
            ("Partition", "a b", "The partition isn’t a partition name.", "dev"),
            ("Search executions", "a" * 201, "The search term is too long", run[:12]),
        ):
            with self.subTest(field=label):
                field = page.get_by_label(label, exact=True)
                field.fill(wrong)
                bad = page.get_by_text(said)
                bad.wait_for()
                reads = len(self.listing_reads())
                field.fill(right)
                bad.wait_for(state="detached")
                table.get_by_role("link", name=run[:12]).wait_for()
                self.assertEqual(len(self.listing_reads()), reads + 1)
        self.assertEqual(self.problems, [])

    def test_putting_one_of_two_bad_filters_right_keeps_the_other_and_reads_nothing(self):
        self.submit_as(self.member)
        page = self.page
        self.go(f"/projects/{self.project}/executions?state=BOGUS&mine=yes", "Executions")
        state = page.get_by_text("a state that doesn’t exist")
        mine = page.get_by_text("for “Only mine”")
        state.wait_for()
        page.wait_for_timeout(600)
        reads = len(self.listing_reads())
        self.pick("State", "Succeeded")
        state.wait_for(state="detached")
        mine.wait_for()
        page.wait_for_timeout(600)
        self.assertEqual(len(self.listing_reads()), reads)
        self.assertIn("mine=yes", page.url)
        self.assertEqual(self.problems, [])

    def test_a_link_with_a_state_that_does_not_exist_reads_nothing_until_it_goes(self):
        execution_id = self.submit_as(self.member)
        route = f"/projects/{self.project}/executions?state=BOGUS"
        for locale, said, clear in (
            ("en-US", "The address names a state that doesn’t exist.", "Clear the invalid filters"),
            ("zh-TW", "網址中指定的狀態不存在。", "清除無效的篩選條件"),
        ):
            with self.subTest(locale=locale):
                if locale == "zh-TW":
                    self.identities.set_locale(self.member, locale)
                page = self.open_as(self.member, locale=locale)
                page.set_viewport_size({"width": 390, "height": 844})
                # This page's own listing reads, so that a failure names the request.
                asked = []
                listing = f"/api/projects/{self.project}/executions?"
                page.on("request", lambda r, l=listing, a=asked: l in r.url and a.append(r.url))
                page.goto(f"{self.base}/console#{route}")
                bad = page.get_by_text(said)
                bad.wait_for()
                box = bad.bounding_box()
                self.assertLessEqual(box["x"] + box["width"], 390)
                page.wait_for_timeout(600)
                self.assertEqual(asked, [])
                page.screenshot(
                    path=os.path.join(_evidence(), f"search-invalid-{locale}-mobile.png")
                )
                page.get_by_role("button", name=clear).click()
                bad.wait_for(state="detached")
                page.get_by_role("link", name=execution_id[:12]).wait_for()
                # Gone before the account's language changes: a page still open reloads in the
                # new one and lists again.
                page.close()
        self.assertEqual(self.problems, [])

    def test_a_link_whose_state_list_has_an_empty_name_reads_nothing(self):
        run = self.submit_as(self.member)
        page = self.page
        # Choosing a state puts it right, and only that state is asked for.
        self.corrected(
            "state=%2C",
            "a state that doesn’t exist",
            partial(self.pick, "State", "Succeeded"),
            {"state": "SUCCEEDED"},
            run,
        )
        for named in ("%2C", "FAILED,,"):
            with self.subTest(state=named):
                reads = len(self.listing_reads())
                self.go(f"/projects/{self.project}/executions?state={named}", "Executions")
                page.get_by_text("The address names a state that doesn’t exist.").wait_for()
                page.wait_for_timeout(600)
                self.assertEqual(len(self.listing_reads()), reads)

    def test_a_bound_that_cannot_be_used_is_said_and_nothing_is_listed_until_it_goes(self):
        execution_id = self.submit_as(self.member)
        page = self.open_as(self.member, timezone_id="America/New_York", locale="en-US")
        route = f"/projects/{self.project}/executions?range=custom&from="
        bad = page.get_by_text("The start isn’t a time that can be searched.")
        start = page.get_by_label("Start", exact=True)
        table = page.get_by_role("table", name="Executions")
        for written in ("yesterday", "2026-02-30T00:00:00Z"):
            with self.subTest(written=written):
                reads = len(self.listing_reads())
                self.go(route + written, "Executions", page)
                bad.wait_for()
                self.assertEqual(start.get_attribute("aria-invalid"), "true")
                self.assertEqual(
                    start.get_attribute("aria-describedby"), "executions-filter-errors"
                )
                self.assertIn(
                    "isn’t a time", page.locator("#executions-filter-errors").inner_text()
                )
                page.reload()
                bad.wait_for()
                # Neither another filter nor passing through the field reads anything.
                start.focus()
                page.keyboard.press("Tab")
                page.get_by_role("button", name="Only mine").click()
                page.wait_for_url(re.compile("mine=1"))
                page.wait_for_timeout(600)
                bad.wait_for()
                self.assertEqual(len(self.listing_reads()), reads)
                self.assertEqual(table.count(), 0)
                page.get_by_role("button", name="Clear the invalid filters").click()
                bad.wait_for(state="detached")
                table.get_by_role("link", name=execution_id[:12]).wait_for()
                self.assertEqual(len(self.listing_reads()), reads + 1)

        # Typed: a date no calendar has, which the field reads as empty.
        self.pick("Accepted", "Any time", page)
        self.pick("Accepted", "Custom", page)
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        page.wait_for_timeout(600)
        reads = len(self.listing_reads())
        start.focus()
        for part in ("02", "30", "2026", "01", "00", "a"):
            page.keyboard.type(part)
            if part == "2026":
                page.keyboard.press("Tab")
        page.get_by_label("Partition").focus()
        bad.wait_for()
        self.assertEqual(start.get_attribute("aria-invalid"), "true")
        self.assertEqual(table.count(), 0)
        page.wait_for_timeout(600)
        self.assertEqual(len(self.listing_reads()), reads)
        page.get_by_role("button", name="Clear all", exact=True).click()
        bad.wait_for(state="detached")
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertEqual(self.problems, [])

    def test_a_range_that_runs_backwards_is_said_and_is_never_asked_for(self):
        execution_id = self.submit_as(self.member)
        self.listing()
        page = self.page
        table = page.get_by_role("table", name="Executions")
        start, end = page.get_by_label("Start"), page.get_by_label("End")
        self.pick("Accepted", "Custom")
        # Read once: asked again in another minute, the same hours are other bounds.
        first, last = self.local_time(-2), self.local_time(2)
        start.fill(first)
        end.fill(last)
        page.wait_for_url(re.compile("&to="))
        url, reads = page.url, len(self.listing_reads())
        # A start that isn't before the end is marked on both fields and said beside them. It
        # is not asked for: the listing stays the one for the bounds asked before.
        backwards = self.local_time(-3)
        end.fill(backwards)
        said = page.get_by_text("The start must be before the end.")
        said.wait_for()
        self.assertEqual(said.get_attribute("role"), "alert")
        for field in (start, end):
            self.assertEqual(field.get_attribute("aria-invalid"), "true")
            self.assertEqual(
                field.get_attribute("aria-describedby"),
                "executions-range-note executions-filter-errors",
            )
        page.wait_for_timeout(600)
        self.assertEqual(len(self.listing_reads()), reads)
        self.assertEqual(page.url, url)
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        # A whole bound replaces the current history entry: typing one adds none.
        entries = page.evaluate("history.length")
        end.fill(self.local_time(1))
        said.wait_for(state="detached")
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertEqual(page.evaluate("history.length"), entries)
        self.assertEqual(end.get_attribute("aria-invalid"), "false")
        self.assertEqual(len(self.listing_reads()), reads + 1)
        # Typed before the listing for the bounds asked before has even been read (Custom was
        # just chosen, then three bounds one after the other), a backwards one stays typed
        # when that listing lands: it was asked for other bounds.
        self.pick("Accepted", "Any time")
        self.pick("Accepted", "Custom")
        start.fill(first)
        end.fill(last)
        end.fill(backwards)
        said.wait_for()
        page.wait_for_timeout(700)
        self.assertEqual(end.input_value(), backwards)
        said.wait_for()
        self.assertEqual(page.url, url)
        self.assertEqual(self.problems, [])
        self.assertEqual(self.problems, [])

    def test_the_submitter_filter_lists_one_members_runs_and_a_left_member_stays_clearable(
        self,
    ):
        mine = self.submit_as(self.member)
        theirs = self.submit_as(self.owner)
        self.listing()
        page = self.page
        table = page.get_by_role("table", name="Executions")
        table.get_by_role("link", name=theirs[:12]).wait_for()
        self.pick("Submitter", "owner")
        page.wait_for_url(re.compile(f"submitter={self.owner}$"))
        table.get_by_role("link", name=mine[:12]).wait_for(state="detached")
        self.assertEqual(table.get_by_role("row").count(), 2)
        self.assertIn("submitted by owner", page.get_by_text("1 shown, filtered by").inner_text())
        self.assertTrue(self.listing_reads()[-1].endswith(f"limit=50&submitter={self.owner}"))
        # The choice is kept in the address, so it is there again after a reload.
        page.reload()
        table.get_by_role("link", name=theirs[:12]).wait_for()
        table.get_by_role("link", name=mine[:12]).wait_for(state="detached")
        self.assertEqual(page.get_by_label("Submitter").inner_text().strip(), "owner")
        # The first choice clears it.
        self.pick("Submitter", "Any submitter")
        page.wait_for_url(re.compile("/executions$"))
        table.get_by_role("link", name=mine[:12]).wait_for()
        self.assertEqual(table.get_by_role("row").count(), 3)
        # A submitter only the address names, who isn't among the members, is still shown as
        # chosen: the first 12 characters of their ID, so that it can be cleared.
        gone = secrets.token_hex(16)
        page.goto(f"{self.base}/console#/projects/{self.project}/executions?submitter={gone}")
        table.get_by_text("No Executions match these filters").wait_for()
        self.assertEqual(page.get_by_label("Submitter").inner_text().strip(), gone[:12])
        self.assertIn(f"submitted by {gone[:12]}", page.content())
        self.pick("Submitter", "Any submitter")
        page.wait_for_url(re.compile("/executions$"))
        table.get_by_role("link", name=mine[:12]).wait_for()
        # At phone width the filters wrap, and each is still within reach.
        page.set_viewport_size({"width": 390, "height": 844})
        self.pick("Submitter", "member")
        page.wait_for_url(re.compile(f"submitter={self.member}$"))
        table.get_by_role("link", name=theirs[:12]).wait_for(state="detached")
        self.assertEqual(page.get_by_label("Submitter").inner_text().strip(), "member")
        self.within_phone_width("State", "Accepted", "Submitter", "Partition")
        self.pick("Accepted", "Custom")
        self.within_phone_width("Start", "End", "Submitter", "Partition")
        self.shoot("executions-submitter-filter")
        self.assertEqual(self.problems, [])

    def members_refused(self, status: int):
        """A handler answering `status` to a read; Playwright gives a handler its request too."""

        def answer(route):
            route.fulfill(status=status, json={"error": "not read"})

        return answer

    def test_no_submitter_filter_is_offered_when_the_members_cannot_be_read(self):
        execution_id = self.submit_as(self.member)
        route = f"**/api/projects/{self.project}/members"
        # Refused, then failed: the listing itself is read either way.
        for status in (403, 500):
            with self.subTest(status=status):
                self.page.route(route, self.members_refused(status))
                self.listing()
                table = self.page.get_by_role("table", name="Executions")
                table.get_by_role("link", name=execution_id[:12]).wait_for()
                self.assertEqual(self.page.get_by_label("Submitter").count(), 0)
                self.page.unroute(route)

    def test_the_partition_filter_lists_the_runs_of_one_partition_by_its_exact_name(self):
        execution_id = self.submit_as(self.member)
        self.listing()
        page = self.page
        table = page.get_by_role("table", name="Executions")
        partition = page.get_by_label("Partition")
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertEqual(table.get_by_text("dev").count(), 1)
        # Applied once typing pauses.
        partition.fill("dev")
        page.wait_for_url(re.compile("partition=dev$"))
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertIn("partition dev", page.get_by_text("1 shown, filtered by").inner_text())
        self.assertTrue(self.listing_reads()[-1].endswith("limit=50&partition=dev"))
        # The name is exact: a part of it lists nothing.
        partition.fill("de")
        page.wait_for_url(re.compile("partition=de$"))
        table.get_by_text("No Executions match these filters").wait_for()
        # Enter applies at once.
        partition.fill("gpu")
        partition.press("Enter")
        page.wait_for_url(re.compile("partition=gpu$"))
        self.assertIn("partition gpu", page.inner_text("body"))
        # Kept in the address, so it is there again after a reload.
        page.reload()
        table.get_by_text("No Executions match these filters").wait_for()
        self.assertEqual(partition.input_value(), "gpu")
        # Clear all clears it with every other filter.
        page.get_by_role("button", name="Clear all", exact=True).click()
        page.wait_for_url(re.compile("/executions$"))
        self.assertEqual(partition.input_value(), "")
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        # Escape clears the field alone.
        partition.fill("dev")
        partition.press("Enter")
        page.wait_for_url(re.compile("partition=dev$"))
        partition.press("Escape")
        page.wait_for_url(re.compile("/executions$"))
        self.assertEqual(partition.input_value(), "")
        self.assertEqual(self.problems, [])

    def test_a_state_unchosen_while_its_answer_is_still_held_leaves_the_list_unfiltered(self):
        execution_id = self.submit_as(self.member)
        self.listing()
        page = self.page
        table = page.get_by_role("table", name="Executions")
        held = []
        page.route("**/executions?*state=FAILED*", lambda route: held.append(route))
        self.pick("State", "Failed")
        for _ in range(50):
            if held:
                break
            page.wait_for_timeout(100)
        self.assertEqual(len(held), 1)
        # Chosen again before its answer, Failed is no longer a filter. Several states can be
        # chosen at once, so the menu stays open after a choice.
        self.pick("State", "Failed")
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertTrue(page.url.endswith("/executions"), page.url)
        # The held answer arrives now: the listing it was for isn't this one, so nothing changes.
        with page.expect_event("requestfinished", lambda request: "state=FAILED" in request.url):
            held[0].fulfill(
                json={"platform": "nano", "executions": [], "next_page_token": None, "reason": None}
            )
        page.wait_for_timeout(500)
        table.get_by_role("link", name=execution_id[:12]).wait_for()
        self.assertNotIn("filtered by", page.inner_text("body"))
        self.assertEqual(self.problems, [])

    def test_a_partition_still_waiting_is_not_dropped_by_typing_a_search(self):
        self.submit_as(self.member)
        self.listing()
        page = self.page
        page.get_by_label("Partition").fill("dev")
        # Within the pause before the partition applies, the reader types a search.
        page.get_by_label("Search executions").fill("nothing-matches-this")
        page.wait_for_url(re.compile("q=nothing-matches-this"))
        self.assertIn("partition=dev", page.url)
        self.assertEqual(self.problems, [])

    def test_leaving_the_listing_before_a_typed_filter_applies_stays_left(self):
        self.submit_as(self.member)
        for label in ("Search executions", "Partition"):
            with self.subTest(field=label):
                self.listing()
                page = self.page
                page.get_by_label(label).fill("nothing-matches-this")
                # Within the pause before the typing is applied, the reader goes elsewhere.
                page.get_by_role("group", name="Project pages").get_by_role(
                    "link", name="Members"
                ).click()
                page.get_by_role("heading", name="Members", level=1).wait_for()
                page.wait_for_timeout(700)
                self.assertTrue(page.url.endswith(f"/projects/{self.project}"), page.url)
                self.assertEqual(page.get_by_role("table", name="Executions").count(), 0)
        self.assertEqual(self.problems, [])


class ExecutionsLookupBrowserTests(_ExecutionsBrowserBase):
    """#491: a run found from the command menu by a Slurm job ID or an Execution ID."""

    LOOKUP = "/api/executions/lookup?"
    NONE = "No run in your Projects has this ID."
    SAID: ClassVar[dict[str, str]] = {
        "listing_timeout": "The search took too long. Try again.",
        "executions_unavailable": "This Nest keeps no run records, so it can’t search runs.",
        "": "Runs couldn’t be searched just now. Try again.",
    }
    ROUTE = "**/api/executions/lookup?*"

    def lookups(self) -> list[str]:
        """The run lookups asked of the server since the test began, newest last."""
        return [r for r in self.requests if r.startswith(self.LOOKUP)]

    def menu(self, page=None):
        """The command menu, opened from the keyboard, and its field."""
        page = page or self.page
        page.keyboard.press("ControlOrMeta+k")
        menu = page.get_by_role("dialog")
        menu.get_by_role("heading", name="Command palette").wait_for()
        return menu, menu.get_by_role("combobox")

    def answered(self, menu, text: str):
        """The row of the one answer to a search: that text, and no other row."""
        row = menu.get_by_role("option", name=text, exact=True)
        row.wait_for()
        self.assertEqual(
            [" ".join(t.split()) for t in menu.get_by_role("option").all_inner_texts()], [text]
        )
        return row

    def whole(self, row):
        """Nothing of the row is cut short: all it says can be read, in a desktop window."""
        self.assertEqual(
            row.locator("span.truncate").evaluate_all(
                "(spans) => spans.filter((s) => s.scrollWidth > s.clientWidth).map((s) => s.textContent)"
            ),
            [],
        )

    def route_error(self, status: int, error: str):
        """A handler answering the lookup with `status` and the error code `error`."""

        def answer(route):
            route.fulfill(status=status, json={"error": error})

        return answer

    def test_a_pasted_execution_id_opens_its_run_from_another_projects_page(self):
        execution_id = self.submit_named(self.member)
        self.projects.add_member(browser(self.outsider), self.other, self.member, "viewer")
        page = self.page
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        self.go(f"/projects/{self.other}", "Members")
        before = len(self.requests)
        menu, field = self.menu()
        field.focus()
        page.evaluate("(id) => navigator.clipboard.writeText(id)", execution_id)
        field.press("ControlOrMeta+v")
        # The run's function and short ID name it; where it is and how it ended follow.
        row = self.answered(menu, f"Model.fit · {execution_id[:12]} alpha · Succeeded")
        self.whole(row)
        self.assertEqual(
            self.requests[before:],
            [f"/api/executions/lookup?q={execution_id}"],
            self.requests[before:],
        )
        self.assertEqual(row.get_attribute("aria-selected"), "true")
        self.shoot("executions-lookup-run")
        # Enter opens it, in the Project it belongs to.
        page.keyboard.press("Enter")
        page.wait_for_url(f"**/executions/{execution_id}")
        page.get_by_role("heading", name=f"Execution {execution_id[:12]}", level=1).wait_for()
        self.assertIn("Model.fit", page.get_by_label("Execution summary").inner_text())
        self.assertEqual(self.problems, [])

    def test_a_job_id_opens_its_run_and_names_the_attempt_that_matched(self):
        named = self.submit_named(self.member)
        job = self.sql(
            "SELECT slurm_job_id FROM execution_attempts WHERE execution_id = %s", named
        )[0]["slurm_job_id"]
        self.listing()
        page = self.page

        # A job ID can find an attempt earlier than the latest one: the row says which. It is the
        # most a row says, and none of it is cut short.
        def earlier(route):
            body = route.fetch().json()
            body["matches"][0].update(attempt=3, matched_attempt=2)
            route.fulfill(json=body)

        page.route(self.ROUTE, earlier)
        menu, field = self.menu()
        field.fill(str(job))
        self.answered(menu, f"Model.fit · {named[:12]} · Matched attempt 2 of 3 alpha · Succeeded")
        self.whole(menu.get_by_role("option"))
        self.assertEqual(self.lookups()[-1], f"/api/executions/lookup?q={job}")
        page.unroute(self.ROUTE)
        # Found by its Execution ID's first characters: no job ID was searched, so no attempt is.
        field.fill(named[:8].upper())
        self.answered(menu, f"Model.fit · {named[:12]} alpha · Succeeded")
        self.assertEqual(self.lookups()[-1], f"/api/executions/lookup?q={named[:8].upper()}")
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        page.get_by_role("heading", name=f"Execution {named[:12]}", level=1).wait_for()
        # The run's own page, in its Project.
        self.assertTrue(
            page.url.endswith(f"/console/#/projects/{self.project}/executions/{named}"), page.url
        )
        self.assertEqual(self.problems, [])

    def test_a_run_without_a_recorded_function_is_named_by_its_short_id(self):
        execution_id = self.submit_as(self.member)
        self.listing()
        menu, field = self.menu()
        field.fill(execution_id.upper())
        self.answered(menu, f"{execution_id[:12]} alpha · Succeeded")
        self.assertEqual(self.lookups()[-1], f"/api/executions/lookup?q={execution_id.upper()}")
        self.assertEqual(self.problems, [])

    def test_nothing_but_an_id_is_looked_up(self):
        self.submit_named(self.member)
        self.listing()
        page = self.page
        for typed in ("train", "train_step", "Model.fit", "alpha", "abcdef1", "run 42"):
            with self.subTest(typed=typed):
                menu, field = self.menu()
                field.fill(typed)
                page.wait_for_timeout(700)
                self.assertEqual(menu.get_by_role("group", name="Executions").count(), 0)
                # Escape clears what's typed, then closes the menu.
                page.keyboard.press("Escape")
                page.keyboard.press("Escape")
                menu.wait_for(state="detached")
        self.assertEqual(self.lookups(), [])

    def test_an_id_no_run_has_is_said_and_a_run_accepted_since_is_found(self):
        self.submit_as(self.member)
        job = self.sql("SELECT max(slurm_job_id) AS top FROM execution_attempts")[0]["top"] + 1
        self.listing()
        page = self.page
        menu, field = self.menu()
        field.fill(str(job))
        none = self.answered(menu, self.NONE)
        # Nothing to open: the row can't be chosen, and Enter opens nothing.
        self.assertEqual(none.get_attribute("aria-disabled"), "true")
        page.keyboard.press("Enter")
        menu.wait_for()
        # A run is accepted with that job ID: typed again, it is found without reloading the page.
        later = self.submit_as(self.member)
        self.assertEqual(self.get(later).slurm_job_id, job)
        page.keyboard.press("Escape")
        self.assertEqual(field.input_value(), "")
        page.keyboard.press("Escape")
        menu.wait_for(state="detached")
        menu, field = self.menu()
        field.fill(str(job))
        self.answered(menu, f"{later[:12]} alpha · Succeeded")
        self.assertEqual(self.lookups(), [f"/api/executions/lookup?q={job}"] * 2)
        self.assertEqual(self.problems, [])

    def test_a_slow_answer_to_an_older_search_never_replaces_the_newer_one(self):
        held = self.submit_as(self.member)
        newest = self.submit_as(self.member)
        self.listing()
        page = self.page
        older = []

        def hold_first(route):
            if older:
                route.continue_()
            else:
                older.append(route)

        page.route(f"**/api/executions/lookup?q={held}", hold_first)
        menu, field = self.menu()
        field.fill(held)
        for _ in range(50):
            if older:
                break
            page.wait_for_timeout(100)
        self.assertEqual(len(older), 1)
        field.fill(newest)
        self.answered(menu, f"{newest[:12]} alpha · Succeeded")
        # The older search's answer arrives now: a run of its own, and not the newest one's.
        older[0].fulfill(
            json={
                "matches": [
                    {
                        "project_id": str(self.project),
                        "project_name": "alpha",
                        "execution_id": held,
                        "state": "FAILED",
                        "function": None,
                        "created_at": None,
                        "attempt": 1,
                        "matched_attempt": 1,
                    }
                ]
            }
        )
        page.wait_for_timeout(500)
        self.answered(menu, f"{newest[:12]} alpha · Succeeded")
        self.assertNotIn("Failed", menu.inner_text())
        # Nor is that answer kept for the search it was meant for.
        field.fill(held)
        self.answered(menu, f"{held[:12]} alpha · Succeeded")
        self.assertEqual(self.problems, [])

    def test_a_failed_search_is_told_apart_and_asking_again_asks_the_server_again(self):
        named = self.submit_named(self.member)
        job = self.sql(
            "SELECT slurm_job_id FROM execution_attempts WHERE execution_id = %s", named
        )[0]["slurm_job_id"]
        self.listing()
        page = self.page
        menu, field = self.menu()
        # The failures come before any search that finds the run: the menu goes on listing an
        # earlier answer's rows that happen to match what is typed next, as a random ID may.
        # Each failure is its own answer, unlike any other and kept from none: Enter asks again,
        # and the server is asked each time.
        # A Nest that records no runs has nothing to ask again with Enter, so its row comes last.
        for error, status in (("listing_timeout", 503), ("", 500), ("executions_unavailable", 409)):
            with self.subTest(error=error):
                page.route(self.ROUTE, self.route_error(status, error))
                if error == "listing_timeout":
                    field.fill(str(job))
                else:
                    page.keyboard.press("Enter")
                row = self.answered(menu, self.SAID[error])
                disabled = "true" if error == "executions_unavailable" else None
                self.assertEqual(row.get_attribute("aria-disabled"), disabled)
                page.unroute(self.ROUTE)
        self.assertEqual(self.lookups(), [f"/api/executions/lookup?q={job}"] * 3)
        # Typed again, the ID is asked of the server again.
        field.fill(named)
        self.answered(menu, f"Model.fit · {named[:12]} alpha · Succeeded")
        # The menu may still list the row of the search before, which reads the same, so the
        # answer to this search is waited for.
        with page.expect_response(lambda r: r.url.endswith(f"/api/executions/lookup?q={job}")):
            field.fill(str(job))
        self.answered(menu, f"Model.fit · {named[:12]} alpha · Succeeded")
        self.assertEqual(len(self.lookups()), 5)
        page.keyboard.press("Enter")
        page.wait_for_url(f"**/executions/{named}")
        page.get_by_role("heading", name=f"Execution {named[:12]}", level=1).wait_for()
        self.assertEqual(self.problems, [])

    def test_a_run_of_a_project_the_user_is_not_in_is_as_absent_as_one_never_run(self):
        status = self.submit_detached(token=self.token(self.outsider), project=self.other)
        self.idle()
        theirs = status.execution_id
        job = self.sql(
            "SELECT slurm_job_id FROM execution_attempts WHERE execution_id = %s", theirs
        )[0]["slurm_job_id"]
        self.listing()
        page = self.page
        menu, field = self.menu()
        for typed in (theirs, str(job)):
            with self.subTest(typed=typed):
                field.fill(typed)
                self.answered(menu, self.NONE)
        self.assertEqual(
            self.lookups(),
            [f"/api/executions/lookup?q={theirs}", f"/api/executions/lookup?q={job}"],
        )
        # An ID no run has, ever: the same answer, in the same words.
        field.fill(secrets.token_hex(16))
        self.answered(menu, self.NONE)
        # What the server never offered can't be opened by typing its address either.
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        menu.wait_for(state="detached")
        page.goto(f"{self.base}/console#/projects/{self.project}/executions/{theirs}")
        page.get_by_role("heading", name="Project not available", level=1).wait_for()
        self.assertEqual(self.problems, [])

    def test_the_rows_speak_the_readers_language(self):
        execution_id = self.submit_named(self.member)
        self.go(f"/projects/{self.project}", "Members")
        page = self.page
        page.get_by_role("button", name="Account: member").click()
        page.get_by_role("menuitemradio", name="繁體中文").click()
        page.get_by_role("heading", name="成員", level=1).wait_for()
        menu, field = self.menu()
        field.fill(execution_id)
        self.answered(menu, f"Model.fit · {execution_id[:12]} alpha · 成功")
        self.assertEqual(menu.get_by_role("group", name="執行紀錄").count(), 1)
        page.route(self.ROUTE, self.route_error(503, "listing_timeout"))
        field.fill(secrets.token_hex(16))
        self.answered(menu, "搜尋逾時。請再試一次。")
        page.unroute(self.ROUTE)
        page.keyboard.press("Enter")
        self.answered(menu, "你所屬的專案中，沒有符合這個 ID 的執行。")
        self.assertEqual(self.problems, [])


class ExecutionsSearchBrowserTests(_ExecutionsBrowserBase):
    """#491: the search box of the Executions page, beside its filters."""

    LISTING = "**/executions?*"
    NO_MATCH = "No Executions match these filters"
    TIMEOUT = "The listing took too long to read. Choose a time range that starts later."

    listing_reads = ExecutionsFilterBrowserTests.listing_reads
    within_phone_width = ExecutionsFilterBrowserTests.within_phone_width
    menu = ExecutionsLookupBrowserTests.menu
    answered = ExecutionsLookupBrowserTests.answered
    route_error = ExecutionsLookupBrowserTests.route_error

    def make_run(self, name: str, job_name: str = "") -> str:
        """A finished run of the member's, recorded as `searched.<name>`, whose Slurm job is
        named `job_name`."""
        status = self.stub.SubmitExecution(
            execution_pb2.ExecuteRequest(
                payload=cloudpickle.dumps((lambda: 42, (), {})),
                job_name=job_name,
                function=execution_pb2.FunctionName(module="searched", qualname=name),
            ),
            timeout=30,
            metadata=self.metadata(
                self.token(self.member), x_nest_idempotency_key=secrets.token_hex()
            ),
        )
        self.idle()
        self.assertEqual(self.get(status.execution_id).state, "SUCCEEDED")
        return status.execution_id

    def job_of(self, execution_id) -> int:
        """The Slurm job ID of `execution_id`'s one attempt, as the registry records it."""
        [row] = self.sql(
            "SELECT slurm_job_id FROM execution_attempts WHERE execution_id = %s", execution_id
        )
        return row["slurm_job_id"]

    def asked(self) -> dict:
        """The filters of the listing's newest read, as the server was asked them."""
        query = urllib.parse.urlsplit(self.listing_reads()[-1]).query
        return {k: v for k, v in urllib.parse.parse_qs(query).items() if k != "page_token"}

    def settled(self, page=None):
        """Waits until the listing for the address's filters has landed, and answers its table."""
        page = page or self.page
        table = page.get_by_role("table", name="Executions")
        table.wait_for()
        # The listing stays marked busy until the read asked for is the one shown: a filter
        # chosen since keeps the older listing under it meanwhile.
        page.locator("[aria-busy='true']").wait_for(state="detached")
        return table

    def listed(self, *execution_ids, page=None):
        """The listing once it has landed: it holds exactly the runs `execution_ids`, each opened
        by its link."""
        page = page or self.page
        table = self.settled(page)
        self.assertEqual(table.get_by_role("row").count(), len(execution_ids) + 1)
        for execution_id in execution_ids:
            table.get_by_role("link", name=execution_id[:12]).wait_for()
        return table

    def no_match(self, page=None):
        """Waits until the listing says that no run matched; it offers no run to open."""
        page = page or self.page
        table = self.settled(page)
        table.get_by_text(self.NO_MATCH).wait_for()
        self.assertEqual(table.get_by_role("link").count(), 0)
        return table

    def search(self, typed: str) -> dict:
        """Types `typed` in the search box, waits for the listing it asks for, and answers what
        the server was asked."""
        self.page.get_by_label("Search executions").fill(typed)
        self.page.wait_for_url(re.compile(f"q={re.escape(typed)}(&|$)"))
        self.settled()
        return self.asked()

    def test_the_search_box_finds_a_run_by_its_job_id_its_ids_start_or_its_name(self):
        fitted = self.make_run("fit_model", job_name="alpha-fit")
        scored = self.make_run("score_model", job_name="beta-eval")
        self.listing()
        self.listed(scored, fitted)
        # What can be searched is said under the box, and read out as the box's description.
        hint = self.page.get_by_text("Search by Slurm job ID (any attempt)")
        box = self.page.get_by_label("Search executions")
        self.assertEqual(box.get_attribute("aria-describedby"), hint.get_attribute("id"))
        self.assertIn("its first 8+ characters", hint.inner_text())
        box.fill("score")
        self.assertTrue(hint.is_visible())
        box.fill("")
        for typed, found, hidden in (
            (str(self.job_of(fitted)), fitted, scored),
            (fitted[:8].upper(), fitted, scored),
            ("FIT_MODEL", fitted, scored),
            ("alpha-fit", fitted, scored),
            ("score", scored, fitted),
            ("beta-eval", scored, fitted),
        ):
            with self.subTest(typed=typed):
                before = len(self.listing_reads())
                self.assertEqual(self.search(typed), {"limit": ["50"], "q": [typed]})
                table = self.listed(found)
                self.assertEqual(table.get_by_role("link", name=hidden[:12]).count(), 0)
                # Typed once whole, it is asked of the server once.
                self.assertEqual(len(self.listing_reads()), before + 1)
        self.assertEqual(self.problems, [])

    def test_a_job_id_of_an_earlier_attempt_says_which_attempt_matched(self):
        retried = self.make_run("fit_model")
        other = self.make_run("score_model")
        job = self.job_of(retried)

        # As the registry answers a run whose second attempt has begun: the first holds the job
        # ID, and the second is the latest.
        def second_attempt(route):
            body = route.fetch().json()
            for run in body["executions"]:
                if run["execution_id"] == retried:
                    run["attempt"] = 2
            route.fulfill(json=body)

        self.page.route(self.LISTING, second_attempt)
        self.listing()
        said = "Matched attempt 1 of 2"
        # Found by the first attempt's job ID, the row says which attempt matched.
        self.assertEqual(self.search(str(job)), {"limit": ["50"], "q": [str(job)]})
        table = self.listed(retried)
        self.assertEqual(table.get_by_text(said).count(), 1)
        # Found by its name, no job ID is matched, so no attempt is named: nor is one on the
        # other run beside it.
        for typed in ("fit", "model"):
            with self.subTest(typed=typed):
                self.search(typed)
                table = self.listed(other, retried) if typed == "model" else self.listed(retried)
                self.assertEqual(table.get_by_text("Matched attempt").count(), 0)
        self.assertEqual(self.problems, [])

    def test_no_match_says_what_was_searched_and_clearing_restores_every_run(self):
        fitted = self.make_run("fit_model")
        scored = self.make_run("score_model", job_name="beta-eval")
        self.listing()
        self.listed(scored, fitted)
        page = self.page
        said = page.get_by_text("Searched for", exact=False)
        self.search("alpha")
        self.no_match()
        # What was searched for is said in the empty listing, as its count is below it.
        self.assertEqual(said.inner_text(), "Searched for “alpha”.")
        page.get_by_text("0 shown", exact=True).wait_for()
        # A filter beside the search is said with it.
        self.pick("State", "Failed")
        page.wait_for_url(re.compile("q=alpha&state=FAILED$"))
        self.no_match()
        self.assertEqual(said.inner_text(), "Searched for “alpha”. Filtered by failed.")
        # Clearing them brings every run back.
        page.get_by_role("button", name="Clear all filters").click()
        page.wait_for_url(re.compile("/executions$"))
        self.listed(scored, fitted)
        self.assertEqual(page.get_by_label("Search executions").input_value(), "")
        self.assertNotIn("filtered by", page.inner_text("#main"))
        self.assertEqual(self.problems, [])

    def test_a_listing_that_took_too_long_says_so_and_is_never_shown_as_no_match(self):
        fitted = self.make_run("fit_model")
        self.listing()
        self.listed(fitted)
        page = self.page
        page.route(self.LISTING, self.route_error(503, "listing_timeout"))
        self.page.get_by_label("Search executions").fill("fit")
        page.get_by_text(self.TIMEOUT).wait_for()
        # A read that failed is never a listing with nothing in it.
        self.assertEqual(page.get_by_text(self.NO_MATCH).count(), 0)
        self.assertEqual(page.get_by_role("table", name="Executions").count(), 0)
        self.assertNotIn("0 shown", page.inner_text("body"))
        # It is announced once, as a notice is.
        self.assertEqual(page.get_by_role("status").filter(has_text=self.TIMEOUT).count(), 1)
        # The search stays, to be narrowed by the range the notice asks for.
        self.assertEqual(page.get_by_label("Search executions").input_value(), "fit")
        page.unroute(self.LISTING)
        self.pick("Accepted", "Last 24 hours")
        page.wait_for_url(re.compile("q=fit&range=24$"))
        self.listed(fitted)
        # A range that starts later is what was asked for, with the search.
        asked = self.asked()
        self.assertEqual((asked["q"], list(asked)), (["fit"], ["limit", "q", "created_after"]))
        page.get_by_text(self.TIMEOUT).wait_for(state="detached")
        self.assertEqual(page.get_by_label("Search executions").input_value(), "fit")
        self.assertEqual(self.problems, [])

    def test_a_nest_without_an_execution_registry_shows_its_own_state(self):
        self.make_run("fit_model")
        self.http.stop()
        self.listen(registry=False)
        page = self.open_as(self.member)
        self.listing(page)
        page.get_by_role("heading", name="Executions aren’t recorded here").wait_for()
        page.get_by_text(
            "This Nest doesn’t keep an Execution Registry, so it has no execution history to show. "
            "The operator turns it on."
        ).wait_for()
        self.assertEqual(page.get_by_text(self.NO_MATCH).count(), 0)
        # There is nothing to search.
        self.assertEqual(page.get_by_label("Search executions").count(), 0)
        self.assertEqual(page.get_by_role("table", name="Executions").count(), 0)
        # The command menu says the same.
        menu, field = self.menu(page)
        field.fill(secrets.token_hex(16))
        self.answered(menu, "This Nest keeps no run records, so it can’t search runs.")
        self.shoot("search-no-registry", page)
        self.assertEqual(self.problems, [])

    def test_a_search_survives_a_reload_and_back_returns_to_the_earlier_choice(self):
        fitted = self.make_run("fit_model")
        scored = self.make_run("score_model")
        self.listing()
        self.listed(scored, fitted)
        page = self.page
        search = page.get_by_label("Search executions")
        self.search("fit")
        self.listed(fitted)
        # The search is kept in the address, so it is there again after a reload.
        page.reload()
        self.listed(fitted)
        self.assertEqual(search.input_value(), "fit")
        # A choice made over the search is a step of its own in history.
        self.pick("State", "Failed")
        page.wait_for_url(re.compile("q=fit&state=FAILED$"))
        self.no_match()
        self.pick("State", "Failed")
        self.listed(fitted)
        # A later search takes the place of the listing it was typed on. Back returns to the
        # choice before it, over the search that was current then.
        self.search("score")
        self.listed(scored)
        page.go_back()
        page.wait_for_url(re.compile("q=fit&state=FAILED$"))
        self.no_match()
        self.assertEqual(search.input_value(), "fit")
        page.go_back()
        page.wait_for_url(re.compile("q=fit$"))
        self.listed(fitted)
        self.assertEqual(search.input_value(), "fit")
        self.assertEqual(self.problems, [])

    def test_enter_searches_at_once_and_escape_clears_the_search_alone(self):
        fitted = self.make_run("fit_model")
        scored = self.make_run("score_model")
        self.listing()
        self.listed(scored, fitted)
        page = self.page
        search = page.get_by_label("Search executions")
        reads = len(self.listing_reads())
        # The page's clock is held from now on, so the pause that follows typing can't end by
        # itself: a listing asked for now was asked for by Enter.
        page.clock.install()
        page.clock.pause_at(datetime.now(UTC) + timedelta(seconds=2))
        search.fill("score")
        # Well after the pause would have ended, nothing has been asked of the server.
        page.wait_for_timeout(700)
        self.assertEqual(len(self.listing_reads()), reads)
        search.press("Enter")
        self.listed(scored)
        self.assertEqual(self.asked(), {"limit": ["50"], "q": ["score"]})
        # Once: no search is still waiting on the pause, and Enter on a search that is already
        # shown asks for nothing again.
        page.clock.run_for(1_000)
        search.press("Enter")
        page.clock.run_for(1_000)
        self.assertEqual(len(self.listing_reads()), reads + 1)
        # Escape clears the search alone; a filter beside it stays.
        self.pick("Accepted", "Last 24 hours")
        page.wait_for_url(re.compile("q=score&range=24$"))
        self.listed(scored)
        search.press("Escape")
        page.wait_for_url(re.compile("/executions\\?range=24$"))
        self.listed(scored, fitted)
        self.assertEqual(search.input_value(), "")
        self.assertEqual(self.problems, [])

    def test_an_older_answer_landing_first_keeps_the_listing_marked_until_the_newest_lands(
        self,
    ):
        fitted = self.make_run("fit_model")
        scored = self.make_run("score_model")
        self.listing()
        self.listed(scored, fitted)
        page = self.page
        held = {}

        # The answers to a search and to a range chosen right after it, each read from the
        # server and kept back from the page.
        def keep(route):
            kind = "range" if "created_after" in route.request.url else "search"
            held[kind] = (route, route.fetch())

        page.route(self.LISTING, keep)
        page.get_by_label("Search executions").fill("fit")
        page.get_by_label("Search executions").press("Enter")
        self.pick("Accepted", "Last 24 hours")
        for _ in range(50):
            if len(held) == 2:
                break
            page.wait_for_timeout(100)
        self.assertEqual(sorted(held), ["range", "search"])
        busy = page.locator("[aria-busy='true']")
        busy.wait_for()
        # The search's answer lands first, for a listing that is no longer the page's: it is
        # shown as still being read, never as the current one.
        route, answer = held["search"]
        with page.expect_event("requestfinished", lambda r: r.url == route.request.url):
            route.fulfill(response=answer)
        page.wait_for_timeout(300)
        busy.wait_for()
        # The listing that was shown before either choice is the one still shown.
        table = page.get_by_role("table", name="Executions")
        self.assertEqual(table.get_by_role("row").count(), 3)  # the header and two runs
        # The newest choice's answer lands: that listing is the page's.
        route, answer = held["range"]
        with page.expect_event("requestfinished", lambda r: r.url == route.request.url):
            route.fulfill(response=answer)
        self.listed(fitted)
        asked = self.asked()
        self.assertEqual((list(asked), asked["q"]), (["limit", "q", "created_after"], ["fit"]))
        busy.wait_for(state="detached")
        self.assertEqual(self.problems, [])

    def test_at_phone_width_the_search_and_the_command_menu_are_within_reach(self):
        fitted = self.make_run("fit_model")
        scored = self.make_run("score_model")
        page = self.page
        page.set_viewport_size({"width": 390, "height": 844})
        self.listing()
        self.listed(scored, fitted)
        self.within_phone_width("Search executions", "State", "Accepted", "Partition")
        # Found by its job ID, as on a wider screen.
        self.search(str(self.job_of(fitted)))
        table = self.listed(fitted)
        self.assertEqual(table.get_by_role("link", name=scored[:12]).count(), 0)
        self.within_phone_width("Search executions")
        self.pick("Accepted", "Custom")
        self.within_phone_width("Start", "End", "Search executions")
        self.search("alpha")
        self.no_match()
        clear = page.get_by_role("button", name="Clear all filters")
        box = clear.bounding_box()
        self.assertIsNotNone(box)
        self.assertGreaterEqual(box["x"], 0)
        self.assertLessEqual(box["x"] + box["width"], 390)
        clear.click()
        page.wait_for_url(re.compile("/executions$"))
        self.listed(scored, fitted)
        # The command menu fits the width, and finds a run by its job ID in it.
        menu, field = self.menu()
        field.fill(str(self.job_of(scored)))
        self.answered(menu, f"score_model · {scored[:12]} alpha · Succeeded")
        box = menu.bounding_box()
        self.assertIsNotNone(box)
        self.assertGreaterEqual(box["x"], 0)
        self.assertLessEqual(box["x"] + box["width"], 390)
        page.keyboard.press("Enter")
        page.wait_for_url(f"**/executions/{scored}")
        page.get_by_role("heading", name=f"Execution {scored[:12]}", level=1).wait_for()
        self.assertEqual(self.problems, [])


class CISubmitterTests(_ServiceBase, _ConsoleExecutionsBase):
    """A run a service principal submitted names its CI access, never the principal (#286)."""

    def setUp(self):
        super().setUp()
        self.approver = self.identities.create_user(display_name="root").id

    def approve(self, principal_id, policy_id, grant_id):
        """Records an approved CI access request for `principal_id`, as an approval does."""
        [row] = self.sql(
            "INSERT INTO ci_access_requests (project_id, requested_by_user_id, repository, "
            "repository_id, repository_owner_id, ref, workflow, event_names, capabilities, "
            "platform_id, status, expires_at, decided_at, decided_by_user_id, decision_reason, "
            "service_principal_id, trust_policy_id, grant_id) VALUES (%s, %s, %s, %s, %s, %s, "
            "%s, ARRAY['push'], ARRAY['run.submit'], %s, 'approved', now() + interval '1 day', "
            "now(), %s, 'ok', %s, %s, %s) RETURNING id",
            self.project,
            self.admin,
            REPOSITORY,
            REPOSITORY_ID,
            OWNER_ID,
            REF,
            WORKFLOW,
            self.platform_id,
            self.approver,
            principal_id,
            policy_id,
            grant_id,
        )
        return str(row["id"])

    def submit_ci_run(self) -> str:
        status = self.submit_ci()
        self.idle()
        self.get(status.execution_id, token=self.svc)
        return status.execution_id

    def owner_of(self, execution_id, user_id, *, detail=False) -> dict:
        if detail:
            return self.ok("GET", self.path(execution_id), user_id)["execution"]["owner"]
        rows = self.ok("GET", self.path(), user_id)["executions"]
        return next(r["owner"] for r in rows if r["execution_id"] == execution_id)

    def test_a_ci_access_principal_is_named_by_its_repository_and_workflow(self):
        request_id = self.approve(self.principal.id, self.policy.id, self.grant.id)
        execution_id = self.submit_ci_run()
        label = {"repository": REPOSITORY, "workflow": "nest.yml", "ref": REF}
        for user in (self.owner, self.admin):
            with self.subTest(user=user):
                self.assertEqual(
                    self.owner_of(execution_id, user),
                    {
                        "kind": "service",
                        "user_id": None,
                        "name": None,
                        "ci": {**label, "request_id": request_id},
                    },
                )
                self.assertEqual(
                    self.owner_of(execution_id, user, detail=True)["ci"],
                    {
                        **label,
                        "request_id": request_id,
                        # The requester is a member; the approver is not, so is not named.
                        "requested_by": "admin",
                        "approved_by": None,
                        "run_id": "3000001",
                        "sha": "0" * 40,
                    },
                )
        # An approver who is a member is named.
        self.projects.add_member(browser(self.owner), self.project, self.approver, "viewer")
        self.assertEqual(
            self.owner_of(execution_id, self.owner, detail=True)["ci"]["approved_by"], "root"
        )
        # Never the principal's, trust policy's or grant's ID.
        text = json.dumps(self.ok("GET", self.path(execution_id), self.owner))
        text += json.dumps(self.ok("GET", self.path(), self.owner))
        for hidden in (self.principal.id, self.policy.id, self.svc_session):
            self.assertNotIn(str(hidden), text)
        # The grant ID is a small integer, so its key is checked rather than its value.
        for key in ("grant_id", "service_principal_id", "trust_policy_id", "session_id"):
            self.assertNotIn(f'"{key}"', text)
        # A member or viewer sees the run (#338) and which workflow submitted it,
        # but nothing of its CI access: no request, requester, approver or run.
        for user in (self.member, self.viewer):
            with self.subTest(user=user):
                self.assertEqual(
                    self.owner_of(execution_id, user),
                    {
                        "kind": "service",
                        "user_id": None,
                        "name": None,
                        "ci": {**label, "request_id": None},
                    },
                )
                self.assertEqual(
                    self.owner_of(execution_id, user, detail=True)["ci"],
                    {
                        **label,
                        "request_id": None,
                        "requested_by": None,
                        "approved_by": None,
                        "run_id": None,
                        "sha": None,
                    },
                )
                answer = self.ok("GET", self.path(execution_id), user)
                self.assertFalse(answer["permissions"]["read_output"])

    def test_revoked_ci_access_still_names_the_run_and_missing_provenance_is_null(self):
        request_id = self.approve(self.principal.id, self.policy.id, self.grant.id)
        execution_id = self.submit_ci_run()
        self.sql(
            "UPDATE ci_access_requests SET status = 'revoked', revoked_at = now(), "
            "revoked_by_user_id = %s WHERE id = %s",
            self.owner,
            request_id,
        )
        # The run happened through that access: it keeps its label and link.
        ci = self.owner_of(execution_id, self.owner, detail=True)["ci"]
        self.assertEqual((ci["repository"], ci["request_id"]), (REPOSITORY, request_id))
        self.assertEqual(ci["run_id"], "3000001")
        # Without its admission's audit event, the GitHub run and commit are not known.
        with mock.patch.object(executions_api, "_ci_run", return_value=None):
            ci = self.owner_of(execution_id, self.owner, detail=True)["ci"]
        self.assertEqual((ci["run_id"], ci["sha"]), (None, None))
        self.assertEqual((ci["repository"], ci["requested_by"]), (REPOSITORY, "admin"))

    def bearer(self, path, user_id, scope) -> tuple[int, dict]:
        """`GET path` with a CLI session's bearer token, as `nest` sends it."""
        request = urllib.request.Request(
            self.base + path, headers={"Authorization": f"Bearer {self.token(user_id, scope)}"}
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read() or b"{}")

    def test_a_caller_who_may_not_see_ci_access_gets_the_label_only(self):
        self.approve(self.principal.id, self.policy.id, self.grant.id)
        execution_id = self.submit_ci_run()
        # An Owner's CLI session reads runs, but CI access is browser-only: no
        # request ID, GitHub run, commit or who requested and approved it.
        label = {"repository": REPOSITORY, "workflow": "nest.yml", "ref": REF, "request_id": None}
        status, answer = self.bearer(self.path(), self.owner, "projects:read jobs:run")
        self.assertEqual(status, 200, answer)
        [row] = answer["executions"]
        self.assertEqual(row["owner"]["ci"], label)
        status, answer = self.bearer(self.path(execution_id), self.owner, "projects:read jobs:run")
        self.assertEqual(status, 200, answer)
        self.assertEqual(
            answer["execution"]["owner"]["ci"],
            {**label, "requested_by": None, "approved_by": None, "run_id": None, "sha": None},
        )
        # Without projects:read, no submitter is shown at all, as before.
        status, answer = self.bearer(self.path(), self.owner, "jobs:run")
        self.assertEqual(status, 200, answer)
        self.assertIsNone(answer["executions"][0]["owner"])

    def test_a_request_of_another_project_does_not_label_this_projects_run(self):
        # The principal's CI access request belongs to another Project: a run
        # here shows the principal's name, never that Project's request.
        [row] = self.sql(
            "INSERT INTO ci_access_requests (project_id, requested_by_user_id, repository, "
            "repository_id, repository_owner_id, ref, workflow, event_names, capabilities, "
            "platform_id, status, expires_at, decided_at, decided_by_user_id, decision_reason, "
            "service_principal_id, trust_policy_id, grant_id) VALUES (%s, %s, 'other-org/x', "
            "'1', '2', %s, %s, ARRAY['push'], ARRAY['run.submit'], %s, 'approved', "
            "now() + interval '1 day', now(), %s, 'ok', %s, %s, %s) RETURNING id",
            self.other,
            self.outsider,
            REF,
            WORKFLOW,
            self.platform_id,
            self.approver,
            self.principal.id,
            self.policy.id,
            self.grant.id,
        )
        execution_id = self.submit_ci_run()
        expected = {"kind": "service", "user_id": None, "name": "nest-ci", "ci": None}
        self.assertEqual(self.owner_of(execution_id, self.owner), expected)
        self.assertEqual(self.owner_of(execution_id, self.owner, detail=True), expected)
        text = json.dumps(self.ok("GET", self.path(execution_id), self.owner))
        for hidden in ("other-org", str(row["id"])):
            self.assertNotIn(hidden, text)

    def test_an_operator_created_principal_is_named_by_its_name(self):
        execution_id = self.submit_ci_run()
        expected = {"kind": "service", "user_id": None, "name": "nest-ci", "ci": None}
        self.assertEqual(self.owner_of(execution_id, self.owner), expected)
        self.assertEqual(self.owner_of(execution_id, self.owner, detail=True), expected)


class ApprovedCISubmitterTests(_ServiceBase, _ConsoleExecutionsBase):
    """As `CISubmitterTests`, through a CI access request approved as the Console does: a
    principal `CIAccessService.approve` creates, a real B09 exchange for it, and
    a platform administrator (not a member) as the approver."""

    def setUp(self):
        super().setUp()
        self.approver = self.identities.create_user(display_name="root").id
        self.identities.grant_platform_role(self.approver, **OPS)
        ci_access = CIAccessService(
            self.db, settings=CIAccessSettings(AUDIENCE, True), lookup=FakeLookup()
        )
        self.request = ci_access.request(
            browser(self.owner), self.project, ci_body(platform=str(self.platform_id))
        )
        self.approval = ci_access.approve(browser(self.approver), self.request.id, "CI for alpha")
        self.ci_principal = self.approval.principal.id

    owner_of = CISubmitterTests.owner_of
    bearer = CISubmitterTests.bearer

    def submit_approved(self, project=None) -> str:
        verifier = WorkloadTokenVerifier(AUDIENCE, jwks_url=self.issuer.jwks_url, timeout=5)
        exchange = WorkloadExchange(
            WorkloadIdentityConfig(AUDIENCE, 600.0), self.db, verifier=verifier, audit=self.audit
        )
        token = exchange.exchange(self.issuer.mint(), str(self.ci_principal)).token
        extra = {"project": str(project)} if project else {}
        status = self.submit_ci(token=token, **extra)
        self.idle()
        self.get(status.execution_id, token=token)
        return status.execution_id

    def test_a_cli_session_of_the_owner_gets_the_label_only(self):
        execution_id = self.submit_approved()
        label = {"repository": REPOSITORY, "workflow": "nest.yml", "ref": REF}
        # In the Owner's browser session: the request, its run and who asked.
        self.assertEqual(
            self.owner_of(execution_id, self.owner, detail=True)["ci"],
            {
                **label,
                "request_id": str(self.request.id),
                "requested_by": "owner",
                # A platform administrator who is not a member is not named.
                "approved_by": None,
                "run_id": "3000001",
                "sha": "0" * 40,
            },
        )
        # In the same Owner's CLI session: CI access is browser-only, so neither
        # the request nor who requested or approved it.
        hidden = {**label, "request_id": None}
        status, answer = self.bearer(self.path(), self.owner, "projects:read jobs:run")
        self.assertEqual(status, 200, answer)
        [row] = [r for r in answer["executions"] if r["execution_id"] == execution_id]
        self.assertEqual(row["owner"]["ci"], hidden)
        status, answer = self.bearer(self.path(execution_id), self.owner, "projects:read jobs:run")
        self.assertEqual(status, 200, answer)
        self.assertEqual(
            answer["execution"]["owner"]["ci"],
            {**hidden, "requested_by": None, "approved_by": None, "run_id": None, "sha": None},
        )
        text = json.dumps(answer)
        for secret in (str(self.request.id), str(self.ci_principal)):
            self.assertNotIn(secret, text)

    def test_a_run_in_another_project_does_not_show_this_projects_request(self):
        # The principal alpha's approval created is also granted in beta: a run
        # there shows only its name, never alpha's repository or request.
        self.principals.grant(
            self.ci_principal, self.other, RUN, platform_id=self.platform_id, **OPS
        )
        execution_id = self.submit_approved(project=self.other)
        [principal] = self.sql(
            "SELECT name FROM service_principals WHERE id = %s", self.ci_principal
        )
        expected = {"kind": "service", "user_id": None, "name": principal["name"], "ci": None}
        rows = self.ok("GET", self.path(project=self.other), self.outsider)["executions"]
        [row] = [r for r in rows if r["execution_id"] == execution_id]
        self.assertEqual(row["owner"], expected)
        answer = self.ok("GET", self.path(execution_id, project=self.other), self.outsider)
        self.assertEqual(answer["execution"]["owner"], expected)
        text = json.dumps([rows, answer])
        for secret in (REPOSITORY, str(self.request.id), "3000001"):
            self.assertNotIn(secret, text)
        # Alpha's Owner can't read beta's run at all.
        self.assertEqual(
            self.api("GET", self.path(execution_id, project=self.other), self.owner)[0], 404
        )


class CISubmitterBrowserTests(_ServiceBase, _ExecutionsBrowserBase):
    approve = CISubmitterTests.approve
    submit_ci_run = CISubmitterTests.submit_ci_run

    def setUp(self):
        super().setUp()
        self.approver = self.identities.create_user(display_name="root").id

    def test_a_ci_run_names_its_repository_and_links_its_ci_access(self):
        request_id = self.approve(self.principal.id, self.policy.id, self.grant.id)
        execution_id = self.submit_ci_run()
        label = f"CI · {REPOSITORY} (nest.yml)"
        page = self.open_as(self.owner)
        self.listing(page)
        table = page.get_by_role("table", name="Executions")
        link = table.get_by_role("link", name=label)
        link.wait_for()
        self.assertTrue(
            link.get_attribute("href").endswith(f"/projects/{self.project}/ci-access/{request_id}")
        )
        self.assertEqual(page.get_by_text("CI workflow").count(), 0)
        self.shoot("executions-ci-submitter", page)
        self.detail(execution_id, page)
        page.get_by_role("link", name=label).wait_for()
        page.get_by_text("main · GitHub run 3000001 · commit 000000000000").wait_for()
        page.get_by_text("Access requested by admin; approver not shown").wait_for()
        self.shoot("execution-ci-submitter", page)
        self.assertEqual(self.problems, [])


class ExecutionsLanguageBrowserTests(_ExecutionsBrowserBase):
    """#466: the Executions pages, the shell and sign-in in Traditional Chinese, offered by
    default."""

    def test_a_member_switches_to_chinese_and_it_follows_them(self):
        execution_id = self.submit_named(self.member)
        self.listing()
        self.assertEqual(self.page.evaluate("document.documentElement.lang"), "en")
        self.shoot("i18n-en-executions-list")
        self.detail(execution_id)
        self.shoot("i18n-en-executions-detail")
        # The account menu offers each language in its own name; choosing one reloads the
        # page in it and keeps it in the profile.
        self.page.get_by_role("button", name="Account: member").click()
        self.page.get_by_role("menuitemradio", name="繁體中文").click()
        heading = f"執行 {execution_id[:12]}"
        self.page.get_by_role("heading", name=heading, level=1).wait_for()
        self.assertEqual(self.page.evaluate("document.documentElement.lang"), "zh-TW")
        self.assertEqual(self.identities.get_locale(self.member), "zh-TW")
        summary = self.page.get_by_label("執行摘要").inner_text()
        self.assertIn("成功", summary)
        self.shoot("i18n-zh-TW-executions-detail")
        self.go(f"/projects/{self.project}/executions", "執行紀錄")
        self.page.get_by_role("table", name="執行紀錄").get_by_role(
            "link", name=execution_id[:12]
        ).wait_for()
        self.shoot("i18n-zh-TW-executions-list")
        # A run the server doesn't answer for reads in the page's language too.
        self.page.goto(f"{self.base}/console#/projects/{self.project}/executions/{'0' * 32}")
        self.page.get_by_text("這個專案不存在，或你已無權存取。").first.wait_for()
        # Another browser, signed in as the same member, follows the profile.
        other = self.open_as(self.member)
        self.go(f"/projects/{self.project}/executions", "執行紀錄", other)
        self.assertEqual(other.evaluate("document.documentElement.lang"), "zh-TW")
        self.assertEqual(self.problems, [])

    def test_sign_in_offers_the_languages(self):
        context = self.chromium.new_context(locale="zh-TW")
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.goto(f"{self.base}/console")
        page.get_by_role("heading", name="登入 Nest").wait_for()
        self.shoot_sign_in("i18n-zh-TW-sign-in", page)
        page.get_by_role("button", name="English").click()
        page.get_by_role("heading", name="Sign in to Nest").wait_for()
        self.assertEqual(page.evaluate("document.documentElement.lang"), "en")
        self.shoot_sign_in("i18n-en-sign-in", page)

    def shoot_sign_in(self, name: str, page) -> None:
        for label, width in (("desktop", 1440), ("mobile", 390)):
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_timeout(200)
            page.screenshot(path=os.path.join(_evidence(), f"{name}-{label}.png"))


class ExecutionsSearchScreenshots(_ExecutionsBrowserBase):
    """#491: the run search as it reads, for review: `search-*.png` in the evidence folder, each
    state in English and in Traditional Chinese, in the light and the dark theme, at desktop,
    laptop and mobile widths. Every run is made by the fake HPC under an invented name."""

    WORDS: ClassVar[dict[str, dict[str, str]]] = {
        "en": {
            "title": "Executions",
            "search": "Search executions",
            "accepted": "Accepted",
            "custom": "Custom",
            "start": "Start",
            "end": "End",
            "partition": "Partition",
            "no_match": "No Executions match these filters",
            "timeout": "The listing took too long to read. Choose a time range that starts later.",
            "none": "No run in your Projects has this ID.",
            "succeeded": "Succeeded",
        },
        "zh-TW": {
            "title": "執行紀錄",
            "search": "搜尋執行紀錄",
            "accepted": "受理時間",
            "custom": "自訂",
            "start": "開始時間",
            "end": "結束時間",
            "partition": "分割區",
            "no_match": "沒有符合這些篩選條件的執行紀錄",
            "timeout": "這份清單讀取太久而逾時。請改選開始時間較晚的時間範圍。",
            "none": "你所屬的專案中，沒有符合這個 ID 的執行。",
            "succeeded": "成功",
        },
    }

    make_run = ExecutionsSearchBrowserTests.make_run
    job_of = ExecutionsSearchBrowserTests.job_of
    local_time = ExecutionsFilterBrowserTests.local_time
    answered = ExecutionsLookupBrowserTests.answered
    route_error = ExecutionsLookupBrowserTests.route_error

    def test_the_search_is_photographed_in_each_language_and_theme(self):
        runs = [self.make_run("fit_model", job_name="alpha-fit") for _ in range(3)]
        self.make_run("score_model", job_name="beta-eval")
        backgrounds = {}
        for language, words in self.WORDS.items():
            for theme in ("light", "dark"):
                with self.subTest(language=language, theme=theme):
                    # A browser that opens the Console in this language and with this theme.
                    page = self.open_as(self.member)
                    page.context.add_cookies(
                        [
                            {"name": LOCALE_COOKIE, "value": language, "url": self.base},
                            {"name": "nest-theme", "value": theme, "url": self.base},
                        ]
                    )
                    self.go(f"/projects/{self.project}/executions", words["title"], page)
                    self.assertEqual(page.evaluate("document.documentElement.lang"), language)
                    self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), theme)
                    self.assertEqual(
                        page.evaluate("document.documentElement.classList.contains('dark')"),
                        theme == "dark",
                    )
                    backgrounds[language, theme] = page.evaluate(
                        "getComputedStyle(document.body).backgroundColor"
                    )
                    self.photograph(page, words, runs, f"{language}-{theme}")

        # The two themes are drawn apart, in each language.
        for language in self.WORDS:
            self.assertNotEqual(backgrounds[language, "light"], backgrounds[language, "dark"])
        self.assertEqual(self.problems, [])

    def photograph(self, page, words: dict[str, str], runs: list[str], name: str) -> None:
        """The five states of a search on the Executions page, each as `search-<state>-<name>`."""
        table = page.get_by_role("table")
        search = page.get_by_label(words["search"])

        def settled():
            table.wait_for()
            page.locator("[aria-busy='true']").wait_for(state="detached")

        def typed(typed: str, wait: str):
            search.fill(typed)
            page.wait_for_url(re.compile(wait))
            settled()

        # The list with a search, a custom range and a partition: three runs named alike.
        typed("fit", "q=fit$")
        self.pick(words["accepted"], words["custom"], page)
        page.get_by_label(words["start"]).fill(self.local_time(-1, page))
        page.wait_for_url(re.compile("from="))
        page.get_by_label(words["end"]).fill(self.local_time(1, page))
        page.wait_for_url(re.compile("&to="))
        page.get_by_label(words["partition"]).fill("dev")
        page.wait_for_url(re.compile("partition=dev$"))
        settled()
        self.assertEqual(table.get_by_role("row").count(), len(runs) + 1)
        self.shoot(f"search-list-{name}", page)
        # No run matches: what was searched and chosen is said, with a way back.
        typed("zeta", "q=zeta&range=custom")
        table.get_by_text(words["no_match"]).wait_for()
        self.assertEqual(table.get_by_role("row").count(), 2)  # the header and the empty row
        self.shoot(f"search-no-match-{name}", page)
        # A listing that read too much history: said apart from an empty result.
        page.route("**/executions?*", self.route_error(503, "listing_timeout"))
        search.fill("fit")
        page.get_by_text(words["timeout"]).wait_for()
        self.assertEqual(table.count(), 0)
        self.shoot(f"search-timeout-{name}", page)
        page.unroute("**/executions?*")
        # The command menu: a run found by its job ID, and an ID no run has.
        page.keyboard.press("ControlOrMeta+k")
        menu = page.get_by_role("dialog")
        field = menu.get_by_role("combobox")
        field.fill(str(self.job_of(runs[0])))
        self.answered(menu, f"fit_model · {runs[0][:12]} alpha · {words['succeeded']}")
        self.shoot(f"search-menu-found-{name}", page)
        field.fill(secrets.token_hex(16))
        self.answered(menu, words["none"])
        self.shoot(f"search-menu-none-{name}", page)
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        menu.wait_for(state="detached")
