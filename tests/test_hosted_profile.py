"""E08: the first-party hosted connection profile and its safety boundaries.

Covers the settings contract (the default since H09 unless a setting names another
Controller, no mixing with custom endpoint settings, the hosted session bound to the
hosted Controller), verified TLS
with no plaintext fallback (wrong roots, wrong name and a plaintext server all fail
before any call reaches a Controller), credential isolation for custom endpoints,
the channel options (no retries, keepalive), and the zero-configuration flow
(install, sign in on first call, select the only Project, run) with no setting.
Everything runs on loopback.
"""

import io
import json
import types
import uuid
from unittest import mock

from hosted_fixture import (
    CertificateAuthority,
    HostedCase,
    RecordingController,
    serve,
    session_for,
)

from nest import cli as nest_cli
from nest import client as nest_client
from nest import config as nest_config
from nest import login as nest_login
from nest.client import channel_options, execute_remote
from nest.config import (
    DEFAULT_CONTROLLER_ADDRESS,
    HOSTED_AUTH_URL,
    HOSTED_CONTROLLER_ADDRESS,
    HOSTED_CONTROLLER_ALIASES,
    HOSTED_GRPC_ADDRESS,
    HOSTED_PROFILE_DEFAULT,
    PUBLIC_GATEWAY_IDLE_TIMEOUT,
    ConfigError,
    is_hosted_controller,
    load_client_config,
)

CUSTOM_AUTH_URL = "https://nest.example.com"
RESOURCES = types.SimpleNamespace(gpu=0, cpu=0, nodes=None)


def double(x):
    return x * 2


class HostedSettingsTests(HostedCase):
    def test_hosted_profile_is_the_default(self):
        # H09 (#90, #221): with no setting, verified TLS to the hosted gateway with the
        # system's public roots and only the hosted origin's session.
        self.assertIs(HOSTED_PROFILE_DEFAULT, True)
        config = load_client_config({})
        self.assertEqual(
            (config.profile, config.address, config.tls, config.auth_url, config.auth_url_source),
            ("hosted", HOSTED_GRPC_ADDRESS, True, HOSTED_AUTH_URL, "hosted profile"),
        )
        self.assertIsNone(config.tls_ca_file)
        self.assertIsNone(config.tls_root_certificates)
        self.assertEqual(config.keepalive, 30)
        self.assertEqual(HOSTED_GRPC_ADDRESS, "grpc.nest.cerulean.works:443")
        self.assertEqual(HOSTED_AUTH_URL, "https://nest.cerulean.works")

    def test_switching_the_default_off_restores_the_local_controller(self):
        # The rollback of the H09 switch: the earlier default, the local Controller.
        with mock.patch.object(nest_config, "HOSTED_PROFILE_DEFAULT", False):
            config = load_client_config({})
            self.assertEqual(
                (config.address, config.profile), (DEFAULT_CONTROLLER_ADDRESS, "local")
            )
            self.assertFalse(config.tls)
            self.assertIsNone(config.auth_url)
            self.assertEqual(load_client_config({"NEST_PROFILE": "hosted"}).profile, "hosted")

    def test_explicit_hosted_profile(self):
        config = load_client_config({"NEST_PROFILE": "Hosted"})
        self.assertEqual(config.address, HOSTED_GRPC_ADDRESS)
        self.assertEqual(config.profile, "hosted")
        self.assertTrue(config.tls)
        self.assertIsNone(config.tls_ca_file)
        self.assertIsNone(config.tls_root_certificates)  # the system's public roots
        self.assertEqual(
            (config.auth_url, config.auth_url_source), (HOSTED_AUTH_URL, "hosted profile")
        )
        self.assertEqual(config.keepalive, 30)
        # The same origin named explicitly is fine.
        same = load_client_config(
            {"NEST_PROFILE": "hosted", "NEST_AUTH_URL": HOSTED_AUTH_URL + "/"}
        )
        self.assertEqual(same.auth_url, HOSTED_AUTH_URL)

    def test_hosted_profile_refuses_custom_endpoint_settings(self):
        for extra in (
            {"NEST_CONTROLLER_ADDRESS": "controller.example.edu:443"},
            {"NEST_CONTROLLER_TLS": "false"},
            {"NEST_CONTROLLER_TLS": "true"},
        ):
            with (
                self.subTest(extra=extra),
                self.assertRaisesRegex(ConfigError, "fixes the Controller"),
            ):
                load_client_config({"NEST_PROFILE": "hosted", **extra})

    def test_hosted_profile_accepts_only_hosted_sessions(self):
        with self.assertRaisesRegex(ConfigError, "accepts only sessions from"):
            load_client_config({"NEST_PROFILE": "hosted", "NEST_AUTH_URL": CUSTOM_AUTH_URL})
        with self.assertRaisesRegex(ConfigError, "NEST_AUTH_URL must be an https"):
            load_client_config({"NEST_PROFILE": "hosted", "NEST_AUTH_URL": "http://x.example"})

    def test_naming_the_gateway_applies_the_hosted_rules(self):
        config = load_client_config(
            {
                "NEST_CONTROLLER_ADDRESS": "GRPC.nest.cerulean.works.:443",
                "NEST_CONTROLLER_TLS": "true",
            }
        )
        self.assertEqual((config.profile, config.address), ("hosted", HOSTED_GRPC_ADDRESS))
        self.assertEqual(config.auth_url, HOSTED_AUTH_URL)
        self.assertTrue(is_hosted_controller(HOSTED_GRPC_ADDRESS))
        with self.assertRaisesRegex(ConfigError, "serves only verified TLS"):
            load_client_config(
                {"NEST_CONTROLLER_ADDRESS": HOSTED_GRPC_ADDRESS, "NEST_CONTROLLER_TLS": "false"}
            )
        ca = self.home / "ca.pem"
        ca.write_bytes(CertificateAuthority().pem)
        with self.assertRaisesRegex(ConfigError, "public roots"):
            load_client_config(
                {
                    "NEST_CONTROLLER_ADDRESS": HOSTED_GRPC_ADDRESS,
                    "NEST_CONTROLLER_TLS_CA_FILE": str(ca),
                }
            )
        with self.assertRaisesRegex(ConfigError, "accepts only sessions from"):
            load_client_config(
                {
                    "NEST_CONTROLLER_ADDRESS": HOSTED_GRPC_ADDRESS,
                    "NEST_CONTROLLER_TLS": "true",
                    "NEST_AUTH_URL": CUSTOM_AUTH_URL,
                }
            )
        # Lookalikes are custom Controllers and get no hosted session.
        for other in (
            "grpc.nest.cerulean.works:50051",
            "grpc.nest.cerulean.works.evil.example:443",
        ):
            with self.subTest(other=other):
                custom = load_client_config(
                    {"NEST_CONTROLLER_ADDRESS": other, "NEST_CONTROLLER_TLS": "true"}
                )
                self.assertEqual((custom.profile, custom.auth_url), ("custom", None))

    def test_other_settings(self):
        with self.assertRaisesRegex(ConfigError, "NEST_PROFILE must be one of"):
            load_client_config({"NEST_PROFILE": "public"})
        with self.assertRaisesRegex(ConfigError, "NEST_RPC_TIMEOUT must be at most"):
            load_client_config(
                {"NEST_PROFILE": "hosted", "NEST_RPC_TIMEOUT": str(PUBLIC_GATEWAY_IDLE_TIMEOUT + 1)}
            )
        for value, expected in (("0", 0.0), ("45", 45.0)):
            config = load_client_config(
                {"NEST_PROFILE": "hosted", "NEST_CONTROLLER_KEEPALIVE": value}
            )
            self.assertEqual(config.keepalive, expected)
        for value in ("5", "301"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "KEEPALIVE"):
                load_client_config({"NEST_CONTROLLER_KEEPALIVE": value})
        with self.assertRaisesRegex(ConfigError, "NEST_PREFERENCES_FILE must be an absolute"):
            load_client_config({"NEST_PREFERENCES_FILE": "prefs.json"})

    def test_explicit_settings_win_over_the_default(self):
        local = load_client_config({"NEST_PROFILE": "local"})
        self.assertEqual(
            (local.profile, local.address, local.tls, local.auth_url),
            ("local", DEFAULT_CONTROLLER_ADDRESS, False, None),
        )
        self.assertEqual(load_client_config({"NEST_PROFILE": "LOCAL"}).profile, "local")
        custom = load_client_config(
            {"NEST_CONTROLLER_ADDRESS": "nest.lab.example:50051", "NEST_CONTROLLER_TLS": "true"}
        )
        self.assertEqual((custom.profile, custom.auth_url), ("custom", None))
        loopback = load_client_config({"NEST_CONTROLLER_ADDRESS": "127.0.0.1:50051"})
        self.assertEqual((loopback.profile, loopback.tls), ("custom", False))
        # A TLS setting alone names the local Controller's transport, not the gateway.
        for extra, tls in (
            ({"NEST_CONTROLLER_TLS": "false"}, False),
            ({"NEST_CONTROLLER_TLS": "true"}, True),
        ):
            with self.subTest(extra=extra):
                config = load_client_config(extra)
                self.assertEqual(
                    (config.profile, config.address, config.tls),
                    ("local", DEFAULT_CONTROLLER_ADDRESS, tls),
                )
        ca = self.home / "ca.pem"
        ca.write_bytes(CertificateAuthority().pem)
        with_ca = load_client_config({"NEST_CONTROLLER_TLS_CA_FILE": str(ca)})
        self.assertEqual((with_ca.profile, with_ca.tls), ("local", True))
        # A private Controller's own sign-in origin, with NEST_PROFILE=local.
        private = load_client_config({"NEST_PROFILE": "local", "NEST_AUTH_URL": CUSTOM_AUTH_URL})
        self.assertEqual(
            (private.address, private.auth_url), (DEFAULT_CONTROLLER_ADDRESS, CUSTOM_AUTH_URL)
        )
        # The Tailnet path stays available for private users and rollback.
        tailnet = load_client_config(
            {
                "NEST_CONTROLLER_ADDRESS": HOSTED_CONTROLLER_ALIASES[0],
                "NEST_CONTROLLER_TLS": "false",
                "NEST_AUTH_URL": HOSTED_AUTH_URL,
            }
        )
        self.assertEqual(
            (tailnet.profile, tailnet.address, tailnet.tls, tailnet.auth_url),
            ("custom", HOSTED_CONTROLLER_ALIASES[0], False, HOSTED_AUTH_URL),
        )
        # The retired web-origin address is refused, never a plaintext fallback.
        with self.assertRaisesRegex(ConfigError, "is retired"):
            load_client_config(
                {
                    "NEST_CONTROLLER_ADDRESS": HOSTED_CONTROLLER_ADDRESS,
                    "NEST_CONTROLLER_TLS": "false",
                }
            )

    def test_the_default_refuses_conflicting_settings(self):
        # Under the default, another origin's session never goes to the hosted gateway;
        # a leftover earlier hosted origin is refused with a re-login hint.
        with self.assertRaisesRegex(ConfigError, "accepts only sessions from"):
            load_client_config({"NEST_AUTH_URL": CUSTOM_AUTH_URL})
        with self.assertRaisesRegex(ConfigError, "run `nest login` again"):
            load_client_config({"NEST_AUTH_URL": "https://auth.nest.cerulean.works"})
        with self.assertRaisesRegex(ConfigError, "NEST_HOSTED_SESSION_ADDRESS applies only"):
            load_client_config({"NEST_HOSTED_SESSION_ADDRESS": "nest.lab.example:443"})
        with self.assertRaisesRegex(ConfigError, "NEST_RPC_TIMEOUT must be at most"):
            load_client_config({"NEST_RPC_TIMEOUT": str(PUBLIC_GATEWAY_IDLE_TIMEOUT + 1)})
        with self.assertRaisesRegex(ConfigError, "NEST_PROFILE must be one of"):
            load_client_config({"NEST_PROFILE": "public"})
        # The same origin named explicitly is fine, and NEST_PROJECT_ID still applies.
        project = str(uuid.uuid4())
        config = load_client_config({"NEST_AUTH_URL": HOSTED_AUTH_URL, "NEST_PROJECT_ID": project})
        self.assertEqual((config.profile, config.project_id), ("hosted", project))

    def test_channel_never_retries_and_keeps_alive_only_when_asked(self):
        local = load_client_config({"NEST_PROFILE": "local"})
        self.assertEqual(channel_options(local), [("grpc.enable_retries", 0)])
        hosted = dict(channel_options(load_client_config({"NEST_PROFILE": "hosted"})))
        self.assertEqual(hosted["grpc.enable_retries"], 0)
        self.assertEqual(hosted["grpc.keepalive_time_ms"], 30_000)
        self.assertEqual(hosted["grpc.keepalive_permit_without_calls"], 0)
        self.assertNotIn("grpc.ssl_target_name_override", hosted)


class HostedTransportTests(HostedCase):
    """Verified TLS to the hosted profile, with no plaintext fallback."""

    def setUp(self):
        super().setUp()
        self.ca = CertificateAuthority()
        self.session = session_for(HOSTED_AUTH_URL)
        self.store.save(self.session)
        self.project = str(uuid.uuid4())

    def run_hosted(self, **env):
        with mock.patch.dict("os.environ", {"NEST_PROFILE": "hosted", **env}):
            return execute_remote(double, RESOURCES, None, 21)

    def test_verified_tls_carries_the_hosted_session_and_project(self):
        controller = RecordingController(projects=[(self.project, "alpha")])
        port = serve(self, controller, tls=self.ca.issue("localhost"))
        self.hosted_at(port, self.ca.pem)
        self.assertEqual(self.run_hosted(), 42)
        self.assertEqual(controller.methods(), ["ListEligibleProjects", "Execute"])
        _, metadata = controller.calls[-1]
        self.assertEqual(metadata["authorization"], f"Bearer {self.session.access_token}")
        self.assertEqual(metadata["x-nest-project-id"], self.project)

    def test_untrusted_or_mismatched_certificate_and_plaintext_fail_closed(self):
        other = CertificateAuthority("unrelated CA")
        cases = {
            "untrusted CA": other.issue("localhost"),
            "wrong name": self.ca.issue("grpc.other.example"),
            "plaintext server": None,
        }
        for label, served in cases.items():
            with self.subTest(label):
                controller = RecordingController(projects=[(self.project, "alpha")])
                port = serve(self, controller, tls=served)
                self.hosted_at(port, self.ca.pem)
                with self.assertRaises(ConnectionError) as caught:
                    self.run_hosted(NEST_RPC_TIMEOUT="5")
                self.assertIn("verified TLS", str(caught.exception))
                self.assertIn("never falls back", str(caught.exception))
                self.assertNotIn("VPN", str(caught.exception))
                self.assertIsInstance(caught.exception.__cause__, nest_client.grpc.RpcError)
                # Nothing reached the Controller: no call, no token.
                self.assertEqual(controller.calls, [])

    def test_custom_endpoint_never_receives_the_hosted_session(self):
        controller = RecordingController(require_session=False)
        port = serve(self, controller, tls=self.ca.issue("localhost"))
        ca = self.home / "ca.pem"
        ca.write_bytes(self.ca.pem)
        with mock.patch.dict(
            "os.environ",
            {
                "NEST_CONTROLLER_ADDRESS": f"localhost:{port}",
                "NEST_CONTROLLER_TLS_CA_FILE": str(ca),
            },
        ):
            self.assertEqual(execute_remote(double, RESOURCES, None, 21), 42)
        self.assertEqual(controller.methods(), ["Execute"])  # no session, so no listing
        text = json.dumps(controller.calls)
        self.assertNotIn("authorization", text)
        self.assertNotIn(self.session.access_token, text)

    def refused_before_any_credential(self, env: dict[str, str]) -> ConfigError:
        """execute_remote with `env` fails on its settings, reading no session."""
        with (
            mock.patch.dict("os.environ", env),
            mock.patch.object(nest_login, "ensure_session") as ensure,
            self.assertRaises(ConfigError) as caught,
        ):
            execute_remote(double, RESOURCES, None, 21)
        ensure.assert_not_called()
        return caught.exception

    def test_a_leftover_hosted_issuer_never_sends_the_session_to_a_custom_controller(self):
        controller = RecordingController(require_session=False)
        port = serve(self, controller, tls=self.ca.issue("localhost"))
        ca = self.home / "ca.pem"
        ca.write_bytes(self.ca.pem)
        error = self.refused_before_any_credential(
            {
                "NEST_CONTROLLER_ADDRESS": f"localhost:{port}",
                "NEST_CONTROLLER_TLS_CA_FILE": str(ca),
                "NEST_AUTH_URL": HOSTED_AUTH_URL,
            }
        )
        self.assertIn("NEST_HOSTED_SESSION_ADDRESS", str(error))
        self.assertEqual(controller.calls, [])

    def test_a_plaintext_custom_controller_never_gets_the_hosted_session(self):
        controller = RecordingController(require_session=False)
        port = serve(self, controller)
        address = f"127.0.0.1:{port}"
        for label, extra in {
            "unbound": {},
            "bound": {"NEST_HOSTED_SESSION_ADDRESS": address},
        }.items():
            with self.subTest(label):
                self.refused_before_any_credential(
                    {
                        "NEST_CONTROLLER_ADDRESS": address,
                        "NEST_CONTROLLER_TLS": "false",
                        "NEST_AUTH_URL": HOSTED_AUTH_URL,
                        **extra,
                    }
                )
        self.assertEqual(controller.calls, [])

    def test_an_explicitly_bound_tls_controller_receives_the_hosted_session(self):
        controller = RecordingController(projects=[(self.project, "alpha")])
        port = serve(self, controller, tls=self.ca.issue("localhost"))
        ca = self.home / "ca.pem"
        ca.write_bytes(self.ca.pem)
        env = {
            "NEST_CONTROLLER_ADDRESS": f"localhost:{port}",
            "NEST_CONTROLLER_TLS_CA_FILE": str(ca),
            "NEST_AUTH_URL": HOSTED_AUTH_URL,
        }
        with self.subTest("another address named"):
            self.refused_before_any_credential(
                {**env, "NEST_HOSTED_SESSION_ADDRESS": "grpc.staging.example.org:443"}
            )
        with mock.patch.dict(
            "os.environ", {**env, "NEST_HOSTED_SESSION_ADDRESS": f"LOCALHOST:{port}"}
        ):
            self.assertEqual(execute_remote(double, RESOURCES, None, 21), 42)
        self.assertIn(self.session.access_token, json.dumps(controller.calls))

    def test_hosted_and_self_hosted_endpoints_keep_their_sessions(self):
        cases = {
            "its MagicDNS name, issuer set": (
                {
                    "NEST_CONTROLLER_ADDRESS": HOSTED_CONTROLLER_ALIASES[0],
                    "NEST_CONTROLLER_TLS": "false",
                    "NEST_AUTH_URL": HOSTED_AUTH_URL,
                },
                HOSTED_AUTH_URL,
            ),
            "public gateway by name": (
                {"NEST_CONTROLLER_ADDRESS": HOSTED_GRPC_ADDRESS, "NEST_CONTROLLER_TLS": "true"},
                HOSTED_AUTH_URL,
            ),
            "self-hosted Nest": (
                {
                    "NEST_CONTROLLER_ADDRESS": "nest.example.com:50051",
                    "NEST_CONTROLLER_TLS": "true",
                    "NEST_AUTH_URL": CUSTOM_AUTH_URL,
                },
                CUSTOM_AUTH_URL,
            ),
            "custom Controller, no issuer": (
                {
                    "NEST_CONTROLLER_ADDRESS": "nest.example.com:50051",
                    "NEST_CONTROLLER_TLS": "true",
                },
                None,
            ),
        }
        for label, (env, auth_url) in cases.items():
            with self.subTest(label):
                self.assertEqual(load_client_config(env).auth_url, auth_url)

    def test_the_binding_setting_is_refused_where_it_does_not_apply(self):
        for label, env in {
            "no hosted issuer": {
                "NEST_CONTROLLER_ADDRESS": "nest.example.com:50051",
                "NEST_CONTROLLER_TLS": "true",
                "NEST_HOSTED_SESSION_ADDRESS": "nest.example.com:50051",
            },
            "hosted profile": {
                "NEST_PROFILE": "hosted",
                "NEST_HOSTED_SESSION_ADDRESS": HOSTED_GRPC_ADDRESS,
            },
        }.items():
            with self.subTest(label), self.assertRaises(ConfigError):
                load_client_config(env)

    def test_another_nest_session_goes_only_to_its_controller(self):
        custom = session_for(CUSTOM_AUTH_URL)
        self.store.save(custom)
        controller = RecordingController(projects=[(self.project, "alpha")])
        port = serve(self, controller)
        with mock.patch.dict(
            "os.environ",
            {"NEST_CONTROLLER_ADDRESS": f"127.0.0.1:{port}", "NEST_AUTH_URL": CUSTOM_AUTH_URL},
        ):
            self.assertEqual(execute_remote(double, RESOURCES, None, 21), 42)
        text = json.dumps(controller.calls)
        self.assertIn(custom.access_token, text)
        self.assertNotIn(self.session.access_token, text)


class ZeroConfigFlowTests(HostedCase):
    """install -> first-call sign-in -> only Project -> run, with no NEST_ setting at all.

    The hosted default is switched on here only, as H09 would switch it on.
    """

    def test_first_call_signs_in_selects_and_runs(self):
        ca = CertificateAuthority()
        project = str(uuid.uuid4())
        controller = RecordingController(projects=[(project, "alpha")])
        port = serve(self, controller, tls=ca.issue("localhost"))
        self.hosted_at(port, ca.pem)
        fresh = session_for(HOSTED_AUTH_URL)

        def login(config, **_options):
            self.assertEqual(config.url, HOSTED_AUTH_URL)
            self.store.save(fresh)
            return fresh

        with (
            mock.patch("sys.stdin.isatty", return_value=True),
            mock.patch.object(nest_login, "login", side_effect=login) as signed_in,
        ):
            self.assertEqual(execute_remote(double, RESOURCES, None, 21), 42)
            signed_in.assert_called_once()
            # The second call reuses the stored session without signing in again.
            self.assertEqual(execute_remote(double, RESOURCES, None, 5), 10)
            signed_in.assert_called_once()
        self.assertEqual(
            controller.methods(),
            ["Execute", "ListEligibleProjects", "Execute", "ListEligibleProjects", "Execute"],
        )
        first, *_ = controller.calls
        self.assertNotIn("authorization", first[1])  # refused before anything ran
        for method, metadata in controller.calls[1:]:
            self.assertEqual(metadata["authorization"], f"Bearer {fresh.access_token}")
            if method == "Execute":
                self.assertEqual(metadata["x-nest-project-id"], project)

    def test_without_a_terminal_it_asks_for_nest_login(self):
        controller = RecordingController(projects=[(str(uuid.uuid4()), "alpha")])
        ca = CertificateAuthority()
        port = serve(self, controller, tls=ca.issue("localhost"))
        self.hosted_at(port, ca.pem)
        with (
            mock.patch("sys.stdin.isatty", return_value=False),
            mock.patch.object(nest_login, "login") as login,
            self.assertRaises(nest_client.AuthenticationRequiredError) as caught,
        ):
            execute_remote(double, RESOURCES, None, 1)
        login.assert_not_called()
        self.assertIn("nest login", str(caught.exception))
        self.assertEqual(controller.methods(), ["Execute"])

    def test_cli_status_names_the_hosted_origin(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = nest_cli.main(["auth", "status"])
        self.assertEqual(code, 1)
        self.assertIn(HOSTED_AUTH_URL, out.getvalue())
