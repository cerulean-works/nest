"""Tests for scripts/nest-deploy-doctor.py and the Traefik passthrough renderer.

The doctor is checked against recorded `docker` answers (the states seen in the
2026-11-26 Dokploy incident and in tests/repro_migrate_stall.sh), and, when a Docker
daemon is available, against a real never-started container of a throwaway project.
"""

import contextlib
import importlib.util
import io
import ipaddress
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import ClassVar
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DOCTOR = ROOT / "scripts" / "nest-deploy-doctor.py"
RENDER = ROOT / "deploy" / "public-grpc" / "traefik" / "render.sh"

# Inside the Controller image only tests/ is present (and sometimes scripts/).
if not DOCTOR.is_file():
    raise unittest.SkipTest("requires the repository's scripts/")
CHECKOUT = (ROOT / "compose.dokploy.yaml").is_file() and RENDER.is_file()

spec = importlib.util.spec_from_file_location("nest_deploy_doctor", DOCTOR)
assert spec is not None and spec.loader is not None
doctor = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = doctor  # dataclasses look their module up
spec.loader.exec_module(doctor)

NEVER = "0001-01-01T00:00:00Z"


def container(
    name,
    status,
    *,
    project="nest",
    service="migrate",
    pid=0,
    exit_code=0,
    started=NEVER,
    finished=NEVER,
    created="2026-11-26T08:00:00Z",
    health=None,
):
    state = {
        "Status": status,
        "Pid": pid,
        "ExitCode": exit_code,
        "StartedAt": started,
        "FinishedAt": finished,
    }
    if health is not None:
        state["Health"] = {"Status": health}
    return {
        "Id": uuid.uuid4().hex + uuid.uuid4().hex,
        "Name": "/" + name,
        "Created": created,
        "State": state,
        "Config": {
            "Image": "nest-controller:local",
            "Labels": {
                "com.docker.compose.project": project,
                "com.docker.compose.service": service,
            },
        },
    }


def doctor_now_iso(offset):
    """A Docker timestamp `offset` seconds from now."""
    import datetime

    moment = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=offset)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def network(name, subnet, bridge=None):
    return {
        "Name": name,
        "Id": uuid.uuid4().hex,
        "IPAM": {"Config": [{"Subnet": subnet}] if subnet else []},
        "Options": {"com.docker.network.bridge.name": bridge} if bridge else {},
    }


class FakeDocker:
    """Answers the docker commands the doctor runs, and records them."""

    def __init__(
        self,
        containers=(),
        networks=(),
        routes=None,
        traefik=None,
        logs=None,
        volumes=(),
        labels=None,
        compose=None,
    ):
        self.containers = {c["Id"]: c for c in containers}
        # Image reference -> its labels, for `docker image inspect`.
        self.labels = labels or {}
        # The settings `docker compose config` renders, or None for no Compose.
        self.compose = compose
        self.compose_version = "5.8.1"
        self.volumes = set(volumes)
        # Container ID -> its full log text, or None when Docker cannot read it.
        self.logs = logs or {}
        self.networks = list(networks)
        self.routes = routes
        self.traefik = traefik
        self.calls = []

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        R = doctor.Result
        if argv[:3] == ["docker", "network", "ls"]:
            return R(0, "\n".join(n["Id"] for n in self.networks))
        if argv[:3] == ["docker", "network", "inspect"]:
            return R(0, json.dumps(self.networks))
        if argv[:2] == ["docker", "ps"]:
            labels = [argv[i + 1] for i, a in enumerate(argv) if a == "--filter"]
            wanted = dict(label.removeprefix("label=").split("=", 1) for label in labels)
            found = [
                c["Id"]
                for c in self.containers.values()
                if all(c["Config"]["Labels"].get(k) == v for k, v in wanted.items())
            ]
            return R(0, "\n".join(found))
        if argv[:3] == ["docker", "container", "inspect"]:
            found = []
            missing = []
            for key in argv[3:]:
                if key == "dokploy-traefik" and self.traefik is not None:
                    found.append(self.traefik)
                elif key in self.containers:
                    found.append(self.containers[key])
                else:
                    missing.append(key)
            if missing:
                error = f"Error response from daemon: No such container: {missing[0]}"
                return R(1, json.dumps(found), error)
            return R(0, json.dumps(found))
        if argv[:2] == ["docker", "logs"]:
            target = argv[-1]
            if target in self.logs:
                text = self.logs[target]
                if text is None:
                    return R(1, "", "Error response from daemon: can not get logs")
                return R(0, text, "")
            return R(0, "line 1\nline 2\nline 3\n")
        if argv[:2] == ["docker", "rm"]:
            target = self.containers.get(argv[-1])
            if target is None or target["State"]["Status"] == "running":
                return R(1, "", "cannot remove")
            del self.containers[argv[-1]]
            return R(0, argv[-1])
        if argv[:3] == ["docker", "volume", "inspect"]:
            found = argv[3] in self.volumes
            error = "" if found else f"Error response from daemon: volume {argv[3]} not found"
            return R(0 if found else 1, "[{}]" if found else "", error)
        if argv[:1] == ["ip"]:
            if self.routes is None:
                return R(1, "", "no ip")
            return R(0, json.dumps(self.routes))
        if argv == ["docker", "compose", "version", "--short"]:
            return R(0, f"{self.compose_version}\n")
        if "compose" in argv and "config" in argv:
            if self.compose is None:
                return R(1, "", "docker: 'compose' is not a docker command.")
            # Every service of the deploy file, on the image these settings give it.
            services = {
                name: {"image": (self.compose.get(variable) or default) if variable else default}
                for name, (variable, default) in doctor.compose_services(
                    (ROOT / "compose.dokploy.yaml").read_text()
                ).items()
            }
            return R(0, json.dumps({"x-nest-settings": self.compose, "services": services}))
        if argv[:3] == ["docker", "image", "inspect"] and argv[-1] in self.labels:
            return R(0, json.dumps(self.labels[argv[-1]]))
        if argv[:3] in (["docker", "image", "inspect"], ["docker", "buildx", "imagetools"]):
            # No image labels readable: image_revision has no evidence.
            return R(1, "", "Error: No such image")
        raise AssertionError(f"unexpected command {argv}")


# Digest references for every prebuilt image (#467), which preflight requires; a
# test that checks image pinning itself passes its own values.
PINNED_IMAGES = {
    "NEST_CONTROLLER_IMAGE": "ghcr.io/cerulean-works/nest-controller@sha256:" + "c" * 64,
    "NEST_POSTGRES_TLS_IMAGE": "ghcr.io/cerulean-works/nest-postgres-tls@sha256:" + "d" * 64,
    "NEST_GRPC_GATEWAY_IMAGE": "ghcr.io/cerulean-works/nest-grpc-gateway@sha256:" + "e" * 64,
    "NEST_GRPC_CERTIFICATES_IMAGE": "ghcr.io/cerulean-works/nest-grpc-certificates@sha256:"
    + "f" * 64,
}


def run(argv, fake, environ=None):
    out = io.StringIO()
    if argv and argv[0] == "preflight":
        environ = {**PINNED_IMAGES, **(environ or {})}
        # These tests have no checkout or image labels to verify: image_revision
        # and image_bundle are tested in tests/test_deploy_images.py, and fail
        # closed without this development escape.
        if "--allow-unpinned-images" not in argv:
            argv = [*argv, "--allow-unpinned-images"]
    with redirect_stdout(out):
        code = doctor.main(argv, docker=doctor.Docker(run=fake), environ=environ or {})
    return code, out.getvalue()


def incident_containers():
    """The 2026-11-26 state: the previous migrate run completed, and an interrupted
    recreate left its replacement Created under Compose's temporary name."""
    done = container(
        "nest-migrate-1",
        "exited",
        started="2026-11-25T10:00:01Z",
        created="2026-11-25T10:00:00Z",
    )
    stuck = container(done["Id"][:12] + "_nest-migrate-1", "created")
    return done, stuck


class MigrateStatusTests(unittest.TestCase):
    def test_incident_state_is_stuck_and_names_the_recovery(self):
        done, stuck = incident_containers()
        code, out = run(["migrate-status"], FakeDocker([done, stuck]))
        self.assertEqual(code, 3)
        self.assertIn("stuck-created", out)
        self.assertIn("replacement prefix", out)
        self.assertIn("recover-migrate --project nest", out)

    def test_completed_failed_running_and_missing(self):
        completed = container("nest-migrate-1", "exited", started="2026-11-26T08:00:01Z")
        self.assertEqual(run(["migrate-status"], FakeDocker([completed]))[0], 0)
        failed = container("nest-migrate-1", "exited", exit_code=1, started="2026-11-26T08:00:01Z")
        code, out = run(["migrate-status", "--logs", "2"], FakeDocker([failed]))
        self.assertEqual(code, 4)
        self.assertIn("the Controller will not start", out)
        self.assertIn("| line 3", out)
        self.assertNotIn("| line 1", out)
        running = container("nest-migrate-1", "running", pid=42, started="2026-11-26T08:00:01Z")
        self.assertEqual(run(["migrate-status"], FakeDocker([running]))[0], 5)
        self.assertEqual(run(["migrate-status"], FakeDocker([]))[0], 6)

    def test_logs_are_bounded(self):
        failed = container("nest-migrate-1", "exited", exit_code=1, started="2026-11-26T08:00:01Z")
        fake = FakeDocker([failed])
        run(["migrate-status", "--logs", "100000"], fake)
        logs = [c for c in fake.calls if c[:2] == ["docker", "logs"]]
        self.assertEqual(logs[0][3], str(doctor.MAX_LOG_LINES))

    def test_only_this_projects_migrate_containers_are_listed(self):
        other = container("other-migrate-1", "created", project="other")
        controller = container("nest-controller-1", "created", service="controller")
        code, out = run(["migrate-status", "--project", "nest"], FakeDocker([other, controller]))
        self.assertEqual(code, 6)
        self.assertNotIn("other-migrate-1", out)

    def test_a_missing_batch_object_stops_instead_of_looking_empty(self):
        done, stuck = incident_containers()
        canary = "migrate-batch-canary-6d4a"
        for label, containers in (("single", [stuck]), ("partial", [done, stuck])):
            with self.subTest(label):
                fake = FakeDocker(containers)
                original = fake.__call__
                ids = [c["Id"] for c in containers]

                has_done = done in containers

                def partly_missing(argv, fake=fake, ids=ids, original=original, has_done=has_done):
                    if (
                        list(argv[:3]) == ["docker", "container", "inspect"]
                        and list(argv[3:]) == ids
                    ):
                        fake.calls.append(list(argv))
                        found = [{**done, "Canary": canary}] if has_done else []
                        missing = stuck["Id"]
                        return doctor.Result(
                            1,
                            json.dumps(found),
                            f"Error response from daemon: No such container: {missing}",
                        )
                    return original(argv)

                out = io.StringIO()
                err = io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = doctor.main(
                        ["migrate-status"],
                        docker=doctor.Docker(run=partly_missing),
                        environ={},
                    )
                output, error = out.getvalue(), err.getvalue()
                self.assertEqual(code, 2, output + error)
                self.assertEqual(output, "")
                self.assertIn("docker container inspect failed: exit code 1", error)
                self.assertIn(
                    f"run it by hand to see why: docker container inspect "
                    f"{' '.join(ids)} >/dev/null",
                    error,
                )
                self.assertNotIn("no migrate container", output + error)
                self.assertNotIn("stuck-created", output + error)
                self.assertNotIn("No such container", output + error)
                self.assertNotIn(canary, output + error)

    def test_json_output(self):
        done, stuck = incident_containers()
        code, out = run(["migrate-status", "--json"], FakeDocker([done, stuck]))
        rows = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([r["state"] for r in rows], ["completed", "stuck-created"])
        self.assertTrue(rows[1]["replacement"])
        self.assertEqual(code, 3)

    def test_unreadable_logs_keep_the_report_and_exit_code(self):
        failed = container("nest-migrate-1", "exited", exit_code=3, started="2026-11-26T08:00:00Z")
        running = container("nest-migrate-1", "running", pid=42, started="2026-11-26T08:00:00Z")
        _, stuck = incident_containers()
        cases = {
            "failed": ([failed], 4, "failed"),
            "failed and stuck": ([failed, stuck], 3, "failed"),
            "running": ([running], 5, "running"),
        }
        for label, (containers, expected, state_name) in cases.items():
            for as_json in (False, True):
                with self.subTest(label=label, json=as_json):
                    fake = FakeDocker(containers, logs={containers[0]["Id"]: None})
                    argv = ["migrate-status", "--logs", "3"] + (["--json"] if as_json else [])
                    code, out = run(argv, fake)
                    self.assertEqual(code, expected, out)
                    expected_failure = (
                        "could not read the logs: docker logs failed: exit code 1; "
                        f"run it by hand to see why: docker logs --tail 0 "
                        f"{containers[0]['Id']} >/dev/null"
                    )
                    self.assertIn(expected_failure, out)
                    self.assertNotIn("Error response from daemon", out)
                    if as_json:
                        rows = [json.loads(line) for line in out.splitlines()]
                        row = next(r for r in rows if r["state"] == state_name)
                        self.assertIn(expected_failure, row["logs"])
                    else:
                        self.assertIn(state_name, out)
                        if expected == 3:
                            self.assertIn("Recover with:", out)

    def test_a_non_utf8_log_byte_is_replaced_and_the_report_kept(self):
        failed = container("nest-migrate-1", "exited", exit_code=3, started="2026-11-26T08:00:00Z")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / "docker"
            program.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                f"ps) printf '%s\\n' '{failed['Id']}' ;;\n"
                "container) cat <<'JSON'\n"
                f"{json.dumps([failed])}\n"
                "JSON\n"
                " ;;\n"
                "logs) printf 'before\\377after\\n' ;;\n"
                "esac\n"
            )
            program.chmod(0o755)
            out = io.StringIO()
            with (
                mock.patch.dict("os.environ", {"PATH": f"{root}:/usr/bin:/bin"}),
                redirect_stdout(out),
            ):
                code = doctor.main(["migrate-status", "--logs", "2"], environ={})
        text = out.getvalue()
        self.assertEqual(code, 4, text)
        self.assertIn(failed["Id"][:12], text)
        self.assertIn("before\ufffdafter", text)


class RecoverMigrateTests(unittest.TestCase):
    def test_dry_run_changes_nothing(self):
        done, stuck = incident_containers()
        fake = FakeDocker([done, stuck])
        code, out = run(["recover-migrate", "--settle", "0"], fake)
        self.assertEqual(code, 0)
        self.assertIn(f"would run: docker rm {stuck['Id'][:12]}", out)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "rm"]])
        self.assertEqual(len(fake.containers), 2)

    def test_apply_removes_only_the_never_started_container(self):
        done, stuck = incident_containers()
        running = container("nest-controller-1", "running", service="controller", pid=7)
        fake = FakeDocker([done, stuck, running])
        code, out = run(["recover-migrate", "--apply", "--settle", "0"], fake)
        self.assertEqual(code, 0)
        removals = [c for c in fake.calls if c[:2] == ["docker", "rm"]]
        # Never forced and never with volumes.
        self.assertEqual(removals, [["docker", "rm", stuck["Id"]]])
        self.assertEqual(set(fake.containers), {done["Id"], running["Id"]})
        self.assertIn("Deploy again", out)

    def test_a_failed_removal_suggests_status_and_recovery_not_a_raw_removal(self):
        done, stuck = incident_containers()
        canary = "remove-canary-91b2"
        fake = FakeDocker([done, stuck])
        original = fake.__call__

        def failing_docker(argv):
            if list(argv[:2]) == ["docker", "rm"]:
                fake.calls.append(list(argv))
                return doctor.Result(1, canary, f"Error: {canary}")
            return original(argv)

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = doctor.main(
                ["recover-migrate", "--apply", "--settle", "0"],
                docker=doctor.Docker(run=failing_docker),
                environ={},
            )
        output = out.getvalue()
        self.assertEqual(code, 2, output)
        self.assertIn("removing the stuck migrate container failed: exit code 1", output)
        self.assertIn("migrate-status", output)
        self.assertIn("recover-migrate", output)
        self.assertNotIn("docker rm", output)
        self.assertNotIn(canary, output)
        self.assertNotIn("Error:", output)

    def test_a_removal_that_times_out_suggests_status_and_recovery_not_a_raw_removal(self):
        done, stuck = incident_containers()
        fake = FakeDocker([done, stuck])
        original = fake.__call__

        def timing_out(argv):
            if list(argv[:2]) == ["docker", "rm"]:
                fake.calls.append(list(argv))
                raise doctor.DockerError("no answer in 30 s", reason="no answer in 30 s")
            return original(argv)

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = doctor.main(
                ["recover-migrate", "--apply", "--settle", "0"],
                docker=doctor.Docker(run=timing_out),
                environ={},
            )
        output = out.getvalue()
        self.assertEqual(code, 2, output)
        self.assertIn("removing the stuck migrate container failed: no answer in 30 s", output)
        self.assertIn("migrate-status", output)
        self.assertIn("recover-migrate", output)
        self.assertNotIn("docker rm", output)

    def test_a_failed_reread_stops_before_removal_with_status_advice(self):
        done, stuck = incident_containers()
        canary = "reread-canary-47c1"
        fake = FakeDocker([done, stuck])
        original = fake.__call__
        reread = ["docker", "container", "inspect", stuck["Id"]]

        def failing_reread(argv):
            if list(argv) == reread:
                fake.calls.append(list(argv))
                return doctor.Result(7, canary, f"Error: {canary}")
            return original(argv)

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = doctor.main(
                ["recover-migrate", "--apply", "--settle", "0"],
                docker=doctor.Docker(run=failing_reread),
                environ={},
            )
        output = out.getvalue()
        self.assertEqual(code, 2, output)
        self.assertIn(f"could not re-read {stuck['Name'].lstrip('/')} before removing it", output)
        self.assertIn("docker container inspect failed: exit code 7", output)
        self.assertIn(
            f"run it by hand to see why: docker container inspect {stuck['Id']} >/dev/null",
            output,
        )
        self.assertIn("run migrate-status, then recover-migrate again", output)
        self.assertNotIn("changed since it was listed", output)
        self.assertNotIn("Deploy again", output)
        self.assertNotIn("docker rm", output)
        self.assertNotIn(canary, output)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "rm"]])

    def test_a_gone_container_is_skipped_and_the_other_stuck_one_is_removed(self):
        done, stuck = incident_containers()
        other = container("nest-migrate-2", "created", created="2026-11-26T08:00:02Z")
        fake = FakeDocker([done, stuck, other])
        original = fake.__call__
        reread = ["docker", "container", "inspect", stuck["Id"]]

        def gone(argv):
            if list(argv) == reread:
                fake.calls.append(list(argv))
                fake.containers.pop(stuck["Id"], None)
            return original(argv)

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = doctor.main(
                ["recover-migrate", "--apply", "--settle", "0"],
                docker=doctor.Docker(run=gone),
                environ={},
            )
        output = out.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn(
            f"skipped {stuck['Name'].lstrip('/')}: it changed since it was listed", output
        )
        self.assertIn(f"removed {other['Name'].lstrip('/')}", output)
        self.assertIn("Deploy again", output)
        removals = [c for c in fake.calls if c[:2] == ["docker", "rm"]]
        self.assertEqual(removals, [["docker", "rm", other["Id"]]])
        self.assertNotIn(other["Id"], fake.containers)

    def test_an_unreadable_reread_leaves_that_one_and_removes_the_rest(self):
        done, stuck = incident_containers()
        other = container("nest-migrate-2", "created", created="2026-11-26T08:00:02Z")
        canary = "recover-failure-canary-c827"
        fake = FakeDocker([done, stuck, other])
        original = fake.__call__
        reread = ["docker", "container", "inspect", stuck["Id"]]

        def failing(argv):
            if list(argv) == reread:
                fake.calls.append(list(argv))
                return doctor.Result(
                    1,
                    canary,
                    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                    f"Is the docker daemon running? {canary}",
                )
            return original(argv)

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = doctor.main(
                ["recover-migrate", "--apply", "--settle", "0"],
                docker=doctor.Docker(run=failing),
                environ={},
            )
        output = out.getvalue()
        self.assertEqual(code, 2, output)
        self.assertIn(f"could not re-read {stuck['Name'].lstrip('/')} before removing it", output)
        self.assertIn("docker container inspect failed: exit code 1", output)
        self.assertIn(
            f"run it by hand to see why: docker container inspect {stuck['Id']} >/dev/null",
            output,
        )
        self.assertIn("run migrate-status, then recover-migrate again", output)
        self.assertIn(f"removed {other['Name'].lstrip('/')}", output)
        self.assertNotIn("Deploy again", output)
        self.assertNotIn(canary, output)
        self.assertNotIn("Cannot connect", output)
        removals = [c for c in fake.calls if c[:2] == ["docker", "rm"]]
        self.assertEqual(removals, [["docker", "rm", other["Id"]]])
        self.assertIn(stuck["Id"], fake.containers)
        self.assertNotIn(other["Id"], fake.containers)

    def test_a_reread_that_times_out_leaves_that_one_and_removes_the_rest(self):
        done, stuck = incident_containers()
        other = container("nest-migrate-2", "created", created="2026-11-26T08:00:02Z")
        fake = FakeDocker([done, stuck, other])
        original = fake.__call__
        reread = ["docker", "container", "inspect", stuck["Id"]]

        def timing_out(argv):
            if list(argv) == reread:
                fake.calls.append(list(argv))
                raise doctor.DockerError("no answer in 30 s", reason="no answer in 30 s")
            return original(argv)

        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = doctor.main(
                ["recover-migrate", "--apply", "--settle", "0"],
                docker=doctor.Docker(run=timing_out),
                environ={},
            )
        output = out.getvalue()
        self.assertEqual(code, 2, output)
        self.assertIn(f"could not re-read {stuck['Name'].lstrip('/')} before removing it", output)
        self.assertIn("no answer in 30 s", output)
        self.assertIn("run migrate-status, then recover-migrate again", output)
        self.assertIn(f"removed {other['Name'].lstrip('/')}", output)
        self.assertNotIn("Deploy again", output)
        removals = [c for c in fake.calls if c[:2] == ["docker", "rm"]]
        self.assertEqual(removals, [["docker", "rm", other["Id"]]])
        self.assertIn(stuck["Id"], fake.containers)
        self.assertNotIn(other["Id"], fake.containers)

    def test_a_reread_with_missing_wrong_or_changed_fields(self):
        done, stuck = incident_containers()
        base = json.loads(json.dumps(stuck))
        reread = ["docker", "container", "inspect", stuck["Id"]]

        def variant(mutate):
            answer = json.loads(json.dumps(base))
            mutate(answer)
            return answer

        def execute(answer):
            fake = FakeDocker([done, stuck])
            original = fake.__call__

            def run_docker(argv):
                if list(argv) == reread:
                    fake.calls.append(list(argv))
                    return doctor.Result(0, json.dumps([answer]))
                return original(argv)

            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = doctor.main(
                    ["recover-migrate", "--apply", "--settle", "0"],
                    docker=doctor.Docker(run=run_docker),
                    environ={},
                )
            return code, out.getvalue(), err.getvalue(), fake

        failed_cases = {
            "missing Id": variant(lambda r: r.pop("Id")),
            "wrong Id": variant(lambda r: r.update(Id="f" * 64)),
            "missing State": variant(lambda r: r.pop("State")),
            "missing Status": variant(lambda r: r["State"].pop("Status")),
            "missing Pid": variant(lambda r: r["State"].pop("Pid")),
            "missing StartedAt": variant(lambda r: r["State"].pop("StartedAt")),
            "wrong Pid type": variant(lambda r: r["State"].update(Pid="0")),
            "Pid: false": variant(lambda r: r["State"].update(Pid=False)),
            "empty StartedAt": variant(lambda r: r["State"].update(StartedAt="")),
            "missing Config": variant(lambda r: r.pop("Config")),
            "Config not an object": variant(lambda r: r.update(Config=[])),
            "missing Labels": variant(lambda r: r["Config"].pop("Labels")),
            "Labels not an object": variant(lambda r: r["Config"].update(Labels=[])),
            "missing Created": variant(lambda r: r.pop("Created")),
            "Created not text": variant(lambda r: r.update(Created=0)),
        }
        for case, answer in failed_cases.items():
            with self.subTest(case=case):
                code, output, error, fake = execute(answer)
                self.assertEqual(code, 2, output + error)
                self.assertIn(
                    f"could not re-read {stuck['Name'].lstrip('/')} before removing it",
                    error,
                )
                self.assertIn("unusable answer", error)
                self.assertIn("run migrate-status, then recover-migrate again", error)
                self.assertNotIn("changed since it was listed", output + error)
                self.assertNotIn("Deploy again", output)
                self.assertFalse([call for call in fake.calls if call[:2] == ["docker", "rm"]])
                self.assertIn(stuck["Id"], fake.containers)

        skipped_cases = {
            "changed Status": variant(lambda r: r["State"].update(Status="running")),
            "changed Pid": variant(lambda r: r["State"].update(Pid=7)),
            "changed StartedAt": variant(
                lambda r: r["State"].update(StartedAt="2026-11-26T09:00:00Z")
            ),
            "changed labels": variant(
                lambda r: r["Config"]["Labels"].update(
                    **{"com.docker.compose.service": "controller"}
                )
            ),
        }
        for case, answer in skipped_cases.items():
            with self.subTest(case=case):
                code, output, error, fake = execute(answer)
                self.assertEqual(code, 0, output + error)
                self.assertIn("changed since it was listed", output)
                self.assertNotIn("could not re-read", error)
                self.assertFalse([call for call in fake.calls if call[:2] == ["docker", "rm"]])
                self.assertIn(stuck["Id"], fake.containers)

    def test_a_vanished_migrate_batch_fails_instead_of_nothing_to_recover(self):
        _, stuck = incident_containers()
        fake = FakeDocker([stuck])
        original = fake.__call__

        def missing(argv):
            if list(argv) == ["docker", "container", "inspect", stuck["Id"]]:
                fake.calls.append(list(argv))
                return doctor.Result(
                    1,
                    "[]",
                    f"Error response from daemon: No such container: {stuck['Id']}",
                )
            return original(argv)

        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = doctor.main(
                ["recover-migrate", "--apply", "--settle", "0"],
                docker=doctor.Docker(run=missing),
                environ={},
            )
        output, error = out.getvalue(), err.getvalue()
        self.assertEqual(code, 2, output + error)
        self.assertIn("docker container inspect failed: exit code 1", error)
        self.assertIn(
            f"run it by hand to see why: docker container inspect {stuck['Id']} >/dev/null",
            error,
        )
        self.assertNotIn("nothing to recover", output)
        self.assertNotIn("removed", output)
        self.assertNotIn("Deploy again", output)
        self.assertNotIn("No such container", output + error)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "rm"]])
        self.assertIn(stuck["Id"], fake.containers)

    def test_a_partly_missing_postgres_batch_does_not_remove_a_waiting_migrate(self):
        old = container("nest-postgres-old", "exited", project="nest", service="postgres")
        current = container(
            "nest-postgres-1",
            "running",
            project="nest",
            service="postgres",
            pid=5,
            health="starting",
        )
        waiting = container("nest-migrate-1", "created")
        fake = FakeDocker([old, current, waiting])
        original = fake.__call__
        postgres_ids = [old["Id"], current["Id"]]

        def partly_missing(argv):
            if (
                list(argv[:3]) == ["docker", "container", "inspect"]
                and list(argv[3:]) == postgres_ids
            ):
                fake.calls.append(list(argv))
                return doctor.Result(
                    1,
                    json.dumps([current]),
                    f"Error response from daemon: No such container: {old['Id']}",
                )
            return original(argv)

        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = doctor.main(
                ["recover-migrate", "--apply", "--settle", "0"],
                docker=doctor.Docker(run=partly_missing),
                environ={},
            )
        output, error = out.getvalue(), err.getvalue()
        self.assertEqual(code, 2, output + error)
        self.assertIn("docker container inspect failed: exit code 1", error)
        self.assertIn(
            f"run it by hand to see why: docker container inspect "
            f"{old['Id']} {current['Id']} >/dev/null",
            error,
        )
        self.assertNotIn("removed", output)
        self.assertNotIn("Deploy again", output)
        self.assertNotIn("No such container", output + error)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "rm"]])
        self.assertIn(waiting["Id"], fake.containers)

    def test_apply_refuses_completed_failed_and_running_containers(self):
        for state in (
            container("nest-migrate-1", "exited", started="2026-11-26T08:00:01Z"),
            container("nest-migrate-1", "exited", exit_code=3, started="2026-11-26T08:00:01Z"),
            container("nest-migrate-1", "running", pid=9, started="2026-11-26T08:00:01Z"),
        ):
            fake = FakeDocker([state])
            _, out = run(["recover-migrate", "--apply", "--settle", "0"], fake)
            self.assertIn("nothing to recover", out)
            self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "rm"]])

    def test_apply_skips_a_container_that_started_since_it_was_listed(self):
        _, stuck = incident_containers()
        fake = FakeDocker([stuck])
        original = fake.__call__
        inspections = []

        def started_meanwhile(argv):
            if list(argv[:3]) == ["docker", "container", "inspect"]:
                inspections.append(argv)
                if len(inspections) == 2:  # the re-read just before acting
                    stuck["State"].update(
                        Status="running", Pid=11, StartedAt="2026-11-26T08:00:05Z"
                    )
            return original(argv)

        _, out = run(["recover-migrate", "--apply", "--settle", "0"], started_meanwhile)
        self.assertIn("changed since it was listed", out)
        self.assertIn(stuck["Id"], fake.containers)

    def test_never_removes_a_container_waiting_for_postgres(self):
        # A healthy deploy: Compose created migrate and waits for PostgreSQL's health
        # check before starting it, however long that takes.
        for health in ("starting", "unhealthy"):
            with self.subTest(health):
                waiting = container("nest-migrate-1", "created")
                postgres = container(
                    "nest-postgres-1", "running", service="postgres", pid=5, health=health
                )
                fake = FakeDocker([waiting, postgres])
                code, out = run(["migrate-status"], fake)
                self.assertEqual(code, 5, out)
                self.assertIn("waiting-dependency", out)
                self.assertIn(f"PostgreSQL is {health}", out)
                self.assertNotIn("Recover with", out)
                _, out = run(["recover-migrate", "--apply", "--settle", "0"], fake)
                self.assertIn("nothing to recover", out)
                self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "rm"]])

    def test_never_removes_a_recently_created_container(self):
        young = container("nest-migrate-1", "created", created=doctor_now_iso(-30))
        fake = FakeDocker([young])
        code, out = run(["migrate-status"], fake)
        self.assertEqual(code, 5)
        self.assertIn("pending", out)
        _, out = run(["recover-migrate", "--apply", "--settle", "0"], fake)
        self.assertIn("nothing to recover", out)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "rm"]])

    def test_stuck_once_postgres_is_healthy_and_the_container_is_old(self):
        _, stuck = incident_containers()
        postgres = container(
            "nest-postgres-1", "running", service="postgres", pid=5, health="healthy"
        )
        fake = FakeDocker([stuck, postgres])
        code, out = run(["migrate-status"], fake)
        self.assertEqual(code, 3, out)
        self.assertIn("PostgreSQL is healthy", out)
        code, _ = run(["recover-migrate", "--apply", "--settle", "0"], fake)
        self.assertEqual(code, 0)
        self.assertEqual(
            [c for c in fake.calls if c[:2] == ["docker", "rm"]], [["docker", "rm", stuck["Id"]]]
        )
        self.assertIn(postgres["Id"], fake.containers)

    def test_rechecks_after_settling_and_skips_a_container_postgres_released(self):
        _, stuck = incident_containers()
        postgres = container(
            "nest-postgres-1", "running", service="postgres", pid=5, health="healthy"
        )
        fake = FakeDocker([stuck, postgres])
        slept = []

        def settle(seconds):
            slept.append(seconds)
            stuck["State"].update(Status="running", Pid=12, StartedAt="2026-11-26T09:00:00Z")

        parsed = doctor.parser().parse_args(["recover-migrate", "--apply"])
        out = io.StringIO()
        with redirect_stdout(out):
            doctor.recover_migrate(parsed, doctor.Docker(run=fake), sleep=settle)
        self.assertEqual(slept, [doctor.DEFAULT_SETTLE])
        self.assertIn("changed since it was listed", out.getvalue())
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "rm"]])


# The wall clock the wait tests run at: the deploy (and the wait) starts here.
DEPLOY_START = "2026-11-26T09:00:00Z"


class WaitMigrateTests(unittest.TestCase):
    def wait(self, fake, timeout=30.0, stuck_after=10.0, extra=()):
        now = [0.0]
        start = doctor.parse_time(DEPLOY_START)

        def sleep(seconds):
            now[0] += seconds

        parsed = doctor.parser().parse_args(
            ["wait-migrate", "--timeout", str(timeout), "--stuck-after", str(stuck_after), *extra]
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = doctor.wait_migrate(
                parsed,
                doctor.Docker(run=fake),
                clock=lambda: now[0],
                sleep=sleep,
                wall=lambda: start + now[0],
            )
        return code, now[0], out.getvalue()

    def test_stuck_container_is_reported_after_the_bound(self):
        code, elapsed, out = self.wait(FakeDocker(incident_containers()))
        self.assertEqual(code, 3)
        self.assertGreaterEqual(elapsed, 10.0)
        self.assertLess(elapsed, 30.0)
        self.assertIn("stuck:", out)

    def test_completed_failed_and_timeout(self):
        after = {"started": "2026-11-26T09:00:01Z", "finished": "2026-11-26T09:00:02.5Z"}
        done = container("nest-migrate-1", "exited", **after)
        self.assertEqual(self.wait(FakeDocker([done]))[0], 0)
        failed = container("nest-migrate-1", "exited", exit_code=1, **after)
        self.assertEqual(self.wait(FakeDocker([failed]))[0], 4)
        running = container("nest-migrate-1", "running", pid=3, started="2026-11-26T08:00:01Z")
        code, elapsed, _ = self.wait(FakeDocker([running]), timeout=12)
        self.assertEqual(code, 5)
        self.assertGreaterEqual(elapsed, 12)
        code, _, _ = self.wait(FakeDocker([]), timeout=4)
        self.assertEqual(code, 5)

    def test_a_previous_deploys_result_does_not_count(self):
        before = {"started": "2026-11-25T10:00:01Z", "finished": "2026-11-25T10:00:02Z"}
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code):
                old = container("nest-migrate-1", "exited", exit_code=exit_code, **before)
                code, elapsed, out = self.wait(FakeDocker([old]), timeout=8)
                self.assertEqual(code, 5, out)
                self.assertGreaterEqual(elapsed, 8)
        # The same container started again by this deploy (Compose reuses an unchanged
        # one) counts once it finishes after the deploy started.
        old = container("nest-migrate-1", "exited", **before)
        fake = FakeDocker([old])
        original = fake.__call__
        polls = []

        def rerun(argv):
            if (
                list(argv[:2]) == ["docker", "ps"]
                and "com.docker.compose.service=migrate" in argv[-1]
            ):
                polls.append(argv)
                if len(polls) == 3:
                    old["State"].update(
                        StartedAt="2026-11-26T09:00:04Z", FinishedAt="2026-11-26T09:00:05Z"
                    )
            return original(argv)

        code, _, out = self.wait(rerun, timeout=60)
        self.assertEqual(code, 0, out)

    def test_since_names_the_deploy_start(self):
        result = {"started": "2026-11-26T08:59:30Z", "finished": "2026-11-26T08:59:40Z"}
        done = container("nest-migrate-1", "exited", **result)
        code, _, _ = self.wait(FakeDocker([done]), extra=("--since", "2026-11-26T08:59:00Z"))
        self.assertEqual(code, 0)
        code, _, _ = self.wait(FakeDocker([done]), timeout=4)
        self.assertEqual(code, 5)
        with self.assertRaises(ValueError):
            self.wait(FakeDocker([done]), extra=("--since", "yesterday"))

    def test_waiting_for_postgres_is_not_stuck(self):
        waiting = container("nest-migrate-1", "created")
        postgres = container(
            "nest-postgres-1", "running", service="postgres", pid=5, health="starting"
        )
        code, _, out = self.wait(FakeDocker([waiting, postgres]), timeout=120, stuck_after=10)
        self.assertEqual(code, 5, out)
        self.assertNotIn("stuck", out)

    def test_docker_timestamps(self):
        self.assertIsNone(doctor.parse_time(NEVER))
        self.assertIsNone(doctor.parse_time(""))
        nanos = doctor.parse_time("2026-11-26T09:30:08.027740823Z")
        self.assertAlmostEqual(
            nanos, doctor.parse_time("2026-11-26T09:30:08Z") + 0.0277408, places=5
        )
        self.assertEqual(
            doctor.parse_time("2026-11-26T10:30:08+01:00"),
            doctor.parse_time("2026-11-26T09:30:08Z"),
        )


class ConfigFileSettingsTests(unittest.TestCase):
    """The doctor resolves settings as the Controller does (#412): built-in default <
    configuration file < non-empty variable, through `nest.config_file`."""

    TOML = (
        '[grpc]\ntrusted_proxies = ["172.31.250.2"]\n'
        '[database]\nurl = "postgresql://nest@db.example/nest"\n'
        '[slurm]\nworkdir = "/work/nest"\naccount = "acct"\n'
    )

    def settings(self, environ):
        values, checks = doctor.settings(None, environ)
        return values, {c.name: c for c in checks}

    def test_env_only_is_unchanged(self):
        values, checks = self.settings({"NEST_GRPC_TRUSTED_PROXIES": "10.0.0.1"})
        self.assertEqual(values, {"NEST_GRPC_TRUSTED_PROXIES": "10.0.0.1"})
        self.assertEqual(checks, {})

    def test_file_only_supplies_the_moved_settings(self):
        values, checks = self.settings({"NEST_CONFIG_TOML": self.TOML})
        self.assertEqual(checks, {})
        self.assertEqual(values["NEST_GRPC_TRUSTED_PROXIES"], "172.31.250.2")
        self.assertEqual(values["NEST_DATABASE_URL"], "postgresql://nest@db.example/nest")
        self.assertEqual(values["NEST_SLURM_WORKDIR"], "/work/nest")

    def test_config_file_path_is_read_too(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nest.toml"
            path.write_text(self.TOML)
            values, _ = self.settings({"NEST_CONFIG_FILE": str(path)})
        self.assertEqual(values["NEST_SLURM_ACCOUNT"], "acct")

    def test_variable_overrides_the_file(self):
        values, _ = self.settings(
            {"NEST_CONFIG_TOML": self.TOML, "NEST_GRPC_TRUSTED_PROXIES": "10.0.0.1"}
        )
        self.assertEqual(values["NEST_GRPC_TRUSTED_PROXIES"], "10.0.0.1")
        self.assertEqual(values["NEST_SLURM_WORKDIR"], "/work/nest")

    def test_empty_variable_leaves_the_file_value(self):
        values, _ = self.settings({"NEST_CONFIG_TOML": self.TOML, "NEST_SLURM_WORKDIR": ""})
        self.assertEqual(values["NEST_SLURM_WORKDIR"], "/work/nest")

    def test_file_platform_joins_the_hpc_targets(self):
        toml = '[[platforms]]\nid = "a"\nlogin_nodes = "h1"\naccount = "x"\nworkdir = "/w/a"\n'
        values, _ = self.settings({"NEST_CONFIG_TOML": toml})
        self.assertEqual(doctor.hpc_targets(values), [("A", frozenset({"h1"}), "x", "/w/a")])

    def test_config_file_path_in_env_file_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / ".env"
            env.write_text("NEST_CONFIG_FILE=/srv/nest.toml\n")
            values, checks = doctor.settings(str(env), {})
        self.assertNotIn("NEST_CONFIG_FILE", values)
        self.assertEqual(checks[0].status, "FAIL")
        self.assertIn("NEST_CONFIG_TOML", checks[0].detail)

    def test_multiline_toml_in_env_file_hint(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / ".env"
            env.write_text("NEST_CONFIG_TOML=\"[grpc]\ntrusted_proxies = ['1.2.3.4']\"\n")
            _, checks = doctor.settings(str(env), {})
        self.assertEqual(checks[0].status, "FAIL")
        self.assertIn("single-quoted line", checks[0].detail)

    def test_platform_in_file_and_platforms_env_fails(self):
        toml = '[[platforms]]\nid = "a"\nworkdir = "/w/file"\n'
        _, checks = self.settings(
            {"NEST_CONFIG_TOML": toml, "NEST_PLATFORMS_ENV": "NEST_PLATFORM_A_WORKDIR=/w/env"}
        )
        self.assertEqual(checks["settings"].status, "FAIL")
        self.assertIn("NEST_PLATFORM_A_WORKDIR", checks["settings"].detail)

    def test_semantic_errors_fail_like_config_check(self):
        _, checks = self.settings({"NEST_CONFIG_TOML": '[slurm]\nworker_exclude = "gpu[04-01]"\n'})
        self.assertEqual(checks["settings"].status, "FAIL")
        self.assertIn("slurm.worker_exclude", checks["settings"].detail)

    def test_container_only_file_paths_are_not_failures(self):
        _, checks = self.settings(
            {
                "NEST_CONFIG_TOML": '[tls]\ncert_file = "/etc/nest/tls.crt"\nkey_file = "/etc/nest/tls.key"\n'
            }
        )
        self.assertNotIn("settings", checks)

    def test_variables_outside_the_checked_settings_count(self):
        """Review of #413: a secret and a redirect URL in the environment complete a
        Google sign-in that the file configures; no false FAIL."""
        toml = '[auth.google]\nclient_id = "id.apps.example"\n'
        env = {
            "NEST_CONFIG_TOML": toml,
            "NEST_GOOGLE_CLIENT_SECRET": "s3cret-not-printed",
            "NEST_GOOGLE_REDIRECT_URL": "https://nest.example.org/cb",
            "NEST_DATABASE_URL": "postgresql://nest@db.example/nest",
            "NEST_DATABASE_PASSWORD": "pw-not-printed",
        }
        _, checks = self.settings(env)
        self.assertNotIn("settings", checks, checks.get("settings"))
        del env["NEST_GOOGLE_CLIENT_SECRET"]
        _, checks = self.settings(env)
        self.assertEqual(checks["settings"].status, "FAIL")
        self.assertNotIn("s3cret", checks["settings"].detail)

    def test_variable_fixes_an_invalid_file_value(self):
        toml = '[slurm]\nworker_exclude = "gpu[04-01]"\n'
        _, checks = self.settings({"NEST_CONFIG_TOML": toml, "NEST_SLURM_WORKER_EXCLUDE": "gpu01"})
        self.assertNotIn("settings", checks)

    def test_invalid_override_of_a_valid_file_value_fails(self):
        toml = '[slurm]\nworker_exclude = "gpu01"\n'
        _, checks = self.settings(
            {"NEST_CONFIG_TOML": toml, "NEST_SLURM_WORKER_EXCLUDE": "gpu[04-01]"}
        )
        self.assertEqual(checks["settings"].status, "FAIL")
        self.assertIn("slurm.worker_exclude", checks["settings"].detail)
        self.assertNotIn("gpu[04-01]", checks["settings"].detail)

    def test_container_paths_without_a_file_suffix_are_not_failures(self):
        for toml in (
            '[ssh]\nknown_hosts = "/run/secrets/known_hosts"\n',
            (
                '[database]\nurl = "postgresql://nest@db.example/nest"\nsslmode = "verify-full"\n'
                'sslrootcert = "/run/secrets/ca"\nsslcert = "/run/secrets/c"\n'
                'sslkey = "/run/secrets/k"\n'
            ),
        ):
            with self.subTest(toml):
                _, checks = self.settings({"NEST_CONFIG_TOML": toml})
                self.assertNotIn("settings", checks, checks.get("settings"))

    def test_source_conflicts_and_pairing_with_a_file_path_still_fail(self):
        cases = {
            "inline and file": (
                '[tls]\ncert_file = "/etc/nest/a"\nkey_file = "/etc/nest/b"\n',
                {"NEST_TLS_CERT": "inline"},
            ),
            "unpaired": ('[tls]\ncert_file = "/etc/nest/a"\n', {}),
        }
        for label, (toml, env) in cases.items():
            with self.subTest(label):
                _, checks = self.settings({"NEST_CONFIG_TOML": toml, **env})
                self.assertEqual(checks["settings"].status, "FAIL")

    JSON_FILES = (
        '[slurm]\ngpu_types_file = "/run/gt.json"\nslurm_profiles_file = "/run/sp.json"\n',
        (
            '[[platforms]]\nid = "a"\nlogin_nodes = "h"\nworkdir = "/w"\n'
            'gpu_types_file = "/run/gt.json"\nslurm_profiles_file = "/run/sp.json"\n'
        ),
    )

    def test_json_content_file_paths_are_left_to_the_controller(self):
        for toml in self.JSON_FILES:
            with self.subTest(toml):
                _, checks = self.settings({"NEST_CONFIG_TOML": toml})
                self.assertNotIn("settings", checks, checks.get("settings"))

    def test_json_content_files_never_read_a_host_path(self):
        config = doctor._nest_config()
        for toml in self.JSON_FILES:
            with self.subTest(toml):
                with mock.patch.object(
                    config._Reader, "_file_text", autospec=True, return_value="{}"
                ) as read:
                    self.settings({"NEST_CONFIG_TOML": toml})
                paths = [call.args[2] for call in read.call_args_list]
                self.assertNotIn("/run/gt.json", paths)
                self.assertNotIn("/run/sp.json", paths)

    def test_json_content_file_and_inline_still_conflict(self):
        cases = (
            ('[slurm]\ngpu_types_file = "/run/gt.json"\n', {"NEST_SLURM_GPU_TYPES": "{}"}),
            (self.JSON_FILES[1], {"NEST_PLATFORM_A_GPU_TYPES": "{}"}),
        )
        for toml, env in cases:
            with self.subTest(toml):
                _, checks = self.settings({"NEST_CONFIG_TOML": toml, **env})
                self.assertEqual(checks["settings"].status, "FAIL")
                self.assertIn("Set only one of", checks["settings"].detail)

    def test_legacy_json_file_variable_beside_a_named_platform_fails(self):
        _, checks = self.settings(
            {
                "NEST_CONFIG_TOML": self.JSON_FILES[1],
                "NEST_SLURM_GPU_TYPES_FILE": "/run/secrets/gpu.json",
            }
        )
        self.assertEqual(checks["settings"].status, "FAIL")
        self.assertIn("NEST_SLURM_GPU_TYPES_FILE", checks["settings"].detail)

    def test_packed_duplicate_of_a_file_held_json_path_fails(self):
        _, checks = self.settings(
            {
                "NEST_CONFIG_TOML": self.JSON_FILES[1],
                "NEST_PLATFORMS_ENV": "NEST_PLATFORM_A_GPU_TYPES_FILE=/run/other.json",
            }
        )
        self.assertEqual(checks["settings"].status, "FAIL")
        self.assertIn("NEST_PLATFORM_A_GPU_TYPES_FILE", checks["settings"].detail)
        self.assertIn("both in NEST_PLATFORMS_ENV", checks["settings"].detail)

    def test_relative_json_paths_never_reach_the_host(self):
        legacy = (
            '[slurm]\\ngpu_types_file = "inventory.json"\\nslurm_profiles_file = "profiles.json"\\n'
        )
        named = (
            self.JSON_FILES[1]
            .replace("/run/gt.json", "inventory.json")
            .replace("/run/sp.json", "profiles.json")
        )
        packed = (
            "NEST_PLATFORMS=lab\\nNEST_PLATFORM_LAB_LOGIN_NODES=h\\nNEST_PLATFORM_LAB_WORKDIR=/w\\n"
            "NEST_PLATFORM_LAB_GPU_TYPES_FILE=inventory.json"
        )
        config = doctor._nest_config()
        for env in (
            {"NEST_CONFIG_TOML": legacy},
            {"NEST_CONFIG_TOML": named},
            {"NEST_CONFIG_TOML": "[grpc]\\nmax_workers = 8\\n", "NEST_PLATFORMS_ENV": packed},
        ):
            with self.subTest(env):
                with mock.patch.object(
                    config._Reader, "_file_text", autospec=True, return_value=""
                ) as read:
                    _, checks = self.settings(env)
                paths = [call.args[2] for call in read.call_args_list]
                self.assertFalse({"inventory.json", "profiles.json"} & set(paths))
                self.assertNotIn("settings", checks, checks.get("settings"))

    def test_packed_platform_paths_are_never_read_from_the_host(self):
        """A partial migration keeps the Platforms in NEST_PLATFORMS_ENV."""
        packed = (
            "NEST_PLATFORMS=lab\\nNEST_PLATFORM_LAB_LOGIN_NODES=h\\nNEST_PLATFORM_LAB_WORKDIR=/w\\n"
            "NEST_PLATFORM_LAB_GPU_TYPES_FILE=/run/secrets/inventory.json\\n"
            "NEST_PLATFORM_LAB_SSH_IDENTITY_FILE=/run/secrets/id"
        )
        config = doctor._nest_config()
        with mock.patch.object(
            config._Reader, "_file_text", autospec=True, return_value="x"
        ) as read:
            _, checks = self.settings(
                {"NEST_CONFIG_TOML": "[grpc]\\nmax_workers = 8\\n", "NEST_PLATFORMS_ENV": packed}
            )
        self.assertNotIn("settings", checks, checks.get("settings"))
        paths = [call.args[2] for call in read.call_args_list]
        self.assertNotIn("/run/secrets/inventory.json", paths)

    def test_whitespace_padded_credential_path_is_not_read(self):
        config = doctor._nest_config()
        with mock.patch.object(
            config._Reader, "_file_text", autospec=True, return_value="x"
        ) as read:
            self.settings(
                {
                    "NEST_CONFIG_TOML": '[database]\\nurl = "postgresql://nest@db.example/nest"\\n'
                    'password_file = " /etc/hostname"\\n'
                }
            )
        self.assertNotIn("/etc/hostname", [call.args[2] for call in read.call_args_list])

    def test_file_paths_are_never_opened_here(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pw"
            path.write_text("host-copy-not-printed\n")
            toml = (
                f'[database]\nurl = "postgresql://nest@db.example/nest"\npassword_file = "{path}"\n'
            )
            config = doctor._nest_config()
            with mock.patch.object(
                config._Reader, "_file_text", autospec=True, return_value="x"
            ) as read:
                _, checks = self.settings({"NEST_CONFIG_TOML": toml})
            paths = [call.args[2] for call in read.call_args_list]
            self.assertTrue(paths)
            self.assertNotIn(str(path), paths)
        self.assertNotIn("host-copy", str(checks))

    def test_duplicate_platform_forms_fail(self):
        toml = '[[platforms]]\nid = "a"\nworkdir = "/w/file"\n'
        for text in (
            "NEST_PLATFORMS=a",
            "export NEST_PLATFORM_A_WORKDIR = /w/env",
            "NEST_PLATFORM_A_WORKDIR=/w/env",
        ):
            with self.subTest(text):
                _, checks = self.settings({"NEST_CONFIG_TOML": toml, "NEST_PLATFORMS_ENV": text})
                self.assertEqual(checks["settings"].status, "FAIL")

    def test_invalid_file_fails_like_config_check(self):
        _, checks = self.settings({"NEST_CONFIG_TOML": "[grpc]\nbogus = 1\n"})
        self.assertEqual(checks["settings"].status, "FAIL")
        self.assertIn("bogus", checks["settings"].detail)

    def test_every_skip_names_file_key_and_variable(self):
        skip = doctor.service_execution_check({})
        self.assertEqual(skip.status, "SKIP")
        for text in ("NEST_SERVICE_EXECUTION", "service_execution", "NEST_WORKLOAD_OIDC_AUDIENCE"):
            self.assertIn(text, skip.detail)
        self.assertIn("slurm.account", doctor.setting_name("NEST_SLURM_ACCOUNT"))
        self.assertIn("[[platforms]]", doctor.setting_name("NEST_PLATFORMS_ENV"))

    def test_skip_names_file_key_and_variable(self):
        check = doctor.database_tls_check({}, set())
        self.assertEqual(check.status, "SKIP")
        self.assertIn("NEST_DATABASE_URL", check.detail)
        self.assertIn("database.url", check.detail)


class PreflightTests(unittest.TestCase):
    def preflight(self, environ, networks=(), routes=None, traefik=None, project="nest"):
        fake = FakeDocker(networks=networks, routes=routes, traefik=traefik)
        code, out = run(["preflight", "--project", project], fake, environ)
        self.assertFalse(
            [
                c
                for c in fake.calls
                if c[:2] in (["docker", "rm"], ["docker", "network"])
                and c[2] not in ("ls", "inspect")
            ],
            "preflight must not change anything",
        )
        return code, {line.split()[1].rstrip(":"): line for line in out.splitlines()}

    def test_incident_overlap_with_the_default_subnet_fails(self):
        code, checks = self.preflight(
            {}, networks=[network("bridge", "172.17.0.0/16"), network("app_x", "172.31.0.0/16")]
        )
        self.assertEqual(code, 1)
        self.assertTrue(checks["origin_subnet_free"].startswith("FAIL"))
        self.assertIn("app_x (172.31.0.0/16)", checks["origin_subnet_free"])

    def test_operator_override_passes_and_own_network_is_not_a_collision(self):
        env = {
            "NEST_GRPC_ORIGIN_SUBNET": "10.253.250.0/28",
            "NEST_GRPC_GATEWAY_ADDRESS": "10.253.250.2",
        }
        own = network("nest_grpc-origin", "10.253.250.0/28", bridge="br-own")
        routes = [
            {"dst": "default", "dev": "eth0"},
            {"dst": "10.253.250.0/28", "dev": "br-own"},
            {"dst": "172.31.0.0/16", "dev": "br-other"},
        ]
        code, checks = self.preflight(
            env, networks=[own, network("app_x", "172.31.0.0/16")], routes=routes
        )
        self.assertEqual(code, 0, checks)
        self.assertTrue(checks["origin_network"].startswith("PASS"))
        self.assertTrue(checks["origin_routes"].startswith("PASS"))
        self.assertTrue(checks["public_grpc"].startswith("SKIP"))

    def test_existing_origin_network_with_another_subnet_is_a_warning(self):
        env = {
            "NEST_GRPC_ORIGIN_SUBNET": "10.253.250.0/28",
            "NEST_GRPC_GATEWAY_ADDRESS": "10.253.250.2",
        }
        own = network("nest_grpc-origin", "10.253.0.0/16")
        code, checks = self.preflight(env, networks=[own])
        self.assertEqual(code, 0)
        self.assertIn("recreate", checks["origin_network"])

    def test_host_route_overlap_fails(self):
        env = {
            "NEST_GRPC_ORIGIN_SUBNET": "10.253.250.0/28",
            "NEST_GRPC_GATEWAY_ADDRESS": "10.253.250.2",
        }
        code, checks = self.preflight(env, routes=[{"dst": "10.253.0.0/16", "dev": "wg0"}])
        self.assertEqual(code, 1)
        self.assertIn("10.253.0.0/16 dev wg0", checks["origin_routes"])

    def test_missing_route_tool_is_skipped_not_passed(self):
        _, checks = self.preflight({})
        self.assertTrue(checks["origin_routes"].startswith("SKIP"))

    def test_invalid_subnets_and_gateway_addresses(self):
        cases = {
            "not a network": ({"NEST_GRPC_ORIGIN_SUBNET": "10.0.0.0/33"}, "origin_subnet"),
            "host bits set": ({"NEST_GRPC_ORIGIN_SUBNET": "10.9.9.9/28"}, "origin_subnet"),
            "too small": (
                {"NEST_GRPC_ORIGIN_SUBNET": "10.9.9.0/30", "NEST_GRPC_GATEWAY_ADDRESS": "10.9.9.2"},
                "origin_subnet",
            ),
            "outside": ({"NEST_GRPC_ORIGIN_SUBNET": "10.9.9.0/28"}, "gateway_address"),
            "bridge gateway": (
                {"NEST_GRPC_ORIGIN_SUBNET": "10.9.9.0/28", "NEST_GRPC_GATEWAY_ADDRESS": "10.9.9.1"},
                "gateway_address",
            ),
            "broadcast": (
                {
                    "NEST_GRPC_ORIGIN_SUBNET": "10.9.9.0/28",
                    "NEST_GRPC_GATEWAY_ADDRESS": "10.9.9.15",
                },
                "gateway_address",
            ),
        }
        for label, (env, check) in cases.items():
            with self.subTest(label):
                code, checks = self.preflight(env)
                self.assertEqual(code, 1)
                self.assertTrue(checks[check].startswith("FAIL"), checks)

    def gateway_env(self, **changes):
        env = {
            "COMPOSE_PROFILES": "local-db,migrate,public-grpc",
            "NEST_PUBLIC_PILOT": "true",
            "NEST_GRPC_ORIGIN_SUBNET": "10.253.250.0/28",
            "NEST_GRPC_ORIGIN_IP_RANGE": "10.253.250.8/29",
            "NEST_GRPC_GATEWAY_ADDRESS": "10.253.250.2",
            "NEST_GRPC_TRUSTED_PROXIES": "10.253.250.2/32",
            "NEST_GRPC_ALLOWED_PEERS": "10.253.250.0/28,172.18.0.0/16",
            "NEST_GRPC_EDGE_PROXY": "10.0.1.7/32",
        }
        env.update(changes)
        return env

    def traefik(self, image="traefik:v3.3.7", address="10.0.1.7"):
        return {
            "Config": {"Image": image},
            "NetworkSettings": {"Networks": {"dokploy-network": {"IPAddress": address}}},
        }

    def gateway_networks(self):
        return [network("nest_tailnet", "172.18.0.0/16"), network("dokploy-network", "10.0.1.0/24")]

    def test_consistent_gateway_settings_pass(self):
        code, checks = self.preflight(
            self.gateway_env(), networks=self.gateway_networks(), traefik=self.traefik()
        )
        self.assertEqual(code, 0, checks)
        for name in (
            "public_pilot",
            "trusted_proxies",
            "allowed_peers",
            "edge_proxy",
            "traefik_version",
        ):
            self.assertTrue(checks[name].startswith("PASS"), checks[name])
        self.assertIn("nest-grpc.yml", checks["traefik_version"])

    def test_unverified_images_fail_preflight_unless_the_development_escape(self):
        """Review of #469 (P2): image_revision and image_bundle fail closed. Without
        a checkout, labels or a recorded set, preflight exits non-zero."""
        environ = {**PINNED_IMAGES, **self.gateway_env()}
        out = io.StringIO()
        fake = FakeDocker(networks=self.gateway_networks(), traefik=self.traefik())
        with redirect_stdout(out):
            code = doctor.main(
                ["preflight", "--project", "nest"], docker=doctor.Docker(run=fake), environ=environ
            )
        checks = {line.split()[1].rstrip(":"): line for line in out.getvalue().splitlines()}
        self.assertEqual(code, 1, checks)
        self.assertTrue(checks["image_revision"].startswith("FAIL"), checks["image_revision"])
        self.assertTrue(checks["image_bundle"].startswith("FAIL"), checks["image_bundle"])
        self.assertIn("NEST_DEPLOY_CHANNEL", checks["image_revision"])
        # A Release deployment checked as Main exits non-zero too.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env_file = Path(tmp.name) / ".env"
        env_file.write_text("NEST_DEPLOY_CHANNEL='release'\n")
        out = io.StringIO()
        with redirect_stdout(out):
            code = doctor.main(
                [
                    "preflight",
                    "--project",
                    "nest",
                    "--channel",
                    "main",
                    "--env-file",
                    str(env_file),
                ],
                docker=doctor.Docker(
                    run=FakeDocker(networks=self.gateway_networks(), traefik=self.traefik())
                ),
                environ=environ,
            )
        self.assertEqual(code, 1)
        self.assertIn("--channel main disagrees with the deployment's", out.getvalue())
        code, checks = self.preflight(
            self.gateway_env(), networks=self.gateway_networks(), traefik=self.traefik()
        )
        self.assertEqual(code, 0, checks)
        self.assertTrue(checks["image_revision"].startswith("WARN"), checks["image_revision"])
        self.assertTrue(checks["image_bundle"].startswith("WARN"), checks["image_bundle"])

    @unittest.skipUnless(shutil.which("git"), "needs git for the checkout")
    @unittest.skipUnless(CHECKOUT, "requires the repository checkout")
    def test_the_channel_and_images_come_from_the_env_file_not_the_shell(self):
        """Review of #469 (P2, lkw50197 and wayne-cerulean): a real env file, main
        images at the checkout's commit with their recorded set. Preflight passes
        only when the file itself declares main and the reviewed digests; the
        shell never stands in for, or overrides, either."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        shutil.copy(ROOT / "compose.dokploy.yaml", repo / "compose.dokploy.yaml")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "one"], check=True)
        head = subprocess.run(
            [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        images = "".join(f"{k}='{v}'\n" for k, v in PINNED_IMAGES.items())
        record = repo / "nest-images-main.env"
        record.write_text("".join(f"{k}={v}\n" for k, v in PINNED_IMAGES.items()))
        labels = {
            image: {
                "org.opencontainers.image.revision": head,
                "works.cerulean.nest.channel": "main release",
            }
            for image in PINNED_IMAGES.values()
        }
        labels[PINNED_IMAGES["NEST_CONTROLLER_IMAGE"]]["works.cerulean.nest.channel"] = "main"
        env_file = repo / ".env"

        # What Compose renders for the approved file (stubbed; compose_config's own
        # tests run the real one where it is installed).
        rendered = {
            **PINNED_IMAGES,
            "NEST_POSTGRES_IMAGE": "",
            "NEST_TAILSCALE_IMAGE": "",
            "NEST_DEPLOY_CHANNEL": "main",
            "NEST_GRPC_ORIGIN_IP_RANGE": "10.253.250.8/29",
        }

        def preflight(
            declaration, shell="main", file_images=images, shell_images=None, compose=rendered
        ):
            env_file.write_text(declaration + file_images)
            out = io.StringIO()
            fake = FakeDocker(
                networks=self.gateway_networks(),
                traefik=self.traefik(),
                labels=labels,
                compose=compose,
            )
            environ = {**self.gateway_env()}
            if shell is not None:
                environ["NEST_DEPLOY_CHANNEL"] = shell
            environ.update(shell_images or {})
            with redirect_stdout(out):
                code = doctor.main(
                    [
                        "preflight",
                        "--project",
                        "nest",
                        "--env-file",
                        str(env_file),
                        "--images",
                        str(record),
                    ],
                    docker=doctor.Docker(run=fake),
                    environ=environ,
                )
            lines = {line.split()[1].rstrip(":"): line for line in out.getvalue().splitlines()}
            return code, lines

        for name, declaration in {
            "the file declares release": "NEST_DEPLOY_CHANNEL='release'\n",
            "the file declares no channel": "",
            "the file interpolates the channel": "NEST_DEPLOY_CHANNEL=${CHANNEL}\n",
        }.items():
            with self.subTest(name):
                code, lines = preflight(declaration)
                self.assertEqual(code, 1, lines)
                self.assertTrue(lines["image_revision"].startswith("FAIL"), lines)
        main = "NEST_DEPLOY_CHANNEL='main'\n"
        stale = "ghcr.io/cerulean-works/nest-stale@sha256:" + "0" * 63 + "1"
        image_cases = {
            "a stale file, the reviewed digests in the shell": (
                "".join(f"{k}='{stale}'\n" for k in PINNED_IMAGES),
                PINNED_IMAGES,
            ),
            "an image only in the shell": (
                "".join(
                    f"{k}='{v}'\n" for k, v in PINNED_IMAGES.items() if k != "NEST_CONTROLLER_IMAGE"
                ),
                {"NEST_CONTROLLER_IMAGE": PINNED_IMAGES["NEST_CONTROLLER_IMAGE"]},
            ),
            "an upstream image only in the shell": (
                images,
                {"NEST_TAILSCALE_IMAGE": "tailscale/tailscale@sha256:" + "a" * 64},
            ),
            **{f"the shell changes {name}": (images, {name: stale}) for name in PINNED_IMAGES},
            **{f"the shell empties {name}": (images, {name: ""}) for name in PINNED_IMAGES},
        }
        for name, (file_images, shell_images) in image_cases.items():
            with self.subTest(name):
                code, lines = preflight(main, file_images=file_images, shell_images=shell_images)
                self.assertEqual(code, 1, lines)
                self.assertTrue(lines["image_source"].startswith("FAIL"), lines["image_source"])
        # Commander ruling on #469 (issuecomment-7903862901): what Compose would
        # read differently from this tool fails, rather than being parsed.
        expression = "${PG_REF:-postgres:latest}"
        ruled = {
            "colon syntax overrides PostgreSQL to a tag": (
                images + "NEST_POSTGRES_IMAGE: postgres:latest\n",
                None,
                "env_file_syntax",
            ),
            "colon syntax overrides the Controller digest": (
                images + f"NEST_CONTROLLER_IMAGE: {stale}\n",
                None,
                "env_file_syntax",
            ),
            "an interpolation the shell matches": (
                images + f"NEST_POSTGRES_IMAGE={expression}\n",
                {"NEST_POSTGRES_IMAGE": expression},
                "image_source",
            ),
            "an interpolated Nest image": (
                images + "NEST_CONTROLLER_IMAGE=${CONTROLLER}\n",
                None,
                "image_source",
            ),
            "an export line": (
                images + "export NEST_DEPLOY_CHANNEL=main\n",
                None,
                "env_file_syntax",
            ),
            "a multi-line quoted value": (images + "NEST_X='a\nb'\n", None, "env_file_syntax"),
            # Review of #469 (lkw50197, 6447989130): Compose trims `= '` and reads
            # a multi-line value that swallows the approved Controller line, keeping
            # the stale digest before it.
            **{
                # Review of #469 (wayne-cerulean, 6448204013): Compose reads `\'`
                # and `\"` as escapes, so the quote stays open and swallows the
                # approved Controller line.
                f"a stale digest hidden by an escaped {quote} quote": (
                    "".join(
                        f"{k}='{v}'\n"
                        for k, v in PINNED_IMAGES.items()
                        if k != "NEST_CONTROLLER_IMAGE"
                    )
                    + f"NEST_CONTROLLER_IMAGE='{stale}'\n"
                    + f"NEST_X={quote}a\\{quote}\n"
                    + f"NEST_CONTROLLER_IMAGE='{PINNED_IMAGES['NEST_CONTROLLER_IMAGE']}'\n"
                    + f"Y=b{quote}\n",
                    None,
                    "env_file_syntax",
                )
                for quote in ("'", '"')
            },
            "a stale digest hidden by a quote after whitespace": (
                "".join(
                    f"{k}='{v}'\n" for k, v in PINNED_IMAGES.items() if k != "NEST_CONTROLLER_IMAGE"
                )
                + f"NEST_CONTROLLER_IMAGE='{stale}'\n"
                + "NEST_X= 'a\n"
                + f"NEST_CONTROLLER_IMAGE='{PINNED_IMAGES['NEST_CONTROLLER_IMAGE']}'\n"
                + "Y=b'\n",
                None,
                "env_file_syntax",
            ),
        }
        for name, (file_images, shell_images, check) in ruled.items():
            with self.subTest(name):
                code, lines = preflight(main, file_images=file_images, shell_images=shell_images)
                self.assertEqual(code, 1, lines)
                self.assertTrue(lines[check].startswith("FAIL"), lines[check])
        code, lines = preflight(main)
        self.assertEqual(code, 0, lines)
        self.assertTrue(lines["image_revision"].startswith("PASS"), lines["image_revision"])
        self.assertTrue(lines["image_source"].startswith("PASS"), lines["image_source"])
        self.assertTrue(lines["env_file_syntax"].startswith("PASS"), lines["env_file_syntax"])
        self.assertTrue(lines["compose_config"].startswith("PASS"), lines["compose_config"])
        # Commander ruling on #469 (issuecomment-7925778401): Compose reading the
        # file differently from the doctor fails, as does no Compose at all.
        for name, compose in {
            "Compose renders another Controller": {
                **rendered,
                "NEST_CONTROLLER_IMAGE": stale,
            },
            "Compose renders another channel": {**rendered, "NEST_DEPLOY_CHANNEL": "release"},
            # #494: only the shell sets the range, so the deployed file lacks it.
            "Compose renders no range": {**rendered, "NEST_GRPC_ORIGIN_IP_RANGE": ""},
            "no Compose": None,
        }.items():
            with self.subTest(name):
                code, lines = preflight(main, compose=compose)
                self.assertEqual(code, 1, lines)
                self.assertTrue(lines["compose_config"].startswith("FAIL"), lines)
        # Commander ruling on #469 (issuecomment-7925417096): no whitespace on
        # either side of `=`, even where Compose would read the same value.
        for line in ("NEST_X= c", "NEST_X= 'a b'", "NEST_X =c", "NEST_X='a", 'NEST_X="a'):
            with self.subTest(line=line):
                code, lines = preflight(main + line + "\n")
                self.assertEqual(code, 1, lines)
                self.assertRegex(lines["env_file_syntax"], r"^FAIL .* line 2 is not KEY=VALUE")
        # The same values in the shell as in the file are no conflict.
        code, lines = preflight(main, shell_images=PINNED_IMAGES)
        self.assertEqual(code, 0, lines)
        code, lines = preflight("NEST_DEPLOY_CHANNEL='main'\n", shell=None)
        self.assertEqual(code, 0, lines)

    def test_gateway_mismatches_fail_closed(self):
        cases = {
            "stale default trusted proxy": (
                {"NEST_GRPC_TRUSTED_PROXIES": "172.31.250.2/32"},
                "trusted_proxies",
            ),
            "trusted proxy wider than the gateway": (
                {"NEST_GRPC_TRUSTED_PROXIES": "10.253.250.0/28"},
                "trusted_proxies",
            ),
            "no Tailnet bridge": ({"NEST_GRPC_ALLOWED_PEERS": "10.253.250.0/28"}, "allowed_peers"),
            "gateway not admitted": ({"NEST_GRPC_ALLOWED_PEERS": "172.18.0.0/16"}, "allowed_peers"),
            "wider than the origin": (
                {"NEST_GRPC_ALLOWED_PEERS": "10.253.0.0/16,172.18.0.0/16"},
                "allowed_peers",
            ),
            "edge moved": ({"NEST_GRPC_EDGE_PROXY": "10.0.1.9/32"}, "edge_proxy"),
            "edge unset, name not Traefik": (
                {"NEST_GRPC_EDGE_PROXY": "", "NEST_GRPC_EDGE_PROXY_NAME": "traefik-old"},
                "edge_proxy",
            ),
            "edge unset, bad name": (
                {"NEST_GRPC_EDGE_PROXY": "", "NEST_GRPC_EDGE_PROXY_NAME": "a b"},
                "edge_proxy",
            ),
            "edge too wide": ({"NEST_GRPC_EDGE_PROXY": "10.0.1.0/24"}, "edge_proxy"),
            "pilot off": ({"NEST_PUBLIC_PILOT": ""}, "public_pilot"),
            # #109 review: a mapped-form IPv4 range is refused, not passed over as IPv6.
            "mapped allowed peers": (
                {"NEST_GRPC_ALLOWED_PEERS": "10.253.250.0/28,172.18.0.0/16,::ffff:0:0/96"},
                "allowed_peers",
            ),
            "mapped trusted proxy": (
                {"NEST_GRPC_TRUSTED_PROXIES": "::ffff:10.253.250.2/128"},
                "trusted_proxies",
            ),
        }
        for label, (changes, check) in cases.items():
            with self.subTest(label):
                code, checks = self.preflight(
                    self.gateway_env(**changes),
                    networks=self.gateway_networks(),
                    traefik=self.traefik(),
                )
                self.assertEqual(code, 1)
                self.assertTrue(checks[check].startswith("FAIL"), checks[check])

    def origin(self, *, ip_range="", containers=()):
        found = network("nest_grpc-origin", "10.253.250.0/28", bridge="br-own")
        if ip_range:
            found["IPAM"]["Config"][0]["IPRange"] = ip_range
        found["Containers"] = {
            container_id: {"Name": name, "IPv4Address": f"{address}/28"}
            for container_id, name, address in containers
        }
        return found

    def check_with_origin(self, origin, **changes):
        return self.preflight(
            self.gateway_env(**changes),
            networks=[origin, *self.gateway_networks()],
            traefik=self.traefik(),
        )

    def test_gateway_address_docker_can_hand_out_fails_and_names_a_range(self):
        # #111, #494: no range, or a range that includes the gateway, reserves nothing.
        for ip_range in ("", "10.253.250.0/28", "10.253.250.0/29"):
            with self.subTest(ip_range):
                code, checks = self.check_with_origin(
                    self.origin(ip_range=ip_range), NEST_GRPC_ORIGIN_IP_RANGE=ip_range
                )
                self.assertEqual(code, 1, checks)
                self.assertTrue(checks["gateway_reserved"].startswith("FAIL"), checks)
                self.assertIn(
                    "NEST_GRPC_ORIGIN_IP_RANGE=10.253.250.8/29 works", checks["gateway_reserved"]
                )
                self.assertTrue(checks["origin_network"].startswith("PASS"), checks)

    def test_the_range_is_required_only_with_the_public_grpc_profile(self):
        for profiles, status in {
            "public-grpc": "FAIL",
            "local-db, public-grpc": "FAIL",
            "*": "FAIL",
            "local-db,migrate": None,
            "public-grpc-acme": None,
            "": None,
        }.items():
            with self.subTest(profiles):
                _, checks = self.check_with_origin(
                    self.origin(), COMPOSE_PROFILES=profiles, NEST_GRPC_ORIGIN_IP_RANGE=""
                )
                if status is None:
                    self.assertNotIn("gateway_reserved", checks)
                    self.assertTrue(checks["public_grpc"].startswith("SKIP"), checks)
                else:
                    self.assertTrue(checks["gateway_reserved"].startswith(status), checks)

    def test_suggested_range_always_reserves_the_gateway_and_fits_two_containers(self):
        net, address = ipaddress.IPv4Network, ipaddress.IPv4Address
        for subnet, gateway, expected in (
            ("10.253.250.0/28", "10.253.250.2", "10.253.250.8/29"),
            ("10.253.250.0/28", "10.253.250.14", "10.253.250.0/29"),
            ("10.253.250.0/28", "10.253.250.7", "10.253.250.8/29"),
            ("10.253.250.0/28", "10.253.250.8", "10.253.250.0/29"),
            ("10.253.250.16/29", "10.253.250.18", "10.253.250.20/30"),
            ("10.253.250.16/29", "10.253.250.22", "10.253.250.16/30"),
            ("10.20.0.0/16", "10.20.0.2", "10.20.128.0/17"),
            # Nothing to suggest until the subnet or the gateway's address is fixed.
            ("10.253.250.0/30", "10.253.250.2", None),
            ("10.0.0.0/8", "10.0.0.2", None),
            ("10.253.250.0/28", "10.253.251.2", None),
            ("10.253.250.0/28", "10.253.250.0", None),
            ("10.253.250.0/28", "10.253.250.15", None),
        ):
            with self.subTest(subnet=subnet, gateway=gateway):
                found = doctor.suggested_ip_range(net(subnet), address(gateway))
                self.assertEqual(found, expected and net(expected))
        for prefix in (24, 28, 29):
            subnet = net(f"10.253.250.0/{prefix}")
            for gateway in subnet.hosts():
                found = doctor.suggested_ip_range(subnet, gateway)
                usable = set(found) - {subnet.network_address, subnet.broadcast_address}
                self.assertNotIn(gateway, found)
                self.assertTrue(found.subnet_of(subnet))
                self.assertGreaterEqual(len(usable), 3)  # bridge, Controller, one spare

    def test_broken_origin_settings_ask_to_fix_them_first(self):
        for changes in (
            {"NEST_GRPC_ORIGIN_SUBNET": "10.253.250.0/30"},
            {"NEST_GRPC_GATEWAY_ADDRESS": "10.253.251.2"},
        ):
            with self.subTest(changes):
                code, checks = self.preflight(
                    self.gateway_env(NEST_GRPC_ORIGIN_IP_RANGE="", **changes),
                    networks=self.gateway_networks(),
                    traefik=self.traefik(),
                )
                self.assertEqual(code, 1)
                self.assertIn(
                    "fix NEST_GRPC_ORIGIN_SUBNET and NEST_GRPC_GATEWAY_ADDRESS first",
                    checks["gateway_reserved"],
                )
        for changes in (
            {"NEST_GRPC_ORIGIN_SUBNET": "fd00::/64"},
            {"NEST_GRPC_GATEWAY_ADDRESS": "fd00::2"},
        ):
            with self.subTest(changes):
                code, checks = self.preflight(
                    self.gateway_env(NEST_GRPC_ORIGIN_IP_RANGE="", **changes),
                    networks=self.gateway_networks(),
                    traefik=self.traefik(),
                )
                self.assertEqual(code, 1)
                self.assertTrue(checks["gateway_settings"].startswith("FAIL"), checks)

    def test_range_without_the_gateway_reserves_its_address(self):
        code, checks = self.check_with_origin(
            self.origin(ip_range="10.253.250.8/29"),
            NEST_GRPC_ORIGIN_IP_RANGE="10.253.250.8/29",
        )
        self.assertEqual(code, 0, checks)
        for name in ("origin_ip_range", "gateway_reserved", "origin_network"):
            self.assertTrue(checks[name].startswith("PASS"), checks[name])

    def test_invalid_allocation_range_fails(self):
        for ip_range in (
            "10.253.251.0/29",
            "10.253.250.9/29",
            "10.253.250.8/31",
            "10.253.250.9/32",
            "10.253.0.0/16",
            "fd00::/64",
            "nonsense",
        ):
            with self.subTest(ip_range):
                code, checks = self.check_with_origin(
                    self.origin(), NEST_GRPC_ORIGIN_IP_RANGE=ip_range
                )
                self.assertEqual(code, 1)
                self.assertTrue(checks["origin_ip_range"].startswith("FAIL"), checks)

    def test_changed_allocation_range_recreates_the_network(self):
        controller = ("c" * 64, "nest-controller-1", "10.253.250.2")
        code, checks = self.check_with_origin(
            self.origin(containers=[controller]),
            NEST_GRPC_ORIGIN_IP_RANGE="10.253.250.8/29",
        )
        # The recreated network moves the Controller, so the held address is no failure.
        self.assertEqual(code, 0, checks)
        self.assertIn("recreate", checks["origin_network"])
        self.assertNotIn("origin_gateway_free", checks)

    def test_gateway_address_held_by_another_container_fails(self):
        controller = ("c" * 64, "nest-controller-1", "10.253.250.2")
        origin = self.origin(ip_range="10.253.250.8/29", containers=[controller])
        code, checks = self.check_with_origin(origin)
        self.assertEqual(code, 1)
        self.assertIn("held by nest-controller-1", checks["origin_gateway_free"])

    def test_the_running_gateway_holding_its_own_address_is_not_a_clash(self):
        gateway = container("nest-grpc-gateway-1", "running", service="grpc-gateway")
        origin = self.origin(containers=[(gateway["Id"], "nest-grpc-gateway-1", "10.253.250.2")])
        fake = FakeDocker(
            containers=[gateway],
            networks=[origin, *self.gateway_networks()],
            traefik=self.traefik(),
        )
        _, out = run(["preflight", "--project", "nest"], fake, self.gateway_env())
        self.assertNotIn("origin_gateway_free", out)

    def test_unset_edge_proxy_follows_the_traefik_name(self):
        code, checks = self.preflight(
            self.gateway_env(NEST_GRPC_EDGE_PROXY=""),
            networks=self.gateway_networks(),
            traefik=self.traefik(address="10.0.1.19"),
        )
        self.assertEqual(code, 0, checks)
        self.assertIn(
            "PASS edge_proxy: NEST_GRPC_EDGE_PROXY unset: the gateway follows dokploy-traefik, "
            "now 10.0.1.19/32 (dokploy-traefik on dokploy-network)",
            checks["edge_proxy"],
        )
        # The pinned form still fails when the edge proxy moved (the 2026-12-06 outage).
        code, checks = self.preflight(
            self.gateway_env(NEST_GRPC_EDGE_PROXY="10.0.1.54/32"),
            networks=self.gateway_networks(),
            traefik=self.traefik(address="10.0.1.19"),
        )
        self.assertEqual(code, 1)
        self.assertIn("NEST_GRPC_EDGE_PROXY is 10.0.1.54/32", checks["edge_proxy"])
        # Review of #182: a dual-stack Traefik resolves to two addresses, which the
        # following gateway refuses at start, so preflight fails it too.
        dual = self.traefik(address="10.0.1.19")
        dual["NetworkSettings"]["Networks"]["dokploy-network"]["GlobalIPv6Address"] = "fd00:1::19"
        code, checks = self.preflight(
            self.gateway_env(NEST_GRPC_EDGE_PROXY=""),
            networks=self.gateway_networks(),
            traefik=dual,
        )
        self.assertEqual(code, 1, checks)
        self.assertIn(
            "dokploy-traefik has two addresses on dokploy-network (10.0.1.19 and fd00:1::19)",
            checks["edge_proxy"],
        )
        self.assertIn("pin NEST_GRPC_EDGE_PROXY=10.0.1.19/32", checks["edge_proxy"])

    def test_missing_traefik_fails(self):
        code, checks = self.preflight(self.gateway_env(), networks=self.gateway_networks())
        self.assertEqual(code, 1)
        self.assertTrue(checks["edge_proxy"].startswith("FAIL"))
        self.assertIn(
            "no container dokploy-traefik; pass --traefik-container", checks["edge_proxy"]
        )
        self.assertNotIn("docker container inspect failed", checks["edge_proxy"])

    def test_a_failed_traefik_inspect_reports_step_exit_code_and_safe_command(self):
        canary = "traefik-inspect-canary-3e5a"
        fake = FakeDocker(networks=self.gateway_networks(), traefik=self.traefik())
        original = fake.__call__

        def failing(argv):
            if list(argv) == ["docker", "container", "inspect", "dokploy-traefik"]:
                fake.calls.append(list(argv))
                return doctor.Result(7, canary, f"Error: {canary}")
            return original(argv)

        out = io.StringIO()
        with redirect_stdout(out):
            code = doctor.main(
                ["preflight", "--project", "nest", "--allow-unpinned-images"],
                docker=doctor.Docker(run=failing),
                environ={**PINNED_IMAGES, **self.gateway_env()},
            )
        text = out.getvalue()
        self.assertEqual(code, 1, text)
        line = next(l for l in text.splitlines() if " edge_proxy: " in l)
        self.assertIn("could not inspect dokploy-traefik", line)
        self.assertNotIn("no container", line)
        self.assertIn("docker container inspect failed: exit code 7", line)
        self.assertIn(
            "run it by hand to see why: docker container inspect dokploy-traefik >/dev/null",
            line,
        )
        self.assertIn("pass --traefik-container", line)
        self.assertNotIn(canary, text)

    def test_a_partly_missing_network_batch_stops_preflight(self):
        first = network("bridge", "172.17.0.0/16")
        second = network("app_x", "172.31.0.0/16")
        fake = FakeDocker(networks=[first, second])
        original = fake.__call__
        canary = "preflight-network-canary-11c3"

        def partly_missing(argv):
            if list(argv[:3]) == ["docker", "network", "inspect"] and list(argv[3:]) == [
                first["Id"],
                second["Id"],
            ]:
                fake.calls.append(list(argv))
                return doctor.Result(
                    1,
                    json.dumps([{**first, "Canary": canary}]),
                    f"Error response from daemon: network {second['Id']} not found",
                )
            return original(argv)

        out = io.StringIO()
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as empty, redirect_stdout(out), redirect_stderr(err):
            code = doctor.main(
                ["preflight", "--project", "nest", "--traefik-dynamic-dir", empty],
                docker=doctor.Docker(run=partly_missing),
                environ={},
            )
        output, error = out.getvalue(), err.getvalue()
        self.assertEqual(code, 2, output + error)
        self.assertEqual(output, "")
        self.assertIn("docker network inspect failed: exit code 1", error)
        self.assertIn(
            f"run it by hand to see why: docker network inspect "
            f"{first['Id']} {second['Id']} >/dev/null",
            error,
        )
        self.assertNotIn("origin_subnet_free", output + error)
        self.assertNotIn("Error response", output + error)
        self.assertNotIn(canary, output + error)

    def test_a_partly_missing_container_batch_stops_preflight(self):
        first = container("nest-controller-1", "running", service="controller", pid=7)
        second = container("nest-controller-2", "exited", service="controller")
        fake = FakeDocker([first, second])
        original = fake.__call__
        canary = "preflight-container-canary-22d7"

        def partly_missing(argv):
            if list(argv[:3]) == ["docker", "container", "inspect"] and list(argv[3:]) == [
                first["Id"],
                second["Id"],
            ]:
                fake.calls.append(list(argv))
                return doctor.Result(
                    1,
                    json.dumps([{**first, "Canary": canary}]),
                    f"Error response from daemon: No such container: {second['Id']}",
                )
            return original(argv)

        out = io.StringIO()
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as empty, redirect_stdout(out), redirect_stderr(err):
            code = doctor.main(
                ["preflight", "--project", "nest", "--traefik-dynamic-dir", empty],
                docker=doctor.Docker(run=partly_missing),
                environ={},
            )
        output, error = out.getvalue(), err.getvalue()
        self.assertEqual(code, 2, output + error)
        self.assertEqual(output, "")
        self.assertIn("docker container inspect failed: exit code 1", error)
        self.assertIn(
            f"run it by hand to see why: docker container inspect "
            f"{first['Id']} {second['Id']} >/dev/null",
            error,
        )
        self.assertNotIn("controller_image", output + error)
        self.assertNotIn("Error response", output + error)
        self.assertNotIn(canary, output + error)

    def test_traefik_file_follows_the_version(self):
        expected = {
            "traefik:v2.11": "nest-grpc.yml",
            "traefik:v3.1.2": "nest-grpc.yml",
            "traefik:v3.4.5": "nest-grpc.yml",
            "traefik:v3.5.0": "nest-grpc.servers-transport.yml",
            "registry.example.org:5000/traefik:v3.6.2": "nest-grpc.servers-transport.yml",
        }
        for image, chosen in expected.items():
            with self.subTest(image):
                check = doctor.traefik_file_check(image)
                self.assertEqual(check.status, "PASS")
                self.assertTrue(check.detail.endswith("/" + chosen))
        self.assertEqual(doctor.traefik_file_check("traefik:latest").status, "WARN")
        self.assertEqual(doctor.traefik_file_check("traefik").status, "WARN")

    def test_env_file_is_read_literally_and_secrets_never_printed(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as handle:
            handle.write(
                "# comment\n"
                "COMPOSE_PROFILES='local-db,migrate'\n"
                'NEST_GRPC_ORIGIN_SUBNET="10.253.250.0/28"\n'
                "export NEST_GRPC_GATEWAY_ADDRESS=10.253.250.2  # fixed\n"
                "NEST_DATABASE_PASSWORD='s3cret-$HOME'\n"
                "NEST_TAILSCALE_AUTHKEY=tskey-should-not-print\n"
            )
        values = doctor.read_env_file(handle.name)
        self.assertEqual(values["NEST_GRPC_ORIGIN_SUBNET"], ("10.253.250.0/28", False))
        self.assertEqual(values["NEST_GRPC_GATEWAY_ADDRESS"], ("10.253.250.2", False))
        self.assertEqual(values["NEST_DATABASE_PASSWORD"][0], "set")  # presence only
        fake = FakeDocker()
        code, out = run(["preflight", "--env-file", handle.name], fake)
        Path(handle.name).unlink()
        # `export` is not the KEY=VALUE form preflight accepts (#469 review).
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL env_file_syntax: \S+ line 4 is not KEY=VALUE")
        self.assertEqual(
            [line for line in out.splitlines() if line.startswith("FAIL")],
            [line for line in out.splitlines() if line.startswith("FAIL env_file_syntax")],
        )
        self.assertNotIn("s3cret", out)
        self.assertNotIn("tskey", out)

    @unittest.skipUnless(CHECKOUT, "requires the repository checkout")
    def test_defaults_match_compose_dokploy(self):
        compose = (ROOT / "compose.dokploy.yaml").read_text()
        self.assertIn(f"${{NEST_GRPC_ORIGIN_SUBNET:-{doctor.DEFAULT_ORIGIN_SUBNET}}}", compose)
        self.assertIn(f"${{NEST_GRPC_GATEWAY_ADDRESS:-{doctor.DEFAULT_GATEWAY_ADDRESS}}}", compose)
        self.assertIn(f"${{NEST_GRPC_EDGE_NETWORK:-{doctor.DEFAULT_EDGE_NETWORK}}}", compose)


class DatabaseTLSCheckTests(unittest.TestCase):
    """`database_tls` (#127): presence and host names only, never a value."""

    URL = "postgresql://nest@nest-postgres-main:5432/nest"
    PEM = "-----BEGIN CERTIFICATE-----"
    # Built at run time so the tracked file holds no key-shaped text.
    KEY = "-----BEGIN " + "PRIVATE KEY----- secret-key-marker"

    def check(self, values, profiles=("local-db", "migrate")):
        result = doctor.database_tls_check({"NEST_DATABASE_URL": self.URL, **values}, set(profiles))
        self.assertNotIn("secret-key-marker", result.detail)
        self.assertNotIn(self.PEM, result.detail)
        return result

    def verified(self, **overrides):
        values = {
            "NEST_DATABASE_TLS_REQUIRED": "true",
            "NEST_DATABASE_SSLROOTCERT_DATA": self.PEM,
            "NEST_POSTGRES_TLS_CERT": self.PEM,
            "NEST_POSTGRES_TLS_KEY": self.KEY,
            "NEST_POSTGRES_TLS_HOSTNAME": "nest-postgres-main",
        }
        values.update(overrides)
        return {k: v for k, v in values.items() if v is not None}

    def test_verified_local_db_passes(self):
        result = self.check(self.verified())
        self.assertEqual(result.status, "PASS", result.detail)
        self.assertIn("local-db server nest-postgres-main", result.detail)

    def test_verified_external_database_passes(self):
        result = self.check(
            {"NEST_DATABASE_TLS_REQUIRED": "true", "NEST_DATABASE_SSLROOTCERT_DATA": self.PEM},
            profiles=("migrate",),
        )
        self.assertEqual(result.status, "PASS", result.detail)

    def test_incomplete_required_settings_fail(self):
        cases = {
            "not require": {"NEST_DATABASE_SSLMODE": "require"},
            "the CA that signed": {"NEST_DATABASE_SSLROOTCERT_DATA": None},
            "NEST_POSTGRES_TLS_KEY unset: the local-db server would not start": {
                "NEST_POSTGRES_TLS_KEY": None
            },
            "presents its internal CA's certificate": {
                "NEST_POSTGRES_TLS_KEY": None,
                "NEST_POSTGRES_TLS_CERT": None,
            },
            "NEST_POSTGRES_TLS_HOSTNAME is unset": {"NEST_POSTGRES_TLS_HOSTNAME": None},
            "not NEST_POSTGRES_TLS_HOSTNAME nest-postgres-release": {
                "NEST_POSTGRES_TLS_HOSTNAME": "nest-postgres-release"
            },
        }
        for message, overrides in cases.items():
            with self.subTest(message=message):
                result = self.check(self.verified(**overrides))
                self.assertEqual(result.status, "FAIL", result.detail)
                self.assertIn(message, result.detail)

    def test_hosted_without_verified_tls_is_reported(self):
        result = self.check({}, profiles=("migrate", "public-grpc"))
        self.assertEqual(result.status, "WARN")
        self.assertIn("may be unencrypted and unverified", result.detail)
        result = self.check({}, profiles=("local-db", "migrate", "public-grpc"))
        self.assertEqual(result.status, "WARN")
        self.assertIn(
            "internal CA gives verify-full by default, but nothing requires", result.detail
        )
        self.assertEqual(self.check({}).status, "SKIP")
        result = self.check({"NEST_POSTGRES_TLS_CERT": self.PEM, "NEST_POSTGRES_TLS_KEY": self.KEY})
        self.assertEqual(result.status, "WARN")
        self.assertIn("do not verify the server", result.detail)

    def test_internal_ca_passes_without_tls_settings(self):
        """#432: no certificate, key or CA setting; the URL names a certificate name."""
        for url, hostname in (
            ("postgresql://nest@postgres:5432/nest", None),
            ("postgresql://nest@postgres:5432/nest", "nest-postgres-main"),
            (self.URL, "nest-postgres-main"),
        ):
            with self.subTest(url=url, hostname=hostname):
                values = {"NEST_DATABASE_URL": url, "NEST_DATABASE_TLS_REQUIRED": "true"}
                if hostname:
                    values["NEST_POSTGRES_TLS_HOSTNAME"] = hostname
                result = self.check(values)
                self.assertEqual(result.status, "PASS", result.detail)
                self.assertIn("with its internal CA", result.detail)

    def test_internal_ca_host_name_and_half_overrides_fail(self):
        result = self.check({"NEST_DATABASE_TLS_REQUIRED": "true"})
        self.assertEqual(result.status, "FAIL", result.detail)
        self.assertIn("internal CA's certificate does not give (postgres)", result.detail)
        for missing in ("NEST_POSTGRES_TLS_CERT", "NEST_POSTGRES_TLS_KEY"):
            with self.subTest(missing=missing):
                values = self.verified(**{missing: None})
                del values["NEST_DATABASE_TLS_REQUIRED"]
                result = self.check(values)
                self.assertEqual(result.status, "FAIL", result.detail)
                self.assertIn(
                    f"{missing} unset: the local-db server would not start", result.detail
                )
        url_ca = self.check(
            {
                "NEST_DATABASE_URL": "postgresql://nest@postgres:5432/nest?sslrootcert=/x",
                "NEST_DATABASE_TLS_REQUIRED": "true",
            }
        )
        self.assertEqual(url_ca.status, "FAIL", url_ca.detail)
        self.assertIn("the sslrootcert of NEST_DATABASE_URL is set", url_ca.detail)

    def test_preflight_agrees_with_the_controllers_loader(self):
        """Review of #129: database_tls PASS must mean the Controller accepts the
        client settings, for external databases where only they matter."""
        from nest.config import ConfigError, load_database_config

        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.crt"
            ca.write_text(self.PEM + "\nAAAA\n-----END CERTIFICATE-----\n")
            quoted = str(ca).replace("/", "%2F")
            base = "postgresql://nest@db.example.internal:5432/nest"
            cases = {
                "nest CA only": ({"NEST_DATABASE_SSLROOTCERT": str(ca)}, base),
                "nest inline CA only": ({"NEST_DATABASE_SSLROOTCERT_DATA": self.PEM + "\\n"}, base),
                "nest CA and verify-full": (
                    {"NEST_DATABASE_SSLROOTCERT": str(ca), "NEST_DATABASE_SSLMODE": "verify-full"},
                    base,
                ),
                "URL verify-full and CA": ({}, f"{base}?sslmode=verify-full&sslrootcert={quoted}"),
                "URL CA without sslmode": ({}, f"{base}?sslrootcert={quoted}"),
                "URL and env sslmode": (
                    {"NEST_DATABASE_SSLROOTCERT": str(ca), "NEST_DATABASE_SSLMODE": "verify-full"},
                    f"{base}?sslmode=verify-full",
                ),
                "URL and env CA": (
                    {"NEST_DATABASE_SSLROOTCERT": str(ca)},
                    f"{base}?sslmode=verify-full&sslrootcert={quoted}",
                ),
                "both CA forms": (
                    {
                        "NEST_DATABASE_SSLROOTCERT": str(ca),
                        "NEST_DATABASE_SSLROOTCERT_DATA": self.PEM,
                    },
                    base,
                ),
                "require": (
                    {"NEST_DATABASE_SSLROOTCERT": str(ca), "NEST_DATABASE_SSLMODE": "require"},
                    base,
                ),
                "invalid URL sslmode": ({}, f"{base}?sslmode=secret-marker&sslrootcert={quoted}"),
                "percent-encoded socket": (
                    {"NEST_DATABASE_SSLROOTCERT": str(ca)},
                    "postgresql://nest@%2Fvar%2Frun%2Fpostgresql/nest",
                ),
                "query socket": ({"NEST_DATABASE_SSLROOTCERT": str(ca)}, f"{base}?host=/tmp"),
                "gssencmode": ({"NEST_DATABASE_SSLROOTCERT": str(ca)}, f"{base}?gssencmode=prefer"),
                "no CA": ({"NEST_DATABASE_SSLMODE": "verify-full"}, base),
            }
            for name, (settings, url) in cases.items():
                with self.subTest(case=name):
                    env = {
                        "NEST_DATABASE_URL": url,
                        "NEST_DATABASE_TLS_REQUIRED": "true",
                        **settings,
                    }
                    try:
                        load_database_config(env)
                        accepted = True
                    except ConfigError:
                        accepted = False
                    result = doctor.database_tls_check(env, {"migrate"})
                    self.assertNotIn("secret-marker", result.detail)
                    self.assertEqual(result.status == "PASS", accepted, (name, result.detail))

    def test_placeholder_server_values_count_as_unset(self):
        result = self.check(
            self.verified(NEST_POSTGRES_TLS_CERT="none", NEST_POSTGRES_TLS_KEY="none")
        )
        self.assertEqual(result.status, "FAIL")
        self.assertIn("presents its internal CA's certificate", result.detail)

    def test_an_invalid_server_name_fails(self):
        for name in ("Nest_Postgres", "a.b", "-x", "x" * 64):
            with self.subTest(name=name):
                result = self.check(self.verified(NEST_POSTGRES_TLS_HOSTNAME=name))
                self.assertEqual(result.status, "FAIL", result.detail)
                self.assertIn("one lowercase DNS label", result.detail)

    def test_the_generic_host_name_is_a_warning(self):
        result = doctor.database_tls_check(
            {
                **self.verified(NEST_POSTGRES_TLS_HOSTNAME="postgres"),
                "NEST_DATABASE_URL": "postgresql://nest@postgres:5432/nest",
            },
            {"local-db"},
        )
        self.assertEqual(result.status, "WARN", result.detail)

    def test_preflight_reads_a_multiline_env_file_without_printing_it(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / ".env"
            env.write_text(
                "COMPOSE_PROFILES='local-db,migrate'\n"
                f"NEST_DATABASE_URL='{self.URL}'\n"
                "NEST_DATABASE_TLS_REQUIRED='true'\n"
                f"NEST_DATABASE_SSLROOTCERT_DATA='{self.PEM}\\nAAAA\\n'\n"
                f'NEST_POSTGRES_TLS_CERT="{self.PEM}\nMIIBbase64line==\n-----END CERTIFICATE-----"\n'
                f"NEST_POSTGRES_TLS_KEY='{self.KEY}\\n'\n"
                "NEST_POSTGRES_TLS_HOSTNAME='nest-postgres-main'\n"
            )
            _, out = run(
                ["preflight", "--project", "nest-main", "--env-file", str(env)], FakeDocker(), {}
            )
        line = next(line for line in out.splitlines() if "database_tls" in line)
        self.assertTrue(line.startswith("PASS"), out)
        self.assertNotIn("secret-key-marker", out)
        self.assertNotIn("MIIBbase64line", out)


class DatabaseTLSLoaderTests(unittest.TestCase):
    """`database_tls` reuses `load_database_config` (#343) and stays credential-safe."""

    PASSWORD = "hunter2-not-printed"
    PEM = "-----BEGIN CERTIFICATE-----"

    def check(self, url, **extra):
        env = {
            "NEST_DATABASE_URL": url,
            "NEST_DATABASE_TLS_REQUIRED": "true",
            "NEST_DATABASE_SSLROOTCERT_DATA": self.PEM,
            **extra,
        }
        result = doctor.database_tls_check(env, {"migrate"})
        self.assertNotIn(self.PASSWORD, result.detail)
        return result

    def test_the_loader_decides_and_its_messages_are_used(self):
        self.assertIsNotNone(doctor.nest_database_problems({"NEST_DATABASE_URL": "x"}))
        result = self.check(f"postgresql://nest:{self.PASSWORD}@db.example/nest?sslmode=require")
        self.assertEqual(result.status, "FAIL")
        self.assertIn("Controller's loader refuses", result.detail)

    def test_passes_exactly_when_the_loader_accepts(self):
        result = self.check(f"postgresql://nest:{self.PASSWORD}@db.example/nest")
        self.assertEqual(result.status, "PASS", result.detail)

    def test_a_ca_file_path_of_the_container_is_not_read_on_the_host(self):
        env = {
            "NEST_DATABASE_URL": f"postgresql://nest:{self.PASSWORD}@db.example/nest",
            "NEST_DATABASE_TLS_REQUIRED": "true",
            "NEST_DATABASE_SSLROOTCERT": "/run/secrets/not-on-this-host.crt",
        }
        result = doctor.database_tls_check(env, {"migrate"})
        self.assertEqual(result.status, "PASS", result.detail)

    def test_empty_host_is_rejected_without_printing_the_url(self):
        for query in ("host=", "host=db1,"):
            with self.subTest(query=query):
                result = self.check(f"postgresql://nest:{self.PASSWORD}@/nest?{query}")
                self.assertEqual(result.status, "FAIL")
                self.assertIn("empty host=", result.detail)
        # Rejected even when TLS is not required.
        result = doctor.database_tls_check(
            {"NEST_DATABASE_URL": f"postgresql://nest:{self.PASSWORD}@db/nest?host="}, {"migrate"}
        )
        self.assertEqual(result.status, "FAIL")
        self.assertNotIn(self.PASSWORD, result.detail)

    def test_a_unix_socket_host_is_not_an_empty_host(self):
        for url in (
            "postgresql://nest@/nest?host=/var/run/postgresql",
            "postgresql://nest@db.example/nest",
        ):
            with self.subTest(url=url):
                self.assertFalse(doctor.database_url_empty_host(urllib_query(url)))
        result = doctor.database_tls_check(
            {"NEST_DATABASE_URL": "postgresql://nest@/nest?host=/var/run/postgresql"}, {"migrate"}
        )
        self.assertNotIn("empty host=", result.detail)

    def test_without_nest_the_doctor_falls_back_to_its_own_reading(self):
        with mock.patch.object(doctor, "nest_database_problems", return_value=None):
            result = self.check(
                f"postgresql://nest:{self.PASSWORD}@db.example/nest?sslmode=require"
            )
        self.assertEqual(result.status, "FAIL")
        self.assertNotIn("loader refuses", result.detail)

    def test_loader_failures_never_print_credentials_or_query_values(self):
        url = f"postgresql://nest:{self.PASSWORD}@db.example/nest?sslmode=secret-marker&password={self.PASSWORD}"
        result = self.check(url)
        self.assertEqual(result.status, "FAIL")
        self.assertNotIn("secret-marker", result.detail)


class DatabaseLoaderScopeTests(unittest.TestCase):
    """Review of #345: the loader is fed no host file access and no raw echo."""

    URL = "postgresql://nest@db.example/nest"

    def problems(self, **env):
        return doctor.nest_database_problems(
            {"NEST_DATABASE_URL": self.URL, "NEST_DATABASE_TLS_REQUIRED": "true", **env}
        )

    def test_container_paths_are_never_opened_on_the_host(self):
        canary = "/run/secrets/canary-not-on-this-host"
        env = {
            "NEST_DATABASE_SSLROOTCERT": canary + "-ca",
            "NEST_DATABASE_SSLCERT": canary + "-cert",
            "NEST_DATABASE_SSLKEY": canary + "-key",
            "NEST_DATABASE_PASSWORD_FILE": canary + "-pw",
        }
        with (
            mock.patch("builtins.open", side_effect=AssertionError("host file read")),
            mock.patch("os.path.isfile", side_effect=AssertionError("host file probe")),
        ):
            self.assertEqual(self.problems(**env), [])

    def test_blank_data_with_a_file_ca_is_a_file_ca(self):
        self.assertEqual(
            self.problems(
                NEST_DATABASE_SSLROOTCERT="/run/secrets/ca.crt", NEST_DATABASE_SSLROOTCERT_DATA=" "
            ),
            [],
        )

    def test_two_ca_sources_and_url_conflicts_are_still_refused(self):
        both = self.problems(
            NEST_DATABASE_SSLROOTCERT="/run/secrets/ca.crt", NEST_DATABASE_SSLROOTCERT_DATA="x"
        )
        self.assertTrue(any("Set only one of" in p for p in both), both)
        conflict = doctor.nest_database_problems(
            {
                "NEST_DATABASE_URL": self.URL + "?sslmode=verify-full",
                "NEST_DATABASE_SSLMODE": "verify-full",
                "NEST_DATABASE_TLS_REQUIRED": "true",
                "NEST_DATABASE_SSLROOTCERT": "/run/secrets/ca.crt",
            }
        )
        self.assertTrue(any("both NEST_DATABASE_URL" in p for p in conflict), conflict)

    def test_invalid_values_are_not_echoed(self):
        canary = "canary-value-not-printed"
        for env in (
            {"NEST_DATABASE_SSLMODE": canary},
            {"NEST_DATABASE_TLS_REQUIRED": canary},
        ):
            with self.subTest(env=env):
                found = self.problems(**env)
                self.assertTrue(found)
                self.assertNotIn(canary, " ".join(found))
        result = doctor.database_tls_check(
            {
                "NEST_DATABASE_URL": self.URL,
                "NEST_DATABASE_TLS_REQUIRED": "true",
                "NEST_DATABASE_SSLMODE": canary,
            },
            {"migrate"},
        )
        self.assertNotIn(canary, result.detail)

    def test_known_errors_in_unreadable_file_settings_are_still_found(self):
        cases = {
            "unpaired client cert": {"NEST_DATABASE_SSLCERT": "/run/secrets/c.crt"},
            "unpaired client key": {
                "NEST_DATABASE_SSLKEY_DATA": "-----BEGIN " + "PRIVATE KEY-----"
            },
            "password twice": {
                "NEST_DATABASE_PASSWORD": "pw",
                "NEST_DATABASE_PASSWORD_FILE": "/run/secrets/pw",
            },
            "URL password and file": {"NEST_DATABASE_PASSWORD_FILE": "/run/secrets/pw"},
            "duplicate client cert": {
                "NEST_DATABASE_SSLCERT": "/run/secrets/c.crt",
                "NEST_DATABASE_SSLCERT_DATA": "-----BEGIN CERTIFICATE-----",
                "NEST_DATABASE_SSLKEY": "/run/secrets/c.key",
            },
            "URL and env client cert": {
                "NEST_DATABASE_SSLCERT": "/run/secrets/c.crt",
                "NEST_DATABASE_SSLKEY": "/run/secrets/c.key",
            },
        }
        ca = {"NEST_DATABASE_SSLROOTCERT": "/run/secrets/ca.crt"}
        for name, extra in cases.items():
            url = self.URL
            if name == "URL password and file":
                url = "postgresql://nest:url-pw-canary@db.example/nest"
            if name == "URL and env client cert":
                url = self.URL + "?sslcert=/x/c.crt&sslkey=/x/c.key"
            env = {
                "NEST_DATABASE_URL": url,
                "NEST_DATABASE_TLS_REQUIRED": "true",
                **ca,
                **extra,
            }
            with self.subTest(case=name):
                loader = doctor.database_tls_check(env, {"migrate"})
                with mock.patch.object(doctor, "nest_database_problems", return_value=None):
                    fallback = doctor.database_tls_check(env, {"migrate"})
                for result in (loader, fallback):
                    self.assertEqual(result.status, "FAIL", result.detail)
                    self.assertNotIn("url-pw-canary", result.detail)

    def test_blank_values_are_unset_on_both_paths(self):
        env = {
            "NEST_DATABASE_URL": self.URL,
            "NEST_DATABASE_TLS_REQUIRED": "true",
            "NEST_DATABASE_SSLROOTCERT": "/run/secrets/ca.crt",
            "NEST_DATABASE_SSLROOTCERT_DATA": "  ",
        }
        blank_only = {**env, "NEST_DATABASE_SSLROOTCERT": " "}
        for source in ("loader", "fallback"):
            with self.subTest(source=source):
                patch = (
                    mock.patch.object(doctor, "nest_database_problems", return_value=None)
                    if source == "fallback"
                    else contextlib.nullcontext()
                )
                with patch:
                    self.assertEqual(doctor.database_tls_check(env, {"migrate"}).status, "PASS")
                    self.assertEqual(
                        doctor.database_tls_check(blank_only, {"migrate"}).status, "FAIL"
                    )

    def test_blank_password_in_an_env_file_is_unset_and_a_secret_is_never_kept(self):
        for blank in ("", "'  '", '""', "   "):
            for source in ("loader", "fallback"):
                with self.subTest(blank=blank, source=source), tempfile.TemporaryDirectory() as d:
                    env_file = Path(d) / ".env"
                    env_file.write_text(
                        f"NEST_DATABASE_URL={self.URL}\n"
                        "NEST_DATABASE_TLS_REQUIRED=true\n"
                        "NEST_DATABASE_SSLROOTCERT=/run/secrets/ca.crt\n"
                        f"NEST_DATABASE_PASSWORD={blank}\n"
                        "NEST_DATABASE_PASSWORD_FILE=/run/secrets/pw\n"
                    )
                    values, _ = doctor.settings(str(env_file), {})
                    self.assertNotIn("NEST_DATABASE_PASSWORD", values)
                    patch = (
                        mock.patch.object(doctor, "nest_database_problems", return_value=None)
                        if source == "fallback"
                        else contextlib.nullcontext()
                    )
                    with patch:
                        result = doctor.database_tls_check(values, {"migrate"})
                    self.assertEqual(result.status, "PASS", result.detail)

    def test_a_blank_shell_override_of_the_password_is_unset(self):
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / ".env"
            env_file.write_text("NEST_DATABASE_PASSWORD=real-password-canary\n")
            values, checks = doctor.settings(str(env_file), {"NEST_DATABASE_PASSWORD": ""})
            self.assertNotIn("NEST_DATABASE_PASSWORD", values)
            # A set value in both places is the same presence, not a different value.
            values, checks = doctor.settings(
                str(env_file), {"NEST_DATABASE_PASSWORD": "another-password-canary"}
            )
            self.assertEqual(values["NEST_DATABASE_PASSWORD"], "set")
            self.assertEqual([c for c in checks if "overrides" in c.detail], [])
            for check in checks:
                self.assertNotIn("password-canary", check.detail)

    def test_an_invalid_tls_required_is_a_failure_not_false(self):
        result = doctor.database_tls_check(
            {"NEST_DATABASE_URL": self.URL, "NEST_DATABASE_TLS_REQUIRED": "canary-flag"},
            {"migrate"},
        )
        self.assertEqual(result.status, "FAIL")
        self.assertNotIn("canary-flag", result.detail)
        off = doctor.database_tls_check(
            {"NEST_DATABASE_URL": self.URL, "NEST_DATABASE_TLS_REQUIRED": "false"}, {"migrate"}
        )
        self.assertNotEqual(off.status, "FAIL")

    def test_a_pass_says_what_was_not_checked(self):
        result = doctor.database_tls_check(
            {
                "NEST_DATABASE_URL": self.URL,
                "NEST_DATABASE_TLS_REQUIRED": "true",
                "NEST_DATABASE_SSLROOTCERT": "/run/secrets/ca.crt",
            },
            {"migrate"},
        )
        self.assertEqual(result.status, "PASS", result.detail)
        self.assertIn("only that they are set was checked", result.detail)
        with mock.patch.object(doctor, "nest_database_problems", return_value=None):
            result = doctor.database_tls_check(
                {
                    "NEST_DATABASE_URL": self.URL,
                    "NEST_DATABASE_TLS_REQUIRED": "true",
                    "NEST_DATABASE_SSLROOTCERT_DATA": "-----BEGIN CERTIFICATE-----",
                },
                {"migrate"},
            )
        self.assertEqual(result.status, "PASS", result.detail)
        self.assertIn("Nest is not importable", result.detail)

    def test_fallback_agrees_with_the_loader(self):
        cases = (
            {
                "NEST_DATABASE_SSLMODE": "require",
                "NEST_DATABASE_SSLROOTCERT_DATA": "-----BEGIN CERTIFICATE-----",
            },
            {"NEST_DATABASE_SSLROOTCERT_DATA": "-----BEGIN CERTIFICATE-----"},
            {},
        )
        for extra in cases:
            env = {"NEST_DATABASE_URL": self.URL, "NEST_DATABASE_TLS_REQUIRED": "true", **extra}
            with self.subTest(extra=extra):
                with_loader = doctor.database_tls_check(env, {"migrate"}).status
                with mock.patch.object(doctor, "nest_database_problems", return_value=None):
                    fallback = doctor.database_tls_check(env, {"migrate"}).status
                self.assertEqual(with_loader, fallback)


def urllib_query(url):
    import urllib.parse

    return urllib.parse.urlsplit(url).query


class NormalizeImageTests(unittest.TestCase):
    def test_implicit_tag_and_registry_are_filled_in(self):
        canonical = "docker.io/library/nest-controller:latest"
        for reference in (
            "nest-controller",
            "nest-controller:latest",
            "library/nest-controller",
            "docker.io/nest-controller",
            "docker.io/library/nest-controller",
            "index.docker.io/library/nest-controller:latest",
            "registry-1.docker.io/library/nest-controller",
        ):
            with self.subTest(reference=reference):
                self.assertEqual(doctor.normalize_image(reference), canonical)

    def test_distinct_images_stay_distinct(self):
        pairs = (
            ("nest-controller:local", "nest-controller:release"),
            ("nest-controller:latest", "nest-controller:Latest"),
            ("nest-controller", "someone/nest-controller"),
            ("ghcr.io/acme/app", "docker.io/acme/app"),
        )
        for a, b in pairs:
            with self.subTest(a=a, b=b):
                self.assertNotEqual(doctor.normalize_image(a), doctor.normalize_image(b))

    def test_a_registry_port_is_not_a_tag_and_a_tag_is_not_a_registry(self):
        self.assertEqual(
            doctor.normalize_image("registry.example:5000/team/app"),
            "registry.example:5000/team/app:latest",
        )
        self.assertEqual(
            doctor.normalize_image("registry.example:5000/team/app:v1"),
            "registry.example:5000/team/app:v1",
        )
        self.assertEqual(doctor.normalize_image("localhost:5000/app"), "localhost:5000/app:latest")
        self.assertEqual(doctor.normalize_image("app:5000"), "docker.io/library/app:5000")

    def test_a_digest_gets_no_latest(self):
        digest = "sha256:" + "a" * 64
        self.assertEqual(
            doctor.normalize_image(f"nest@{digest}"), f"docker.io/library/nest@{digest}"
        )
        self.assertEqual(
            doctor.normalize_image(f"registry.example:5000/nest:v1@{digest}"),
            f"registry.example:5000/nest:v1@{digest}",
        )
        self.assertNotEqual(
            doctor.normalize_image(f"nest@{digest}"), doctor.normalize_image("nest")
        )


class ServiceExecutionCheckTests(unittest.TestCase):
    """`service_execution` (D10): enabled without an audience would stop the Controller."""

    AUDIENCE = "https://auth.nest.example.org/workload"
    # The rest of what the Controller needs to start with the exchange on.
    EXCHANGE: ClassVar[dict[str, str]] = {
        "NEST_WORKLOAD_OIDC_AUDIENCE": AUDIENCE,
        "NEST_DATABASE_URL": "postgresql://nest@postgres:5432/nest",
        "NEST_GOOGLE_CLIENT_ID": "client-id.example",
    }

    def test_states(self):
        enabled = {**self.EXCHANGE, "NEST_SERVICE_EXECUTION": "enabled"}
        cases = {
            "unset": ({}, "SKIP"),
            "disabled": ({"NEST_SERVICE_EXECUTION": "disabled"}, "SKIP"),
            "exchange only": (self.EXCHANGE, "SKIP"),
            "enabled": (enabled, "PASS"),
            "enabled, explicit session auth and ttl": (
                {**enabled, "NEST_CONTROLLER_AUTH": "session", "NEST_WORKLOAD_TOKEN_TTL": "300"},
                "PASS",
            ),
            "enabled without audience": ({"NEST_SERVICE_EXECUTION": "enabled"}, "FAIL"),
            "misspelt": ({"NEST_SERVICE_EXECUTION": "on"}, "FAIL"),
            "ttl without audience": ({"NEST_WORKLOAD_TOKEN_TTL": "300"}, "FAIL"),
            "session limit without audience": ({"NEST_SERVICE_SESSION_LIMIT_MAX": "8"}, "FAIL"),
        }
        for name, (values, status) in cases.items():
            with self.subTest(name):
                result = doctor.service_execution_check(values)
                self.assertEqual(result.status, status, result.detail)
                self.assertNotIn(self.AUDIENCE, result.detail)

    def test_settings_the_controller_refuses_to_start_with_fail(self):
        """Review of #180: PASS must mean the workload settings would start."""
        enabled = {**self.EXCHANGE, "NEST_SERVICE_EXECUTION": "enabled"}
        cases = {
            "audience with a space": (
                {"NEST_WORKLOAD_OIDC_AUDIENCE": "aud with space"},
                "1 to 255 printable ASCII",
            ),
            "audience too long": ({"NEST_WORKLOAD_OIDC_AUDIENCE": "a" * 256}, "1 to 255"),
            "ttl too long": ({"NEST_WORKLOAD_TOKEN_TTL": "7200"}, "60 and 3600"),
            "ttl too short": ({"NEST_WORKLOAD_TOKEN_TTL": "10"}, "60 and 3600"),
            "ttl not a number": ({"NEST_WORKLOAD_TOKEN_TTL": "ten"}, "60 and 3600"),
            "session limit too high": ({"NEST_SERVICE_SESSION_LIMIT_MAX": "101"}, "1 to 100"),
            "no database": ({"NEST_DATABASE_URL": ""}, "NEST_DATABASE_URL"),
            "no google": ({"NEST_GOOGLE_CLIENT_ID": ""}, "NEST_GOOGLE_CLIENT_ID"),
            "auth none": ({"NEST_CONTROLLER_AUTH": "none"}, "NEST_CONTROLLER_AUTH=session"),
        }
        for mode in ("enabled", "disabled"):
            for name, (override, message) in cases.items():
                with self.subTest(mode=mode, case=name):
                    values = {**enabled, "NEST_SERVICE_EXECUTION": mode, **override}
                    result = doctor.service_execution_check(values)
                    self.assertEqual(result.status, "FAIL", result.detail)
                    self.assertIn(message, result.detail)
                    self.assertIn("refuse to start", result.detail)
                    self.assertNotIn("aud with space", result.detail)

    def test_preflight_reads_it_from_the_env_file_and_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / ".env"
            env.write_text("NEST_SERVICE_EXECUTION='enabled'\n")
            code, out = run(
                ["preflight", "--project", "nest-main", "--env-file", str(env)], FakeDocker(), {}
            )
        line = next(line for line in out.splitlines() if "service_execution" in line)
        self.assertTrue(line.startswith("FAIL"), out)
        self.assertIn("NEST_WORKLOAD_OIDC_AUDIENCE", line)
        self.assertEqual(code, 1)

    @unittest.skipUnless(CHECKOUT, "requires the repository checkout")
    def test_the_templates_ship_disabled(self):
        for name in ("main.env.example", "release.env.example"):
            with self.subTest(name):
                text = (ROOT / "deploy" / "environments" / name).read_text()
                self.assertIn("\nNEST_SERVICE_EXECUTION='disabled'\n", text)


class SettingsPrecedenceTests(unittest.TestCase):
    """Preflight checks what `docker compose --env-file .env` would use."""

    def env_file(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as handle:
            handle.write(text)
        self.addCleanup(Path(handle.name).unlink)
        return handle.name

    def preflight(self, environ, text, networks=(), traefik=None):
        path = self.env_file(text)
        fake = FakeDocker(networks=networks, traefik=traefik)
        code, out = run(["preflight", "--env-file", path], fake, environ)
        return code, out

    SAFE = "NEST_GRPC_ORIGIN_SUBNET='10.253.250.0/28'\nNEST_GRPC_GATEWAY_ADDRESS='10.253.250.2'\n"

    def test_the_shell_environment_wins_over_the_env_file(self):
        squatter = [network("app_x", "172.31.0.0/16")]
        code, out = self.preflight({}, self.SAFE, networks=squatter)
        self.assertEqual(code, 0, out)
        # The invoking shell exports the colliding default: Compose would use it.
        shell = {
            "NEST_GRPC_ORIGIN_SUBNET": "172.31.250.0/28",
            "NEST_GRPC_GATEWAY_ADDRESS": "172.31.250.2",
        }
        code, out = self.preflight(shell, self.SAFE, networks=squatter)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL origin_subnet_free: 172.31.250.0/28 overlaps", out)
        self.assertIn("WARN settings: the shell environment overrides", out)
        self.assertIn("NEST_GRPC_ORIGIN_SUBNET, NEST_GRPC_GATEWAY_ADDRESS", out)

    def test_an_empty_shell_value_overrides_the_file_and_takes_the_default(self):
        squatter = [network("app_x", "172.31.0.0/16")]
        shell = {"NEST_GRPC_ORIGIN_SUBNET": "", "NEST_GRPC_GATEWAY_ADDRESS": ""}
        code, out = self.preflight(shell, self.SAFE, networks=squatter)
        self.assertEqual(code, 1, out)
        self.assertIn("PASS origin_subnet: 172.31.250.0/28", out)

    def test_empty_and_unset_file_values_take_the_compose_default(self):
        code, out = self.preflight({}, "NEST_GRPC_ORIGIN_SUBNET=''\n")
        self.assertIn("PASS origin_subnet: 172.31.250.0/28", out)
        self.assertIn("PASS gateway_address: 172.31.250.2 in 172.31.250.0/28", out)
        self.assertEqual(code, 0, out)

    def test_interpolated_values_are_refused_not_guessed(self):
        for line in (
            "NEST_GRPC_ORIGIN_SUBNET=${SUBNET}\n",
            'NEST_GRPC_ORIGIN_SUBNET="$SUBNET"\n',
            "NEST_GRPC_TRUSTED_PROXIES=${GATEWAY:-10.0.0.2}/32\n",
        ):
            with self.subTest(line):
                code, out = self.preflight({}, line)
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL settings:", out)
                self.assertIn("interpolates", out)
        # Single quotes are literal for Compose too: checked as written (and invalid).
        code, out = self.preflight({}, "NEST_GRPC_ORIGIN_SUBNET='$SUBNET'\n")
        self.assertNotIn("FAIL settings:", out)
        self.assertIn("FAIL origin_subnet:", out)

    def test_the_shell_decides_the_profiles_and_the_gateway_checks(self):
        text = self.SAFE + (
            "COMPOSE_PROFILES='local-db,migrate'\n"
            "NEST_PUBLIC_PILOT='true'\n"
            "NEST_GRPC_TRUSTED_PROXIES='10.253.250.2/32'\n"
            "NEST_GRPC_ALLOWED_PEERS='10.253.250.0/28,172.18.0.0/16'\n"
            "NEST_GRPC_EDGE_PROXY='10.0.1.7/32'\n"
        )
        traefik = {
            "Config": {"Image": "traefik:v3.3.7"},
            "NetworkSettings": {"Networks": {"dokploy-network": {"IPAddress": "10.0.1.7"}}},
        }
        nets = [network("nest_tailnet", "172.18.0.0/16")]
        code, out = self.preflight({}, text, networks=nets, traefik=traefik)
        self.assertIn("SKIP public_grpc", out)
        shell = {
            "COMPOSE_PROFILES": "local-db,migrate,public-grpc",
            "NEST_GRPC_EDGE_PROXY": "10.0.1.9/32",
        }
        code, out = self.preflight(shell, text, networks=nets, traefik=traefik)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL edge_proxy: NEST_GRPC_EDGE_PROXY is 10.0.1.9/32", out)
        self.assertIn("PASS trusted_proxies", out)


class DockerFailureTextTests(unittest.TestCase):
    """#501: a failed Docker call names the step, the exit code and the command to run
    by hand. Docker's own text is never printed, since it can quote secrets."""

    CANARY = "nest-docker-canary-4f0d1c"

    def test_a_failed_command_through_main_prints_no_docker_text(self):
        def failing(argv):
            return doctor.Result(7, self.CANARY, f"Error response from daemon: {self.CANARY}")

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = doctor.main(
                ["migrate-status", "--project", "nest"],
                docker=doctor.Docker(run=failing),
                environ={},
            )
        self.assertEqual(code, 2)
        output = out.getvalue() + err.getvalue()
        self.assertIn("docker ps failed: exit code 7; run it by hand to see why: docker ps", output)
        self.assertIn("--filter label=com.docker.compose.project=nest", output)
        self.assertIn("--filter label=com.docker.compose.service=migrate", output)
        self.assertIn(">/dev/null", output)
        self.assertNotIn(self.CANARY, output)
        self.assertNotIn("Error response from daemon", output)

    def test_every_ok_step_reports_its_step_exit_code_and_command(self):
        cases = (
            (
                ["docker", "network", "ls", "--quiet", "--no-trunc"],
                "docker network ls",
                11,
                "docker network ls --quiet --no-trunc >/dev/null",
            ),
            (
                ["docker", "network", "inspect", "net-id"],
                "docker network inspect",
                12,
                "docker network inspect net-id >/dev/null",
            ),
            (
                [
                    "docker",
                    "ps",
                    "--all",
                    "--quiet",
                    "--no-trunc",
                    "--filter",
                    "label=com.docker.compose.project=nest",
                ],
                "docker ps",
                13,
                (
                    "docker ps --all --quiet --no-trunc --filter "
                    "label=com.docker.compose.project=nest >/dev/null"
                ),
            ),
            (
                ["docker", "container", "inspect", "container-id"],
                "docker container inspect",
                14,
                "docker container inspect container-id >/dev/null",
            ),
        )
        for argv, step, code, hint in cases:
            with self.subTest(step=step):
                docker = doctor.Docker(
                    run=lambda called, argv=argv, code=code: (
                        doctor.Result(code, self.CANARY, self.CANARY + "\nlast line")
                        if list(called) == argv
                        else doctor.Result(0, "[]")
                    )
                )
                with self.assertRaises(doctor.DockerError) as caught:
                    docker._ok(argv)
                message = str(caught.exception)
                self.assertEqual(
                    message,
                    f"{step} failed: exit code {code}; run it by hand to see why: {hint}",
                )
                self.assertNotIn(self.CANARY, message)
                self.assertNotIn("last line", message)

    def test_logs_and_run_command_failures_name_the_command(self):
        docker = doctor.Docker(
            run=lambda argv: doctor.Result(9, self.CANARY, f"Error: {self.CANARY}")
        )
        with self.assertRaises(doctor.DockerError) as caught:
            docker.full_logs("abc123def456789", "2026-11-26T09:00:00Z")
        message = str(caught.exception)
        self.assertIn("could not read the logs: docker logs failed: exit code 9", message)
        self.assertIn(
            "run it by hand to see why: docker logs --tail 0 abc123def456789 >/dev/null",
            message,
        )
        self.assertNotIn(self.CANARY, message)

        with self.assertRaises(doctor.DockerError) as caught:
            docker.logs("abc123def456", 5)
        message = str(caught.exception)
        self.assertIn("could not read the logs: docker logs failed: exit code 9", message)
        self.assertIn(
            "run it by hand to see why: docker logs --tail 0 abc123def456 >/dev/null", message
        )
        self.assertNotIn(self.CANARY, message)

        with self.assertRaises(doctor.DockerError) as caught:
            doctor.run_command(["nest-no-such-doctor-command", "--flag"])
        self.assertIn("is not installed", str(caught.exception))
        self.assertIn(
            "the command is: nest-no-such-doctor-command --flag >/dev/null",
            str(caught.exception),
        )

        with (
            mock.patch.object(
                doctor.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(["docker", "network", "ls", "--quiet"], 1),
            ),
            self.assertRaises(doctor.DockerError) as caught,
        ):
            doctor.run_command(["docker", "network", "ls", "--quiet"], timeout=1)
        self.assertEqual(
            str(caught.exception),
            "docker network ls failed: no answer in 1 s; "
            "run it by hand to see why: docker network ls --quiet >/dev/null",
        )

    def test_a_script_probe_reports_step_and_exit_code_without_a_command(self):
        for argv in (
            ["docker", "exec", "cid", "sh", "-c", doctor.SOCKET_TABLES],
            [
                "docker",
                "exec",
                "cid",
                "bash",
                "-c",
                doctor.ADMIN_GET,
                "admin",
                "80",
                "/config_dump",
            ],
            ["docker", "exec", "--detach", "cid", "bash", "-c", "sleep 1"],
        ):
            with self.subTest(argv=argv[:6]):
                message = doctor.command_failure(argv, 3)
                self.assertIn("docker exec failed: exit code 3", message)
                self.assertNotIn("run it by hand", message)
                self.assertNotIn("sh -c", message)
                self.assertNotIn("bash -c", message)

    def test_every_hint_drops_the_data_a_fake_docker_prints(self):
        canary = "nest-hint-canary-6a1c"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root / "docker"
            program.write_text(f"#!/bin/sh\nprintf '%s\\n' '{canary}'\nexit 1\n")
            program.chmod(0o755)
            hints = [
                doctor.command_failure(["docker", "network", "ls", "--quiet", "--no-trunc"], 7),
                doctor.command_failure(["docker", "network", "inspect", "net-id"], 7),
                doctor.command_failure(["docker", "ps", "--all", "--quiet", "--no-trunc"], 7),
                doctor.command_failure(["docker", "container", "inspect", "container-id"], 7),
                doctor.command_failure(
                    ["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", "img"], 7
                ),
                doctor.command_failure(
                    ["docker", "logs", "--since", "2026-01-01T00:00:00Z", "cid"], 7
                ),
                doctor.command_failure(["docker", "exec", "cid", "cat", "/run/secrets/x"], 7),
                doctor.command_failure(["docker", "exec", "cid", "getent", "ahosts", "name"], 7),
                doctor.command_failure(["docker", "exec", "cid", "nest-postgres-tls", "status"], 7),
                doctor.command_failure(["docker", "compose", "version", "--short"], 7),
            ]
            for message in hints:
                hint = message.split("run it by hand to see why: ", 1)[1]
                with self.subTest(hint=hint):
                    done = subprocess.run(
                        ["/bin/sh", "-c", hint],
                        env={"PATH": f"{root}:/usr/bin:/bin"},
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotIn(canary, done.stdout + done.stderr)

    def test_a_hint_keeps_a_path_with_shell_characters(self):
        tricky = "nest dir ;$'\"quoted/secret file"
        message = doctor.command_failure(["docker", "exec", "cid", "cat", tricky], 1)
        hint = message.split("run it by hand to see why: ", 1)[1]
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / "docker"
            program.write_text('#!/bin/sh\nfor arg in "$@"; do printf \'%s\\n\' "$arg" >&2; done\n')
            program.chmod(0o755)
            done = subprocess.run(
                ["/bin/sh", "-c", hint],
                env={"PATH": f"{directory}:/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr.splitlines(), ["exec", "cid", "cat", tricky])

    def test_docker_file_that_cannot_be_executed_reports_reason_and_step(self):
        with (
            mock.patch.object(
                doctor.subprocess,
                "run",
                side_effect=PermissionError(13, "Permission denied", "docker"),
            ),
            self.assertRaises(doctor.DockerError) as caught,
        ):
            doctor.run_command(["docker", "container", "inspect", "cid"])
        message = str(caught.exception)
        self.assertEqual(
            message,
            "docker container inspect failed: docker cannot be run; "
            "run it by hand to see why: docker container inspect cid >/dev/null",
        )
        self.assertEqual(caught.exception.reason, "docker cannot be run")


class InspectFailureTests(unittest.TestCase):
    """#501 round 4: one helper decides what a failed inspect means. A single-object
    inspect accepts only Docker's exact one-line no-such text on stderr for the object
    asked for; a batch may mark `object_missing` for one such line per requested
    object, used only by the network attachment recheck. Stdout is ignored, and
    everything else is a safe failure. A batch with a missing object stops with a safe
    failure, never an empty or partial list, and an exit-0 unusable answer never
    invents an exit code."""

    CANARY = "inspect-canary-7c2e"
    UNREACHABLE = (
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
        "Is the docker daemon running?"
    )
    KINDS: ClassVar[dict] = {
        "container": (
            "gone",
            "Error response from daemon: No such container: gone",
            ["docker", "container", "inspect", "gone"],
        ),
        "network": (
            "gone",
            "Error response from daemon: network gone not found",
            ["docker", "network", "inspect", "gone"],
        ),
        "volume": (
            "gone",
            "Error response from daemon: volume gone not found",
            ["docker", "volume", "inspect", "gone"],
        ),
    }

    def assert_safe_failure(self, failure, step, hint, *, canary=None):
        self.assertIsNotNone(failure)
        assert failure is not None
        self.assertIn(f"{step} failed: exit code 1", failure)
        self.assertIn(f"run it by hand to see why: {hint}", failure)
        self.assertNotIn("No such", failure)
        self.assertNotIn("Cannot connect", failure)
        if canary:
            self.assertNotIn(canary, failure)

    def test_only_exact_docker_one_line_for_the_asked_object_means_absent(self):
        for kind, (name, missing, argv) in self.KINDS.items():
            step = " ".join(argv[:3])
            hint = f"{step} {name} >/dev/null"
            for label, stderr, stdout in (
                ("exact", missing, ""),
                ("trailing newline", missing + "\n", ""),
                ("stdout ignored", missing, self.CANARY),
            ):
                with self.subTest(kind, case=label):
                    self.assertIsNone(
                        doctor.inspect_failure(
                            argv,
                            doctor.Result(1, stdout, stderr),
                            kind=kind,
                            names=(name,),
                        )
                    )

            failures = {
                "second line": f"{missing}\nsecond line",
                "second missing line": f"{missing}\n{missing}",
                "blank second line": f"{missing}\n\n",
                "missing plus daemon": f"{missing}\n{self.UNREACHABLE}",
                "daemon plus missing": f"{self.UNREACHABLE}\n{missing}",
                "missing plus permission denied": f"{missing}\npermission denied",
                "different object": missing.replace("gone", "other"),
                "quoted phrase": f'Error response from daemon: failed: "{missing}"',
                "phrase inside another error": f"Error response from daemon: read failed: {missing}",
                "suffix timeout": f"{missing}: i/o timeout",
                "no such file or directory": "no such file or directory",
                "no such host": "no such host",
                "permission denied": "permission denied",
                "unreachable": self.UNREACHABLE,
                "empty": "",
                "other tool Error container": "Error: No such container: gone",
                "other tool bare container": "No such container: gone",
                "other tool network": "Error: No such network: gone",
                "other tool image": "Error response from daemon: No such image: gone",
                "other tool volume": "Error: No such volume: gone",
                "other tool file": "cat: gone: No such file or directory",
            }
            for case, text in failures.items():
                with self.subTest(kind, case=case):
                    failure = doctor.inspect_failure(
                        argv,
                        doctor.Result(1, self.CANARY, text),
                        kind=kind,
                        names=(name,),
                    )
                    self.assert_safe_failure(failure, step, hint, canary=self.CANARY)

            for label, stdout, stderr in (
                ("phrase only on stdout, daemon on stderr", missing, self.UNREACHABLE),
                (
                    "phrase with canary on stdout, daemon on stderr",
                    f"{missing} {self.CANARY}",
                    self.UNREACHABLE,
                ),
                ("phrase on stdout, permission denied on stderr", missing, "permission denied"),
            ):
                with self.subTest(kind, case=label):
                    failure = doctor.inspect_failure(
                        argv,
                        doctor.Result(1, stdout, stderr),
                        kind=kind,
                        names=(name,),
                    )
                    self.assert_safe_failure(failure, step, hint, canary=self.CANARY)

    def test_container_inspect_absent_failed_and_unusable(self):
        docker = doctor.Docker(run=lambda argv: doctor.Result(1, "", self.KINDS["container"][1]))
        self.assertEqual(docker.container("gone"), (None, None))

        docker = doctor.Docker(
            run=lambda argv: doctor.Result(
                1, "", "Error response from daemon: No such container: other"
            )
        )
        found, failure = docker.container("gone")
        self.assertIsNone(found)
        self.assert_safe_failure(
            failure, "docker container inspect", "docker container inspect gone >/dev/null"
        )

        docker = doctor.Docker(
            run=lambda argv: doctor.Result(1, self.CANARY, f"{self.UNREACHABLE} {self.CANARY}")
        )
        found, failure = docker.container("cid")
        self.assertIsNone(found)
        self.assert_safe_failure(
            failure, "docker container inspect", "docker container inspect cid >/dev/null"
        )

        for answer in ("not json", "[]", "{}", "null", json.dumps([self.CANARY])):
            with self.subTest(answer=answer):
                docker = doctor.Docker(
                    run=lambda argv, answer=answer: doctor.Result(0, answer, self.CANARY)
                )
                found, failure = docker.container("cid")
                self.assertIsNone(found)
                assert failure is not None
                self.assertIn("docker container inspect failed: unusable answer", failure)
                self.assertNotIn("unexpected answer", failure)
                self.assertNotIn("exit code", failure)
                self.assertIn(
                    "run it by hand to see why: docker container inspect cid >/dev/null",
                    failure,
                )
                self.assertNotIn(self.CANARY, failure)

    def test_network_inspect_absent_failed_and_unusable(self):
        docker = doctor.Docker(run=lambda argv: doctor.Result(1, "", self.KINDS["network"][1]))
        self.assertEqual(docker.network("gone"), (None, None))

        docker = doctor.Docker(
            run=lambda argv: doctor.Result(
                1, "", "Error response from daemon: network other not found"
            )
        )
        found, failure = docker.network("gone")
        self.assertIsNone(found)
        self.assert_safe_failure(
            failure, "docker network inspect", "docker network inspect gone >/dev/null"
        )

        match = {"Id": "net-id", "Name": "nest_grpc-origin"}
        docker = doctor.Docker(run=lambda argv: doctor.Result(0, json.dumps([match])))
        self.assertEqual(docker.network("nest_grpc-origin"), (match, None))
        docker = doctor.Docker(run=lambda argv: doctor.Result(0, json.dumps(match)))
        self.assertEqual(docker.network("nest_grpc-origin"), (match, None))

        docker = doctor.Docker(
            run=lambda argv: doctor.Result(1, self.CANARY, f"{self.UNREACHABLE} {self.CANARY}")
        )
        found, failure = docker.network("origin")
        self.assertIsNone(found)
        self.assert_safe_failure(
            failure, "docker network inspect", "docker network inspect origin >/dev/null"
        )

        for answer in (
            "not json",
            "null",
            "42",
            "[]",
            "{}",
            json.dumps([{"Id": "other", "Name": "other"}]),
            json.dumps({"Id": "other", "Name": "other"}),
            json.dumps([self.CANARY]),
        ):
            with self.subTest(answer=answer):
                docker = doctor.Docker(
                    run=lambda argv, answer=answer: doctor.Result(0, answer, self.CANARY)
                )
                found, failure = docker.network("origin")
                self.assertIsNone(found)
                assert failure is not None
                self.assertIn("docker network inspect failed: unusable answer", failure)
                self.assertNotIn("unexpected answer", failure)
                self.assertNotIn("exit code", failure)
                self.assertIn(
                    "run it by hand to see why: docker network inspect origin >/dev/null",
                    failure,
                )
                self.assertNotIn(self.CANARY, failure)
                self.assertNotIn("not json", failure)

    def test_batch_and_service_inspect_calls_stop_safely_when_one_object_is_missing(self):
        cases = (
            (
                "networks",
                lambda docker: docker.networks(),
                "net-1\nnet-2\n",
                "network",
                "docker network inspect",
            ),
            (
                "containers",
                lambda docker: docker.containers("nest", "controller"),
                "cid-1\ncid-2\n",
                "container",
                "docker container inspect",
            ),
            (
                "service_containers",
                lambda docker: docker.service_containers("controller"),
                "cid-1\ncid-2\n",
                "container",
                "docker container inspect",
            ),
            (
                "inspect",
                lambda docker: docker.inspect(["cid-1", "cid-2"]),
                None,
                "container",
                "docker container inspect",
            ),
            (
                "project_containers",
                lambda docker: docker.project_containers("nest"),
                "cid-1\ncid-2\n",
                "container",
                "docker container inspect",
            ),
        )
        for name, call, pre, kind, step in cases:
            first, second = pre.split() if pre else ["cid-1", "cid-2"]
            missing = (
                f"Error response from daemon: No such container: {second}"
                if kind == "container"
                else f"Error response from daemon: network {second} not found"
            )
            hint = f"run it by hand to see why: {step} {first} {second} >/dev/null"

            def run(argv, pre=pre, missing=missing, first=first):
                if pre is not None and (
                    list(argv[:2]) == ["docker", "ps"]
                    or list(argv[:3]) == ["docker", "network", "ls"]
                ):
                    return doctor.Result(0, pre)
                return doctor.Result(1, json.dumps([{"Id": first}]), missing)

            with self.subTest(name, case="one of two missing"):
                with self.assertRaises(doctor.DockerError) as caught:
                    call(doctor.Docker(run=run))
                message = str(caught.exception)
                self.assertTrue(caught.exception.object_missing)
                self.assertIn(f"{step} failed: exit code 1", message)
                self.assertIn(hint, message)
                self.assertNotIn("Error response", message)
                self.assertNotIn("No such", message)
                self.assertNotIn("not found", message)

            with self.subTest(name, case="failed"):
                docker = doctor.Docker(
                    run=lambda argv, pre=pre: (
                        doctor.Result(0, pre)
                        if pre is not None
                        and (
                            list(argv[:2]) == ["docker", "ps"]
                            or list(argv[:3]) == ["docker", "network", "ls"]
                        )
                        else doctor.Result(1, self.CANARY, f"{self.UNREACHABLE} {self.CANARY}")
                    )
                )
                with self.assertRaises(doctor.DockerError) as caught:
                    call(docker)
                message = str(caught.exception)
                self.assertFalse(caught.exception.object_missing)
                self.assertIn(f"{step} failed: exit code 1", message)
                self.assertIn(hint, message)
                self.assertNotIn(self.CANARY, message)
                self.assertNotIn("Cannot connect", message)

            with self.subTest(name, case="unusable"):
                docker = doctor.Docker(
                    run=lambda argv, pre=pre: (
                        doctor.Result(0, pre)
                        if pre is not None
                        and (
                            list(argv[:2]) == ["docker", "ps"]
                            or list(argv[:3]) == ["docker", "network", "ls"]
                        )
                        else doctor.Result(0, "not json", self.CANARY)
                    )
                )
                with self.assertRaises(doctor.DockerError) as caught:
                    call(docker)
                message = str(caught.exception)
                self.assertFalse(caught.exception.object_missing)
                self.assertIn("unusable answer", message)
                self.assertNotIn("unexpected answer", message)
                self.assertNotIn("exit code", message)
                self.assertIn(hint, message)
                self.assertNotIn(self.CANARY, message)

    def test_batch_inspect_marks_object_missing_only_for_exact_requested_lines(self):
        ids = ["cid-1", "cid-2"]
        missing = "\n".join(
            f"Error response from daemon: No such container: {name}" for name in ids
        )
        hint = "run it by hand to see why: docker container inspect cid-1 cid-2 >/dev/null"
        docker = doctor.Docker(
            run=lambda argv: doctor.Result(
                1, json.dumps([{"Id": "cid-1", "Canary": self.CANARY}]), f"{missing}\n"
            )
        )
        with self.assertRaises(doctor.DockerError) as caught:
            docker.inspect(ids)
        message = str(caught.exception)
        self.assertTrue(caught.exception.object_missing)
        self.assertIn("docker container inspect failed: exit code 1", message)
        self.assertIn(hint, message)
        self.assertNotIn("Error response", message)
        self.assertNotIn("No such", message)
        self.assertNotIn(self.CANARY, message)

        rejected = {
            "missing plus daemon": f"{missing}\n{self.UNREACHABLE}",
            "blank second line": f"{missing}\n\n",
            "wrong object": f"{missing}\nError response from daemon: No such container: other",
        }
        for case, stderr in rejected.items():
            with self.subTest(case):
                docker = doctor.Docker(
                    run=lambda argv, stderr=stderr: doctor.Result(1, self.CANARY, stderr)
                )
                with self.assertRaises(doctor.DockerError) as caught:
                    docker.inspect(ids)
                message = str(caught.exception)
                self.assertFalse(caught.exception.object_missing)
                self.assertIn("docker container inspect failed: exit code 1", message)
                self.assertIn(hint, message)
                self.assertNotIn("Cannot connect", message)
                self.assertNotIn("No such", message)
                self.assertNotIn(self.CANARY, message)

        docker = doctor.Docker(run=lambda argv: doctor.Result(1, missing, self.UNREACHABLE))
        with self.assertRaises(doctor.DockerError) as caught:
            docker.inspect(ids)
        self.assertFalse(caught.exception.object_missing)
        self.assertNotIn("No such", str(caught.exception))

    def test_network_attachments_retries_when_all_batch_objects_are_missing(self):
        first_id, second_id = "a" * 64, "b" * 64
        network = {
            "Id": "net-id",
            "Name": "nest_grpc-edge",
            "Containers": {
                first_id: {"Name": "controller", "IPv4Address": "10.0.0.2/28"},
                second_id: {"Name": "gateway", "IPv4Address": "10.0.0.3/28"},
            },
        }
        fresh = {"Id": "net-id", "Name": "nest_grpc-edge", "Containers": {}}
        missing = (
            f"Error response from daemon: No such container: {first_id}\n"
            f"Error response from daemon: No such container: {second_id}"
        )
        calls = []

        def run(argv):
            calls.append(list(argv))
            if list(argv) == ["docker", "container", "inspect", first_id, second_id]:
                return doctor.Result(1, "", missing)
            if list(argv) == ["docker", "network", "inspect", "net-id"]:
                return doctor.Result(0, json.dumps([fresh]))
            raise AssertionError(argv)

        attached, problems = doctor.network_attachments(doctor.Docker(run=run), network)
        self.assertEqual(attached, [])
        self.assertEqual(problems, [])
        self.assertEqual(
            calls,
            [
                ["docker", "container", "inspect", first_id, second_id],
                ["docker", "network", "inspect", "net-id"],
            ],
        )

    def test_network_attachments_batch_failure_is_not_swallowed_as_a_race(self):
        ghost_id = "a" * 64
        network = {
            "Id": "net-id",
            "Name": "nest_grpc-edge",
            "Containers": {ghost_id: {"Name": "controller", "IPv4Address": "10.0.0.2/28"}},
        }
        calls = []

        def unreachable(argv):
            calls.append(list(argv))
            return doctor.Result(
                1,
                self.CANARY,
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                f"Is the docker daemon running? {self.CANARY}",
            )

        attached, problems = doctor.network_attachments(doctor.Docker(run=unreachable), network)
        self.assertEqual(attached, [])
        assert len(problems) == 1
        self.assertIn(
            "could not inspect containers: docker container inspect failed: exit code 1",
            problems[0],
        )
        self.assertIn(
            f"run it by hand to see why: docker container inspect {ghost_id} >/dev/null",
            problems[0],
        )
        self.assertNotIn(self.CANARY, problems[0])
        self.assertNotIn("Cannot connect", problems[0])
        # No fallback re-read of the network or single-container inspect: the daemon
        # failure is reported, not mistaken for a container that left mid-check.
        self.assertEqual(calls, [["docker", "container", "inspect", ghost_id]])

        def missing_container(argv):
            if list(argv[:3]) == ["docker", "network", "inspect"]:
                return doctor.Result(0, json.dumps([network]))
            return doctor.Result(
                1, "", f"Error response from daemon: No such container: {ghost_id}"
            )

        attached, problems = doctor.network_attachments(
            doctor.Docker(run=missing_container), network
        )
        self.assertEqual(attached, [])
        self.assertEqual(
            problems,
            ["container aaaaaaaaaaaa is attached but cannot be inspected"],
        )

    def test_image_labels_quiet_local_miss_and_failures_without_docker_text(self):
        image = "ghcr.io/cerulean-works/nest-controller@sha256:" + "a" * 64
        host = ["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", image]
        registry = [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            image,
            "--format",
            "{{json .Image}}",
        ]
        labels = {"works.cerulean.nest.channel": "release"}

        def docker(host_result, registry_result):
            def run(argv):
                if list(argv) == host:
                    return host_result
                if list(argv) == registry:
                    return registry_result
                raise AssertionError(argv)

            return doctor.Docker(run=run)

        missing = doctor.Result(1, "", "Error response from daemon: No such image: gone")
        readable = doctor.Result(0, json.dumps({"config": {"Labels": labels}}))
        self.assertEqual(doctor.image_labels(docker(missing, readable), image), (labels, None))
        unusable_host = doctor.Result(0, "not json", "not json")
        self.assertEqual(
            doctor.image_labels(docker(unusable_host, readable), image), (labels, None)
        )

        for label, host_result, registry_result in (
            (
                "both missing",
                missing,
                doctor.Result(1, "", "Error response from daemon: No such image: gone"),
            ),
            (
                "both unreachable",
                doctor.Result(1, self.CANARY, f"{self.UNREACHABLE} {self.CANARY}"),
                doctor.Result(1, self.CANARY, f"{self.UNREACHABLE} {self.CANARY}"),
            ),
        ):
            with self.subTest(label):
                found, failure = doctor.image_labels(docker(host_result, registry_result), image)
                self.assertIsNone(found)
                assert failure is not None
                self.assertIn("docker image inspect failed: exit code 1", failure)
                self.assertIn("docker buildx imagetools failed: exit code 1", failure)
                self.assertIn(
                    f"run it by hand to see why: docker image inspect --format "
                    f"'{{{{json .Config.Labels}}}}' {image} >/dev/null",
                    failure,
                )
                self.assertIn(
                    f"run it by hand to see why: docker buildx imagetools inspect "
                    f"{image} --format '{{{{json .Image}}}}' >/dev/null",
                    failure,
                )
                self.assertNotIn(self.CANARY, failure)
                self.assertNotIn("Cannot connect", failure)
                self.assertNotIn("No such image", failure)

        unusable = doctor.Result(0, f"not json {self.CANARY}", self.CANARY)
        found, failure = doctor.image_labels(docker(unusable, unusable), image)
        self.assertIsNone(found)
        assert failure is not None
        self.assertIn("docker image inspect failed: unusable answer", failure)
        self.assertIn("docker buildx imagetools failed: unusable answer", failure)
        self.assertNotIn("unexpected answer", failure)
        self.assertNotIn("exit code", failure)
        self.assertIn(
            f"run it by hand to see why: docker image inspect --format "
            f"'{{{{json .Config.Labels}}}}' {image} >/dev/null",
            failure,
        )
        self.assertIn(
            f"run it by hand to see why: docker buildx imagetools inspect "
            f"{image} --format '{{{{json .Image}}}}' >/dev/null",
            failure,
        )
        self.assertNotIn(self.CANARY, failure)

    def test_stale_internal_ca_volume_missing_failed_and_unusable(self):
        url = {"NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest"}
        volume = "app_postgres-tls-trust"

        def check(result):
            return doctor.stale_internal_ca_check(
                url, {"migrate"}, "app", doctor.Docker(run=lambda argv: result)
            )

        self.assertIsNone(
            check(doctor.Result(1, "", f"Error response from daemon: volume {volume} not found"))
        )

        result = check(
            doctor.Result(
                1, "", "Error response from daemon: volume other_postgres-tls-trust not found"
            )
        )
        assert result is not None
        self.assertEqual(result.status, "FAIL")
        self.assertIn(f"could not inspect volume {volume}", result.detail)
        self.assertNotIn("Error response", result.detail)
        self.assertNotIn("not found", result.detail)

        result = check(doctor.Result(1, self.CANARY, f"{self.UNREACHABLE} {self.CANARY}"))
        assert result is not None
        self.assertEqual(result.status, "FAIL")
        self.assertIn(f"could not inspect volume {volume}", result.detail)
        self.assertIn("docker volume inspect failed: exit code 1", result.detail)
        self.assertIn(
            f"run it by hand to see why: docker volume inspect {volume} >/dev/null",
            result.detail,
        )
        self.assertNotIn(self.CANARY, result.detail)
        self.assertNotIn("Cannot connect", result.detail)

        for answer in ("not json", "[]", "{}", "null"):
            with self.subTest(answer=answer):
                result = check(doctor.Result(0, answer, self.CANARY))
                assert result is not None
                self.assertEqual(result.status, "FAIL")
                self.assertIn(f"could not inspect volume {volume}", result.detail)
                self.assertIn("unusable answer", result.detail)
                self.assertNotIn("unexpected answer", result.detail)
                self.assertNotIn("exit code", result.detail)
                self.assertIn(
                    f"run it by hand to see why: docker volume inspect {volume} >/dev/null",
                    result.detail,
                )
                self.assertNotIn(self.CANARY, result.detail)

    def test_stale_internal_ca_volume_inspect_timeout_is_reported(self):
        url = {"NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest"}
        volume = "app_postgres-tls-trust"
        argv = ["docker", "volume", "inspect", volume]
        with mock.patch.object(
            doctor.subprocess, "run", side_effect=subprocess.TimeoutExpired(argv, 30)
        ):
            result = doctor.stale_internal_ca_check(url, {"migrate"}, "app", doctor.Docker())
        assert result is not None
        self.assertEqual(result.status, "FAIL")
        self.assertIn(f"could not inspect volume {volume}", result.detail)
        self.assertIn("docker volume inspect failed: no answer in 30 s", result.detail)
        self.assertIn(
            f"run it by hand to see why: docker volume inspect {volume} >/dev/null",
            result.detail,
        )
        self.assertNotIn("TimeoutExpired", result.detail)


class ComposeVersionTests(unittest.TestCase):
    """#494: compose.dokploy.yaml needs Compose v2.26."""

    def check(self, output, deploy=True, code=0):
        docker = doctor.Docker(run=lambda argv: doctor.Result(code, output, "error"))
        return doctor.compose_version_check(docker, deploy)

    def test_versions(self):
        for output, status in {
            "2.26.0\n": "PASS",
            "v2.26.0": "PASS",
            "2.40.3-desktop.1": "PASS",
            "2.30.3+ds1-0ubuntu1~24.04.1": "PASS",
            "5.8.1": "PASS",
            "10.0.0": "PASS",
            "2.25.0": "FAIL",
            "v2.24.7": "FAIL",
            "2.3.0": "FAIL",
            "1.29.2": "FAIL",
            "": "FAIL",
            "dev": "FAIL",
        }.items():
            with self.subTest(output):
                check = self.check(output)
                self.assertEqual(check.status, status, check.detail)
                if status == "FAIL":
                    self.assertIn("needs v2.26", check.detail)
        # Too old never deploys; only an unknown version is a development warning.
        self.assertEqual(self.check("2.25.0", deploy=False).status, "FAIL")
        self.assertEqual(self.check("", deploy=False).status, "WARN")
        self.assertEqual(self.check("5.8.1", code=1).status, "FAIL")

        def missing(argv):
            raise doctor.DockerError("docker is not installed", reason="docker is not installed")

        docker = doctor.Docker(run=missing)
        check = doctor.compose_version_check(docker, True)
        self.assertEqual(check.status, "FAIL")
        self.assertIn(
            "docker compose version failed: docker is not installed; "
            "run it by hand to see why: docker compose version --short >/dev/null",
            check.detail,
        )

    def test_a_failed_call_names_step_exit_code_and_command_without_docker_text(self):
        canary = "compose-version-canary-8b2e"
        check = self.check(f"{canary}\n", code=7)
        self.assertEqual(check.status, "FAIL")
        self.assertIn("needs v2.26", check.detail)
        self.assertIn(
            "docker compose version failed: exit code 7; run it by hand to see why: "
            "docker compose version --short >/dev/null",
            check.detail,
        )
        self.assertNotIn(canary, check.detail)

    def test_a_timeout_keeps_its_reason_and_safe_command(self):
        def slow(argv):
            raise doctor.DockerError(
                "docker compose version failed: no answer in 30 s",
                reason="no answer in 30 s",
            )

        check = doctor.compose_version_check(doctor.Docker(run=slow), True)
        self.assertEqual(check.status, "FAIL")
        self.assertIn(
            "docker compose version failed: no answer in 30 s; "
            "run it by hand to see why: docker compose version --short >/dev/null",
            check.detail,
        )


class DokployEnvFormTests(unittest.TestCase):
    """#494: the one extra .env line form Dokploy writes, `NAME="<escaped>"`."""

    # Built at run time so the tracked file holds no key-shaped text.
    PEM = "-----BEGIN " + "PRIVATE KEY-----\\nZmFrZQ==\\n-----END " + "PRIVATE KEY-----"
    MULTILINE_HINT = (
        "; a multi-line value: in Dokploy, enter it on one line with \\n between the "
        "lines, unquoted or in single quotes"
    )

    def env_file(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as handle:
            handle.write(text)
        self.addCleanup(Path(handle.name).unlink)
        return handle.name

    def check(self, text):
        result = doctor.env_file_syntax_check(self.env_file(text))
        assert result is not None
        return result

    def test_dokploy_encoded_values_pass_and_read_back(self):
        values = {
            "one-line PEM with \\n": self.PEM,
            "SSH config on one line with \\n": (
                "Host hpc\\n  HostName hpc.example.invalid\\n  User demo"
            ),
            "a double quote": 'say "hello"',
            "a single quote": "it's fake",
            "a dollar and a name": "cost $HOME",
            "a dollar at the end": "trailing$",
            "a backslash at the end": "trailing\\",
            "two backslashes": "two\\\\backslashes",
            "a backslash and quote": 'a\\"b',
            "a space and hash": "value # hash",
            "an equals sign": "a=b=c",
            "a plain value": "plain",
            "an empty value": "",
        }
        for label, value in values.items():
            with self.subTest(label):
                path = self.env_file('NEST_X="' + doctor.dokploy_encode(value) + '"\n')
                check = doctor.env_file_syntax_check(path)
                assert check is not None
                self.assertEqual(check.status, "PASS", check.detail)
                self.assertEqual(doctor.read_env_file(path, all_nest=True)["NEST_X"][0], value)

    def test_dokploy_panel_single_quoted_and_unquoted_keep_the_escape(self):
        for label, panel_line in {
            "unquoted": f"NEST_X={self.PEM}",
            "single-quoted": f"NEST_X='{self.PEM}'",
        }.items():
            with self.subTest(label):
                # Dokploy parses either panel style to the value with `\n` still
                # two characters, so both write the same .env line.
                stored = panel_line.split("=", 1)[1].strip("'")
                self.assertEqual(stored, self.PEM)
                line = 'NEST_X="' + doctor.dokploy_encode(stored) + '"\n'
                self.assertEqual(line, 'NEST_X="' + doctor.dokploy_encode(self.PEM) + '"\n')
                path = self.env_file(line)
                check = doctor.env_file_syntax_check(path)
                assert check is not None
                self.assertEqual(check.status, "PASS", check.detail)
                self.assertEqual(doctor.read_env_file(path, all_nest=True)["NEST_X"][0], self.PEM)

    def test_dokploy_panel_double_quoted_value_is_refused_as_multiline(self):
        value_with_breaks = self.PEM.replace("\\n", "\n")
        text = 'NEST_X="' + doctor.dokploy_encode(value_with_breaks) + '"\n'
        check = self.check(text)
        self.assertEqual(check.status, "FAIL")
        self.assertRegex(check.detail, r"line 1, 3 is not KEY=VALUE")
        self.assertIn(self.MULTILINE_HINT, check.detail)
        for part in ("BEGIN", "PRIVATE", "ZmFrZQ", "END"):
            self.assertNotIn(part, check.detail)

    def test_other_lines_stay_refused(self):
        cases = {
            "closing quote escaped": r'NEST_X="a\"',
            "lone escape next to a doubled one": r'NEST_X="a\nb\\"c"',
            "mixed single and doubled escapes": r'NEST_X="a\\nb\nc"',
            "an unescaped dollar Dokploy would escape": r'NEST_X="a$HOME\\n"',
            "single quotes": r"NEST_X='a\\n'",
            "space after the equals sign": r'NEST_X= "a\\n"',
            "export prefix": r'export NEST_X="a\\n"',
            "colon syntax": r'NEST_X: "a\\n"',
        }
        for label, line in cases.items():
            with self.subTest(label):
                check = self.check(line + "\n")
                self.assertEqual(check.status, "FAIL", check.detail)
                self.assertRegex(check.detail, r" line 1 is not KEY=VALUE")
                if label == "closing quote escaped":
                    self.assertIn(self.MULTILINE_HINT, check.detail)
                else:
                    self.assertNotIn(self.MULTILINE_HINT, check.detail)

    def test_interpolation_follows_unescaped_dollars(self):
        path = self.env_file(r'NEST_X="${OTHER}\\n"' + "\n")
        check = doctor.env_file_syntax_check(path)
        assert check is not None
        self.assertEqual(check.status, "PASS", check.detail)
        self.assertEqual(doctor.read_env_file(path, all_nest=True)["NEST_X"], ("${OTHER}\\n", True))
        path = self.env_file(r'NEST_X="\$OTHER"' + "\n")
        check = doctor.env_file_syntax_check(path)
        assert check is not None
        self.assertEqual(check.status, "PASS", check.detail)
        self.assertEqual(doctor.read_env_file(path, all_nest=True)["NEST_X"], ("$OTHER", False))

    def test_secret_setting_stays_masked_in_dokploy_form(self):
        path = self.env_file(
            'NEST_DATABASE_PASSWORD="' + doctor.dokploy_encode("fake-password$") + '"\n'
        )
        self.assertEqual(
            doctor.read_env_file(path, all_nest=True)["NEST_DATABASE_PASSWORD"],
            ("set", False),
        )

    def test_escaped_closing_quote_still_hides_the_approved_image(self):
        stale = "ghcr.io/cerulean-works/nest-stale@sha256:" + "0" * 63 + "1"
        text = (
            f"NEST_CONTROLLER_IMAGE='{stale}'\n"
            'NEST_X="a\\"\n'
            f"NEST_CONTROLLER_IMAGE='{PINNED_IMAGES['NEST_CONTROLLER_IMAGE']}'\n"
            'Y=b"\n'
        )
        check = self.check(text)
        self.assertEqual(check.status, "FAIL", check.detail)
        self.assertRegex(check.detail, r"line 2 is not KEY=VALUE")
        self.assertNotIn(stale, check.detail)

    def test_only_the_last_literal_line_of_a_variable_is_compared(self):
        path = self.env_file(
            'NEST_A="x\\\\n"\n'
            'NEST_B="${NEST_A}\\\\n"\n'
            'NEST_C="x\\\\n"\nNEST_C=plain\n'
            "NEST_D=plain\n"
        )
        self.assertEqual(doctor.dokploy_values(path), {"NEST_A": "x\\n"})

    @unittest.skipUnless(CHECKOUT, "requires the repository checkout")
    def test_the_range_in_the_compose_error_is_the_one_the_doctor_names(self):
        """Compose shows the config's name when the range is missing (#494): its example
        is the doctor's answer for the file's own defaults, and the docs quote it."""
        compose = (ROOT / "compose.dokploy.yaml").read_text()

        def default(name):
            found = set(re.findall(rf"\$\{{{name}:-([^}}]*)\}}", compose)) - {""}
            self.assertEqual(len(found), 1, (name, found))
            return found.pop()

        suggested = doctor.suggested_ip_range(
            ipaddress.ip_network(default("NEST_GRPC_ORIGIN_SUBNET")),
            ipaddress.ip_address(default("NEST_GRPC_GATEWAY_ADDRESS")),
        )
        example = f"for-the-default-subnet-use-{str(suggested).replace('/', '-slash-')}."
        name = doctor.RANGE_REQUIRED_CONFIG
        self.assertIn(example, name)
        self.assertIn(f"- source: {name}${{NEST_GRPC_ORIGIN_IP_RANGE:+.set}}\n", compose)
        self.assertIn(f"\n  {name}.set:\n", compose)
        docs = (ROOT / "docs/source/deployment-recovery.md").read_text()
        self.assertIn(f'service "grpc-origin-range" refers to undefined config {name}', docs)
        self.assertIn(f"NEST_GRPC_ORIGIN_IP_RANGE='{suggested}'", docs)
        self.assertIn(name, (ROOT / "tests/smoke_deploy_hardening.sh").read_text())

    @unittest.skipUnless(CHECKOUT, "requires the repository checkout")
    def test_compose_reads_the_text_the_doctor_decodes(self):
        """The real Compose on what Dokploy writes for 400 awkward values, in one call;
        and a value Compose reads otherwise fails by its name alone."""
        if not shutil.which("docker"):
            self.skipTest("needs the docker compose CLI")
        probe = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
        if probe.returncode != 0:
            self.skipTest("needs the docker compose CLI")
        generator = random.Random(4940)
        alphabet = ["a", "\\", '"', "'", "$", "{", "}", "#", "=", "n", ":", " ", "\\n"]
        values = {"NEST_T_PEM": self.PEM}
        for number in range(400):
            value = "".join(generator.choice(alphabet) for _ in range(generator.randint(1, 12)))
            values[f"NEST_T_{number}"] = value
        with tempfile.TemporaryDirectory() as directory:
            shutil.copy(ROOT / "compose.dokploy.yaml", directory)
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "NEST_TAILSCALE_AUTHKEY=\n"
                + "".join(f'{k}="{doctor.dokploy_encode(v)}"\n' for k, v in values.items())
            )
            decoded = doctor.dokploy_values(str(env_file))
            self.assertGreater(len(decoded), 200)
            self.assertEqual(decoded, {k: values[k] for k in decoded})

            def config(run):
                return doctor.compose_config_check(
                    {}, "", str(env_file), "nest", doctor.Docker(run=run), True, {}
                )

            check = config(doctor.run_command)
            self.assertEqual(check.status, "PASS", check.detail)

            def otherwise(argv):
                result = doctor.run_command(argv)
                rendered = json.loads(result.stdout)
                rendered["x-nest-decoded"]["NEST_T_PEM"] += "x"
                return doctor.Result(0, json.dumps(rendered))

            check = config(otherwise)
            self.assertEqual(check.status, "FAIL")
            self.assertIn("the text of NEST_T_PEM (not shown)", check.detail)
            self.assertNotIn("BEGIN", check.detail)

    def test_random_values_round_trip(self):
        generator = random.Random(494)
        alphabet = ["a", "\\", '"', "'", "$", "{", "}", "#", "=", "n", ":", " "]
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as handle:
            path = Path(handle.name)
        self.addCleanup(path.unlink)
        for _ in range(2000):
            value = "".join(generator.choice(alphabet) for _ in range(generator.randint(0, 12)))
            encoded = doctor.dokploy_encode(value)
            line = 'NEST_X="' + encoded + '"'
            if "\n" in line or "\r" in line:
                continue
            path.write_text(line + "\n", encoding="utf-8")
            check = doctor.env_file_syntax_check(str(path))
            assert check is not None
            self.assertEqual(check.status, "PASS", (value, check.detail))
            if any(escape in encoded for escape in ("\\\\", '\\"', "\\$")):
                self.assertEqual(doctor.dokploy_decode('"' + encoded + '"'), value)
                self.assertEqual(doctor.read_env_file(str(path), all_nest=True)["NEST_X"][0], value)


SYNTHETIC_TOKEN = "nest-synthetic-" + "0123456789abcdef" * 2


class LogLeakCheckTests(unittest.TestCase):
    def services(self):
        gateway = container("nest-grpc-gateway-1", "running", service="grpc-gateway", pid=4)
        controller = container("nest-controller-1", "running", service="controller", pid=5)
        other = container(
            "other-controller-1", "running", project="other", service="controller", pid=6
        )
        return gateway, controller, other

    def check(self, fake, argv=(), secret=SYNTHETIC_TOKEN + "\n"):
        parsed = doctor.parser().parse_args(["log-leak-check", *argv])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), mock.patch.object(sys, "stderr", err):
            try:
                code = doctor.log_leak_check(
                    parsed, doctor.Docker(run=fake), stdin=io.StringIO(secret)
                )
            except doctor.DockerError as error:
                print(f"nest-deploy-doctor: {error}", file=sys.stderr)
                code = 2
        return code, out.getvalue() + err.getvalue()

    def test_a_leak_is_counted_and_the_value_never_printed(self):
        gateway, controller, other = self.services()
        logs = {
            gateway[
                "Id"
            ]: f"GET /nest.ExecutionService/Execute authorization: Bearer {SYNTHETIC_TOKEN}\n",
            controller["Id"]: "started\n",
            other["Id"]: SYNTHETIC_TOKEN,
        }
        fake = FakeDocker([gateway, controller, other], logs=logs)
        code, out = self.check(fake)
        self.assertEqual(code, 1)
        self.assertIn("LEAK nest-grpc-gateway-1: 1 occurrence(s)", out)
        self.assertIn("PASS nest-controller-1: 0 occurrence(s)", out)
        self.assertNotIn("other-controller-1", out)
        self.assertNotIn(SYNTHETIC_TOKEN, out)
        self.assertNotIn(SYNTHETIC_TOKEN[:20], out)
        # The value is never part of a Docker command line.
        self.assertFalse([c for c in fake.calls if any(SYNTHETIC_TOKEN in a for a in c)])

    def test_several_values_from_stdin_are_all_searched(self):
        gateway, controller, _ = self.services()
        refresh = "nest-synthetic-refresh-" + "f" * 32
        fake = FakeDocker(
            [gateway, controller], logs={gateway["Id"]: "ok", controller["Id"]: f"x {refresh} y"}
        )
        code, out = self.check(fake, secret=f"{SYNTHETIC_TOKEN}\n{refresh}\n")
        self.assertEqual(code, 1)
        self.assertIn("LEAK nest-controller-1: 1 occurrence(s)", out)
        self.assertNotIn(refresh, out)
        # One short value refuses the whole run, before any log is read.
        code, out = self.check(FakeDocker([gateway]), secret=f"{SYNTHETIC_TOKEN}\nshort\n")
        self.assertEqual(code, 2)

    def test_clean_logs_pass(self):
        gateway, controller, _ = self.services()
        fake = FakeDocker(
            [gateway, controller], logs={gateway["Id"]: "ok\n", controller["Id"]: "ok\n"}
        )
        code, out = self.check(fake, ["--since", "2026-11-26T09:00:00Z"])
        self.assertEqual(code, 0, out)
        logs = [c for c in fake.calls if c[:2] == ["docker", "logs"]]
        self.assertTrue(all(c[2:4] == ["--since", "2026-11-26T09:00:00Z"] for c in logs))

    def test_an_unreadable_log_never_passes(self):
        gateway, controller, _ = self.services()
        fake = FakeDocker(
            [gateway, controller], logs={gateway["Id"]: None, controller["Id"]: "ok\n"}
        )
        code, out = self.check(fake)
        self.assertEqual(code, 2, out)
        self.assertIn(
            "could not read the logs: docker logs failed: exit code 1; "
            "run it by hand to see why: docker logs --tail 0 ",
            out,
        )
        self.assertIn(">/dev/null", out)
        self.assertNotIn("Error response from daemon", out)

    def test_a_missing_service_or_project_never_passes(self):
        _, controller, _ = self.services()
        code, out = self.check(FakeDocker([controller]), ["--service", "grpc-gateway"])
        self.assertEqual(code, 2)
        self.assertIn("no container for grpc-gateway", out)
        code, _ = self.check(FakeDocker([]))
        self.assertEqual(code, 2)

    def test_service_selection(self):
        gateway, controller, _ = self.services()
        fake = FakeDocker(
            [gateway, controller], logs={gateway["Id"]: "ok", controller["Id"]: SYNTHETIC_TOKEN}
        )
        code, out = self.check(fake, ["--service", "grpc-gateway"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("nest-controller-1", out)

    def test_short_or_missing_values_are_refused(self):
        gateway, controller, _ = self.services()
        fake = FakeDocker([gateway, controller])
        for secret in ("", "short\n"):
            code, out = self.check(fake, secret=secret)
            self.assertEqual(code, 2)
            self.assertIn("nothing was searched", out)
        self.assertFalse([c for c in fake.calls if c[:2] == ["docker", "logs"]])

    def test_a_synthetic_canary_needs_no_secret(self):
        gateway, controller, _ = self.services()
        fake = FakeDocker(
            [gateway, controller], logs={gateway["Id"]: "nest-canary-42", controller["Id"]: ""}
        )
        code, out = self.check(fake, ["--canary", "nest-canary-42"], secret="")
        self.assertEqual(code, 1)
        self.assertIn("LEAK nest-grpc-gateway-1", out)

    def test_the_value_is_typed_without_echo_on_a_terminal(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        prompts = []

        def prompt(text):
            prompts.append(text)
            return SYNTHETIC_TOKEN

        self.assertEqual(doctor.read_secret(Terminal(), prompt), [SYNTHETIC_TOKEN])
        self.assertEqual(len(prompts), 1)
        self.assertNotIn(SYNTHETIC_TOKEN, prompts[0])
        self.assertNotIn("--token", " ".join(doctor.parser().format_help().split()))


def _proc_word(address: str) -> str:
    """One IPv4 address as /proc/net/tcp prints it on a little-endian host."""
    return bytes(int(octet) for octet in address.split("."))[::-1].hex().upper()


def _proc_word6(address: str) -> str:
    """One IPv6 address as /proc/net/tcp6 prints it: four host-order (little-endian)
    32-bit words. IPv4 addresses are written in mapped form."""
    import ipaddress

    parsed = ipaddress.ip_address(address)
    if parsed.version == 4:
        parsed = ipaddress.IPv6Address(f"::ffff:{parsed}")
    raw = parsed.packed
    return "".join(raw[i : i + 4][::-1].hex().upper() for i in range(0, 16, 4))


def _socket_line(i, word, socket):
    local, lport, remote, rport, *rest = socket
    inode = rest[0] if rest else 1000 + i
    return (
        f"   {i}: {word(local)}:{lport:04X} {word(remote)}:{rport:04X} 01 "
        f"00000000:00000000 00:00000000 00000000   101        0 {inode} 1 0000000000000000"
    )


def proc_tcp(*sockets) -> str:
    """/proc/net/tcp text for established `(local, lport, remote, rport[, inode])`
    sockets, after a listening socket that must be ignored."""
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
    header += "   uid  timeout inode"
    listening = "   0: 00000000:C383 00000000:0000 0A 00000000:00000000 00:00000000 00000000"
    listening += "   101        0 999 1 0000000000000000"
    lines = [header, listening]
    lines += [_socket_line(i, _proc_word, s) for i, s in enumerate(sockets, 1)]
    return "\n".join(lines) + "\n"


def proc_tcp6(*sockets) -> str:
    """/proc/net/tcp6 text: IPv4 ends in mapped form (a dual-stack listener), IPv6
    ends native."""
    header = "  sl  local_address                         remote_address                        st"
    lines = [header + " tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"]
    lines += [_socket_line(i, _proc_word6, s) for i, s in enumerate(sockets, 1)]
    return "\n".join(lines) + "\n"


ORIGIN = "nest_grpc-origin"
EDGE = "dokploy-network"
PROBE_INODE = 5555
PROBE = ("10.253.250.3", 41000, "10.253.250.2", 50051, PROBE_INODE)
MIRROR = ("10.253.250.2", 50051, "10.253.250.3", 41000, 7777)


def rbac_file(address, prefix):
    """edge-rbac.yaml as gateway-entrypoint.sh writes it (the principal line)."""
    return (
        f'version_info: "{address}/{prefix}"\nresources:\n  - name: edge_rbac\n'
        f'              - direct_remote_ip: {{ address_prefix: "{address}", prefix_len: {prefix} }}\n'
    )


def admin_response(peers, chunk=40):
    """Envoy's whole `/config_dump` answer, as far as the doctor reads it: one ECDS
    dump per filter type, the HTTP edge gate's first; HTTP/1.1, chunked."""
    principals = [
        {
            "direct_remote_ip": {
                "address_prefix": p.split("/")[0],
                "prefix_len": int(p.split("/")[1]),
            }
        }
        for p in peers
    ]
    ecds = "type.googleapis.com/envoy.admin.v3.EcdsConfigDump"
    body = json.dumps(
        {
            "configs": [
                {"@type": "type.googleapis.com/envoy.admin.v3.BootstrapConfigDump"},
                {
                    "@type": ecds,
                    "ecds_filters": [
                        {
                            "version_info": "pass",
                            "ecds_filter": {
                                "name": "edge_gate",
                                "typed_config": {"rules": {"action": "DENY"}},
                            },
                        }
                    ],
                },
                {
                    "@type": ecds,
                    "ecds_filters": [
                        {
                            "version_info": ",".join(peers),
                            "ecds_filter": {
                                "name": "edge_rbac",
                                "typed_config": {
                                    # No peer (admitting nobody): ALLOW without policies.
                                    "rules": {
                                        "policies": {
                                            "edge_proxy": {
                                                "permissions": [{"any": True}],
                                                "principals": principals,
                                            }
                                        }
                                    }
                                    if peers
                                    else {},
                                    "stat_prefix": "edge_only",
                                },
                            },
                        }
                    ],
                },
            ]
        },
        indent=1,
    )
    chunks = "".join(
        f"{len(body[i : i + chunk]):x}\r\n{body[i : i + chunk]}\r\n"
        for i in range(0, len(body), chunk)
    )
    return (
        "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\nconnection: close\r\n"
        f"transfer-encoding: chunked\r\n\r\n{chunks}0\r\n\r\n"
    )


def edge_proxy(address="10.0.1.7", *, name="dokploy-traefik", aliases=()):
    """Dokploy's Traefik (another project) on the edge network, answering to its name."""
    found = container(name, "running", project="dokploy", service="traefik", pid=7)
    found["NetworkSettings"] = {
        "Networks": {
            EDGE: {
                "IPAddress": address,
                "DNSNames": [name, found["Id"][:12], *aliases],
                "Aliases": list(aliases),
            }
        }
    }
    return found


def edge_network(*members):
    """dokploy-network with the given containers attached."""
    found = network(EDGE, "10.0.1.0/24")
    found["Containers"] = {c["Id"]: {"Name": c["Name"].lstrip("/")} for c in members}
    return found


def runtime_container(service, networks, env, *, started="2026-11-26T15:00:00Z"):
    found = container(f"nest-{service}-1", "running", service=service, pid=42, started=started)
    found["Config"]["Env"] = [f"{k}={v}" for k, v in env.items()]
    found["NetworkSettings"] = {
        "Networks": {
            name: {"IPAddress": address, "DNSNames": names, "Aliases": names}
            for name, (address, names) in networks.items()
        }
    }
    return found


class RuntimeDocker(FakeDocker):
    """Also answers `docker exec`: getent in the gateway, the detached probe, and each
    container's socket tables. The gateway's table read names the probe's socket
    inode (`probe_inode`) only when it is given the probe's token."""

    def __init__(
        self,
        containers,
        *,
        resolves,
        sockets,
        probe=0,
        probe_inode=PROBE_INODE,
        networks=(),
        edge=None,
    ):
        super().__init__(containers=containers, networks=networks)
        self.resolves = resolves  # gateway getent answer, or None when it fails
        self.sockets = sockets  # container ID -> socket table text, or None (read fails)
        self.probe = probe  # exit status of `docker exec --detach`
        self.probe_inode = probe_inode  # None: the probe never connected
        self.token = None
        # The edge proxy as the gateway sees it: what the edge name resolves to, the
        # peers in edge-rbac.yaml and in Envoy's admin dump, and the watcher's state
        # (None: that read fails).
        self.edge = {
            "name": "dokploy-traefik",
            "resolves": ["10.0.1.7"],
            "rendered": ["10.0.1.7/32"],
            "enforced": ["10.0.1.7/32"],
            # Confirmed just now by a running watcher.
            "state": f"status=ok\npeer=10.0.1.7/32\nchecked={int(time.time())}\nreason=\n",
            **(edge or {}),
        }

    def __call__(self, argv):
        argv = list(argv)
        if argv[:2] != ["docker", "exec"]:
            return super().__call__(argv)
        self.calls.append(argv)
        R = doctor.Result
        rest = argv[2:]
        if rest[0] == "--detach":
            assert rest[2:4] == ["bash", "-c"] and "/dev/tcp/" in rest[4], rest
            self.token = rest[5]
            assert self.token.startswith("nest-doctor-probe-"), rest
            return R(self.probe, "")
        target, command = rest[0], rest[1:]
        if command[0] == "getent":
            answer = self.edge["resolves"] if command[2] == self.edge["name"] else self.resolves
            if answer is None:
                return R(2, "")
            return R(0, "".join(f"{a} STREAM {command[2]}\n{a} DGRAM\n" for a in answer))
        if command[0] == "cat" and command[1].endswith("/edge-rbac.yaml"):
            if self.edge["rendered"] is None:
                return R(1, "", "cat: No such file or directory")
            return R(0, "".join(rbac_file(*p.split("/")) for p in self.edge["rendered"]))
        if command[0] == "cat" and command[1].endswith("/edge-proxy.state"):
            if self.edge["state"] is None:
                return R(1, "", "cat: No such file or directory")
            return R(0, self.edge["state"])
        if command[:2] == ["bash", "-c"] and command[2] == doctor.ADMIN_GET:
            assert command[5] == "/config_dump", command
            if self.edge["enforced"] is None:
                return R(1, "", "bash: connect: Connection refused")
            if self.edge["enforced"] == "absent":  # an Envoy without the ECDS filter
                return R(0, 'HTTP/1.1 200 OK\r\ncontent-length: 16\r\n\r\n{"configs": []}\n')
            return R(0, admin_response(self.edge["enforced"]))
        if command[:2] == ["sh", "-c"]:
            text = self.sockets.get(target)
            if text is None:
                return R(3, "", "cat: /proc/net/tcp: Permission denied")
            if command[3:] == ["sockets", self.token] and self.probe_inode is not None:
                text = f"probe socket:[{self.probe_inode}]\n" + text
            return R(0, text)
        raise AssertionError(f"unexpected exec {argv}")


class GatewayRuntimeTests(unittest.TestCase):
    """#109: what the running gateway and Controller actually do, from recorded answers
    shaped like the 2026-11-26 staging host (Controller .2 and Envoy .3 on grpc-origin,
    both also on dokploy-network)."""

    CONTROLLER_ENV: ClassVar[dict[str, str]] = {
        "NEST_GRPC_TRUSTED_PROXIES": "10.253.250.3/32",
        "NEST_GRPC_ALLOWED_PEERS": "10.253.250.3/32,172.20.0.0/16",
        "NEST_DATABASE_PASSWORD": "never-printed-secret",
        "NEST_GOOGLE_CLIENT_SECRET": "GOCSPX-never-printed",
    }

    def setUp(self):
        patcher = mock.patch.object(doctor.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def deployment(self, *, upstream="controller-grpc-origin:50051", generic_on_edge=False, **env):
        origin_names = ["nest-controller-1", "controller", "controller-grpc-origin"]
        edge_names = ["nest-controller-1", "controller"]
        if generic_on_edge:
            origin_names = ["nest-controller-1", "controller"]
        controller = runtime_container(
            "controller",
            {
                ORIGIN: ("10.253.250.2", origin_names),
                EDGE: ("10.0.1.12", edge_names),
                "nest_tailnet": ("172.20.0.3", ["nest-controller-1", "controller"]),
            },
            {**self.CONTROLLER_ENV, **env},
        )
        gateway = runtime_container(
            "grpc-gateway",
            {
                ORIGIN: ("10.253.250.3", ["nest-grpc-gateway-1"]),
                EDGE: ("10.0.1.13", ["nest-grpc-gateway-1", "nest-grpc-gateway"]),
            },
            {"NEST_GRPC_UPSTREAM": upstream, "NEST_GRPC_EDGE_PROXY": "10.0.1.7/32"},
            started="2026-11-26T15:00:05Z",
        )
        gateway["NetworkSettings"]["Networks"][ORIGIN]["IPAMConfig"] = {
            "IPv4Address": "10.253.250.3"
        }
        return controller, gateway

    def origin(self, ip_range="10.253.250.2/32"):
        """grpc-origin as Docker reports it, with the range that leaves out the gateway."""
        found = network(ORIGIN, "10.253.250.0/28")
        if ip_range:
            found["IPAM"]["Config"][0]["IPRange"] = ip_range
        return found

    def dual_stack_edge(self, controller, gateway):
        """Both containers also get a native IPv6 address on the edge network."""
        controller["NetworkSettings"]["Networks"][EDGE]["GlobalIPv6Address"] = "fd00:1::12"
        gateway["NetworkSettings"]["Networks"][EDGE]["GlobalIPv6Address"] = "fd00:1::13"

    def run_runtime(self, fake):
        return run(["gateway-runtime", "--project", "nest"], fake)

    def healthy(self, controller, gateway, edge_proxies=None, **overrides):
        proxies = [edge_proxy()] if edge_proxies is None else edge_proxies
        options = {
            "resolves": ["10.253.250.2"],
            "sockets": {gateway["Id"]: proc_tcp(PROBE), controller["Id"]: proc_tcp(MIRROR)},
            "networks": [edge_network(*proxies, gateway), self.origin()],
        }
        options.update(overrides)
        return RuntimeDocker([controller, gateway, *proxies], **options)

    def following(self):
        """A deployment whose gateway follows dokploy-traefik (NEST_GRPC_EDGE_PROXY unset)."""
        controller, gateway = self.deployment()
        gateway["Config"]["Env"] = [
            e for e in gateway["Config"]["Env"] if not e.startswith("NEST_GRPC_EDGE_PROXY=")
        ]
        return controller, gateway

    def edge_line(self, out):
        return next(line for line in out.splitlines() if " edge_proxy_runtime: " in line)

    def test_a_followed_edge_proxy_passes(self):
        controller, gateway = self.following()
        code, out = self.run_runtime(self.healthy(controller, gateway))
        self.assertEqual(code, 0, out)
        self.assertEqual(
            self.edge_line(out),
            "PASS edge_proxy_runtime: Envoy admits only 10.0.1.7/32, which is dokploy-traefik "
            f"on {EDGE} (following dokploy-traefik)",
        )
        # A longer refresh widens the watcher's window as --health does (3 x 60 s).
        controller, gateway = self.following()
        gateway["Config"]["Env"].append("NEST_GRPC_EDGE_PROXY_REFRESH=60")
        state = f"status=ok\npeer=10.0.1.7/32\nchecked={int(time.time()) - 100}\n"
        code, out = self.run_runtime(self.healthy(controller, gateway, edge={"state": state}))
        self.assertEqual(code, 0, out)

    def test_the_2026_12_06_outage_fails(self):
        """Traefik was recreated and moved from .54 to .19; the pinned gateway kept .54."""
        controller, gateway = self.deployment()
        gateway["Config"]["Env"] = [
            "NEST_GRPC_UPSTREAM=controller-grpc-origin:50051",
            "NEST_GRPC_EDGE_PROXY=10.0.1.54/32",
        ]
        edge = {"rendered": ["10.0.1.54/32"], "enforced": ["10.0.1.54/32"]}
        fake = self.healthy(controller, gateway, [edge_proxy("10.0.1.19")], edge=edge)
        code, out = self.run_runtime(fake)
        self.assertEqual(code, 1, out)
        line = self.edge_line(out)
        self.assertTrue(line.startswith("FAIL"), line)
        self.assertIn("pinned by NEST_GRPC_EDGE_PROXY=10.0.1.54/32", line)
        self.assertIn(
            f"Envoy admits 10.0.1.54/32 but dokploy-traefik is 10.0.1.19/32 on {EDGE}", line
        )
        self.assertIn("unset NEST_GRPC_EDGE_PROXY so the gateway follows dokploy-traefik", line)
        # A setting that matches the edge proxy but an Envoy that still enforces the old
        # peer (not recreated since): the RBAC peer in effect is what counts.
        gateway["Config"]["Env"][1] = "NEST_GRPC_EDGE_PROXY=10.0.1.19/32"
        code, out = self.run_runtime(
            self.healthy(controller, gateway, [edge_proxy("10.0.1.19")], edge=edge)
        )
        self.assertEqual(code, 1, out)
        self.assertIn("Envoy admits 10.0.1.54/32 but dokploy-traefik is 10.0.1.19/32", out)

    def test_followed_edge_proxy_mismatches_fail(self):
        moved = {
            "rendered": ["10.0.1.7/32"],
            "enforced": ["10.0.1.7/32"],
            "resolves": ["10.0.1.19"],
        }
        cases = {
            "Envoy still on the old peer": (
                [edge_proxy("10.0.1.19")],
                {
                    **moved,
                    "state": "status=stale\npeer=10.0.1.7/32\nreason=Envoy has not confirmed\n",
                },
                [
                    f"Envoy admits 10.0.1.7/32 but dokploy-traefik is 10.0.1.19/32 on {EDGE}",
                    "edge watcher reports stale: Envoy has not confirmed",
                ],
            ),
            "file not loaded": (
                None,
                {"rendered": ["10.0.1.9/32"]},
                ["edge-rbac.yaml has 10.0.1.9/32 but Envoy enforces 10.0.1.7/32"],
            ),
            "ambiguous name": (
                None,
                {"resolves": ["10.0.1.7", "10.0.1.66"]},
                ["dokploy-traefik resolves inside the gateway to 10.0.1.66, 10.0.1.7"],
            ),
            "watcher stopped": (None, {"state": None}, ["edge watcher reports no state"]),
            # Review of #182: a watcher that stopped leaves its last ok behind; the
            # same window as --health (three intervals, at least 30 s) applies.
            "watcher stopped after ok": (
                None,
                {"state": "status=ok\npeer=10.0.1.7/32\nchecked=1\nreason=\n"},
                ["edge watcher last confirmed the peer", "it has stopped"],
            ),
            "ok just past the window": (
                None,
                {"state": f"status=ok\npeer=10.0.1.7/32\nchecked={int(time.time()) - 45}\n"},
                ["more than 30 s"],
            ),
            "ok without a time": (
                None,
                {"state": "status=ok\npeer=10.0.1.7/32\nchecked=soon\n"},
                ["edge watcher state has no valid time (soon)"],
            ),
            "rbac file unreadable": (
                None,
                {"rendered": None},
                ["could not read /tmp/nest-grpc/edge/edge-rbac.yaml"],
            ),
            # The name was ambiguous, so the watcher made Envoy admit no one.
            "refused after a second claimant": (
                None,
                {
                    "enforced": [],
                    "rendered": [],
                    "state": "status=refused\npeer=none\nreason=dokploy-traefik resolves to 2 addresses\n",
                },
                [
                    f"Envoy admits no peer but dokploy-traefik is 10.0.1.7/32 on {EDGE}",
                    "edge watcher reports refused: dokploy-traefik resolves to 2 addresses",
                ],
            ),
            "admin unreadable": (
                None,
                {"enforced": None},
                ["could not read the RBAC peer in effect"],
            ),
            "gateway from before this change": (
                None,
                {"enforced": "absent", "rendered": None, "state": None},
                ["could not read the RBAC peer in effect", "loaded from edge-rbac.yaml"],
            ),
            "wide peer in effect": (
                None,
                {"enforced": ["10.0.1.0/24"], "rendered": ["10.0.1.0/24"]},
                ["Envoy admits 10.0.1.0/24 but dokploy-traefik is 10.0.1.7/32"],
            ),
            "two containers claim the name": (
                [
                    edge_proxy(),
                    edge_proxy("10.0.1.66", name="impostor", aliases=["dokploy-traefik"]),
                ],
                {},
                [
                    "dokploy-traefik names 2 containers on dokploy-network (dokploy-traefik, impostor)"
                ],
            ),
            "no edge proxy": ([], {}, ["dokploy-traefik names 0 containers on dokploy-network"]),
        }
        for label, (proxies, edge, messages) in cases.items():
            with self.subTest(label):
                controller, gateway = self.following()
                fake = self.healthy(controller, gateway, proxies, edge=edge)
                code, out = self.run_runtime(fake)
                self.assertEqual(code, 1, out)
                line = self.edge_line(out)
                self.assertTrue(line.startswith("FAIL edge_proxy_runtime"), line)
                for message in messages:
                    self.assertIn(message, line)

    def test_http_body_dechunks_only_a_complete_200(self):
        response = admin_response(["10.0.1.7/32"], chunk=7)
        body = doctor.http_body(response)
        assert body is not None
        self.assertEqual(
            json.loads(body)["configs"][2]["ecds_filters"][0]["version_info"], "10.0.1.7/32"
        )
        self.assertEqual(doctor.http_body("HTTP/1.1 200 OK\r\nx: y\r\n\r\nplain"), "plain")
        for broken in (
            "HTTP/1.1 426 Upgrade Required\r\n\r\nUpgrade Required",
            "HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\nzz\r\nx\r\n",
            "HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n5\r\nab",
            "garbage",
        ):
            self.assertIsNone(doctor.http_body(broken), broken)

    def test_current_configuration_passes_with_socket_evidence(self):
        controller, gateway = self.deployment()
        fake = self.healthy(controller, gateway)
        code, out = self.run_runtime(fake)
        self.assertEqual(code, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertIn("PASS upstream_dns: controller-grpc-origin -> 10.253.250.2 only", out)
        self.assertIn(
            "PASS private_path: probe 10.253.250.3:41000 -> 10.253.250.2:50051 seen from both ends",
            out,
        )
        for secret in ("never-printed-secret", "GOCSPX-never-printed"):
            self.assertNotIn(secret, out)
        # The gateway's table read looked for this run's probe token, and the
        # Controller's read is the strict table script.
        reads = [c for c in fake.calls if c[:2] == ["docker", "exec"] and c[3:5] == ["sh", "-c"]]
        self.assertIn(["sockets", fake.token], [c[6:] for c in reads])
        self.assertIn(doctor.SOCKET_TABLES, [c[5] for c in reads])

    def test_staging_topology_with_the_generic_name_fails(self):
        """The observed failure: `controller` resolves to the edge address and the
        Controller's socket shows the gateway's edge address."""
        controller, gateway = self.deployment(upstream="controller:50051", generic_on_edge=True)
        fake = self.healthy(
            controller,
            gateway,
            resolves=["10.0.1.12"],
            sockets={
                gateway["Id"]: proc_tcp(("10.0.1.13", 41000, "10.0.1.12", 50051, PROBE_INODE)),
                controller["Id"]: proc_tcp6(("10.0.1.12", 50051, "10.0.1.13", 41000)),
            },
        )
        code, out = self.run_runtime(fake)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL upstream_setting: NEST_GRPC_UPSTREAM is controller:50051", out)
        self.assertIn(f"FAIL upstream_alias: controller is a Controller name on {EDGE}", out)
        self.assertIn("FAIL upstream_dns: controller resolves inside the gateway to 10.0.1.12", out)
        self.assertIn(
            "FAIL private_path: the probe connected 10.0.1.13 -> 10.0.1.12:50051, not "
            "10.253.250.3 -> 10.253.250.2:50051",
            out,
        )

    def test_ipv4_mapped_controller_sockets_are_recognised(self):
        """A dual-stack Controller lists the gateway as ::ffff:10.253.250.3."""
        controller, gateway = self.deployment()
        sockets = {gateway["Id"]: proc_tcp(PROBE), controller["Id"]: proc_tcp6(MIRROR)}
        code, out = self.run_runtime(self.healthy(controller, gateway, sockets=sockets))
        self.assertEqual(code, 0, out)
        self.assertIn(
            "every gateway connection to the Controller is 10.253.250.3 -> 10.253.250.2", out
        )

    def test_any_gateway_connection_over_the_edge_fails(self):
        controller, gateway = self.deployment()
        sockets = {
            gateway["Id"]: proc_tcp(PROBE),
            controller["Id"]: proc_tcp(
                MIRROR,
                ("10.0.1.12", 50051, "10.0.1.13", 41002),  # a pooled Envoy connection
                ("172.20.0.3", 50051, "172.20.0.2", 40000),  # Tailscale Serve: not the gateway
            ),
        }
        code, out = self.run_runtime(self.healthy(controller, gateway, sockets=sockets))
        self.assertEqual(code, 1, out)
        self.assertIn(
            "FAIL private_path: the gateway also reaches the Controller as 10.0.1.13 -> 10.0.1.12",
            out,
        )
        self.assertNotIn("172.20.0.2", out)

    def test_gateway_side_connection_to_another_controller_address_fails(self):
        """An origin-sourced connection to the Controller's edge address is refused too."""
        controller, gateway = self.deployment()
        sockets = {
            gateway["Id"]: proc_tcp(PROBE, ("10.253.250.3", 41005, "10.0.1.12", 50051)),
            controller["Id"]: proc_tcp(MIRROR),
        }
        code, out = self.run_runtime(self.healthy(controller, gateway, sockets=sockets))
        self.assertEqual(code, 1, out)
        self.assertIn("as 10.253.250.3 -> 10.0.1.12", out)

    def test_failed_probe_with_existing_healthy_sockets_fails(self):
        """#110 review: the detached probe is acknowledged at launch; pooled healthy
        connections must not stand in for a probe that never connected."""
        controller, gateway = self.deployment()
        pooled = ("10.253.250.3", 41000, "10.253.250.2", 50051, 4242)
        sockets = {gateway["Id"]: proc_tcp(pooled), controller["Id"]: proc_tcp(MIRROR)}
        fake = self.healthy(controller, gateway, sockets=sockets, probe_inode=None)
        code, out = self.run_runtime(fake)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL private_path: the probe never held a connection", out)
        # The probe socket named but absent from the tables is the same failure.
        code, out = self.run_runtime(self.healthy(controller, gateway, sockets=sockets))
        self.assertIn("FAIL private_path: the probe never held a connection", out)

    def test_probe_without_a_controller_mirror_fails(self):
        """The Controller must hold the exact mirror of the probe's 4-tuple."""
        controller, gateway = self.deployment()
        other = ("10.253.250.2", 50051, "10.253.250.3", 41999)
        sockets = {gateway["Id"]: proc_tcp(PROBE), controller["Id"]: proc_tcp(other)}
        code, out = self.run_runtime(self.healthy(controller, gateway, sockets=sockets))
        self.assertEqual(code, 1, out)
        self.assertIn(
            "FAIL private_path: the Controller holds no connection from 10.253.250.3:41000", out
        )

    def test_probe_to_the_wrong_destination_fails(self):
        controller, gateway = self.deployment()
        for probe in (
            ("10.253.250.3", 41000, "10.253.250.9", 50051, PROBE_INODE),  # another host
            ("10.253.250.3", 41000, "10.253.250.2", 50052, PROBE_INODE),  # another port
        ):
            with self.subTest(probe=probe):
                mirror = (probe[2], probe[3], probe[0], probe[1])
                sockets = {gateway["Id"]: proc_tcp(probe), controller["Id"]: proc_tcp(mirror)}
                code, out = self.run_runtime(self.healthy(controller, gateway, sockets=sockets))
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL private_path: the probe connected", out)

    def test_dual_stack_edge_allowlist_fails(self):
        """#110 review: an IPv6 allowlist entry admits a native IPv6 peer, so the
        gateway's IPv6 edge address counts as a non-origin address."""
        controller, gateway = self.deployment(
            NEST_GRPC_ALLOWED_PEERS="10.253.250.3/32,172.20.0.0/16,fd00:1::/64"
        )
        self.dual_stack_edge(controller, gateway)
        code, out = self.run_runtime(self.healthy(controller, gateway))
        self.assertEqual(code, 1, out)
        self.assertIn(
            "FAIL controller_trust: NEST_GRPC_ALLOWED_PEERS admits the gateway's non-origin "
            "address fd00:1::13",
            out,
        )
        # A healthy IPv4 probe and no IPv6 allowlist: the dual-stack edge alone passes.
        controller, gateway = self.deployment()
        self.dual_stack_edge(controller, gateway)
        code, out = self.run_runtime(self.healthy(controller, gateway))
        self.assertEqual(code, 0, out)

    def test_dual_stack_edge_socket_fails(self):
        """A held native IPv6 edge connection fails, though the IPv4 probe is healthy."""
        controller, gateway = self.deployment()
        self.dual_stack_edge(controller, gateway)
        sockets = {
            gateway["Id"]: proc_tcp(PROBE),
            controller["Id"]: proc_tcp(MIRROR)
            + proc_tcp6(("fd00:1::12", 50051, "fd00:1::13", 41007)),
        }
        code, out = self.run_runtime(self.healthy(controller, gateway, sockets=sockets))
        self.assertEqual(code, 1, out)
        self.assertIn("as fd00:1::13 -> fd00:1::12", out)

    def test_wrong_or_extra_addresses_fail(self):
        controller, gateway = self.deployment()
        for resolves in (["10.253.250.2", "10.0.1.12"], ["10.253.250.9"], []):
            with self.subTest(resolves=resolves):
                code, out = self.run_runtime(self.healthy(controller, gateway, resolves=resolves))
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL upstream_dns", out)

    def test_alias_on_another_network_fails(self):
        controller, gateway = self.deployment()
        controller["NetworkSettings"]["Networks"][EDGE]["DNSNames"].append("controller-grpc-origin")
        code, out = self.run_runtime(self.healthy(controller, gateway))
        self.assertEqual(code, 1, out)
        self.assertIn(
            f"FAIL upstream_alias: controller-grpc-origin is a Controller name on {EDGE}, {ORIGIN}",
            out,
        )

    def test_widened_trust_fails(self):
        for env, message in (
            ({"NEST_GRPC_TRUSTED_PROXIES": "10.0.1.0/24"}, "is 10.0.1.0/24, not 10.253.250.3/32"),
            (
                {"NEST_GRPC_ALLOWED_PEERS": "10.253.250.3/32,10.0.1.0/24"},
                "NEST_GRPC_ALLOWED_PEERS admits the gateway's non-origin address 10.0.1.13",
            ),
            ({"NEST_GRPC_ALLOWED_PEERS": "172.20.0.0/16"}, "does not admit 10.253.250.3/32"),
            ({"NEST_GRPC_TRUSTED_PROXIES": "not-a-network"}, "does not parse"),
            # #109 review: a mapped-form entry covering the edge address would admit it
            # in an older guard; it is refused, never skipped as "IPv6".
            (
                {"NEST_GRPC_ALLOWED_PEERS": "10.253.250.3/32,::ffff:10.0.1.0/120"},
                "::ffff:10.0.1.0/120 is an IPv4-mapped IPv6 network",
            ),
            (
                {"NEST_GRPC_TRUSTED_PROXIES": "::ffff:10.253.250.3/128"},
                "is an IPv4-mapped IPv6 network",
            ),
        ):
            with self.subTest(env):
                controller, gateway = self.deployment(**env)
                code, out = self.run_runtime(self.healthy(controller, gateway))
                self.assertEqual(code, 1, out)
                self.assertIn("FAIL controller_trust", out)
                self.assertIn(message, out)

    def test_unavailable_checks_fail(self):
        controller, gateway = self.deployment()
        for label, overrides, message in (
            ("getent", {"resolves": None}, "FAIL upstream_dns"),
            ("probe launch", {"probe": 1}, "FAIL private_path: could not start the probe"),
            (
                "gateway table",
                {"sockets": {gateway["Id"]: None, controller["Id"]: proc_tcp(MIRROR)}},
                "FAIL private_path: could not read a socket table",
            ),
            (
                "Controller table",
                {"sockets": {gateway["Id"]: proc_tcp(PROBE), controller["Id"]: None}},
                "in the Controller",
            ),
            (
                "no connection",
                {"sockets": {gateway["Id"]: proc_tcp(), controller["Id"]: proc_tcp()}},
                "FAIL private_path: the probe never held a connection",
            ),
        ):
            with self.subTest(label):
                code, out = self.run_runtime(self.healthy(controller, gateway, **overrides))
                self.assertEqual(code, 1, out)
                self.assertIn(message, out)

    def test_stale_or_missing_containers_fail(self):
        controller, gateway = self.deployment()
        _, stale = self.deployment()
        fake = RuntimeDocker([controller, gateway, stale], resolves=["10.253.250.2"], sockets={})
        code, out = self.run_runtime(fake)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL grpc-gateway_container: 2 running grpc-gateway containers", out)
        gateway["State"]["Status"] = "restarting"
        code, out = self.run_runtime(RuntimeDocker([controller, gateway], resolves=[], sockets={}))
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL grpc-gateway_container: no running grpc-gateway container", out)
        self.assertIn("found: restarting", out)

    def test_gateway_that_lost_its_address_names_the_holder(self):
        controller, gateway = self.deployment()
        gateway["State"]["Status"] = "created"
        gateway["NetworkSettings"]["Networks"][ORIGIN] = {
            "IPAddress": "",
            "IPAMConfig": {"IPv4Address": "10.253.250.2"},
        }
        origin = network(ORIGIN, "10.253.250.0/28")
        origin["Containers"] = {
            controller["Id"]: {"Name": "nest-controller-1", "IPv4Address": "10.253.250.2/28"}
        }
        code, out = self.run_runtime(self.healthy(controller, gateway, networks=[origin]))
        self.assertEqual(code, 1)
        self.assertIn("FAIL grpc-gateway_container", out)
        self.assertIn("FAIL origin_gateway_free: 10.253.250.2", out)
        self.assertIn("held by nest-controller-1", out)

    def test_what_docker_gave_the_gateway_and_the_network_counts(self):
        """#494: a Compose that reattaches the gateway without its address, or keeps the
        old network, leaves two healthy containers."""
        label = "subnet=10.253.250.0/28 range={}"
        for name, change, expected in (
            ("reattached", {"config": None}, "FAIL origin_address: the gateway has no fixed"),
            (
                "another address",
                {"config": {"IPv4Address": "10.253.250.4"}},
                "FAIL origin_address: the gateway has 10.253.250.3 on nest_grpc-origin, not",
            ),
            ("no range", {"range": None}, "FAIL origin_range: nest_grpc-origin has no address"),
            (
                "holds the gateway",
                {"range": "10.253.250.0/29"},
                "FAIL origin_range: nest_grpc-origin's range 10.253.250.0/29 holds the",
            ),
            (
                "Controller outside",
                {"range": "10.253.250.8/29"},
                "FAIL origin_range: the Controller has 10.253.250.2, outside",
            ),
            (
                "an old range kept",
                {"label": label.format("10.253.250.8/29")},
                (
                    "FAIL origin_range: nest_grpc-origin has the range 10.253.250.2/32, but the "
                    "deployment sets 10.253.250.8/29"
                ),
            ),
            (
                "not inspectable",
                {"gone": True},
                (
                    "FAIL origin_range: could not inspect nest_grpc-origin; "
                    "docker network inspect failed: unusable answer"
                ),
            ),
        ):
            with self.subTest(name):
                controller, gateway = self.deployment()
                if "config" in change:
                    gateway["NetworkSettings"]["Networks"][ORIGIN]["IPAMConfig"] = change["config"]
                if "label" in change:
                    gateway["Config"]["Labels"][doctor.ORIGIN_LABEL] = change["label"]
                networks = [edge_network(edge_proxy(), gateway)]
                if "gone" not in change:
                    networks.append(self.origin(change.get("range", "10.253.250.2/32")))
                fake = self.healthy(controller, gateway, networks=networks)
                code, out = self.run_runtime(fake)
                self.assertEqual(code, 1, out)
                self.assertIn(expected, out)
                self.assertIn(
                    "(docs/source/deployment-recovery.md)" if "gone" not in change else "", out
                )
        controller, gateway = self.deployment()
        gateway["Config"]["Labels"][doctor.ORIGIN_LABEL] = label.format("10.253.250.2/32")
        code, out = self.run_runtime(self.healthy(controller, gateway))
        self.assertEqual(code, 0, out)
        self.assertIn("PASS origin_address", out)
        self.assertIn("PASS origin_range", out)

    def test_a_failed_origin_network_inspect_reports_step_exit_code_and_safe_command(self):
        canary = "origin-inspect-canary-91d7"
        controller, gateway = self.deployment()
        fake = self.healthy(controller, gateway)
        original = fake.__call__

        def failing(argv):
            if list(argv) == ["docker", "network", "inspect", ORIGIN]:
                fake.calls.append(list(argv))
                return doctor.Result(7, canary, f"Error: {canary}")
            return original(argv)

        code, out = self.run_runtime(failing)
        self.assertEqual(code, 1, out)
        line = next(l for l in out.splitlines() if " origin_range: " in l)
        self.assertIn(f"could not inspect {ORIGIN}", line)
        self.assertIn("docker network inspect failed: exit code 7", line)
        self.assertIn(
            f"run it by hand to see why: docker network inspect {ORIGIN} >/dev/null", line
        )
        self.assertNotIn(canary, out)

    def test_origin_network_absent_or_unreadable_for_a_stopped_gateway(self):
        controller, gateway = self.deployment()
        gateway["State"]["Status"] = "created"
        target = ["docker", "network", "inspect", ORIGIN]
        canary = "gateway-network-canary-3e6a"
        base = self.healthy(controller, gateway, networks=[edge_network(edge_proxy(), gateway)])

        def wrapping(answer):
            def run(argv):
                if list(argv) == target:
                    return answer
                return base(argv)

            return run

        # Docker's real text for a missing network: no origin_gateway_free line.
        absent = wrapping(
            doctor.Result(1, "", f"Error response from daemon: network {ORIGIN} not found")
        )
        code, out = self.run_runtime(absent)
        self.assertEqual(code, 1, out)
        self.assertNotIn("origin_gateway_free", out)
        self.assertNotIn("could not inspect", out)

        unreachable = wrapping(
            doctor.Result(
                1,
                canary,
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                f"Is the docker daemon running? {canary}",
            )
        )
        code, out = self.run_runtime(unreachable)
        self.assertEqual(code, 1, out)
        line = next(l for l in out.splitlines() if " origin_gateway_free: " in l)
        self.assertIn(f"could not inspect {ORIGIN}", line)
        self.assertIn("docker network inspect failed: exit code 1", line)
        self.assertIn(
            f"run it by hand to see why: docker network inspect {ORIGIN} >/dev/null", line
        )
        self.assertNotIn(canary, out)
        self.assertNotIn("Cannot connect", out)

    @unittest.skipUnless(CHECKOUT, "requires the repository checkout")
    def test_the_controller_and_the_gateway_carry_the_subnet_and_range(self):
        compose = (ROOT / "compose.dokploy.yaml").read_text()
        value = (
            f'      {doctor.ORIGIN_LABEL}: "subnet=${{NEST_GRPC_ORIGIN_SUBNET:-172.31.250.0/28}} '
            'range=${NEST_GRPC_ORIGIN_IP_RANGE:-none}"\n'
        )
        services = re.split(r"(?m)^  (?=[a-z][a-z-]*:$)", compose)
        self.assertEqual(
            sorted(s.partition(":")[0] for s in services if value in s),
            ["controller", "grpc-gateway"],
        )

    def test_controller_restarted_after_the_gateway_is_reported(self):
        controller, gateway = self.deployment()
        controller["State"]["StartedAt"] = "2026-11-26T16:00:00Z"
        code, out = self.run_runtime(self.healthy(controller, gateway))
        self.assertEqual(code, 0, out)
        self.assertIn("WARN containers: the Controller was (re)started after the gateway", out)

    def test_failed_calls_report_step_exit_code_and_safe_hint_without_output(self):
        canary = "gateway-failure-canary-6d1f"

        class CanaryRuntimeDocker(RuntimeDocker):
            def __call__(self, argv):
                result = super().__call__(argv)
                if result.returncode != 0:
                    return doctor.Result(result.returncode, canary, canary)
                return result

        controller, gateway = self.following()

        def make(*, resolves="default", sockets=None, **options):
            if resolves == "default":
                resolves = ["10.253.250.2"]
            if sockets is None:
                sockets = {gateway["Id"]: proc_tcp(PROBE), controller["Id"]: proc_tcp(MIRROR)}
            proxy = edge_proxy()
            return CanaryRuntimeDocker(
                [controller, gateway, proxy],
                resolves=resolves,
                sockets=sockets,
                networks=[edge_network(proxy, gateway), self.origin()],
                **options,
            )

        edge_hint = f"docker exec {gateway['Id']}"
        cases = (
            (
                "upstream getent",
                lambda: make(resolves=None),
                None,
                (
                    "does not resolve inside the gateway; docker exec failed: exit code 2; "
                    f"run it by hand to see why: {edge_hint} getent ahosts "
                    "controller-grpc-origin >/dev/null"
                ),
                False,
            ),
            (
                "edge getent",
                lambda: make(edge={"resolves": None}),
                "edge_proxy_runtime",
                (
                    "dokploy-traefik could not be resolved inside the gateway; docker exec "
                    f"failed: exit code 2; run it by hand to see why: {edge_hint} getent "
                    "ahosts dokploy-traefik >/dev/null"
                ),
                False,
            ),
            (
                "rbac read",
                lambda: make(edge={"rendered": None}),
                "edge_proxy_runtime",
                (
                    "could not read /tmp/nest-grpc/edge/edge-rbac.yaml in the gateway; "
                    f"docker exec failed: exit code 1; run it by hand to see why: {edge_hint} "
                    "cat /tmp/nest-grpc/edge/edge-rbac.yaml >/dev/null"
                ),
                False,
            ),
            (
                "watcher state read",
                lambda: make(edge={"state": None}),
                "edge_proxy_runtime",
                (
                    "edge watcher reports no state; docker exec failed: exit code 1; run it "
                    f"by hand to see why: {edge_hint} cat "
                    "/tmp/nest-grpc/edge-proxy.state >/dev/null"
                ),
                False,
            ),
            (
                "admin probe script",
                lambda: make(edge={"enforced": None}),
                "edge_proxy_runtime",
                (
                    "could not read the RBAC peer in effect from Envoy's admin port 9901 in "
                    "the gateway; docker exec failed: exit code 1;"
                ),
                True,
            ),
            (
                "probe launch",
                lambda: make(probe=1),
                None,
                (
                    "could not start the probe in the gateway (needs bash); docker exec "
                    "failed: exit code 1"
                ),
                True,
            ),
            (
                "gateway socket table",
                lambda: make(sockets={gateway["Id"]: None, controller["Id"]: proc_tcp(MIRROR)}),
                None,
                (
                    "could not read a socket table (/proc/net/tcp or an existing "
                    "/proc/net/tcp6) in the gateway; docker exec failed: exit code 3"
                ),
                True,
            ),
            (
                "Controller socket table",
                lambda: make(sockets={gateway["Id"]: proc_tcp(PROBE), controller["Id"]: None}),
                None,
                (
                    "could not read a socket table (/proc/net/tcp or an existing "
                    "/proc/net/tcp6) in the Controller; docker exec failed: exit code 3"
                ),
                True,
            ),
        )
        for label, make_fake, check, expected, script_probe in cases:
            with self.subTest(label):
                code, out = self.run_runtime(make_fake())
                self.assertEqual(code, 1, out)
                line = self.edge_line(out) if check else out
                self.assertIn(expected, line)
                self.assertNotIn(canary, out)
                if script_probe:
                    self.assertNotIn("run it by hand", out)
                    self.assertNotIn("bash -c", out)
                    self.assertNotIn("sh -c", out)
                # A failed getent answer is never read as addresses.
                self.assertNotIn("resolves inside the gateway to", out)

    def test_parse_proc_net_byte_order(self):
        text = proc_tcp(PROBE)
        ((local, lport, remote, rport, inode),) = doctor.parse_proc_net(text, "little")
        self.assertEqual(
            (str(local), lport, str(remote), rport, inode),
            ("10.253.250.3", 41000, "10.253.250.2", 50051, PROBE_INODE),
        )
        big = "   1: 0AFDFA03:A028 0AFDFA02:C383 01 0 0 0 101 0 31337 1 0\n"
        ((local, _, remote, _, inode),) = doctor.parse_proc_net(big, "big")
        self.assertEqual((str(local), str(remote), inode), ("10.253.250.3", "10.253.250.2", 31337))
        native = doctor.parse_proc_net(proc_tcp6(("fd00:1::12", 50051, "fd00:1::13", 1)))
        self.assertEqual([str(native[0][0]), str(native[0][2])], ["fd00:1::12", "fd00:1::13"])
        self.assertEqual(doctor.parse_proc_net("   1: zz:1 yy:2 01 0 0 0 0 0 1\n"), [])
        self.assertEqual(doctor.parse_proc_net("   1: 0AFDFA03:A028 0AFDFA02:C383 01\n"), [])


class SocketTableScriptTests(unittest.TestCase):
    """The table scripts the doctor runs in the containers, against a stand-in /proc."""

    def run_script(self, script, proc, *args):
        text = script.replace("/proc/net/", f"{proc}/net/").replace(
            "/proc/[0-9]*", f"{proc}/[0-9]*"
        )
        return subprocess.run(
            ["sh", "-c", text, "sockets", *args], capture_output=True, text=True, check=False
        )

    def setUp(self):
        self.proc = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.proc / "net").mkdir()
        (self.proc / "net" / "tcp").write_text(proc_tcp(PROBE))

    def test_an_absent_tcp6_table_is_fine(self):
        result = self.run_script(doctor.SOCKET_TABLES, self.proc)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(doctor.parse_proc_net(result.stdout)), 1)

    def test_an_unreadable_existing_table_fails(self):
        (self.proc / "net" / "tcp6").mkdir()  # exists, but cat cannot read it
        result = self.run_script(doctor.SOCKET_TABLES, self.proc)
        self.assertEqual(result.returncode, 4)
        (self.proc / "net" / "tcp").unlink()
        result = self.run_script(doctor.SOCKET_TABLES, self.proc)
        self.assertEqual(result.returncode, 3)

    def test_the_probe_socket_is_found_by_its_token(self):
        token = "nest-doctor-probe-0123456789ab"
        for pid, cmdline, fd3 in (
            (
                "41",
                f"bash\0-c\0exec 3<>...\0{token}\0controller-grpc-origin\050051\0",
                "socket:[5555]",
            ),
            ("42", "bash\0-c\0exec 3<>...\0nest-doctor-probe-other\0", "socket:[6666]"),
            ("43", "envoy\0-c\0/tmp/nest-grpc/envoy.yaml\0", "socket:[7777]"),
            ("44", f"sh\0-c\0for p in ...\0sockets\0{token}\0", "pipe:[8888]"),
        ):
            (self.proc / pid / "fd").mkdir(parents=True)
            (self.proc / pid / "cmdline").write_text(cmdline)
            (self.proc / pid / "fd" / "3").symlink_to(fd3)
        result = self.run_script(doctor.PROBE_SOCKET, self.proc, token)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("probe socket:[5555]", result.stdout)
        self.assertNotIn("6666", result.stdout)
        self.assertNotIn("7777", result.stdout)
        self.assertNotIn("8888", result.stdout)  # the reader's own pipe, not a socket


@unittest.skipUnless(CHECKOUT, "requires the repository checkout")
class RunbookCommandTests(unittest.TestCase):
    """Every Compose command in the operator docs targets compose.dokploy.yaml, and
    every service they name exists there."""

    DOCS = ("hosted-rollout.md", "public-grpc-gateway.md", "deployment-recovery.md", "dokploy.md")

    def services(self):
        compose = (ROOT / "compose.dokploy.yaml").read_text()
        block = compose.split("\nservices:\n", 1)[1].split("\nnetworks:\n", 1)[0]
        return set(re.findall(r"^  ([a-z][a-z0-9-]*):$", block, re.MULTILINE))

    def commands(self):
        for name in self.DOCS:
            text = (ROOT / "docs" / "source" / name).read_text()
            for block in re.findall(r"```(?:bash|sh)\n(.*?)```", text, re.DOTALL):
                for line in block.replace("\\\n", " ").splitlines():
                    yield name, line.strip()

    def test_compose_commands_name_the_dokploy_file(self):
        for name, line in self.commands():
            if "docker compose" not in line or line.startswith("#"):
                continue
            command = line.split("#", 1)[0]
            if re.search(r"docker compose (ls|version)\b", command):
                continue
            with self.subTest(doc=name, line=line):
                self.assertRegex(command, r"-f \S*compose\.dokploy\.yaml\b")

    def test_named_services_exist(self):
        services = self.services()
        seen = 0
        for name, line in self.commands():
            match = re.search(
                # `-T` (no TTY, for piped input) takes no value; other options do.
                r"(?:^|\s|\()dc\s+(?:logs|exec|restart|up -d --force-recreate)\s+"
                r"((?:-T\s+|-[\w-]+\s+\S+\s+)*)([a-z][a-z0-9-]*)",
                line,
            )
            if match:
                seen += 1
                with self.subTest(doc=name, line=line):
                    self.assertIn(match.group(2), services)
        self.assertGreater(seen, 3)

    def test_the_helper_is_the_dokploy_invocation(self):
        text = (ROOT / "docs" / "source" / "hosted-rollout.md").read_text()
        self.assertIn(
            'dc() { docker compose -p "$APP" --project-directory "$CODE" -f "$CODE/compose.dokploy.yaml" --env-file "$CODE/.env" "$@"; }',
            text,
        )
        self.assertNotRegex(text, r"docker compose -p <appName> (logs|exec|restart)")


@unittest.skipUnless(CHECKOUT, "requires the repository checkout")
class TraefikRenderTests(unittest.TestCase):
    def render(self, *args):
        return subprocess.run(
            ["/bin/sh", str(RENDER), *args], capture_output=True, text=True, check=False, timeout=30
        )

    def test_version_selects_the_proxy_protocol_form(self):
        old = self.render("grpc.staging.example.org", "v3.4.5")
        self.assertEqual(old.returncode, 0, old.stderr)
        self.assertIn("rule: HostSNI(`grpc.staging.example.org`)", old.stdout)
        self.assertRegex(old.stdout, r"loadBalancer:\n(?:.*\n)*?\s+proxyProtocol:\n\s+version: 2")
        self.assertNotIn("serversTransports:", old.stdout)
        new = self.render("grpc.staging.example.org", "3.5.3")
        self.assertEqual(new.returncode, 0, new.stderr)
        self.assertIn("serversTransport: nest-grpc-proxy-v2", new.stdout)
        self.assertRegex(
            new.stdout,
            r"serversTransports:\n\s+nest-grpc-proxy-v2:\n\s+(?:#.*\n\s+)*proxyProtocol:\n\s+version: 2",
        )
        for text in (old.stdout, new.stdout):
            self.assertIn("passthrough: true", text)
            self.assertIn("- address: nest-grpc-gateway:8443", text)
            self.assertNotIn("grpc.nest.cerulean.works`", text)

    def test_bad_input_is_refused(self):
        for args in (
            ("grpc.example.org`) || HostSNI(`*", "v3.3"),
            ("localhost", "v3.3"),
            ("grpc.example.org", "latest"),
            ("grpc.example.org", "v1.7"),
            ("grpc.example.org",),
        ):
            with self.subTest(args):
                result = self.render(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")

    def test_both_files_route_the_same_name_and_backend(self):
        directory = RENDER.parent
        texts = [
            (directory / n).read_text()
            for n in ("nest-grpc.yml", "nest-grpc.servers-transport.yml")
        ]
        for text in texts:
            self.assertIn("rule: HostSNI(`grpc.nest.cerulean.works`)", text)
            self.assertEqual(len(re.findall(r"version: 2", text)), 1)


def docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    result = subprocess.run(["docker", "info"], capture_output=True, check=False, timeout=30)
    return result.returncode == 0


@unittest.skipUnless(docker_available(), "needs a Docker daemon")
class RealDockerTests(unittest.TestCase):
    """A never-started container carrying Compose's labels, as an interrupted
    recreate leaves it; nothing else on the daemon is touched."""

    IMAGE = "busybox:1.37"

    def setUp(self):
        have = subprocess.run(
            ["docker", "image", "inspect", self.IMAGE], capture_output=True, check=False
        )
        if have.returncode != 0:
            pulled = subprocess.run(
                ["docker", "pull", "-q", self.IMAGE], capture_output=True, check=False, timeout=300
            )
            if pulled.returncode != 0:
                self.skipTest(f"cannot pull {self.IMAGE}")
        self.project = f"nest-doctor-{uuid.uuid4().hex[:8]}"
        self.addCleanup(self.cleanup)

    def cleanup(self):
        found = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
        if found:
            subprocess.run(["docker", "rm", "-f", *found], capture_output=True, check=False)

    def create(self, name, service="migrate"):
        return subprocess.run(
            [
                "docker",
                "create",
                "--name",
                name,
                "--label",
                f"com.docker.compose.project={self.project}",
                "--label",
                f"com.docker.compose.service={service}",
                self.IMAGE,
                "true",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def doctor(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = doctor.main([*args, "--project", self.project, "--min-age", "0"])
        return code, out.getvalue()

    def test_detects_and_removes_only_the_never_started_container(self):
        stuck = self.create(f"0123456789ab_{self.project}-migrate-1")
        controller = self.create(f"{self.project}-controller-1", service="controller")
        code, out = self.doctor("migrate-status")
        self.assertEqual(code, 3, out)
        self.assertIn("replacement prefix", out)
        code, _ = self.doctor("recover-migrate", "--settle", "0")
        self.assertEqual(code, 0)
        self.assertEqual(self.doctor("migrate-status")[0], 3)
        code, out = self.doctor("recover-migrate", "--apply", "--settle", "0")
        self.assertEqual(code, 0, out)
        remaining = subprocess.run(
            [
                "docker",
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                f"label=com.docker.compose.project={self.project}",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertNotIn(stuck, remaining)
        self.assertIn(controller, remaining)
        self.assertEqual(self.doctor("migrate-status")[0], 6)

    def test_allocation_range_keeps_the_gateway_address_free(self):
        """#111 on a real daemon: the "Controller" starts first, then the gateway
        asks for its fixed address."""
        network_name = f"{self.project}_grpc-origin"
        self.addCleanup(
            subprocess.run,
            ["docker", "network", "rm", network_name],
            capture_output=True,
            check=False,
        )

        def docker(*argv, check=True):
            return subprocess.run(
                ["docker", *argv], capture_output=True, text=True, check=check, timeout=60
            )

        def start(service, *address):
            name = f"{self.project}-{service}-1"
            docker(
                "create", "--name", name, "--network", network_name, *address,
                "--label", f"com.docker.compose.project={self.project}",
                "--label", f"com.docker.compose.service={service}",
                self.IMAGE, "sleep", "300",
            )  # fmt: skip
            return docker("start", name, check=False)

        for ip_range, clashes in (((), True), (("--ip-range", "10.253.249.8/29"), False)):
            with self.subTest(ip_range):
                subnet = ("--subnet", "10.253.249.0/28")
                docker("network", "create", "--internal", *subnet, *ip_range, network_name)
                self.assertEqual(start("controller").returncode, 0)
                gateway = start("grpc-gateway", "--ip", "10.253.249.2")
                clash = doctor.gateway_address_clash(doctor.Docker(), self.project)
                if clashes:
                    self.assertNotEqual(gateway.returncode, 0)
                    self.assertIn(f"held by {self.project}-controller-1", clash.detail)
                else:
                    self.assertEqual(gateway.returncode, 0, gateway.stderr)
                    self.assertIsNone(clash)
                self.cleanup()
                docker("network", "rm", network_name)


if __name__ == "__main__":
    unittest.main()


class InternalCARuntimeTests(unittest.TestCase):
    """`database-tls-runtime` (#432): the running internal CA, from its status."""

    STATUS: ClassVar[dict[str, str]] = {
        "mode": "internal",
        "tls_dir": "750:root:postgres",
        "ca_dir": "700:root",
        "ca_key": "600:root",
        "trust": "644:root",
        "trust_cas": "1",
        "previous_ca": "no",
        "generation": "gen-20261220T000000Z-abcdef",
        "names": "postgres,nest-postgres-main",
        "leaf_san": "postgres,nest-postgres-main",
        "leaf_not_after": "1805000000",
        "leaf_seconds_left": str(80 * 86400),
        "leaf_lifetime": str(90 * 86400),
        "leaf_fingerprint": "AA:BB",
        "leaf_key": "600:postgres",
        "leaf_verifies": "yes",
        "ca_seconds_left": str(3000 * 86400),
    }

    def statuses(self, checks):
        return {c.name: c.status for c in checks}

    def test_a_healthy_internal_ca_passes(self):
        checks = doctor.internal_ca_checks(dict(self.STATUS), "AA:BB")
        self.assertEqual(set(self.statuses(checks).values()), {"PASS"}, checks)

    def test_modes_lifetime_names_and_reload_are_checked(self):
        cases = [
            ("internal_ca_modes", "FAIL", {"leaf_key": "640:postgres"}),
            ("internal_ca_modes", "FAIL", {"ca_dir": "755:root"}),
            ("internal_ca_leaf", "WARN", {"leaf_seconds_left": str(10 * 86400)}),
            ("internal_ca_leaf", "FAIL", {"leaf_seconds_left": "-5"}),
            ("internal_ca_leaf", "FAIL", {"leaf_verifies": "no"}),
            ("internal_ca_san", "FAIL", {"leaf_san": "postgres"}),
            ("internal_ca_expiry", "WARN", {"ca_seconds_left": str(200 * 86400)}),
            ("internal_ca_expiry", "FAIL", {"ca_seconds_left": "-1"}),
            ("internal_ca_rotation", "WARN", {"rotation": "interrupted"}),
        ]
        for name, status, overrides in cases:
            with self.subTest(name=name, overrides=overrides):
                checks = doctor.internal_ca_checks({**self.STATUS, **overrides}, "AA:BB")
                self.assertEqual(self.statuses(checks)[name], status, checks)
        stale = doctor.internal_ca_checks(dict(self.STATUS), "CC:DD")
        self.assertEqual(self.statuses(stale)["internal_ca_served"], "FAIL")

    def test_failed_status_and_served_probe_report_step_and_exit_code(self):
        issuer = container("nest-postgres-tls-1", "running", service="postgres-tls", pid=7)
        server = container("nest-postgres-1", "running", service="postgres", pid=8)
        status = "".join(f"{k}={v}\n" for k, v in self.STATUS.items())
        canary = "database-tls-canary-9f3b"

        class Failing(FakeDocker):
            def __init__(self, containers, *, fail_status=False, fail_server=False):
                super().__init__(containers)
                self.fail_status = fail_status
                self.fail_server = fail_server

            def __call__(self, argv):
                argv = list(argv)
                if argv[:2] == ["docker", "exec"]:
                    self.calls.append(argv)
                    if argv[2] == issuer["Id"]:
                        if self.fail_status:
                            return doctor.Result(4, canary, canary)
                        return doctor.Result(0, status)
                    if self.fail_server:
                        return doctor.Result(5, canary, canary)
                    return doctor.Result(0, "sha256 Fingerprint=AA:BB\n")
                return super().__call__(argv)

        code, out = run(
            ["database-tls-runtime", "--project", "nest"],
            Failing([issuer, server], fail_status=True),
        )
        self.assertEqual(code, 1, out)
        self.assertIn(
            f"FAIL internal_ca_status: nest-postgres-tls status failed: exit code 4; "
            f"run it by hand to see why: docker exec {issuer['Id']} nest-postgres-tls "
            f"status >/dev/null",
            out,
        )
        self.assertNotIn(canary, out)

        code, out = run(
            ["database-tls-runtime", "--project", "nest"],
            Failing([issuer, server], fail_server=True),
        )
        self.assertEqual(code, 1, out)
        self.assertIn(
            "FAIL internal_ca_served: could not read the served certificate; "
            "docker exec failed: exit code 5",
            out,
        )
        self.assertNotIn("run it by hand", out)
        self.assertNotIn("sh -c", out)
        self.assertNotIn(canary, out)

    def test_an_operator_certificate_skips_the_served_check(self):
        status = {**self.STATUS, "mode": "override"}
        del status["trust"]
        checks = self.statuses(doctor.internal_ca_checks(status, None))
        self.assertEqual(checks["internal_ca_modes"], "PASS")
        self.assertEqual(checks["internal_ca_served"], "SKIP")

    def test_command_reads_status_and_the_served_certificate(self):
        issuer = container("nest-postgres-tls-1", "running", service="postgres-tls", pid=7)
        server = container("nest-postgres-1", "running", service="postgres", pid=8)
        status = "".join(f"{k}={v}\n" for k, v in self.STATUS.items())

        class Fake(FakeDocker):
            def __call__(self, argv):
                argv = list(argv)
                if argv[:2] == ["docker", "exec"]:
                    self.calls.append(argv)
                    if argv[2] == issuer["Id"]:
                        return doctor.Result(0, status)
                    return doctor.Result(0, "sha256 Fingerprint=AA:BB\n")
                return super().__call__(argv)

        fake = Fake([issuer, server])
        code, out = run(["database-tls-runtime", "--project", "nest"], fake)
        self.assertEqual(code, 0, out)
        self.assertIn("PASS internal_ca_served", out)
        execs = [c for c in fake.calls if c[:2] == ["docker", "exec"]]
        self.assertEqual(execs[0][3:], ["nest-postgres-tls", "status"])
        self.assertNotIn("server.key", " ".join(" ".join(c) for c in execs))
        code, out = run(["database-tls-runtime", "--project", "nest"], FakeDocker([server]))
        self.assertEqual(code, 1)
        self.assertIn("no running postgres-tls container", out)


class StaleInternalCATests(unittest.TestCase):
    """#432: a postgres-tls-trust volume left after leaving local-db is reported."""

    def check(self, profiles, volumes, url="postgresql://nest@db.example.internal:5432/nest"):
        docker = doctor.Docker(run=FakeDocker(volumes=volumes))
        return doctor.stale_internal_ca_check({"NEST_DATABASE_URL": url}, profiles, "app", docker)

    def test_a_leftover_trust_volume_without_local_db_warns(self):
        result = self.check({"migrate"}, {"app_postgres-tls-trust"})
        assert result is not None
        self.assertEqual(result.status, "WARN")
        self.assertIn("app_postgres-tls-trust", result.detail)

    def test_nothing_to_report_otherwise(self):
        self.assertIsNone(self.check({"local-db"}, {"app_postgres-tls-trust"}))
        self.assertIsNone(self.check({"migrate"}, set()))
        self.assertIsNone(self.check({"migrate"}, {"app_postgres-tls-trust"}, url=""))
