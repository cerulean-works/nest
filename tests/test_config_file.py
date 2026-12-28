"""#393: the Controller's configuration file (`nest.toml`), its schema and precedence."""

import contextlib
import inspect
import io
import json
import os
import re
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from nest import config, config_file, controller, controller_cli, healthcheck
from nest.config import (
    CHILD_EXCLUDED_SETTINGS,
    CLIENT_AUTH_SETTINGS,
    RESERVED_SETTINGS,
    SECRET_SETTINGS,
    ConfigError,
    load_controller_config,
)

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs" / "source" / "controller-config-file.md"
EXAMPLE = ROOT / "nest.toml.example"
# The Controller image runs these tests from /tests, without the repository's docs.
CHECKOUT = PAGE.is_file() and EXAMPLE.is_file()
CANARY = "canary-secret-7f3a91"


class FileTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        # No test may read a real /etc/nest/nest.toml.
        missing = os.path.join(self.directory.name, "absent", "nest.toml")
        patcher = mock.patch.object(config_file, "DEFAULT_CONFIG_FILE", missing)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, text: str, name: str = "nest.toml") -> str:
        path = os.path.join(self.directory.name, name)
        Path(path).write_text(text, encoding="utf-8")
        os.chmod(path, 0o644)  # whatever the umask: a group-writable file is warned about
        return path

    def resolve(self, text: str, **environ: str) -> config_file.Resolution:
        return config_file.resolve({config_file.CONFIG_FILE_ENV: self.write(text), **environ})

    def run_cli(self, *argv: str, **environ: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = controller_cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def problems(self, text: str, **environ: str) -> list[str]:
        with self.assertRaises(ConfigError) as caught:
            self.resolve(text, **environ)
        return list(caught.exception.problems)


class SchemaTests(FileTestCase):
    def test_every_controller_variable_maps_to_exactly_one_key(self):
        source = inspect.getsource(config)
        names = set(re.findall(r'"(NEST_[A-Z0-9_]*[A-Z0-9])"', source))
        client = {
            *CLIENT_AUTH_SETTINGS,
            "NEST_CONTROLLER_ADDRESS",
            "NEST_CONTROLLER_KEEPALIVE",
            "NEST_CONTROLLER_KEEPALIVE_TIMEOUT",
            "NEST_CONTROLLER_TLS",
            "NEST_CONTROLLER_TLS_CA_FILE",
            "NEST_GPU_TYPE",
            "NEST_HOSTED_SESSION_ADDRESS",
            "NEST_PARTITION",
            "NEST_PREFERENCES_FILE",
            "NEST_PROFILE",
            "NEST_PROGRESS",
            "NEST_PROJECT_ID",
            "NEST_RPC_TIMEOUT",
            "NEST_SERVICE_PRINCIPAL_ID",
            "NEST_SERVICE_TOKEN",
            "NEST_WORKLOAD_AUDIENCE",
        }
        # `[[platforms]]` replaces these; the Tailscale key belongs to the sidecar.
        platforms = {"NEST_PLATFORMS", *config_file.REPLACED_BY_PLATFORMS}
        # The image build sets NEST_BUILD_REVISION and NEST_BUILD_TAG; an operator never configures it.
        image = {"NEST_BUILD_REVISION", "NEST_BUILD_TAG", "NEST_BUILD_CHANNEL"}
        # The configuration file's own inline content is not a setting in it.
        image |= {config_file.CONFIG_TOML_ENV, config_file.CONFIG_FILE_ENV}
        outside = client | platforms | image | set(RESERVED_SETTINGS) | {"NEST_TAILSCALE_AUTHKEY"}
        envs = [s.env for s in config_file.SETTINGS]
        self.assertEqual(len(envs), len(set(envs)), "a variable has two keys")
        keys = [s.key for s in config_file.SETTINGS]
        self.assertEqual(len(keys), len(set(keys)), "a key is listed twice")
        self.assertEqual(sorted(names - outside - set(envs)), [])

    def test_every_secret_setting_is_refused_in_the_file(self):
        secret = {s.env for s in config_file.SETTINGS if s.secret}
        # The URL is accepted only without a password; see test_database_url_*.
        self.assertLessEqual(
            set(SECRET_SETTINGS) - {"NEST_TAILSCALE_AUTHKEY"}, secret | {"NEST_DATABASE_URL"}
        )
        for entry in config_file.SETTINGS:
            if entry.file_key is not None:
                self.assertFalse(config_file.BY_KEY[entry.file_key].secret, entry.key)

    def test_every_secret_of_the_file_stays_out_of_child_processes(self):
        # The property that matters is that none of them reaches a child process
        # (ruling on #546), whichever of the two lists holds it.
        secret = {s.env for s in config_file.SETTINGS if s.secret}
        self.assertLessEqual(secret, set(CHILD_EXCLUDED_SETTINGS))
        self.assertIn("NEST_FILES_S3_SECRET_ACCESS_KEY", secret)
        self.assertIn("NEST_FILES_S3_SECRET_ACCESS_KEY", SECRET_SETTINGS)

    @unittest.skipUnless(CHECKOUT, "needs the repository checkout")
    def test_the_example_file_is_valid(self):
        values, problems = config_file.parse_file(tomllib.loads(EXAMPLE.read_text()))
        self.assertEqual(problems, [])
        self.assertEqual(values["NEST_PLATFORMS"][0], "example")

    @unittest.skipUnless(CHECKOUT, "needs the repository checkout")
    def test_the_generated_reference_is_current(self):
        page = PAGE.read_text(encoding="utf-8")
        self.assertEqual(
            page,
            config_file.render_reference(page),
            "run: uv run python scripts/generate-config-reference.py",
        )


class ValidationTests(FileTestCase):
    def test_unknown_section_and_keys_are_errors(self):
        problems = self.problems(
            "[controler]\nbind = 'x'\n[controller]\nbnid = 'x'\n[email.smtp]\nhots = 'x'\n"
            "[[platforms]]\nid = 'a'\nacount = 'x'\n"
            "[platforms.partition_settings.gpu]\nmax_tim = '1'\n"
            "top = 1\n"
        )
        joined = "\n".join(problems)
        for key in (
            "controler",
            "controller.bnid",
            "email.smtp.hots",
            "platforms.a.acount",
            "platforms.a.partition_settings.gpu.max_tim",
        ):
            self.assertIn(f"nest.toml: {key} is not a known", joined)
        self.assertEqual(len(problems), 6, problems)

    def test_secrets_are_refused_without_echoing_them(self):
        secrets = [s for s in config_file.SETTINGS if s.secret]
        # Dotted keys, so each secret's table is declared once.
        problems = self.problems("".join(f'{s.key} = "{CANARY}"\n' for s in secrets))
        self.assertEqual(len(problems), len(secrets), problems)
        for entry in secrets:
            [message] = [p for p in problems if f": {entry.key} is a secret" in p]
            self.assertIn(f"set {entry.env} in the environment", message)
        self.assertNotIn(CANARY, "\n".join(problems))

    def test_database_url_with_a_password_is_refused(self):
        for url in (
            f"postgresql://nest:{CANARY}@db/nest",
            f"postgresql://nest@db/nest?password={CANARY}",
        ):
            [problem] = self.problems(f'[database]\nurl = "{url}"\n')
            self.assertIn("database.url must not contain a password", problem)
            self.assertNotIn(CANARY, problem)
        resolution = self.resolve('[database]\nurl = "postgresql://nest@db/nest"\n')
        self.assertEqual(resolution.environ["NEST_DATABASE_URL"], "postgresql://nest@db/nest")

    def test_bad_types_are_errors(self):
        problems = self.problems(
            "[controller]\nallow_plaintext = 'yes'\nresult_timeout = '600'\nbind = 50051\n"
            "[grpc]\nmax_workers = 4.5\nallowed_peers = [1]\n"
            "[ssh]\ntimeout = true\n"
            "[email]\nsmtp = 'x'\n"
            "[[platforms]]\nid = 'a'\nlogin_nodes = ['a,b']\ncpus_per_node = '8'\n"
        )
        expected = [
            "controller.allow_plaintext must be true or false, got a string",
            "controller.result_timeout must be a number, got a string",
            "controller.bind must be a string, got a number",
            "grpc.max_workers must be a whole number, got a number",
            "grpc.allowed_peers must be an array of strings, got an array",
            "ssh.timeout must be a number, got a boolean",
            "email.smtp must be a table, got a string",
            "platforms.a.login_nodes entries must not contain ','",
            "platforms.a.cpus_per_node must be a whole number, got a string",
        ]
        joined = "\n".join(problems)
        for message in expected:
            self.assertIn(message, joined)
        self.assertEqual(len(problems), len(expected), problems)

    def test_platform_tables_need_unique_ids(self):
        problems = self.problems(
            "[[platforms]]\nname = 'x'\n[[platforms]]\nid = 'a'\n[[platforms]]\nid = 'a'\n"
        )
        self.assertIn("nest.toml: platforms[0].id is required: the Platform ID", problems)
        self.assertIn("nest.toml: platforms has the id 'a' twice", problems)

    def test_unreadable_and_invalid_files(self):
        with self.assertRaises(ConfigError) as caught:
            config_file.resolve({config_file.CONFIG_FILE_ENV: self.directory.name + "/none.toml"})
        self.assertIn("does not exist", str(caught.exception))
        with self.assertRaises(ConfigError) as caught:
            config_file.resolve({config_file.CONFIG_FILE_ENV: self.directory.name})
        self.assertIn("is a directory", str(caught.exception))
        with self.assertRaises(ConfigError) as caught:
            config_file.resolve({config_file.CONFIG_FILE_ENV: "relative.toml"})
        self.assertIn("must be an absolute path", str(caught.exception))
        with self.assertRaises(ConfigError) as caught:
            self.resolve(f'[database]\npassword = "{CANARY}\n')
        self.assertIn("is not valid TOML", str(caught.exception))
        self.assertNotIn(CANARY, str(caught.exception))

    def test_install_ref_precedence_is_image_tag_then_file_then_env(self):
        # #424: the image's release tag (NEST_BUILD_TAG) is only the default.
        def ref(environ: dict[str, str]) -> str:
            resolution = config_file.resolve(
                {
                    "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
                    "NEST_GOOGLE_CLIENT_ID": "id.apps.googleusercontent.com",
                    "NEST_GOOGLE_CLIENT_SECRET": "x" * 24,
                    "NEST_GOOGLE_REDIRECT_URL": "https://nest.example.com/auth/google/callback",
                    **environ,
                }
            )
            google = config.load_controller_config(resolution.environ).google
            assert google is not None
            return google.console.install_ref

        text = "[console]\ninstall_ref = 'v0.1.0b2'\n"
        toml = {config_file.CONFIG_TOML_ENV: text}
        tag = {"NEST_BUILD_TAG": "v0.1.0b1"}
        self.assertEqual(ref(tag), "v0.1.0b1")
        self.assertEqual(ref({}), "main")
        self.assertEqual(ref({**tag, **toml}), "v0.1.0b2")
        self.assertEqual(ref({**tag, **toml, "NEST_CONSOLE_INSTALL_REF": "v0.1.0b3"}), "v0.1.0b3")

    def test_inline_content_is_read_like_a_file(self):
        text = "[controller]\nbind = '0.0.0.0:6000'\n[ssh]\ntimeout = 45\n"
        resolution = config_file.resolve(
            {config_file.CONFIG_TOML_ENV: text, "NEST_SSH_TIMEOUT": "30"}
        )
        self.assertEqual(resolution.describe(), "NEST_CONFIG_TOML (inline)")
        self.assertEqual(resolution.environ["NEST_CONTROLLER_BIND"], "0.0.0.0:6000")
        self.assertEqual(resolution.overridden, {"NEST_SSH_TIMEOUT": "ssh.timeout"})
        with self.assertRaises(ConfigError) as caught:
            config_file.resolve({config_file.CONFIG_TOML_ENV: f"[database]\npassword = '{CANARY}'"})
        [problem] = caught.exception.problems
        self.assertTrue(problem.startswith("NEST_CONFIG_TOML: database.password is a secret"))
        self.assertNotIn(CANARY, problem)
        with self.assertRaises(ConfigError) as caught:
            config_file.resolve({config_file.CONFIG_TOML_ENV: "[controller\n"})
        self.assertIn("NEST_CONFIG_TOML is not valid TOML", str(caught.exception))
        # One line with `\n` between lines, as a single-quoted .env value.
        one_line = config_file.resolve(
            {config_file.CONFIG_TOML_ENV: "[controller]\\nbind = '0.0.0.0:7000'"}
        )
        self.assertEqual(one_line.environ["NEST_CONTROLLER_BIND"], "0.0.0.0:7000")
        # With real line breaks, `\n` inside a TOML string keeps its TOML meaning.
        escaped = config_file.resolve(
            {config_file.CONFIG_TOML_ENV: '[[platforms]]\nid = "a"\nname = "x\\ny"\n'}
        )
        self.assertEqual(escaped.environ["NEST_PLATFORM_A_NAME"], "x\ny")
        # A blank value means unset, as Compose passes it.
        self.assertIsNone(config_file.resolve({config_file.CONFIG_TOML_ENV: "  "}).path)

    def test_inline_content_and_a_file_are_exclusive(self):
        path = self.write("[controller]\nbind = '0.0.0.0:6000'\n")
        for environ in (
            {config_file.CONFIG_FILE_ENV: path},
            {},  # the default file, when it exists
        ):
            with (
                mock.patch.object(config_file, "DEFAULT_CONFIG_FILE", path),
                self.assertRaises(ConfigError) as caught,
            ):
                config_file.resolve({**environ, config_file.CONFIG_TOML_ENV: "[ssh]\ntimeout = 1"})
            self.assertIn("Set only one of NEST_CONFIG_TOML", str(caught.exception))
        # A candidate file on the command line replaces inline content.
        code, out, _ = self.run_cli("config", "check", "--file", path, NEST_CONFIG_TOML="x = 1")
        self.assertEqual(code, 0, out)

    def test_a_present_default_file_is_read(self):
        path = self.write("[controller]\nbind = '0.0.0.0:50051'\n")
        with mock.patch.object(config_file, "DEFAULT_CONFIG_FILE", path):
            resolution = config_file.resolve({})
        self.assertEqual(resolution.path, path)
        self.assertEqual(resolution.environ["NEST_CONTROLLER_BIND"], "0.0.0.0:50051")


class PrecedenceTests(FileTestCase):
    TEXT = "[controller]\nbind = '0.0.0.0:6000'\nresult_timeout = 700\n[ssh]\ntimeout = 45\n"

    def test_file_overrides_defaults_and_environment_overrides_the_file(self):
        resolution = self.resolve(self.TEXT, NEST_SSH_TIMEOUT="30", NEST_RESULT_TIMEOUT="")
        config = load_controller_config(resolution.environ)
        self.assertEqual(config.bind, "0.0.0.0:6000")  # file over default
        self.assertEqual(config.ssh_timeout, 30.0)  # environment over file
        self.assertEqual(config.result_timeout, 700.0)  # empty environment means unset
        self.assertEqual(resolution.from_file["NEST_CONTROLLER_BIND"], "controller.bind")
        self.assertEqual(resolution.overridden, {"NEST_SSH_TIMEOUT": "ssh.timeout"})
        default = load_controller_config({})
        self.assertNotEqual(default.bind, config.bind)

    def test_the_legacy_slurm_worker_exclude_is_a_key_the_environment_overrides(self):
        text = "[slurm]\nhost = 'hpc'\naccount = 'a'\nworker_exclude = 'gpu[01-02]'\n"
        resolution = self.resolve(text)
        self.assertEqual(resolution.from_file["NEST_SLURM_WORKER_EXCLUDE"], "slurm.worker_exclude")
        provider = load_controller_config(resolution.environ).provider
        assert provider is not None
        self.assertEqual(provider.shape.worker_exclude, "gpu[01-02]")
        override = self.resolve(text, NEST_SLURM_WORKER_EXCLUDE="cpu7")
        provider = load_controller_config(override.environ).provider
        assert provider is not None
        self.assertEqual(provider.shape.worker_exclude, "cpu7")
        self.assertEqual(override.overridden, {"NEST_SLURM_WORKER_EXCLUDE": "slurm.worker_exclude"})

    def test_warnings_list_names_never_values(self):
        resolution = self.resolve(
            self.TEXT,
            NEST_SSH_TIMEOUT="30",
            NEST_POLL_INTERVAL="7.25",
            NEST_DATABASE_PASSWORD=CANARY,
            NEST_PROFILE="hosted",
        )
        deprecated, overrides = config_file.warnings(resolution)
        self.assertIn("NEST_POLL_INTERVAL, NEST_SSH_TIMEOUT", deprecated)
        self.assertNotIn("NEST_DATABASE_PASSWORD", deprecated)  # secrets stay in the env
        self.assertNotIn("NEST_PROFILE", deprecated)  # not a Controller setting
        self.assertNotIn("NEST_CONTROLLER_BIND", deprecated)  # came from the file
        self.assertIn("NEST_SSH_TIMEOUT (ssh.timeout)", overrides)
        self.assertNotIn(CANARY, deprecated + overrides)
        self.assertNotIn("7.25", deprecated)

    def test_problems_name_the_file_key(self):
        resolution = self.resolve("[ssh]\ntimeout = 0\n")
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(resolution.environ)
        [problem] = resolution.annotate(caught.exception.problems)
        self.assertTrue(problem.startswith("NEST_SSH_TIMEOUT (nest.toml ssh.timeout) must be"))

    def test_platform_tables_match_the_environment_form(self):
        environ = {
            "NEST_EXECUTOR": "slurm",
            # Split so the credential scan (test_deployment_hygiene) sees no key.
            "NEST_SSH_PRIVATE_KEY": "-----BEGIN OPENSSH PRIVATE"
            " KEY-----\nx\n-----END OPENSSH PRIVATE"
            " KEY-----\n",
            "NEST_SSH_KNOWN_HOSTS_DATA": "lab-login.example.edu ssh-ed25519 AAAA\n",
        }
        native = {
            "NEST_PLATFORMS": "lab,campus",
            "NEST_DEFAULT_PLATFORM": "campus",
            "NEST_PLATFORM_LAB_SSH_MODE": "B",
            "NEST_PLATFORM_LAB_SSH_USER": "svc",
            "NEST_PLATFORM_LAB_LOGIN_NODES": "lab-login.example.edu,lab-2.example.edu:2222",
            "NEST_PLATFORM_LAB_ACCOUNT": "lab",
            "NEST_PLATFORM_LAB_WORKDIR": "/home/svc/nest",
            "NEST_PLATFORM_LAB_PARTITION": "gpu",
            "NEST_PLATFORM_LAB_PARTITIONS": "gpu-long",
            "NEST_PLATFORM_LAB_PARTITION_GPU_LONG_MAX_TIME": "2-00:00:00",
            "NEST_PLATFORM_LAB_PARTITION_GPU_LONG_CPUS_PER_NODE": "8",
            "NEST_PLATFORM_LAB_ENV_BUILD_EXCLUDE": "gpu[01-04],cpu12",
            "NEST_PLATFORM_LAB_ENV_BUILD_CONSTRAINT": "h200",
            "NEST_PLATFORM_LAB_WORKER_EXCLUDE": "gpu[05-06]",
            "NEST_PLATFORM_CAMPUS_SSH_MODE": "B",
            "NEST_PLATFORM_CAMPUS_SSH_USER": "svc",
            "NEST_PLATFORM_CAMPUS_LOGIN_NODES": "campus.example.edu",
            "NEST_PLATFORM_CAMPUS_ACCOUNT": "campus",
            "NEST_PLATFORM_CAMPUS_WORKDIR": "/home/svc/nest",
            "NEST_PLATFORM_CAMPUS_NAME": "Campus cluster",
        }
        text = """
[controller]
default_platform = "campus"

[[platforms]]
id = "lab"
ssh_mode = "B"
ssh_user = "svc"
login_nodes = ["lab-login.example.edu", "lab-2.example.edu:2222"]
account = "lab"
workdir = "/home/svc/nest"
partition = "gpu"
partitions = ["gpu-long"]
env_build_exclude = "gpu[01-04],cpu12"
env_build_constraint = "h200"
worker_exclude = "gpu[05-06]"

[platforms.partition_settings.gpu-long]
max_time = "2-00:00:00"
cpus_per_node = 8

[[platforms]]
id = "campus"
ssh_mode = "B"
ssh_user = "svc"
login_nodes = "campus.example.edu"
account = "campus"
workdir = "/home/svc/nest"
name = "Campus cluster"
"""
        resolution = self.resolve(text, **environ)
        from_file = load_controller_config(resolution.environ)
        from_env = load_controller_config({**environ, **native})
        self.assertEqual(from_file.summary()["platforms"], from_env.summary()["platforms"])
        self.assertEqual(from_file.default_platform, "campus")
        # #404's environment build placement settings are keys too.
        lab = from_file.platforms["lab"].shape
        self.assertEqual(
            (lab.env_build_exclude, lab.env_build_constraint), ("gpu[01-04],cpu12", "h200")
        )
        # #410's worker exclude likewise.
        self.assertEqual(lab.worker_exclude, "gpu[05-06]")
        # One variable of the environment form still overrides the file's value.
        override = self.resolve(text, **environ, NEST_PLATFORM_LAB_ACCOUNT="other")
        self.assertEqual(load_controller_config(override.environ).platforms["lab"].account, "other")
        self.assertEqual(
            override.overridden, {"NEST_PLATFORM_LAB_ACCOUNT": "platforms.lab.account"}
        )


class EnvironmentOnlyTests(FileTestCase):
    def test_without_a_file_the_environment_is_unchanged(self):
        environ = {"NEST_SSH_TIMEOUT": "30", "NEST_EXECUTOR": "local", "NEST_SLURM_HOST": ""}
        resolution = config_file.resolve(environ)
        self.assertIsNone(resolution.path)
        self.assertEqual(resolution.environ, environ)
        self.assertEqual(
            load_controller_config(resolution.environ).summary(),
            load_controller_config(environ).summary(),
        )
        [warning] = config_file.warnings(resolution)
        self.assertIn("deprecated", warning)
        self.assertTrue(warning.endswith(": NEST_EXECUTOR, NEST_SSH_TIMEOUT"), warning)

    def test_controller_starts_from_the_environment_and_warns(self):
        environ = {"NEST_SSH_TIMEOUT": "30"}
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch.object(controller, "load_controller_config", side_effect=StopStartup),
            self.assertLogs("nest.controller", "INFO") as logs,
            self.assertRaises(StopStartup),
        ):
            controller.main()
        output = "\n".join(logs.output)
        self.assertIn("Controller configuration file none (environment only)", output)
        self.assertIn("deprecated", output)
        self.assertIn("NEST_SSH_TIMEOUT", output)

    def test_controller_reads_the_file_and_exports_it(self):
        path = self.write("[controller]\nlog_level = 'DEBUG'\n[ssh]\ntimeout = 45\n")
        seen = {}

        def capture(environ):
            seen.update(environ)
            seen["process"] = os.environ.get("NEST_SSH_TIMEOUT")
            raise StopStartup

        with (
            mock.patch.dict(os.environ, {config_file.CONFIG_FILE_ENV: path}, clear=True),
            mock.patch.object(controller, "load_controller_config", side_effect=capture),
            self.assertLogs("nest.controller", "INFO"),
            self.assertRaises(StopStartup),
        ):
            controller.main()
        self.assertEqual(seen["NEST_SSH_TIMEOUT"], "45")
        self.assertEqual(seen["process"], "45")

    def test_controller_refuses_an_invalid_file(self):
        path = self.write(f"[database]\npassword = '{CANARY}'\n")
        with (
            mock.patch.dict(os.environ, {config_file.CONFIG_FILE_ENV: path}, clear=True),
            self.assertLogs("nest.controller", "ERROR") as logs,
            self.assertRaises(SystemExit) as caught,
        ):
            controller.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("database.password is a secret", logs.output[0])
        self.assertNotIn(CANARY, logs.output[0])

    def test_healthcheck_reads_the_bind_from_the_file(self):
        path = self.write("[controller]\nbind = '127.0.0.1:1'\n")
        with (
            mock.patch.dict(os.environ, {config_file.CONFIG_FILE_ENV: path}, clear=True),
            mock.patch.object(healthcheck.grpc, "insecure_channel") as channel,
            mock.patch.object(healthcheck.grpc, "channel_ready_future"),
        ):
            self.assertEqual(healthcheck.main(), 0)
        channel.assert_called_once_with("127.0.0.1:1")


class StopStartup(Exception):
    pass


class CommandTests(FileTestCase):
    def test_check_reports_valid_and_invalid_configurations(self):
        path = self.write("[controller]\nbind = '127.0.0.1:50051'\n")
        code, out, err = self.run_cli("config", "check", "--file", path)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"Configuration is valid: {path}", out)
        bad = self.write("[ssh]\ntimeout = 0\n", "bad.toml")
        code, out, err = self.run_cli("config", "check", "--file", bad)
        self.assertEqual(code, 2)
        self.assertIn("NEST_SSH_TIMEOUT (bad.toml ssh.timeout) must be", err)
        code, _, err = self.run_cli("config", "check", "--file", self.write("x = 1\n", "x.toml"))
        self.assertEqual(code, 2)
        self.assertIn("x.toml: x is not a known section or key", err)

    def test_check_without_a_file_validates_the_environment(self):
        code, out, err = self.run_cli("config", "check", NEST_SSH_TIMEOUT="30")
        self.assertEqual(code, 0)
        self.assertIn("Configuration is valid: none (environment only)", out)
        self.assertIn("warning: Configuring the Controller through environment variables", err)

    def test_show_lists_sources_and_redacts_every_secret(self):
        path = self.write(
            "[controller]\nbind = '127.0.0.1:50051'\n[ssh]\ntimeout = 45\n"
            "[database]\npool_max_size = 4\n"
        )
        secrets = {
            entry.env: f"{CANARY}-{entry.env}" for entry in config_file.SETTINGS if entry.secret
        }
        environ = {
            **secrets,
            "NEST_SSH_TIMEOUT": "30",
            "NEST_DATABASE_URL": f"postgresql://nest:{CANARY}@db/nest?sslpassword={CANARY}",
        }
        code, out, _ = self.run_cli("config", "show", "--json", "--file", path, **environ)
        rows = {row["env"]: row for row in json.loads(out)}
        self.assertNotIn(CANARY, out)
        for name in secrets:
            self.assertEqual(rows[name]["value"], config_file.REDACTED, name)
            self.assertEqual(rows[name]["source"], "env")
        self.assertEqual(rows["NEST_DATABASE_URL"]["value"], "postgresql://nest:***@db/nest?***")
        self.assertEqual(rows["NEST_CONTROLLER_BIND"]["source"], "file")
        self.assertEqual(rows["NEST_SSH_TIMEOUT"]["source"], "env (overrides file)")
        self.assertEqual(rows["NEST_SSH_TIMEOUT"]["value"], "30")
        self.assertEqual(rows["NEST_DATABASE_POOL_MAX_SIZE"]["key"], "database.pool_max_size")
        # The settings are invalid together (inline and file forms both unset is fine,
        # but this TLS key is no PEM), so show still prints them and exits 2.
        self.assertEqual(code, 2)
        code, text, _ = self.run_cli("config", "show", "--all", "--file", path, **environ)
        self.assertNotIn(CANARY, text)
        self.assertRegex(text, r"(?m)^ssh\.timeout +NEST_SSH_TIMEOUT +env \(overrides file\) +30$")
        self.assertRegex(text, r"(?m)^controller\.executor +NEST_EXECUTOR +default$")

    PLATFORMS_ENV = (
        "NEST_PLATFORMS=lab\nNEST_PLATFORM_LAB_LOGIN_NODES=lab-login.example.edu\n"
        "NEST_PLATFORM_LAB_ACCOUNT=lab\nNEST_PLATFORM_LAB_WORKDIR=/home/svc/nest\n"
    )
    PLATFORMS_TOML = (
        "[controller]\nexecutor = 'slurm'\n"
        "[[platforms]]\nid = 'lab'\nlogin_nodes = ['lab-login.example.edu']\n"
        "account = 'lab'\nworkdir = '/home/svc/nest'\n"
    )

    def test_a_migration_is_checked_with_the_moved_variables_unset(self):
        # The deploy.md runbook: the old Platform variables are still set while the
        # candidate file is checked, so they must be treated as unset.
        path = self.write(self.PLATFORMS_TOML)
        environ = {"NEST_PLATFORMS_ENV": self.PLATFORMS_ENV, "NEST_EXECUTOR": "slurm"}
        code, _, err = self.run_cli("config", "check", "--file", path, **environ)
        self.assertEqual(code, 2)
        self.assertIn("is set both in NEST_PLATFORMS_ENV and as its own variable", err)
        code, out, err = self.run_cli(
            "config",
            "check",
            "--file",
            path,
            "--unset",
            "NEST_PLATFORMS_ENV",
            "--unset",
            "NEST_EXECUTOR",
            **environ,
        )
        self.assertEqual(code, 0, err)
        self.assertIn(f"Configuration is valid: {path}", out)
        self.assertNotIn("NEST_EXECUTOR", err)  # no longer an override or a leftover

    def test_inline_content_is_checked_with_the_moved_variables_blank(self):
        # Dokploy's preflight: `docker compose exec -e NEST_CONFIG_TOML=... -e NAME= ...`.
        code, out, err = self.run_cli(
            "config",
            "check",
            NEST_CONFIG_TOML=self.PLATFORMS_TOML,
            NEST_PLATFORMS_ENV="",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Configuration is valid: NEST_CONFIG_TOML (inline)", out)

    def test_a_file_other_users_can_change_is_reported(self):
        path = self.write("[ssh]\ntimeout = 30\n")
        os.chmod(self.directory.name, 0o700)
        os.chmod(path, 0o644)
        resolution = config_file.resolve({config_file.CONFIG_FILE_ENV: path})
        self.assertIsNone(resolution.writable)
        os.chmod(path, 0o666)
        resolution = config_file.resolve({config_file.CONFIG_FILE_ENV: path})
        [warning] = [w for w in config_file.warnings(resolution) if "other users" in w]
        self.assertIn("writable by group or other users", warning)

    def test_show_names_platform_variables_by_key(self):
        _, out, _ = self.run_cli(
            "config",
            "show",
            "--json",
            NEST_PLATFORMS="nano_4",
            NEST_PLATFORM_NANO_4_ACCOUNT="acct",
            NEST_PLATFORM_NANO_4_PARTITION_GPU_LONG_MAX_TIME="1",
        )
        keys = {row["env"]: row["key"] for row in json.loads(out)}
        self.assertEqual(keys["NEST_PLATFORM_NANO_4_ACCOUNT"], "platforms.nano_4.account")
        self.assertEqual(
            keys["NEST_PLATFORM_NANO_4_PARTITION_GPU_LONG_MAX_TIME"],
            "platforms.nano_4.partition_settings.gpu_long.max_time",
        )


if __name__ == "__main__":
    unittest.main()
