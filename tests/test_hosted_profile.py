"""E08: the first-party hosted connection profile and its safety boundaries.

Covers the settings contract (an explicit opt-in until H09, no mixing with custom
endpoint settings, the hosted session bound to the hosted Controller), verified TLS
with no plaintext fallback (wrong roots, wrong name and a plaintext server all fail
before any call reaches a Controller), credential isolation for custom endpoints,
the channel options (no retries, keepalive), and the zero-configuration flow
(install, sign in on first call, select the only Project, run) with the hosted
default switched on in the test only. Everything runs on loopback.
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
    MAIN_AUTH_URL,
    MAIN_GRPC_ADDRESS,
    MAIN_TAILNET_ADDRESS,
    PUBLIC_GATEWAY_DEADLINE_MAX,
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
    def test_hosted_default_is_active_since_h09(self):
        # #221 (G5): H09 approved the zero-env hosted path for v0.1.0a5.
        self.assertIs(HOSTED_PROFILE_DEFAULT, True)
        self.assertEqual(HOSTED_GRPC_ADDRESS, "grpc.nest.cerulean.works:443")
        # NEST_PROFILE=local is the one-line way back to the local Controller.
        config = load_client_config({"NEST_PROFILE": "local"})
        self.assertEqual((config.address, config.profile), (DEFAULT_CONTROLLER_ADDRESS, "local"))
        self.assertFalse(config.tls)
        self.assertIsNone(config.auth_url)
        # Rolling the switch back restores the earlier local default (older SDKs).
        with mock.patch.object(nest_config, "HOSTED_PROFILE_DEFAULT", False):
            config = load_client_config({})
        self.assertEqual((config.address, config.profile), (DEFAULT_CONTROLLER_ADDRESS, "local"))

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
        self.assertEqual(load_client_config({}).keepalive_timeout, 10.0)
        for value, expected in (("5", 5.0), ("60", 60.0), ("12.5", 12.5)):
            config = load_client_config({"NEST_CONTROLLER_KEEPALIVE_TIMEOUT": value})
            self.assertEqual(config.keepalive_timeout, expected)
        for value in ("0", "4.9", "61", "-1", "inf", "nan", "soon"):
            with (
                self.subTest(timeout=value),
                self.assertRaisesRegex(ConfigError, "NEST_CONTROLLER_KEEPALIVE_TIMEOUT"),
            ):
                load_client_config({"NEST_CONTROLLER_KEEPALIVE_TIMEOUT": value})
        with self.assertRaisesRegex(ConfigError, "NEST_PREFERENCES_FILE must be an absolute"):
            load_client_config({"NEST_PREFERENCES_FILE": "prefs.json"})

    def test_rpc_timeout_is_capped_for_every_public_gateway(self):
        # The gateway ends every call at grpc_timeout_header_max, even with time left,
        # so a longer NEST_RPC_TIMEOUT is refused wherever the SDK knows it is in use.
        cap = PUBLIC_GATEWAY_DEADLINE_MAX
        longer = str(cap + 1)
        staging = "staging.example.org:443"
        gateways = {
            "hosted default": {},
            "hosted profile": {"NEST_PROFILE": "hosted"},
            "hosted gateway by address": {
                "NEST_CONTROLLER_ADDRESS": HOSTED_GRPC_ADDRESS,
                "NEST_CONTROLLER_TLS": "true",
            },
            "Main's gateway": {
                "NEST_CONTROLLER_ADDRESS": MAIN_GRPC_ADDRESS,
                "NEST_CONTROLLER_TLS": "true",
                "NEST_AUTH_URL": MAIN_AUTH_URL,
            },
            "Main's gateway, no session": {
                "NEST_CONTROLLER_ADDRESS": MAIN_GRPC_ADDRESS.upper(),
                "NEST_CONTROLLER_TLS": "true",
            },
            "hosted staging gateway": {
                "NEST_CONTROLLER_ADDRESS": staging,
                "NEST_CONTROLLER_TLS": "true",
                "NEST_AUTH_URL": HOSTED_AUTH_URL,
                "NEST_HOSTED_SESSION_ADDRESS": staging,
            },
        }
        for name, environ in gateways.items():
            with self.subTest(name):
                self.assertEqual(
                    load_client_config({**environ, "NEST_RPC_TIMEOUT": str(cap)}).rpc_timeout,
                    cap,
                )
                with self.assertRaisesRegex(
                    ConfigError,
                    rf"NEST_RPC_TIMEOUT must be at most {cap:g} seconds with .*public gateway"
                    rf".*\(got {cap + 1:g}\)",
                ):
                    load_client_config({**environ, "NEST_RPC_TIMEOUT": longer})
        # Only the hosted default points at the local Controller's opt-out.
        with self.assertRaisesRegex(ConfigError, "set NEST_PROFILE=local"):
            load_client_config({"NEST_RPC_TIMEOUT": longer})
        with self.assertRaises(ConfigError) as refused:
            load_client_config({"NEST_PROFILE": "hosted", "NEST_RPC_TIMEOUT": longer})
        self.assertNotIn("NEST_PROFILE=local", str(refused.exception))
        # Direct connections are not capped: a Tailnet name reaches its Controller
        # without the gateway, and the SDK cannot know what is behind other addresses.
        direct = {
            "Main's Tailnet name": {
                "NEST_CONTROLLER_ADDRESS": MAIN_TAILNET_ADDRESS,
                "NEST_CONTROLLER_TLS": "false",
                "NEST_AUTH_URL": MAIN_AUTH_URL,
            },
            "custom": {
                "NEST_CONTROLLER_ADDRESS": "controller.example.org:50051",
                "NEST_CONTROLLER_TLS": "true",
            },
            "loopback": {"NEST_PROFILE": "local"},
        }
        for name, environ in direct.items():
            with self.subTest(name):
                config = load_client_config({**environ, "NEST_RPC_TIMEOUT": "3600"})
                self.assertEqual(config.rpc_timeout, 3600)

    def test_activated_default_keeps_explicit_and_local_choices(self):
        self.assertTrue(HOSTED_PROFILE_DEFAULT)
        self.assertEqual(load_client_config({}).profile, "hosted")
        self.assertEqual(load_client_config({"NEST_PROFILE": "local"}).profile, "local")
        custom = load_client_config(
            {"NEST_CONTROLLER_ADDRESS": "nest.lab.example:50051", "NEST_CONTROLLER_TLS": "true"}
        )
        self.assertEqual((custom.profile, custom.auth_url), ("custom", None))
        local = load_client_config({"NEST_CONTROLLER_ADDRESS": "127.0.0.1:50051"})
        self.assertEqual((local.profile, local.tls), ("custom", False))
        # The Tailnet path stays available for rollback and internal access.
        tailnet = load_client_config(
            {
                "NEST_CONTROLLER_ADDRESS": HOSTED_CONTROLLER_ALIASES[0],
                "NEST_CONTROLLER_TLS": "false",
                "NEST_AUTH_URL": HOSTED_AUTH_URL,
            }
        )
        self.assertEqual(
            (tailnet.address, tailnet.auth_url), (HOSTED_CONTROLLER_ALIASES[0], HOSTED_AUTH_URL)
        )
        # A timeout the gateway cannot honor names the way back to the local Controller.
        with self.assertRaisesRegex(ConfigError, "set NEST_PROFILE=local"):
            load_client_config({"NEST_RPC_TIMEOUT": str(PUBLIC_GATEWAY_IDLE_TIMEOUT + 1)})
        slow = {"NEST_PROFILE": "local", "NEST_RPC_TIMEOUT": str(PUBLIC_GATEWAY_IDLE_TIMEOUT + 1)}
        self.assertEqual(load_client_config(slow).profile, "local")
        # Conflicting explicit settings are still refused under the default.
        for endpoint in (
            {"NEST_CONTROLLER_ADDRESS": "nest.lab.example:50051"},
            {"NEST_CONTROLLER_TLS": "true"},
            {"NEST_CONTROLLER_TLS_CA_FILE": "/etc/ssl/certs/ca-certificates.crt"},
        ):
            with (
                self.subTest(endpoint=endpoint),
                self.assertRaisesRegex(ConfigError, "NEST_PROFILE=hosted fixes the Controller"),
            ):
                load_client_config({"NEST_PROFILE": "hosted", **endpoint})
        # A lone TLS setting names no Controller: it never selects the hosted one.
        self.assertEqual(load_client_config({"NEST_CONTROLLER_TLS": "false"}).profile, "local")
        # The retired web-origin address is refused, never a plaintext fallback.
        with self.assertRaisesRegex(ConfigError, "is retired"):
            load_client_config(
                {
                    "NEST_CONTROLLER_ADDRESS": HOSTED_CONTROLLER_ADDRESS,
                    "NEST_CONTROLLER_TLS": "false",
                }
            )

    def test_zero_env_path_reaches_the_hosted_gateway(self):
        # #96 B / #221: an ordinary hosted user sets nothing: verified TLS to the
        # gateway with the canonical origin's session, no Tailnet and no NEST_* setting.
        config = load_client_config({})
        self.assertEqual(
            (
                config.profile,
                config.address,
                config.tls,
                config.auth_url,
                config.auth_url_source,
            ),
            (
                "hosted",
                HOSTED_GRPC_ADDRESS,
                True,
                "https://nest.cerulean.works",
                "hosted profile",
            ),
        )
        self.assertIsNone(config.tls_ca_file)
        # Explicit and local choices still win (see the test above); another
        # origin's session is never sent to the hosted gateway, and a leftover
        # earlier hosted origin is refused with a re-login hint.
        with self.assertRaisesRegex(ConfigError, "accepts only sessions from"):
            load_client_config({"NEST_AUTH_URL": CUSTOM_AUTH_URL})
        with self.assertRaisesRegex(ConfigError, "run `nest login` again"):
            load_client_config({"NEST_AUTH_URL": "https://auth.nest.cerulean.works"})

    def test_channel_never_retries_and_keeps_alive_through_the_gateway(self):
        local = load_client_config({"NEST_PROFILE": "local"})
        self.assertEqual(channel_options(local), [("grpc.enable_retries", 0)])
        expected = {
            "grpc.enable_retries": 0,
            "grpc.keepalive_time_ms": 30_000,
            "grpc.keepalive_timeout_ms": 10_000,
            "grpc.http2.ping_timeout_ms": 10_000,
            # The gateway's Envoy answers PINGs with no call open.
            "grpc.keepalive_permit_without_calls": 1,
            "grpc.http2.max_pings_without_data": 0,
        }
        for env in (
            {},
            {"NEST_PROFILE": "hosted"},
            # Main's public gateway, named as a custom Controller.
            {
                "NEST_CONTROLLER_ADDRESS": "grpc.main.nest.cerulean.works:443",
                "NEST_CONTROLLER_TLS": "true",
            },
        ):
            with self.subTest(env=env):
                self.assertEqual(dict(channel_options(load_client_config(env))), expected)
        # Operators can tune or switch off the keepalive.
        tuned = dict(
            channel_options(
                load_client_config(
                    {"NEST_CONTROLLER_KEEPALIVE": "60", "NEST_CONTROLLER_KEEPALIVE_TIMEOUT": "20"}
                )
            )
        )
        self.assertEqual(tuned["grpc.keepalive_time_ms"], 60_000)
        self.assertEqual(tuned["grpc.keepalive_timeout_ms"], 20_000)
        self.assertEqual(tuned["grpc.http2.ping_timeout_ms"], 20_000)
        off = load_client_config({"NEST_CONTROLLER_KEEPALIVE": "0"})
        self.assertEqual(channel_options(off), [("grpc.enable_retries", 0)])
        self.assertFalse(off.keepalive_without_calls)
        # A Controller reached directly gets none unless asked, and then only
        # during a call (the Controller refuses PINGs without one).
        tailnet = {
            "NEST_CONTROLLER_ADDRESS": "nest-controller.tail8e5ba1.ts.net:50051",
            "NEST_CONTROLLER_TLS": "false",
        }
        self.assertEqual(channel_options(load_client_config(tailnet)), [("grpc.enable_retries", 0)])
        direct = dict(
            channel_options(load_client_config({**tailnet, "NEST_CONTROLLER_KEEPALIVE": "30"}))
        )
        self.assertEqual(direct["grpc.keepalive_permit_without_calls"], 0)
        hosted = dict(channel_options(load_client_config({})))
        self.assertNotIn("grpc.ssl_target_name_override", hosted)

    def test_a_session_binding_does_not_make_an_address_a_gateway(self):
        # NEST_HOSTED_SESSION_ADDRESS says where the hosted session may go, not
        # that Envoy answers PINGs there: a Tailnet name bound to its own origin is
        # a Controller reached directly, and a staging gateway the SDK does not
        # know is treated the same way.
        bound = (
            {
                "NEST_CONTROLLER_ADDRESS": MAIN_TAILNET_ADDRESS,
                "NEST_CONTROLLER_TLS": "false",
                "NEST_AUTH_URL": MAIN_AUTH_URL,
                "NEST_HOSTED_SESSION_ADDRESS": MAIN_TAILNET_ADDRESS,
            },
            {
                "NEST_CONTROLLER_ADDRESS": "grpc.staging.example:443",
                "NEST_CONTROLLER_TLS": "true",
                "NEST_AUTH_URL": HOSTED_AUTH_URL,
                "NEST_HOSTED_SESSION_ADDRESS": "grpc.staging.example:443",
            },
        )
        for env in bound:
            with self.subTest(env=env):
                config = load_client_config(env)
                self.assertEqual(config.keepalive, 0)
                self.assertFalse(config.keepalive_without_calls)
                self.assertEqual(channel_options(config), [("grpc.enable_retries", 0)])
                # Opting in PINGs only during a call.
                opted = dict(
                    channel_options(load_client_config({**env, "NEST_CONTROLLER_KEEPALIVE": "30"}))
                )
                self.assertEqual(opted["grpc.keepalive_time_ms"], 30_000)
                self.assertEqual(opted["grpc.keepalive_permit_without_calls"], 0)
        # Every hosted Tailnet name stays direct, whatever else is set.
        for alias in HOSTED_CONTROLLER_ALIASES:
            with self.subTest(alias=alias):
                config = load_client_config(
                    {"NEST_CONTROLLER_ADDRESS": alias, "NEST_CONTROLLER_TLS": "false"}
                )
                self.assertFalse(config.keepalive_without_calls)
        # The gateway's own deadline cap still applies to the bound staging gateway.
        with self.assertRaisesRegex(ConfigError, "NEST_RPC_TIMEOUT must be at most"):
            load_client_config(
                {**bound[1], "NEST_RPC_TIMEOUT": str(PUBLIC_GATEWAY_DEADLINE_MAX + 1)}
            )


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
            mock.patch.object(nest_config, "HOSTED_PROFILE_DEFAULT", True),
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
            mock.patch.object(nest_config, "HOSTED_PROFILE_DEFAULT", True),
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
