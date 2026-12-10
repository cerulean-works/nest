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
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import ClassVar, NoReturn
from unittest import mock

import cloudpickle
from fake_github_oidc import (
    AUDIENCE,
    OWNER_ID,
    REF,
    REPOSITORY,
    REPOSITORY_ID,
    WORKFLOW,
    FakeGitHubOIDC,
)
from fake_oidc import CLIENT_ID, CLIENT_SECRET, FakeGoogle
from test_call_identity import FAKE_IMAGE_DIGEST
from test_ci_access import FakeLookup
from test_ci_access import body as ci_body
from test_console import BROWSER_REQUIRED, _evidence
from test_execution_logs import _LogBase, say
from test_google_auth import free_port
from test_registry_admission import OPS, browser
from test_service_execution import RUN

from nest import _logging
from nest.auth import (
    INSECURE_SESSION_COOKIE,
    GoogleSignIn,
    WorkloadExchange,
    WorkloadTokenVerifier,
    start_auth_service,
)
from nest.auth.executions_api import LOG_VIEW_BYTES
from nest.authz import AllowedProjects, ExecutionAccess
from nest.authz.ci_access import CIAccessService, CIAccessSettings
from nest.backends.slurm import SlurmBackend
from nest.config import WorkloadIdentityConfig, load_controller_config
from nest.db import ServicePrincipalStore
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


class _ConsoleExecutionsBase(_LogBase):
    """An auth listener serving the Console's Executions API beside the gRPC service."""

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
    def test_managers_list_every_run_members_their_own_and_viewers_none(self):
        mine = self.submit_as(self.member, say("member's run"))
        owners = self.submit_as(self.owner)
        for user in (self.owner, self.admin):
            with self.subTest(user=user):
                answer = self.ok("GET", self.path(), user)
                listed = [row["execution_id"] for row in answer["executions"]]
                self.assertEqual(listed, [owners, mine])
                self.assertEqual(answer["platform"], "nano")
                self.assertIsNone(answer["next_page_token"])
        # A member lists only their own runs, with or without mine=1.
        for query in ("", "?mine=1", "?mine=0"):
            with self.subTest(query=query):
                own = self.ok("GET", self.path() + query, self.member)["executions"]
                self.assertEqual([r["execution_id"] for r in own], [mine])
        # mine=1 narrows a manager's listing to their own.
        owned = self.ok("GET", self.path() + "?mine=1", self.owner)["executions"]
        self.assertEqual([r["execution_id"] for r in owned], [owners])
        # A viewer lists nothing, and the refusal is recorded.
        code, answer = self.api("GET", self.path(), self.viewer)
        self.assertEqual((code, answer), (403, {"error": "forbidden", "reason": "role"}))
        denied = self.sql(
            "SELECT event, details FROM security_audit_events "
            "WHERE outcome = 'denied' AND actor_user_id = %s",
            self.viewer,
        )
        self.assertIn("artifact.read_sensitive", [d["event"] for d in denied])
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

    def test_without_an_execution_registry_the_routes_say_so(self):
        self.http.stop()
        self.listen(registry=False)
        status, answer = self.api("GET", self.path(), self.member)
        self.assertEqual((status, answer), (409, {"error": "executions_unavailable"}))


class DetailTests(_ConsoleExecutionsBase):
    def test_a_run_shows_its_attempts_identity_and_what_the_caller_may_do(self):
        execution_id = self.submit_as(self.member)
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
        self.assertEqual(answer["output"], {"log": "available", "result": "available"})
        # Final: nobody may cancel; its submitter reads its output.
        self.assertEqual(answer["permissions"], {"read_output": True, "cancel": False})
        for user in (self.owner, self.admin):
            with self.subTest(user=user):
                seen = self.ok("GET", self.path(execution_id), user)
                self.assertEqual(seen["permissions"], {"read_output": True, "cancel": False})
        # A viewer, and a member who didn't submit it, open nothing: not its error
        # message, attempts or whether it has a result. The refusal says why.
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        for user in (self.viewer, other):
            with self.subTest(user=user):
                code, answer = self.api("GET", self.path(execution_id), user)
                self.assertEqual((code, answer), (403, {"error": "forbidden", "reason": "role"}))
                self.assertEqual(self.api("GET", self.path(), user)[1].get("executions", []), [])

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
        # Authorization is unchanged: who may not open the run sees none of it.
        code, refused = self.api("GET", self.path(execution_id), self.viewer)
        self.assertEqual((code, refused), (403, {"error": "forbidden", "reason": "role"}))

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


class LogTests(_ConsoleExecutionsBase):
    def test_the_submitter_and_managers_read_it_and_a_viewer_is_refused(self):
        execution_id = self.submit_as(self.member, say("hello <script>alert(1)</script>"))
        for user in (self.member, self.owner, self.admin):
            with self.subTest(user=user):
                log = self.ok("GET", self.path(execution_id, "/logs"), user)
                self.assertEqual(log["status"], "available")
                # Text as written: the Console renders it as text, never markup.
                self.assertIn("hello <script>alert(1)</script>", log["text"])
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
        self.assertEqual(reads[0]["details"]["read"], "logs")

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
        job = self.get(execution_id).slurm_job_id
        # The key straddles the start of the shown window: its first lines are cut off.
        filler = b"f" * (LOG_VIEW_BYTES - 120) + b"\n"
        self.hpc.write_log(job, b"x" * 4096 + b"\n" + key.encode() + b"\n" + filler)
        for path in (self.path(execution_id, "/logs"), self.path(execution_id, "/logs?download=1")):
            with self.subTest(path=path):
                status, _, body = self.raw("GET", path, self.member)
                self.assertEqual(status, 200)
                for line in key.splitlines()[1:-1]:
                    self.assertNotIn(line.encode(), body)
                    # Nor a part of one long enough to matter.
                    self.assertNotIn(line[8:].encode(), body)

    def test_a_live_logs_unfinished_last_line_waits_for_the_next_read(self):
        execution_id, job = self.held_job()
        canary = "nest-canary-" + secrets.token_hex(12)
        _logging.register_secret(canary)
        self.addCleanup(_logging._secrets.discard, canary)
        # The job is mid-write: half of the secret, no newline yet.
        self.hpc.write_log(job, b"epoch 1\ntoken=" + canary[:16].encode())
        log = self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.assertEqual((log["text"], log["terminal"]), ("epoch 1\n", False))
        self.hpc.write_log(job, f"epoch 1\ntoken={canary}\n".encode())
        log = self.ok("GET", self.path(execution_id, "/logs"), self.member)
        self.assertEqual(log["text"], "epoch 1\ntoken=***\n")

    def test_a_long_log_is_cut_at_a_line_and_offered_as_a_download(self):
        execution_id = self.submit_as(self.member, chatty(4000))  # 400,000 bytes printed
        written = self.log_path(self.get(execution_id).slurm_job_id).read_bytes()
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
            headers["Content-Disposition"], f'attachment; filename="execution-{execution_id}.log"'
        )
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(body, written)
        # Past the download cap: a note says what was left out.
        done = self.get(execution_id)
        self.hpc.write_log(done.slurm_job_id, b"line\n" * (SlurmBackend.MAX_LOG_BYTES // 5 + 10))
        status, _, body = self.raw("GET", self.path(execution_id, "/logs?download=1"), self.member)
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"[Nest: the first "))

    def test_missing_unwritten_unstarted_and_unreachable_logs_are_told_apart(self):
        execution_id = self.submit_as(self.member)
        done = self.get(execution_id)
        self.log_path(done.slurm_job_id).unlink()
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
            SlurmBackend, "read_log_window", autospec=True, side_effect=SlurmBackend.read_log_window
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

    def open_as(self, user_id):
        context = self.chromium.new_context()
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

    def shoot(self, name: str, page=None):
        page = page or self.page
        for label, width in (("desktop", 1280), ("mobile", 390)):
            page.set_viewport_size({"width": width, "height": 900})
            page.wait_for_timeout(200)
            page.screenshot(path=os.path.join(_evidence(), f"{name}-{label}.png"), full_page=True)
        page.set_viewport_size({"width": 1280, "height": 900})


class ExecutionsBrowserTests(_ExecutionsBrowserBase):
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
        owner.get_by_label("Only mine").check()
        listed.get_by_role("link", name=mine[:12]).wait_for(state="detached")
        listed.get_by_role("link", name=theirs[:12]).wait_for()
        # The member lists only their own run, and isn't offered the filter.
        self.listing()
        table = self.page.get_by_role("table", name="Executions")
        table.get_by_role("link", name=mine[:12]).wait_for()
        self.assertEqual(table.get_by_role("row").count(), 2)
        self.assertEqual(self.page.get_by_label("Only mine").count(), 0)
        pages = self.page.get_by_role("group", name="Project pages")
        self.assertEqual(
            pages.get_by_role("link", name="Executions").get_attribute("aria-current"), "page"
        )
        self.page.get_by_label("State").select_option("FAILED")
        table.get_by_text("No Executions match these filters.").wait_for()
        self.page.get_by_label("State").select_option("")
        table.get_by_role("link", name=mine[:12]).click()
        self.page.get_by_role("heading", name=f"Execution {mine[:12]}", level=1).wait_for()
        log = self.page.get_by_role("region", name="Execution log").or_(
            self.page.get_by_label("Execution log")
        )
        log.wait_for()
        # The markup is shown as text and never runs.
        self.assertIn(f"hello {xss}", log.inner_text())
        self.assertEqual(self.page.locator("pre img, pre script").count(), 0)
        summary = self.page.get_by_label("Execution summary").inner_text()
        self.assertIn("Succeeded", summary)
        self.assertIn("Detached call (.submit())", summary)
        self.page.get_by_text(f'nest.Execution.attach("{mine}").result()').wait_for()
        download = self.page.get_by_role("link", name="Download log")
        self.assertEqual(
            download.get_attribute("href"),
            f"/api/projects/{self.project}/executions/{mine}/logs?download=1",
        )
        self.assertEqual(self.page.get_by_role("button", name="Cancel run").count(), 0)
        self.shoot("executions-detail")
        self.listing()
        self.shoot("executions-list")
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

    def test_a_viewer_sees_no_runs_and_another_member_not_this_one(self):
        execution_id = self.submit_as(self.member)
        page = self.open_as(self.viewer)
        self.go(f"/projects/{self.project}", "Members", page)
        pages = page.get_by_role("group", name="Project pages")
        self.assertEqual(pages.get_by_role("link", name="Executions").count(), 0)
        self.listing(page)
        page.get_by_role("heading", name="Runs are private").wait_for()
        self.go(f"/projects/{self.project}/executions/{execution_id}", "Execution", page)
        page.get_by_role("heading", name="This run is private").wait_for()
        other = self.identities.create_user(display_name="other").id
        self.projects.add_member(browser(self.owner), self.project, other, "member")
        page = self.open_as(other)
        self.listing(page)
        page.get_by_role("heading", name="No Executions yet").wait_for()
        self.go(f"/projects/{self.project}/executions/{execution_id}", "Execution", page)
        page.get_by_role("heading", name="This run is private").wait_for()
        self.assertFalse(any(r.endswith("/logs") for r in self.requests))
        self.assertEqual(self.problems, [])

    def test_managers_read_any_runs_log_and_outsiders_see_nothing(self):
        execution_id = self.submit_as(self.member, say("for the admins"))
        for user in (self.owner, self.admin):
            with self.subTest(user=user):
                page = self.open_as(user)
                self.detail(execution_id, page)
                self.assertIn("for the admins", page.get_by_label("Execution log").inner_text())
                self.assertEqual(page.get_by_role("button", name="Cancel run").count(), 0)
        page = self.open_as(self.outsider)
        page.goto(f"{self.base}/console#/projects/{self.project}/executions/{execution_id}")
        page.get_by_role("heading", name="Project not available", level=1).wait_for()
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
        text = self.page.get_by_label("Execution log").inner_text()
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

    def test_a_refresh_that_finds_access_gone_shows_the_run_as_private(self):
        execution_id, _ = self.held_job()
        self.detail(execution_id)
        self.page.route(
            f"**/api/projects/{self.project}/executions/{execution_id}",
            lambda r: r.fulfill(
                status=403,
                content_type="application/json",
                body=json.dumps({"error": "forbidden", "reason": "role"}),
            ),
        )
        self.page.get_by_role("button", name="Refresh").click()
        self.page.get_by_role("heading", name="This run is private").wait_for()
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
        self.assertIn("the second run", self.page.get_by_label("Execution log").inner_text())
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
        self.page.get_by_role("status").get_by_text("Cancellation requested.").first.wait_for()
        self.assertEqual(len(self.hpc.calls("scancel")), 1)
        # FakeHpc's scancel ends the job at once: the page shows the state Slurm reports.
        self.page.get_by_label("Execution summary").get_by_text("Cancelled", exact=True).wait_for()
        self.assertEqual(self.problems, [])


class _ServiceOwnerBase(_ConsoleExecutionsBase):
    """Runs submitted by two service principals (#286): `ci`, created by approving a
    CI access request in the Console, and `ops`, created by an operator with
    `nest-db service-principal`, each with a real B09 service session."""

    def setUp(self):
        self.issuer = FakeGitHubOIDC()
        self.addCleanup(self.issuer.close)
        super().setUp()
        self.root = self.identities.create_user(display_name="root").id
        self.identities.grant_platform_role(self.root, **OPS)
        ci_access = CIAccessService(
            self.db, settings=CIAccessSettings(AUDIENCE, True), lookup=FakeLookup()
        )
        self.request = ci_access.request(
            browser(self.owner), self.project, ci_body(platform=str(self.platform_id))
        )
        approval = ci_access.approve(browser(self.root), self.request.id, "CI for alpha")
        principals = ServicePrincipalStore(self.db)
        ops = principals.create_principal("nightly-ops", **OPS)
        principals.add_trust_policy(
            ops.id,
            audience=AUDIENCE,
            repository=REPOSITORY,
            repository_id=REPOSITORY_ID,
            repository_owner_id=OWNER_ID,
            refs=[REF],
            workflows=[WORKFLOW],
            **OPS,
        )
        principals.grant(ops.id, self.project, RUN, platform_id=self.platform_id, **OPS)
        self.principal_ids = {"ci": approval.principal.id, "ops": ops.id}
        self.ci_run = self.submit_as_service(approval.principal.id)
        self.ops_run = self.submit_as_service(ops.id)

    def serve(self, admission, backend=None):
        # Service sessions need the exchange enabled and the operator's opt-in.
        self.access = ExecutionAccess(
            self.db,
            AllowedProjects([str(self.project), str(self.other)]),
            provider_id="nano",
            platform_id=self.platform_id,
            audit=self.audit,
            workload=True,
            service_execution=True,
        )
        return super().serve(admission, backend)

    def submit_as_service(self, principal_id) -> str:
        verifier = WorkloadTokenVerifier(AUDIENCE, jwks_url=self.issuer.jwks_url, timeout=5)
        exchange = WorkloadExchange(
            WorkloadIdentityConfig(AUDIENCE, 600.0), self.db, verifier=verifier, audit=self.audit
        )
        token = exchange.exchange(self.issuer.mint(), str(principal_id)).token
        status = self.submit_detached(token=token)
        self.idle()
        self.get(status.execution_id, token=token)
        return status.execution_id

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


class ServiceOwnerTests(_ServiceOwnerBase):
    def ci_owner(self, *, with_request: bool) -> dict:
        ci: dict = {"repository": REPOSITORY, "workflow": WORKFLOW, "ref": REF}
        if with_request:
            # The approver is a platform administrator, not a member: not named.
            ci.update(request_id=str(self.request.id), requested_by="owner", approved_by=None)
        return {"kind": "service", "user_id": None, "name": None, "ci": ci}

    OPS_OWNER: ClassVar[dict] = {
        "kind": "service",
        "user_id": None,
        "name": "nightly-ops",
        "ci": None,
    }

    def test_managers_see_which_repository_and_workflow_or_principal_submitted(self):
        for user in (self.owner, self.admin):
            with self.subTest(user=user):
                rows = {
                    r["execution_id"]: r for r in self.ok("GET", self.path(), user)["executions"]
                }
                self.assertEqual(rows[self.ci_run]["owner"], self.ci_owner(with_request=True))
                self.assertEqual(rows[self.ops_run]["owner"], self.OPS_OWNER)
                self.assertFalse(rows[self.ci_run]["mine"])
                detail = self.ok("GET", self.path(self.ci_run), user)["execution"]
                self.assertEqual(detail["owner"], self.ci_owner(with_request=True))
                ops = self.ok("GET", self.path(self.ops_run), user)["execution"]
                self.assertEqual(ops["owner"], self.OPS_OWNER)

    def test_a_caller_who_may_not_see_ci_access_gets_the_label_without_the_request(self):
        # A CLI session reads runs, but CI access is browser-only.
        status, answer = self.bearer(self.path(), self.owner, "projects:read jobs:run")
        self.assertEqual(status, 200, answer)
        rows = {r["execution_id"]: r for r in answer["executions"]}
        self.assertEqual(rows[self.ci_run]["owner"], self.ci_owner(with_request=False))
        self.assertEqual(rows[self.ops_run]["owner"], self.OPS_OWNER)
        status, answer = self.bearer(self.path(self.ci_run), self.owner, "projects:read jobs:run")
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["execution"]["owner"], self.ci_owner(with_request=False))
        # Without projects:read, no submitter is shown at all, as before.
        status, answer = self.bearer(self.path(), self.owner, "jobs:run")
        self.assertEqual(status, 200, answer)
        self.assertEqual({r["owner"] is None for r in answer["executions"]}, {True})

    def test_no_principal_id_or_trust_policy_is_ever_answered(self):
        text = json.dumps(
            [
                self.ok("GET", self.path(), self.owner),
                self.ok("GET", self.path(self.ci_run), self.owner),
                self.ok("GET", self.path(self.ops_run), self.owner),
            ]
        )
        for principal_id in self.principal_ids.values():
            self.assertNotIn(str(principal_id), text)
        for hidden in (AUDIENCE, REPOSITORY_ID, OWNER_ID, "trust_policy", "grant_id"):
            self.assertNotIn(hidden, text)

    def test_members_and_viewers_still_see_no_service_runs(self):
        own = self.ok("GET", self.path(), self.member)["executions"]
        self.assertEqual(own, [])
        status, _ = self.api("GET", self.path(self.ci_run), self.member)
        self.assertEqual(status, 403)
        status, _ = self.api("GET", self.path(), self.viewer)
        self.assertEqual(status, 403)

    def test_a_request_of_another_project_does_not_name_the_principal(self):
        # Seen from another Project, alpha's request is not shown: only the name.
        rows = self.sql(
            "SELECT p.name FROM service_principals p WHERE p.id = %s", self.principal_ids["ci"]
        )
        services = self.console()._service_owners(
            browser(self.owner), self.other, "owner", [self.execution(self.ci_run)]
        )
        self.assertEqual(
            services, {self.principal_ids["ci"]: {"name": rows[0]["name"], "ci": None}}
        )

    def console(self):
        assert self.http.server is not None
        return self.http.server.executions

    def execution(self, execution_id):
        found = self.registry.get(execution_id, project_id=self.project)
        assert found is not None
        return found


class ServiceOwnerBrowserTests(_ExecutionsBrowserBase, _ServiceOwnerBase):
    def test_a_ci_run_names_its_repository_and_workflow_and_links_its_request(self):
        label = "CI · example-org/pipeline (nest.yml)"
        request = f"#/projects/{self.project}/ci-access/{self.request.id}"
        owner = self.open_as(self.owner)
        page = self.listing(owner)
        link = page.get_by_role("link", name=label)
        link.wait_for()
        self.assertTrue(link.get_attribute("href").endswith(request))
        page.get_by_text("nightly-ops", exact=True).wait_for()
        self.assertEqual(page.get_by_text("CI workflow", exact=True).count(), 0)
        self.shoot("console-executions-ci-submitter", page)
        page = self.detail(self.ci_run, owner)
        detail = page.get_by_role("link", name=label)
        detail.wait_for()
        self.assertTrue(detail.get_attribute("href").endswith(request))
        page.get_by_text(
            "refs/heads/main · Access requested by owner, approved by a platform administrator"
        ).wait_for()
        self.shoot("console-execution-ci-submitter", page)
        detail.click()
        page.get_by_role("heading", name="example-org/pipeline", level=1).wait_for()
        page = self.detail(self.ops_run, owner)
        page.get_by_text("nightly-ops", exact=True).wait_for()
        self.assertEqual(self.problems, [])
