"""The SDK's CI service identity (D10): settings, the in-memory GitHub Actions
exchange and Project selection, with no browser and nothing written to disk.

GitHub's token endpoint and Nest's `/auth/workload/token` are a local HTTP stub;
nothing contacts GitHub or a Nest deployment.
"""

import json
import logging
import os
import tempfile
import threading
import unittest
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest import mock

from local_server import REDIRECTS, LocalServer

from nest import client, service_auth
from nest.config import HOSTED_AUTH_URL, ClientConfig, ConfigError, load_client_config
from nest.errors import AuthenticationRequiredError, ProjectSelectionError
from nest.project_selection import EligibleProject, select_project

AUTH = "https://nest.example.com"
PRINCIPAL = str(uuid.uuid4())
TOKEN = "nest_svc_" + "A" * 43
GITHUB = {
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://pipelines.actions.example/idtoken?x=1",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "gh-request-secret",
}


class SettingsTests(unittest.TestCase):
    def load(self, **env: str) -> ClientConfig:
        # A self-hosted Nest on the local Controller; zero settings mean the hosted one.
        return load_client_config({"NEST_PROFILE": "local", "NEST_AUTH_URL": AUTH, **env})

    def problem(self, **env: str) -> str:
        with self.assertRaises(ConfigError) as caught:
            load_client_config(env)
        return str(caught.exception)

    def test_no_service_identity_by_default(self):
        config = self.load()
        self.assertFalse(config.service_identity)
        self.assertIsNone(config.service_token)

    def test_a_service_token(self):
        config = self.load(NEST_SERVICE_TOKEN=TOKEN)
        self.assertTrue(config.service_identity)
        self.assertEqual(config.service_token, TOKEN)
        self.assertNotIn(TOKEN, repr(config))

    def test_the_in_process_exchange(self):
        config = self.load(
            NEST_SERVICE_PRINCIPAL_ID=PRINCIPAL.upper(), NEST_WORKLOAD_AUDIENCE="aud-1", **GITHUB
        )
        self.assertEqual(config.service_principal_id, PRINCIPAL)
        self.assertEqual(config.workload_audience, "aud-1")
        self.assertNotIn("gh-request-secret", repr(config))

    def test_the_hosted_default_never_receives_a_token_unasked(self):
        # Zero settings mean Cerulean-hosted Nest, but a CI token goes only to a Nest
        # its job names: NEST_PROFILE=hosted or the hosted NEST_AUTH_URL.
        for env in (
            {"NEST_SERVICE_TOKEN": TOKEN},
            {"NEST_SERVICE_PRINCIPAL_ID": PRINCIPAL, "NEST_WORKLOAD_AUDIENCE": "aud", **GITHUB},
        ):
            with self.subTest(env=sorted(env)):
                message = self.problem(**env)
                self.assertIn("NEST_PROFILE=hosted", message)
                self.assertNotIn(TOKEN, message)
                for named in ({"NEST_PROFILE": "hosted"}, {"NEST_AUTH_URL": HOSTED_AUTH_URL}):
                    config = load_client_config({**env, **named})
                    self.assertEqual((config.profile, config.auth_url), ("hosted", HOSTED_AUTH_URL))
                    self.assertTrue(config.service_identity)

    def test_invalid_settings_never_echo_a_token(self):
        bad = "nest_svc_short"
        cases = {
            "malformed token": {"NEST_AUTH_URL": AUTH, "NEST_SERVICE_TOKEN": bad},
            "a User's token": {"NEST_AUTH_URL": AUTH, "NEST_SERVICE_TOKEN": "x" * 43},
            "no Nest to send it to": {"NEST_SERVICE_TOKEN": TOKEN},
            "both ways": {
                "NEST_AUTH_URL": AUTH,
                "NEST_SERVICE_TOKEN": TOKEN,
                "NEST_SERVICE_PRINCIPAL_ID": PRINCIPAL,
            },
            "principal alone": {"NEST_AUTH_URL": AUTH, "NEST_SERVICE_PRINCIPAL_ID": PRINCIPAL},
            "not a UUID": {
                "NEST_AUTH_URL": AUTH,
                "NEST_SERVICE_PRINCIPAL_ID": "nest-ci",
                "NEST_WORKLOAD_AUDIENCE": "aud",
                **GITHUB,
            },
            "no id-token permission": {
                "NEST_AUTH_URL": AUTH,
                "NEST_SERVICE_PRINCIPAL_ID": PRINCIPAL,
                "NEST_WORKLOAD_AUDIENCE": "aud",
            },
            "plain-text token URL": {
                "NEST_AUTH_URL": AUTH,
                "NEST_SERVICE_PRINCIPAL_ID": PRINCIPAL,
                "NEST_WORKLOAD_AUDIENCE": "aud",
                "ACTIONS_ID_TOKEN_REQUEST_URL": "http://pipelines.actions.example/idtoken",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "gh-request-secret",
            },
        }
        for name, env in cases.items():
            with self.subTest(name):
                message = self.problem(NEST_PROFILE="local", **env)
                for secret in (TOKEN, bad, "x" * 43, "gh-request-secret"):
                    self.assertNotIn(secret, message)


class _Stub(BaseHTTPRequestHandler):
    """GitHub's token endpoint (GET) and Nest's exchange (POST) in one server."""

    def log_message(self, format: str, *args: Any) -> None:  # keep test output quiet
        pass

    def reply(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        server: Any = self.server
        server.seen.append(("GET", self.path, self.headers.get("Authorization")))
        self.reply(200, {"value": "github-oidc-jwt"})

    def do_POST(self):
        server: Any = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server.seen.append(("POST", self.path, body))
        if server.refuse:
            self.reply(403, {"error": "untrusted_workload"})
            return
        server.issued += 1
        self.reply(
            200,
            {"access_token": f"nest_svc_{'B' * 40}{server.issued:03d}", "expires_in": 600},
        )


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        service_auth.forget()
        self.addCleanup(service_auth.forget)
        self.server: Any = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        self.server.seen, self.server.issued, self.server.refuse = [], 0, False
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        base = f"http://127.0.0.1:{self.server.server_port}"
        self.config = ClientConfig(
            auth_url=base,
            service_principal_id=PRINCIPAL,
            workload_audience="aud-1",
            github_oidc=(f"{base}/idtoken?api-version=2.0", "gh-request-secret"),
        )

    def test_exchanges_once_and_reuses_the_session_in_memory(self):
        home = tempfile.mkdtemp()
        with (
            mock.patch.dict(os.environ, {"HOME": home, "XDG_CONFIG_HOME": home}),
            self.assertLogs("nest", level="DEBUG") as logs,
        ):
            first = service_auth.service_credential(self.config)
            second = service_auth.service_credential(self.config)
            logging.getLogger("nest").debug("end")
        assert first is not None and second is not None
        self.assertEqual(first.access_token, second.access_token)
        self.assertIsNone(first.user_id)
        self.assertNotIn(first.access_token, repr(first))
        self.assertEqual(self.server.issued, 1)
        (get, path, auth), (post, exchange_path, body) = self.server.seen
        self.assertEqual((get, auth), ("GET", "bearer gh-request-secret"))
        self.assertIn("api-version=2.0&audience=aud-1", path)
        self.assertEqual((post, exchange_path), ("POST", "/auth/workload/token"))
        self.assertEqual(body, {"token": "github-oidc-jwt", "service_principal_id": PRINCIPAL})
        output = "\n".join(logs.output)
        for secret in (first.access_token, "github-oidc-jwt", "gh-request-secret"):
            self.assertNotIn(secret, output)
        self.assertEqual(os.listdir(home), [], "nothing is written to disk")

    def test_a_refusal_is_an_authentication_error_without_secrets(self):
        self.server.refuse = True
        with self.assertRaises(AuthenticationRequiredError) as caught:
            service_auth.service_credential(self.config)
        self.assertIn("untrusted_workload", str(caught.exception))
        self.assertNotIn("github-oidc-jwt", str(caught.exception))

    def assert_redirect_refused(self, config, status, *parts):
        with self.assertRaises(AuthenticationRequiredError) as caught:
            service_auth.service_credential(config)
        message = str(caught.exception)
        for part in ("with a redirect", f"(HTTP {status})", "not followed", *parts):
            self.assertIn(part, message)
        for hidden in ("hidden", "github-oidc-jwt", "gh-request-secret", "trust policy"):
            self.assertNotIn(hidden, message)

    def test_the_oidc_request_follows_no_redirect(self):
        other = LocalServer(self, 200, {"value": "github-oidc-jwt"})
        for status in REDIRECTS:
            with self.subTest(status=status):
                github = LocalServer(self, status, location=other.url + "/hidden?b=hidden")
                config = replace(self.config, github_oidc=(github.url, "gh-request-secret"))
                self.assert_redirect_refused(
                    config, status, "GitHub Actions", "ACTIONS_ID_TOKEN_REQUEST_URL"
                )
                self.assertEqual(github.requests, ["GET"])
        self.assertEqual((other.requests, self.server.seen), ([], []))

    def test_the_exchange_follows_no_redirect(self):
        other = LocalServer(self, 200, {"access_token": TOKEN, "expires_in": 600})
        for status in REDIRECTS:
            with self.subTest(status=status):
                nest = LocalServer(self, status, location=other.url + "/hidden?b=hidden")
                config = replace(self.config, auth_url=nest.url)
                self.assert_redirect_refused(config, status, f"Nest at {nest.url}", "NEST_AUTH_URL")
                self.assertEqual(nest.requests, ["POST"])
        self.assertEqual(other.requests, [])

    def test_the_sdk_session_is_the_service_credential_and_never_signs_in(self):
        with mock.patch("nest.login.ensure_session") as ensure:
            credential = client._session(self.config, interactive=True)
        ensure.assert_not_called()
        assert credential is not None
        self.assertTrue(credential.access_token.startswith("nest_svc_"))

    def test_a_given_token_is_used_as_is(self):
        config = ClientConfig(auth_url=AUTH, service_token=TOKEN)
        with mock.patch("nest.login.ensure_session") as ensure:
            credential = client._session(config, interactive=True)
        ensure.assert_not_called()
        assert credential is not None
        self.assertEqual(credential.access_token, TOKEN)
        self.assertEqual(self.server.seen, [])

    def test_without_a_sign_in_origin_no_token_is_sent(self):
        config = ClientConfig(auth_url=None, service_token=TOKEN)
        self.assertIsNone(client._session(config, interactive=False))


class ServiceProjectSelectionTests(unittest.TestCase):
    def choose(self, projects, **config):
        settings = ClientConfig(auth_url=AUTH, service_token=TOKEN, **config)
        store = mock.Mock()
        with (
            mock.patch("nest.project_selection.list_eligible", return_value=projects),
            mock.patch("nest.project_selection.store_for", return_value=store),
        ):
            choice = select_project(settings, mock.Mock(), TOKEN, None, interactive=True)
        store.set.assert_not_called()
        store.get.assert_not_called()
        return choice

    def test_the_only_granted_project_is_used(self):
        pid = str(uuid.uuid4())
        choice = self.choose([EligibleProject(pid, "ci", "service")])
        assert choice is not None
        self.assertEqual((choice.project_id, choice.source), (pid, "only eligible"))

    def test_none_or_several_fail_without_prompting(self):
        with self.assertRaises(ProjectSelectionError) as none:
            self.choose([])
        self.assertEqual(none.exception.reason, "none_eligible")
        several = [EligibleProject(str(uuid.uuid4()), f"p{i}", "service") for i in range(2)]
        with self.assertRaises(ProjectSelectionError) as ambiguous:
            self.choose(several)
        self.assertEqual(ambiguous.exception.reason, "ambiguous")

    def test_nest_project_id_still_wins(self):
        pid = str(uuid.uuid4())
        choice = self.choose([], project_id=pid)
        assert choice is not None
        self.assertEqual(choice.source, "NEST_PROJECT_ID")
