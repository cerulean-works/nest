"""`nest-deploy-doctor.py secrets-runtime` (#494): the running containers have the
configured secrets, said with yes or no only. Every value here is generated and fake.
Real containers are covered by tests/smoke_deploy_hardening.sh."""

import base64
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCTOR = ROOT / "scripts" / "nest-deploy-doctor.py"
COMPOSE = ROOT / "compose.dokploy.yaml"
if not (DOCTOR.is_file() and COMPOSE.is_file()):
    raise unittest.SkipTest("needs the repository checkout")
spec = importlib.util.spec_from_file_location("nest_deploy_doctor_secrets", DOCTOR)
assert spec is not None and spec.loader is not None
doctor = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = doctor
spec.loader.exec_module(doctor)

MOUNTED = {name: (service, target) for service, name, target, _ in doctor.MOUNTED_SECRETS}
SERVICES = sorted({service for service, _ in MOUNTED.values()} | {"controller"})
NAMES = sorted({*MOUNTED, *doctor.ENVIRONMENT_SECRETS})


def compose_available() -> bool:
    if not shutil.which("docker"):
        return False
    done = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
    return done.returncode == 0


class Deployment:
    """A deployment whose containers have `mounted` while `.env` says `configured`."""

    def __init__(self, configured, mounted, stopped=(), disabled=(), unreadable=(), absent=()):
        self.configured, self.mounted = configured, mounted
        self.stopped, self.disabled = stopped, disabled
        self.unreadable, self.absent = unreadable, absent
        self.argv = []
        self.overrides = []
        self.rendering: bytes | None = json.dumps(
            {
                "x-nest-secrets": {k: v.replace("$", "$$") for k, v in configured.items()},
                "services": {name: {} for name in SERVICES if name not in disabled},
            }
        ).encode()

    def container(self, service):
        return {
            "Id": f"id-{service}",
            "Name": f"/nest-{service}-1",
            "State": {
                "Running": service not in self.stopped,
                "Status": "exited" if service in self.stopped else "running",
            },
            "Config": {
                "Labels": {"com.docker.compose.service": service},
                "Env": [f"{k}={self.mounted[k]}" for k in doctor.ENVIRONMENT_SECRETS]
                if service == "controller"
                else [],
            },
        }

    def run(self, argv):
        self.argv.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            service = next(a.rsplit("=", 1)[1] for a in argv if "compose.service=" in a)
            return doctor.Result(0, f"id-{service}\n")
        if argv[:3] == ["docker", "container", "inspect"]:
            found = [self.container(key.removeprefix("id-")) for key in argv[3:]]
            return doctor.Result(0, json.dumps(found))
        raise AssertionError(argv)

    def capture(self, argv):
        self.argv.append(list(argv))
        if "compose" in argv:
            files = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
            self.overrides.append(Path(files[-1]).read_text())
            return self.rendering
        if argv[:2] == ["docker", "exec"] and argv[3:6] == ["test", "!", "-e"]:
            absent = {MOUNTED[name] for name in self.absent}
            return b"" if (argv[2].removeprefix("id-"), argv[6]) in absent else None
        assert argv[:2] == ["docker", "exec"] and argv[3] == "cat", argv
        for name, (service, target) in MOUNTED.items():
            if (argv[2], argv[4]) == (f"id-{service}", target):
                return (
                    None
                    if name in (*self.unreadable, *self.absent)
                    else self.mounted[name].encode()
                )
        raise AssertionError(argv)

    def check(self, *extra, run=None, capture=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = doctor.main(
                ["secrets-runtime", "--project", "nest", "--env-file", "/srv/nest/.env", *extra],
                docker=doctor.Docker(run=run or self.run),
                environ={"NEST_DATABASE_PASSWORD": "shell-value-that-must-not-appear"},
                capture=capture or self.capture,
            )
        return code, out.getvalue(), err.getvalue()


def fakes(tag):
    """One unique fake value per variable, with characters that need escaping."""
    return {name: f"{uuid.uuid4().hex}-{tag}-\"q'$x\\n{name[-3:]}" for name in NAMES}


class SecretsRuntimeTests(unittest.TestCase):
    def lines(self, out):
        return {
            match.group(2): (match.group(1), match.group(3))
            for match in re.finditer(r"(?m)^(PASS|FAIL|SKIP)\s+secret_current: (.*?): (.*)$", out)
        }

    def assert_no_leak(self, values, *texts):
        text = "\n".join(texts)
        for value in values:
            raw = value.encode()
            for needle in (value, value[:6], base64.b64encode(raw).decode()[:8], raw.hex()[:12]):
                self.assertNotIn(needle, text)

    def test_the_same_values_are_yes(self):
        values = fakes("a")
        code, out, err = Deployment(values, values).check()
        self.assertEqual((code, err), (0, ""), out)
        lines = self.lines(out)
        for name, (service, _) in MOUNTED.items():
            self.assertEqual(lines[f"{service} has the configured {name}"], ("PASS", "yes"))
        for name in doctor.ENVIRONMENT_SECRETS:
            self.assertEqual(lines[f"controller has the configured {name}"], ("PASS", "yes"))
        self.assertEqual(len(lines), len(MOUNTED) + len(doctor.ENVIRONMENT_SECRETS))

    def test_each_stale_value_is_no_and_only_that_one(self):
        values = fakes("a")
        for name in NAMES:
            with self.subTest(name):
                code, out, _ = Deployment(values, {**values, name: "old" + values[name]}).check()
                self.assertEqual(code, 1)
                stale = [k for k, (status, _) in self.lines(out).items() if status == "FAIL"]
                self.assertTrue(stale and all(k.endswith(name) for k in stale), out)
                self.assertRegex(out, rf"FAIL secret_current: \S+ has the configured {name}: no;")

    def test_near_misses_are_no(self):
        name = "NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN"
        values = fakes("a")
        token = values[name]
        for label, found in {
            "a trailing newline": token + "\n",
            "a carriage return": token + "\r\n",
            "a leading space": " " + token,
            "a prefix": token[:-1],
            "other case": token.swapcase(),
            "empty": "",
        }.items():
            with self.subTest(label):
                code, out, _ = Deployment(values, {**values, name: found}).check()
                self.assertEqual(code, 1)
                self.assertIn(f"grpc-certificates has the configured {name}: no;", out)
        # The same trailing newline on both sides is the same value.
        same = {**values, name: token + "\n"}
        self.assertEqual(Deployment(same, same).check()[0], 0)

    def test_unset_operator_certificate_is_the_placeholder(self):
        unset = {"NEST_POSTGRES_TLS_CERT": "", "NEST_POSTGRES_TLS_KEY": ""}
        values = {**fakes("a"), **unset}
        placeholder = {**values, **dict.fromkeys(unset, "none")}
        self.assertEqual(Deployment(values, placeholder).check()[0], 0)
        self.assertEqual(
            Deployment(values, {**values, **dict.fromkeys(unset, "old")}).check()[0], 1
        )

    def test_a_secret_that_is_not_set_is_neither_yes_nor_a_failure(self):
        """Compose v2 mounts an empty file for an empty secret, v5 mounts none."""
        values = fakes("a")
        empty = {**values, **dict.fromkeys(NAMES, "")}
        placeholder = {"NEST_POSTGRES_TLS_CERT": "none", "NEST_POSTGRES_TLS_KEY": "none"}
        name = "NEST_TAILSCALE_AUTHKEY"
        for label, options in {"empty files": {}, "no files": {"absent": tuple(MOUNTED)}}.items():
            with self.subTest(label):
                code, out, _ = Deployment(empty, {**empty, **placeholder}, **options).check()
                self.assertEqual(code, 0, out)
                self.assertIn(
                    f"SKIP secret_current: tailscale has the configured {name}: not set", out
                )
                self.assertNotIn(": yes", out)
                self.assertEqual(out.count(": not set"), len(out.splitlines()))
        # Set on one side only is a "no", with or without a file.
        for configured, mounted, options in (
            (values, {**values, name: ""}, {}),
            (values, values, {"absent": (name,)}),
            ({**values, name: ""}, values, {}),
        ):
            code, out, _ = Deployment(configured, mounted, **options).check()
            self.assertEqual(code, 1, out)
            self.assertIn(f"FAIL secret_current: tailscale has the configured {name}: no;", out)

    def test_what_cannot_be_checked_is_never_yes(self):
        values = fakes("a")
        name = "NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN"
        code, out, _ = Deployment(values, values, stopped=("grpc-certificates",)).check()
        self.assertEqual(code, 1)
        self.assertIn("FAIL secret_current: grpc-certificates: not checked, it is not running", out)
        self.assertNotIn(name, out)
        code, out, _ = Deployment(values, values, unreadable=(name,)).check()
        self.assertEqual(code, 1)
        self.assertIn(f"{name}: not checked, its value could not be read", out)
        # A profile that is off is not a failure, and is not a yes.
        code, out, _ = Deployment(values, values, disabled=("grpc-certificates",)).check()
        self.assertEqual(code, 0)
        self.assertIn("SKIP secret_current: grpc-certificates is not in this deployment", out)
        self.assertNotIn(name, out)

    def test_unreadable_renderings_are_not_checked(self):
        values = fakes("a")
        good = json.loads(Deployment(values, values).rendering or b"")
        renderings = {
            "Compose failed": None,
            "not JSON": f"error near {values[NAMES[0]]}".encode(),
            "not an object": b"[]",
            "not text": b"\xff\xfe" + values[NAMES[0]].encode(),
            "no services": json.dumps({**good, "services": None}).encode(),
            "a variable missing": json.dumps(
                {**good, "x-nest-secrets": {k: values[k] for k in NAMES[1:]}}
            ).encode(),
            "a variable null": json.dumps(
                {**good, "x-nest-secrets": {**good["x-nest-secrets"], NAMES[0]: None}}
            ).encode(),
        }
        for label, rendering in renderings.items():
            with self.subTest(label):
                deployment = Deployment(values, values)
                deployment.rendering = rendering
                code, out, err = deployment.check()
                self.assertEqual(code, 1)
                self.assertRegex(out, r"\AFAIL secret_current: not checked: .*\n\Z")
                self.assert_no_leak(values.values(), out, err)

    def test_no_path_shows_a_value(self):
        """Every outcome, in text and JSON: no secret, prefix, base64 or hex of one in
        stdout, stderr, any argument, or the override file."""
        old, new = fakes("old"), fakes("new")
        everything = [*old.values(), *new.values(), "shell-value-that-must-not-appear"]

        def docker_error(argv):
            raise doctor.DockerError("docker ps failed: daemon")

        def bad_json(argv):
            if argv[:2] == ["docker", "ps"]:
                return doctor.Result(0, "id-x")
            return doctor.Result(0, f'[{{"Env": "{old[NAMES[0]]}')

        deployments = {
            "yes": (Deployment(new, new), {}),
            "no": (Deployment(new, old), {}),
            "stopped": (Deployment(new, old, stopped=SERVICES), {}),
            "unreadable": (Deployment(new, old, unreadable=tuple(MOUNTED)), {}),
            "disabled": (Deployment(new, old, disabled=("postgres",)), {}),
            "docker error": (Deployment(new, old), {"run": docker_error}),
            "bad JSON": (Deployment(new, old), {"run": bad_json}),
        }
        for label, (deployment, replaced) in deployments.items():
            for extra in ((), ("--json",)):
                with self.subTest(label, extra=extra):
                    code, out, err = deployment.check(*extra, **replaced)
                    self.assertEqual(code != 0, label != "yes")
                    self.assertTrue(out or err)
                    self.assert_no_leak(
                        everything, out, err, json.dumps(deployment.argv), *deployment.overrides
                    )

    def test_capture_drops_everything_but_a_successful_output(self):
        canary = uuid.uuid4().hex
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            for script, expected in {
                f"printf '{canary}\\r\\n'": f"{canary}\r\n".encode(),
                f"echo {canary}; echo {canary} >&2; exit 1": None,
            }.items():
                self.assertEqual(doctor.capture_bytes(["sh", "-c", script]), expected)
            slow = ["sh", "-c", f"echo {canary}; exec sleep 5"]
            self.assertIsNone(doctor.capture_bytes(slow, timeout=0.3))
            self.assertIsNone(doctor.capture_bytes(["/nonexistent/docker"]))
        self.assertEqual(out.getvalue() + err.getvalue(), "")


class ComposeFileTests(unittest.TestCase):
    """The doctor's lists are the Compose file's."""

    @classmethod
    def setUpClass(cls):
        import yaml

        cls.compose = yaml.safe_load(COMPOSE.read_text())

    def test_every_environment_sourced_file_is_listed(self):
        sources = {
            name: (secret["environment"], "") for name, secret in self.compose["secrets"].items()
        }
        for name, config in self.compose["configs"].items():
            match = re.fullmatch(r"\$\{(\w+):-(.*)\}", config["content"])
            if match:
                sources[name] = (match.group(1), match.group(2))
        found = set()
        for service, definition in self.compose["services"].items():
            for secret in definition.get("secrets", ()):
                self.assertIsInstance(secret, str)
                variable, unset = sources[secret]
                found.add((service, variable, f"/run/secrets/{secret}", unset))
            for config in definition.get("configs", ()):
                if config["source"] in sources:
                    variable, unset = sources[config["source"]]
                    found.add((service, variable, config["target"], unset))
        self.assertEqual(found, set(doctor.MOUNTED_SECRETS))

    def test_every_secret_variable_of_the_controller_is_listed(self):
        environment = self.compose["services"]["controller"]["environment"]
        secret = re.compile(r"PASSWORD$|SECRET$|TOKEN$|PRIVATE_KEY$|_KEY$|KEY_DATA$|DATABASE_URL$")
        named = {name for name in environment if secret.search(name)}
        # Whole documents that can hold a credential.
        named |= {"NEST_CONFIG_TOML", "NEST_PLATFORMS_ENV"}
        self.assertEqual(named, set(doctor.ENVIRONMENT_SECRETS))

    @unittest.skipUnless(compose_available(), "needs the docker compose CLI")
    def test_compose_itself_gives_the_values_and_its_errors_are_not_shown(self):
        """The real Compose reads the file: escapes, `$` and quotes come back as the
        container gets them, and only the enabled services are listed."""
        with tempfile.TemporaryDirectory() as directory:
            shutil.copy(COMPOSE, Path(directory) / "compose.dokploy.yaml")
            env_file = Path(directory) / ".env"
            token, password = uuid.uuid4().hex, uuid.uuid4().hex
            env_file.write_text(
                f'NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN="{token}\\\\n\\$x\\"q$$"\n'
                f"NEST_DATABASE_PASSWORD='{password}$HOME'\n"
                "NEST_TAILSCALE_AUTHKEY=\n"
                "COMPOSE_PROFILES=public-grpc-acme\n"
            )
            shell = {"NEST_DATABASE_PASSWORD": "from the shell"}
            found = doctor.configured_secrets(str(env_file), "nest", shell, doctor.capture_bytes)
            self.assertIsNotNone(found)
            services, values = found
            self.assertIn("grpc-certificates", services)
            self.assertNotIn("postgres", services)
            self.assertTrue(
                values["NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN"].startswith(f'{token}\\n$x"q')
            )
            self.assertEqual(values["NEST_DATABASE_PASSWORD"], f"{password}$HOME")
            self.assertEqual(values["NEST_TAILSCALE_AUTHKEY"], "")
            # Compose quotes a line it cannot parse; neither command repeats it.
            for broken in (f'BAD {token}"\nX=1\n', f'NEST_X="{token}\nX=1\n'):
                env_file.write_text(broken)
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = doctor.main(["secrets-runtime", "--env-file", str(env_file)], environ={})
                self.assertEqual(code, 1)
                check = doctor.compose_config_check(
                    {}, "main", str(env_file), "nest", doctor.Docker(), True, {}
                )
                self.assertEqual(check.status, "FAIL")
                self.assertRegex(check.detail, r"cannot read the env file at line \d+")
                self.assertNotIn(token[:6], out.getvalue() + err.getvalue() + check.detail)


if __name__ == "__main__":
    unittest.main()
