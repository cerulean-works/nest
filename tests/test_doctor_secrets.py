"""`nest-deploy-doctor.py secrets-runtime` (#494): the running containers have the
configured secrets, said with yes or no only. Every value here is generated and fake.
Real containers are covered by tests/smoke_deploy_hardening.sh."""

import base64
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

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


STATUSES = ("PASS ", "FAIL ", "SKIP ")


class Deployment:
    """A deployment whose containers have `mounted` while `.env` says `configured`."""

    def __init__(
        self,
        configured,
        mounted,
        stopped=(),
        disabled=(),
        unreadable=(),
        absent=(),
        oneoff=None,
    ):
        self.configured, self.mounted = configured, mounted
        self.stopped, self.disabled = stopped, disabled
        self.unreadable, self.absent = unreadable, absent
        # Maps a service to the value of the `com.docker.compose.oneoff` label of a
        # second, running container of it, started by `docker compose run` before the
        # secrets changed: it holds `old` and what the service had then.
        self.oneoff = oneoff or {}
        self.argv = []
        self.overrides = []
        self.rendering: bytes | None = json.dumps(
            {
                "x-nest-secrets": {k: v.replace("$", "$$") for k, v in configured.items()},
                "services": {name: {} for name in SERVICES if name not in disabled},
            }
        ).encode()

    def container(self, name):
        """`<service>-run` is the one-off container of `service`."""
        run = name.endswith("-run")
        service = name.removesuffix("-run")
        running = run or service not in self.stopped
        return {
            "Id": f"id-{name}",
            "Name": f"/nest-{service}-1",
            "State": {"Running": running, "Status": "running" if running else "exited"},
            "Config": {
                "Labels": {
                    "com.docker.compose.service": service,
                    **({"com.docker.compose.oneoff": self.oneoff[service]} if run else {}),
                },
                "Env": [
                    f"{k}={'old' if run else ''}{self.mounted[k]}"
                    for k in doctor.ENVIRONMENT_SECRETS
                ]
                if service == "controller"
                else [],
            },
        }

    def capture(self, argv):
        output = self.output(argv)
        return doctor.Captured(output, "" if output is not None else "exit code 1")

    def output(self, argv):
        self.argv.append(list(argv))
        if argv[:2] == ["docker", "ps"]:
            service = next(a.rsplit("=", 1)[1] for a in argv if "compose.service=" in a)
            ids = [f"id-{service}"] + ([f"id-{service}-run"] if service in self.oneoff else [])
            return "".join(f"{key}\n" for key in ids).encode()
        if argv[:3] == ["docker", "container", "inspect"]:
            found = [self.container(key.removeprefix("id-")) for key in argv[3:]]
            return json.dumps(found).encode()
        if "compose" in argv:
            files = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
            self.overrides.append(Path(files[-1]).read_text())
            return self.rendering
        if argv[:2] == ["docker", "exec"] and argv[3:6] == ["test", "!", "-e"]:
            absent = {MOUNTED[name] for name in self.absent}
            return b"" if (argv[2].removeprefix("id-"), argv[6]) in absent else None
        assert argv[:2] == ["docker", "exec"] and argv[3] == "cat", argv
        for name, (service, target) in MOUNTED.items():
            if (argv[2].removesuffix("-run"), argv[4]) == (f"id-{service}", target):
                if argv[2].endswith("-run"):
                    return ("old" + self.mounted[name]).encode()
                return (
                    None
                    if name in (*self.unreadable, *self.absent)
                    else self.mounted[name].encode()
                )
        raise AssertionError(argv)

    def check(self, *extra, capture=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = doctor.main(
                ["secrets-runtime", "--project", "nest", "--env-file", "/srv/nest/.env", *extra],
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
        self.assertIn(f"{name}: not checked, docker exec failed: exit code 1", out)
        # A profile that is off is not a failure, and is not a yes.
        code, out, _ = Deployment(values, values, disabled=("grpc-certificates",)).check()
        self.assertEqual(code, 0)
        self.assertIn("SKIP secret_current: grpc-certificates is not in this deployment", out)
        self.assertNotIn(name, out)

    def test_containers_of_docker_compose_run_are_left_out(self):
        """#501: a container that `docker compose run` started (label oneoff=True) is
        not the service's, so it is not looked at: one that is still up from before a
        secret changed must not turn every secret into a "no"."""
        values = fakes("a")
        every = len(MOUNTED) + len(doctor.ENVIRONMENT_SECRETS)

        def old(label):
            return dict.fromkeys(SERVICES, label)

        # Counted on the printed lines, not on one line per subject: when the one-off
        # is checked too, every subject is printed twice.
        # The service's own container and an older one-off both run.
        code, out, _ = Deployment(values, values, oneoff=old("True")).check()
        self.assertEqual((code, len(out.splitlines())), (0, every), out)
        self.assertEqual(out.count(": yes"), every, out)
        self.assertNotIn("FAIL ", out)

        # Only the one-off runs: the service is not running, so nothing is checked.
        code, out, _ = Deployment(values, values, stopped=SERVICES, oneoff=old("True")).check()
        self.assertEqual(code, 1)
        self.assertEqual(len(out.splitlines()), len(SERVICES), out)
        self.assertEqual(out.count(": not checked, it is not running"), len(SERVICES))
        self.assertNotIn(": yes", out)
        self.assertNotIn(": no;", out)

        # Any other label value is a container of the service itself, and is checked:
        # the service's container says yes to every secret, the one-off no.
        code, out, _ = Deployment(values, values, oneoff=old("False")).check()
        self.assertEqual(code, 1)
        self.assertEqual(len(out.splitlines()), 2 * every, out)
        self.assertEqual((out.count(": yes"), out.count(": no;")), (every, every), out)

    def test_the_file_is_asked_to_be_absent_only_after_cat_failed_with_an_exit_code(self):
        """#501: `test ! -e` runs after `cat` exited with a code, which is how Compose
        v5 leaves an empty secret without a file. After `cat` did not answer, or
        could not be started, the secret is "not checked": the file is not asked."""
        name = "NEST_TAILSCALE_AUTHKEY"
        service, target = MOUNTED[name]
        same = {**fakes("a"), name: ""}
        failures = {
            "exit code 1": "SKIP",
            f"no answer in {doctor.SECRET_STEP_TIMEOUT:g} s": "FAIL",
            "it could not be started": "FAIL",
        }
        for failure, status in failures.items():
            with self.subTest(failure):
                deployment = Deployment(same, same, absent=(name,))

                def capture(argv, deployment=deployment, failure=failure):
                    if argv[:2] == ["docker", "exec"] and argv[3:5] == ["cat", target]:
                        return doctor.Captured(None, failure)
                    return deployment.capture(argv)

                code, out, _ = deployment.check(capture=capture)
                probes = [a for a in deployment.argv if a[3:6] == ["test", "!", "-e"]]
                self.assertEqual(code, status != "SKIP", out)
                self.assertRegex(
                    out, rf"{status} secret_current: {service} has the configured {name}: .+"
                )
                if status == "SKIP":
                    self.assertIn("not set, there or here", out)
                    self.assertEqual(len(probes), 1)
                else:
                    self.assertIn(f"not checked, docker exec failed: {failure}", out)
                    self.assertEqual(probes, [])

    def test_an_unreadable_compose_answer_keeps_the_hint_and_warning(self):
        values = fakes("a")
        deployment = Deployment(values, values)
        deployment.rendering = f"not json {values[NAMES[0]]}".encode()
        code, out, err = deployment.check()
        self.assertEqual((code, err), (1, ""))
        self.assertIn(
            "FAIL secret_current: not checked, docker compose config failed: unusable answer",
            out,
        )
        self.assertNotIn("unexpected answer", out)
        self.assertIn("the output can quote the env file and must not be shared", out)
        self.assertIn("run it by hand to see why: ", out)
        self.assertIn("docker compose -p nest", out)
        self.assertNotIn("exit code", out)
        self.assertNotIn("unexpected error or answer", out)
        self.assert_no_leak(values.values(), out, err)

    def test_inspect_missing_failure_and_unusable_are_classified_without_leaking(self):
        """#501 round 4: a batch with two objects and one gone stops with the safe
        failure (never an empty list), and a failed or unusable answer is reported
        safely, with the step, exit code (or none) and safe command."""
        canary = "inspect-secret-canary-5a91"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / "docker"
            program.write_text(
                f"""#!/bin/sh
if [ "$1" = ps ]; then
    echo "id-x id-y"
    exit 0
fi
if [ "$1" = container ] && [ "$2" = inspect ]; then
    case "$FAKE_MODE" in
    missing)
        echo '[{{"Id":"id-x","Config":{{"Env":[],"Labels":{{}}}}}}]'
        echo "Error response from daemon: No such container: id-y" >&2
        exit 1
        ;;
    unreachable)
        echo "{canary}"
        echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running? {canary}" >&2
        echo "{canary}" >&2
        exit 1
        ;;
    unusable)
        echo "not json {canary}"
        exit 0
        ;;
    esac
fi
exit 1
"""
            )
            program.chmod(0o755)
            path = f"{root}:/usr/bin:/bin"
            hints = "run it by hand to see why: docker container inspect id-x id-y >/dev/null"

            with mock.patch.dict(os.environ, {"PATH": path, "FAKE_MODE": "missing"}):
                with self.assertRaises(doctor.SecretStepError) as caught:
                    doctor.secret_containers("nest", "controller", doctor.capture_bytes)
                message = str(caught.exception)
                self.assertIn("docker container inspect failed: exit code 1", message)
                self.assertIn(hints, message)
                self.assertNotIn("No such container", message)
                self.assertNotIn(canary, message)

            with mock.patch.dict(os.environ, {"PATH": path, "FAKE_MODE": "unreachable"}):
                with self.assertRaises(doctor.SecretStepError) as caught:
                    doctor.secret_containers("nest", "controller", doctor.capture_bytes)
                message = str(caught.exception)
                self.assertIn("docker container inspect failed: exit code 1", message)
                self.assertIn(hints, message)
                self.assertNotIn(canary, message)
                self.assertNotIn("Cannot connect", message)

            with mock.patch.dict(os.environ, {"PATH": path, "FAKE_MODE": "unusable"}):
                with self.assertRaises(doctor.SecretStepError) as caught:
                    doctor.secret_containers("nest", "controller", doctor.capture_bytes)
                message = str(caught.exception)
                self.assertIn("docker container inspect failed: unusable answer", message)
                self.assertNotIn("unexpected answer", message)
                self.assertIn(hints, message)
                self.assertNotIn("exit code", message)
                self.assertNotIn(canary, message)
                self.assertNotIn("not json", message)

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
                self.assertRegex(
                    out, r"\AFAIL secret_current: not checked, docker compose config failed: .*\n\Z"
                )
                self.assert_no_leak(values.values(), out, err)

    def test_no_path_shows_a_value(self):
        """Every outcome, in text and JSON: no secret, prefix, base64 or hex of one in
        stdout, stderr, any argument, or the override file."""
        old, new = fakes("old"), fakes("new")
        everything = [*old.values(), *new.values(), "shell-value-that-must-not-appear"]

        shown = f"failed: {NAMES[0]}={old[NAMES[0]]}"

        def answering(step, answer):
            """The deployment, but `step` gives `answer` or raises it."""
            deployment = Deployment(new, old)

            def capture(argv):
                if step not in argv:
                    return deployment.capture(argv)
                if isinstance(answer, Exception):
                    raise answer
                return doctor.Captured(answer)

            return deployment, {"capture": capture}

        deployments = {
            f"{step}: {label}": answering(step, answer)
            for step in ("config", "ps", "inspect", "exec")
            for label, answer in {
                "unexpected error": RuntimeError(shown),
                "Docker error": doctor.DockerError(shown),
                "not JSON": f'[{{"Env": "{shown}'.encode(),
                "odd shape": json.dumps([shown]).encode(),
                "not text": b"\xff" + shown.encode(),
            }.items()
            # Any text of a successful `docker ps` is a list of container IDs.
            if step != "ps" or label not in ("not JSON", "odd shape")
        }
        deployments |= {
            "yes": (Deployment(new, new), {}),
            "no": (Deployment(new, old), {}),
            "stopped": (Deployment(new, old, stopped=SERVICES), {}),
            "unreadable": (Deployment(new, old, unreadable=tuple(MOUNTED)), {}),
            "disabled": (Deployment(new, old, disabled=("postgres",)), {}),
        }
        for label, (deployment, replaced) in deployments.items():
            for extra in ((), ("--json",)):
                with self.subTest(label, extra=extra):
                    code, out, err = deployment.check(*extra, **replaced)
                    self.assertEqual(code != 0, label != "yes")
                    self.assertEqual(err, "")
                    for line in out.splitlines():
                        self.assertTrue(json.loads(line) if extra else line.startswith(STATUSES))
                    self.assert_no_leak(
                        everything, out, err, json.dumps(deployment.argv), *deployment.overrides
                    )

    def test_a_missing_or_repeated_variable_is_not_checked(self):
        """Not "not set", also when the configured value is empty."""
        name = "NEST_SMTP_PASSWORD"
        for value in ("", "fake-value"):
            values = {**fakes("a"), name: value}
            for label, change in {
                "missing": lambda entries: [e for e in entries if not e.startswith(f"{name}=")],
                "repeated": lambda entries, value=value: [*entries, f"{name}={value}"],
            }.items():
                with self.subTest(label, value=value):
                    deployment = Deployment(values, values)
                    inspected = deployment.container

                    def container(service, inspected=inspected, change=change):
                        found = inspected(service)
                        found["Config"]["Env"] = change(found["Config"]["Env"])
                        return found

                    with mock.patch.object(deployment, "container", container):
                        code, out, _ = deployment.check()
                    self.assertEqual(code, 1, out)
                    line = f"FAIL secret_current: controller has the configured {name}: not checked"
                    self.assertIn(line, out)
                    self.assertEqual(out.count("FAIL"), 1, out)

    def test_an_interrupt_is_not_swallowed(self):
        def interrupted(argv):
            raise KeyboardInterrupt

        values = fakes("a")
        with self.assertRaises(KeyboardInterrupt):
            Deployment(values, values).check(capture=interrupted)

    def test_a_failing_docker_program_is_named_by_step_exit_code_and_command_only(self):
        """The real command with a `docker` on PATH that writes a canary to stdout and
        stderr and fails, or does not answer, at each step in turn."""
        canary = uuid.uuid4().hex
        values = {name: f"{canary}-{name}" for name in NAMES}
        deployment = Deployment(values, values)
        service, target = MOUNTED["NEST_TAILSCALE_AUTHKEY"]
        steps = {
            "compose": "docker compose config",
            "ps": "docker ps",
            "inspect": "docker container inspect",
            "exec": "docker exec",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("")
            answers = {
                "compose": deployment.rendering,
                "inspect": json.dumps([deployment.container("controller")]).encode(),
            }
            for name, answer in answers.items():
                (root / name).write_bytes(answer or b"")
            program = root / "docker"
            program.write_text(
                f"""#!/bin/sh
step=$1
[ "$1" = container ] && step=inspect
hit=$step
[ "$step" = exec ] && [ "$3 $4" != "cat {target}" ] && [ "$3" != test ] && hit=other
if [ "$hit" = "$FAKE_STEP" ]; then
    echo {canary}
    echo {canary} >&2
    [ "$FAKE_CODE" = hang ] && exec sleep 60
    exit "$FAKE_CODE"
fi
case $step in
compose | inspect) cat "{root}/$step" ;;
ps) echo id-x ;;
exec) echo {canary} ;;
esac
"""
            )
            program.chmod(0o755)

            def run(step, code, extra, path):
                out, err = io.StringIO(), io.StringIO()
                fake = {"PATH": path, "FAKE_STEP": step, "FAKE_CODE": code}

                def is_target(argv):
                    words = [str(word) for word in argv]
                    if "docker" not in words:
                        return False
                    args = words[words.index("docker") + 1 :]
                    if step == "compose":
                        return args[:1] == ["compose"]
                    if step == "ps":
                        return args[:1] == ["ps"]
                    if step == "inspect":
                        return args[:2] == ["container", "inspect"]
                    if step == "exec":
                        return args[:1] == ["exec"] and (
                            args[2:4] == ["cat", target] or args[2:3] == ["test"]
                        )
                    return False

                def capture(argv):
                    if code == "hang" and is_target(argv):
                        with mock.patch.object(doctor, "SECRET_STEP_TIMEOUT", 1.0):
                            return doctor.capture_bytes(argv)
                    return doctor.capture_bytes(argv)

                kwargs = {"capture": capture} if code == "hang" else {}
                with (
                    mock.patch.dict("os.environ", fake),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    result = doctor.main(
                        ["secrets-runtime", "--env-file", f"{root}/.env", *extra],
                        **kwargs,
                    )
                self.assertEqual((result, err.getvalue()), (1, ""))
                self.assertNotIn(canary[:6], out.getvalue())
                return out.getvalue()

            path = f"{root}:/usr/bin:/bin"
            for extra in ((), ("--json",)):
                for step, name in steps.items():
                    for code, reason in {"37": "exit code 37", "hang": "no answer in 1 s"}.items():
                        with self.subTest(step, code=code, extra=extra):
                            out = run(step, code, extra, path)
                            self.assertIn(f"{name} failed: {reason}", out)
                            self.assertIn("run it by hand to see why: ", out)
                            self.assertNotIn(canary[:6], out)
                            if step == "compose":
                                self.assertIn(
                                    "the output can quote the env file and must not be shared", out
                                )
                            elif step == "exec":
                                self.assertIn(f"{service} has the configured", out)
                                self.assertIn("cat ", out)
                                self.assertIn(">/dev/null", out)
                            else:
                                self.assertEqual(len(out.splitlines()), 1, out)
                                self.assertIn(">/dev/null", out)
                with self.subTest("not executable", extra=extra):
                    program.chmod(0o644)
                    # A PATH with `env` and no other `docker`.
                    if not (root / "env").exists():
                        (root / "env").symlink_to(shutil.which("env") or "/usr/bin/env")
                    out = run("none", "0", extra, str(root))
                    self.assertIn("docker compose config failed: it could not be started", out)
                    program.chmod(0o755)

    def test_capture_drops_everything_but_a_successful_output(self):
        canary = uuid.uuid4().hex
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            for script, expected in {
                f"printf '{canary}\\r\\n'": doctor.Captured(f"{canary}\r\n".encode()),
                f"echo {canary}; echo {canary} >&2; exit 3": doctor.Captured(None, "exit code 3"),
            }.items():
                self.assertEqual(doctor.capture_bytes(["sh", "-c", script]), expected)
            slow = ["sh", "-c", f"echo {canary}; exec sleep 5"]
            with mock.patch.object(doctor, "SECRET_STEP_TIMEOUT", 0.3):
                self.assertEqual(
                    doctor.capture_bytes(slow), doctor.Captured(None, "no answer in 0.3 s")
                )
            missing = doctor.Captured(None, "it could not be started")
            for argv in (["/nonexistent/docker"], ["env", "/nonexistent/docker"]):
                self.assertEqual(doctor.capture_bytes(argv), missing)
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
            services, values = doctor.configured_secrets(
                str(env_file), "nest", shell, doctor.capture_bytes
            )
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
                self.assertRegex(
                    check.detail, rf"cannot read {re.escape(str(env_file))} at line \d+"
                )
                self.assertNotIn("run it by hand", check.detail)
                self.assertNotIn(token[:6], out.getvalue() + err.getvalue() + check.detail)
                self.assertIn(
                    "the output can quote the env file and must not be shared", out.getvalue()
                )
                # Compose prints the absolute path even with --env-file .env.
                with chdir(directory):
                    relative = doctor.compose_config_check(
                        {}, "main", ".env", "nest", doctor.Docker(), True, {}
                    )
                self.assertEqual(relative.status, "FAIL")
                self.assertRegex(relative.detail, r"cannot read \.env at line [0-9]+")
                self.assertNotIn("run it by hand", relative.detail)
                self.assertNotIn(token[:6], relative.detail)

    def test_hint_keeps_a_path_and_project_name_with_shell_characters(self):
        tricky = "secrets ;$'\"quoted"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / tricky
            root.mkdir()
            shutil.copy(COMPOSE, root / "compose.dokploy.yaml")
            env_file = root / ".env"
            env_file.write_text("")
            project = "proj ;$'\"quoted"
            out = io.StringIO()
            with redirect_stdout(out):
                code = doctor.main(
                    ["secrets-runtime", "--project", project, "--env-file", str(env_file)],
                    environ={},
                    capture=lambda argv: doctor.Captured(None, "exit code 1"),
                )
            self.assertEqual(code, 1)
            text = out.getvalue()
            marker = "run it by hand to see why: "
            self.assertIn(marker, text)
            hint = text.split(marker, 1)[1].split("; run preflight", 1)[0].strip()
            with tempfile.TemporaryDirectory() as bin_dir:
                program = Path(bin_dir) / "docker"
                program.write_text('#!/bin/sh\nfor arg in "$@"; do printf \'%s\\n\' "$arg"; done\n')
                program.chmod(0o755)
                done = subprocess.run(
                    hint,
                    shell=True,
                    executable="/bin/sh",
                    env={**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"},
                    capture_output=True,
                    text=True,
                    check=False,
                )
        self.assertEqual(done.returncode, 0, done.stderr)
        args = done.stdout.splitlines()
        self.assertEqual(args[args.index("-p") + 1], project)
        self.assertEqual(args[args.index("--env-file") + 1], str(env_file))
        self.assertEqual(args[args.index("-f") + 1], str(root / "compose.dokploy.yaml"))
        self.assertNotIn("--profile", args)
        self.assertEqual(args[-2:], ["config", "--quiet"])

    @unittest.skipUnless(compose_available(), "needs the docker compose CLI")
    def test_real_compose_hint_matches_the_doctor_call_without_a_range(self):
        """The hint printed after a failed secrets-runtime Compose call is the
        call that failed: with no NEST_GRPC_ORIGIN_IP_RANGE in the env file, both
        exit as the doctor call did, and a shell-only range is unset by both."""
        with tempfile.TemporaryDirectory() as directory:
            shutil.copy(COMPOSE, Path(directory) / "compose.dokploy.yaml")
            env_file = Path(directory) / ".env"
            cases = (
                ("no profiles", "", None, 0),
                ("no profiles with a shell-only range", "", "10.253.250.8/29", 0),
                ("public-grpc without a range", "COMPOSE_PROFILES=public-grpc\n", None, 1),
                (
                    "public-grpc with a shell-only range",
                    "COMPOSE_PROFILES=public-grpc\n",
                    "10.253.250.8/29",
                    1,
                ),
            )
            for label, env_text, shell_range, expected in cases:
                with self.subTest(label):
                    env_file.write_text(env_text)
                    environ = (
                        {} if shell_range is None else {"NEST_GRPC_ORIGIN_IP_RANGE": shell_range}
                    )
                    with mock.patch.dict(os.environ, environ, clear=False):
                        if shell_range is None:
                            os.environ.pop("NEST_GRPC_ORIGIN_IP_RANGE", None)
                        real_codes = []

                        def capture(argv, real_codes=real_codes):
                            real = doctor.run_command(argv)
                            real_codes.append(real.returncode)
                            # Make the doctor report the call as failed so it prints
                            # the same hint a failed call prints.
                            return doctor.Captured(None, "exit code 1")

                        out = io.StringIO()
                        with redirect_stdout(out):
                            code = doctor.main(
                                [
                                    "secrets-runtime",
                                    "--project",
                                    "nest",
                                    "--env-file",
                                    str(env_file),
                                ],
                                environ=environ,
                                capture=capture,
                            )
                        text = out.getvalue()
                        self.assertEqual(code, 1, text)
                        self.assertEqual(real_codes, [expected], text)
                        marker = "run it by hand to see why: "
                        self.assertIn(marker, text)
                        hint = text.split(marker, 1)[1].split("; run preflight", 1)[0].strip()
                        if shell_range is not None:
                            self.assertIn("env -u", hint)
                            self.assertIn("NEST_GRPC_ORIGIN_IP_RANGE", hint)
                        done = subprocess.run(
                            hint, shell=True, capture_output=True, text=True, check=False
                        )
                        self.assertEqual(done.returncode, real_codes[0], hint + "\n" + done.stderr)


if __name__ == "__main__":
    unittest.main()
