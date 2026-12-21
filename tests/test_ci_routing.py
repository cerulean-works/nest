"""The self-hosted CI routing of .github/workflows/ci-route.yml (#463): fork heads,
untrusted events and publishing jobs never get the self-hosted labels, and the jobs
that do run there cannot collide with another run on the same host."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
RUNNER_KIT = ROOT / "scripts" / "ci-runner"
if not WORKFLOWS.is_dir() or not RUNNER_KIT.is_dir():
    # Inside the Controller image only tests/ is present.
    raise unittest.SkipTest("requires the repository's .github/workflows and scripts/")
try:
    import yaml
except ImportError:  # pragma: no cover - depends on the environment
    raise unittest.SkipTest("requires PyYAML (the dev dependency group)") from None

POOL = ["self-hosted", "linux", "x64", "nest-ci"]
REPOSITORY = "cerulean-works/nest"
# The only jobs that may run on the pool. Adding one is a reviewed change here.
ROUTED = {
    "tests.yml": {"test"},
    "code-quality.yml": {"lint"},
    "console.yml": {"console"},
    "controller-image.yml": {"smoke"},
}
ROUTE_ENV = {
    "ENABLED": "${{ vars.NEST_CI_SELF_HOSTED }}",
    "EVENT": "${{ github.event_name }}",
    "REF": "${{ github.ref }}",
    "REPOSITORY": "${{ github.repository }}",
    "HEAD_REPOSITORY": "${{ github.event.pull_request.head.repo.full_name }}",
    "HOSTED": "${{ inputs.hosted }}",
}
ROUTED_RUNS_ON = "${{ fromJSON(needs.route.outputs.runs-on) }}"


def load(name: str) -> dict:
    with (WORKFLOWS / name).open() as handle:
        workflow = yaml.safe_load(handle)
    # YAML 1.1 reads the `on` key as true.
    if True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


def workflows() -> dict[str, dict]:
    return {path.name: load(path.name) for path in sorted(WORKFLOWS.glob("*.y*ml"))}


def route_step() -> dict:
    [step] = load("ci-route.yml")["jobs"]["route"]["steps"]
    return step


def grants_write(permissions) -> bool:
    if permissions in ("write-all", "write"):
        return True
    return isinstance(permissions, dict) and "write" in permissions.values()


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class RouteDecisionTest(unittest.TestCase):
    """Runs the route step's own script with the values GitHub would give it."""

    def route(self, enabled="true", event="push", ref="refs/heads/dev", head=None, hosted="h"):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            output.touch()
            env = {
                "PATH": os.environ["PATH"],
                "GITHUB_OUTPUT": str(output),
                "ENABLED": enabled,
                "EVENT": event,
                "REF": ref,
                "REPOSITORY": REPOSITORY,
                "HEAD_REPOSITORY": head or "",
                "HOSTED": hosted,
            }
            # The shell GitHub Actions uses for `run:` steps.
            subprocess.run(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", route_step()["run"]],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        runs_on = yaml.safe_load(values["runs-on"])
        self.assertEqual(values["self-hosted"], "true" if runs_on == POOL else "false")
        return runs_on

    def test_trusted_events_use_the_pool_only_with_the_variable_true(self) -> None:
        trusted = [
            {"event": "push", "ref": "refs/heads/dev"},
            {"event": "push", "ref": "refs/heads/main"},
            {"event": "push", "ref": "refs/heads/release"},
            {"event": "pull_request", "ref": "refs/pull/7/merge", "head": REPOSITORY},
            {"event": "workflow_dispatch", "ref": "refs/heads/feature"},
        ]
        for case in trusted:
            with self.subTest(**case):
                self.assertEqual(self.route(**case), POOL)
                for off in ("", "false", "TRUE", "1", "yes", " true"):
                    self.assertEqual(self.route(enabled=off, **case), "h", off)

    def test_fork_and_other_untrusted_events_stay_on_the_hosted_label(self) -> None:
        untrusted = [
            {"event": "pull_request", "ref": "refs/pull/7/merge", "head": "someone/nest"},
            {"event": "pull_request", "ref": "refs/pull/7/merge", "head": "cerulean-works/nest2"},
            {"event": "pull_request", "ref": "refs/pull/7/merge", "head": "CERULEAN-WORKS/nest"},
            # A deleted fork has no head repository.
            {"event": "pull_request", "ref": "refs/pull/7/merge", "head": None},
            {"event": "pull_request_target", "ref": "refs/heads/dev", "head": REPOSITORY},
            {"event": "workflow_run", "ref": "refs/heads/dev"},
            {"event": "schedule", "ref": "refs/heads/dev"},
            {"event": "push", "ref": "refs/tags/v0.1.0"},
            {"event": "push", "ref": "refs/heads/feature"},
            {"event": "push", "ref": "refs/heads/dev-x"},
            {"event": "push", "ref": "refs/heads/x/dev"},
        ]
        for case in untrusted:
            for enabled in ("true", "dispatch"):
                with self.subTest(enabled=enabled, **case):
                    self.assertEqual(self.route(enabled=enabled, **case), "h")

    def test_dispatch_mode_moves_only_manual_runs(self) -> None:
        self.assertEqual(self.route(enabled="dispatch", event="workflow_dispatch"), POOL)
        self.assertEqual(self.route(enabled="dispatch", event="push"), "h")
        self.assertEqual(self.route(enabled="dispatch", event="pull_request", head=REPOSITORY), "h")

    def test_the_hosted_label_is_passed_through_and_checked(self) -> None:
        self.assertEqual(self.route(enabled="", hosted="ubuntu-24.04"), "ubuntu-24.04")
        for bad in ("", "self-hosted\nx", 'a"b', "Ubuntu"):
            with self.subTest(bad=bad), self.assertRaises(subprocess.CalledProcessError):
                self.route(hosted=bad)


class WorkflowRoutingTest(unittest.TestCase):
    def test_the_route_reads_the_event_from_github_not_from_inputs(self) -> None:
        self.assertEqual(route_step()["env"], ROUTE_ENV)
        route = load("ci-route.yml")
        self.assertEqual(list(route["on"]), ["workflow_call"])
        self.assertEqual(route["permissions"], {})
        self.assertEqual(route["jobs"]["route"]["permissions"], {})
        self.assertNotIn("self-hosted", str(route["jobs"]["route"]["runs-on"]))

    def test_only_the_listed_read_only_jobs_use_the_route(self) -> None:
        found: dict[str, set[str]] = {}
        for name, workflow in workflows().items():
            if name == "ci-route.yml":
                continue
            jobs = workflow["jobs"]
            for job_id, job in jobs.items():
                if job.get("uses", "").endswith("ci-route.yml"):
                    self.assertEqual(job_id, "route", name)
                    self.assertEqual(job["uses"], "./.github/workflows/ci-route.yml", name)
                    continue
                runs_on = job.get("runs-on", "")
                text = yaml.safe_dump(runs_on)
                if "route" not in text:
                    # A fixed label is never the pool.
                    self.assertNotIn("self-hosted", text, f"{name}: {job_id}")
                    continue
                found.setdefault(name, set()).add(job_id)
                self.assertEqual(runs_on, ROUTED_RUNS_ON, f"{name}: {job_id}")
                needs = job.get("needs", [])
                self.assertIn("route", [needs] if isinstance(needs, str) else needs)
                where = f"{name}: {job_id}"
                self.assertFalse(grants_write(job.get("permissions")), where)
                self.assertFalse(grants_write(workflow.get("permissions")), where)
                self.assertNotIn("environment", job, where)
                self.assertNotIn("secrets.", yaml.safe_dump(job), where)
                # A workflow that uses the pool runs only on events the route judges.
                self.assertLessEqual(
                    set(workflow["on"]), {"push", "pull_request", "workflow_dispatch"}, where
                )
        self.assertEqual(found, ROUTED)

    def test_publishing_workflows_never_reach_the_route(self) -> None:
        for name, workflow in workflows().items():
            text = (WORKFLOWS / name).read_text()
            publishes = any(
                grants_write(job.get("permissions"))
                or "environment" in job
                or "secrets." in str(job)
                for job in workflow["jobs"].values()
            ) or grants_write(workflow.get("permissions"))
            if publishes:
                with self.subTest(name=name):
                    self.assertNotIn("ci-route.yml", text)
                    self.assertNotIn("nest-ci", text)

    def test_the_shard_count_is_one_setting(self) -> None:
        job = load("tests.yml")["jobs"]["test"]
        matrix = job["strategy"]["matrix"]
        self.assertEqual(len(matrix["python-version"]), 1, "job-total counts shards only")
        self.assertEqual(matrix["shard"], list(range(1, len(matrix["shard"]) + 1)))
        self.assertIn("/${{ strategy.job-total }})", job["name"])
        [test] = [s for s in job["steps"] if "pytest" in s.get("run", "")]
        self.assertEqual(
            test["env"]["NEST_TEST_SHARD"], "${{ matrix.shard }}/${{ strategy.job-total }}"
        )
        self.assertIn('--numprocesses "$(nproc)"', test["run"])

    def test_routed_jobs_bind_no_fixed_host_port_or_container_name(self) -> None:
        for name, job_ids in ROUTED.items():
            for job_id in job_ids:
                job = load(name)["jobs"][job_id]
                for service in job.get("services", {}).values():
                    for port in service.get("ports", []):
                        # host_ip::container_port: Docker picks the host port.
                        self.assertRegex(str(port), r"^127\.0\.0\.1::\d+$", f"{name}: {port}")
                script = "\n".join(s.get("run", "") for s in job["steps"])
                script += yaml.safe_dump(job.get("strategy", {}))
                where = f"{name}: {job_id}"
                self.assertIsNone(re.search(r"(-p|--publish)[ =][\d.]*:?\d+:\d+", script), where)
                for container in re.findall(r"--name[ =](\S+)", script):
                    self.assertRegex(container, r"NEST_CI_JOB_ID|NEST_SMOKE_ID|\$id", where)
                self.assertNotIn("nest-controller:test", script, where)

    def test_smoke_jobs_name_their_docker_resources_per_run(self) -> None:
        job = load("controller-image.yml")["jobs"]["smoke"]
        run = "${{ github.run_id }}-${{ github.run_attempt }}-${{ matrix.group }}"
        self.assertEqual(job["env"]["NEST_SMOKE_ID"], run)
        self.assertEqual(job["env"]["NEST_CONTROLLER_IMAGE"], f"nest-controller:ci-{run}")
        for script in sorted((ROOT / "tests").glob("smoke_*.sh")):
            text = script.read_text()
            for project in re.findall(r"^export COMPOSE_PROJECT_NAME=(.*)$", text, re.MULTILINE):
                self.assertTrue(project.startswith("$(smoke_name "), f"{script.name}: {project}")
        test = load("tests.yml")["jobs"]["test"]
        self.assertEqual(
            test["env"]["NEST_CI_JOB_ID"],
            "nest-ci-${{ github.run_id }}-${{ github.run_attempt }}-shard-${{ matrix.shard }}",
        )
        [cleanup] = [s for s in test["steps"] if s.get("name") == "Remove this job's containers"]
        self.assertEqual(cleanup["if"], "always()")

    def test_smoke_name_appends_the_run(self) -> None:
        def name(smoke_id: str | None) -> subprocess.CompletedProcess:
            env = {"PATH": os.environ["PATH"]}
            if smoke_id is not None:
                env["NEST_SMOKE_ID"] = smoke_id
            return subprocess.run(
                ["bash", "-c", ". tests/smoke_isolation.sh && smoke_name nest-x-smoke"],
                check=False,
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
            )

        self.assertEqual(name(None).stdout, "nest-x-smoke\n")
        self.assertEqual(name("12-1-postgres").stdout, "nest-x-smoke-12-1-postgres\n")
        for bad in ("A", "-x", "a b", "a;b", "x" * 42):
            with self.subTest(bad=bad):
                self.assertEqual(name(bad).returncode, 2)


def run_hook(
    payload: dict | str | None, repository: str | None = REPOSITORY, **env: str
) -> subprocess.CompletedProcess:
    """Runs job-started.sh as a runner container would: from the host's read-only
    directory, next to the `repository` file setup-runners.sh writes."""
    with tempfile.TemporaryDirectory() as tmp:
        hook = Path(tmp) / "job-started.sh"
        shutil.copy(RUNNER_KIT / "container" / "job-started.sh", hook)
        if repository is not None:
            (Path(tmp) / "repository").write_text(repository + "\n")
        variables = {"PATH": os.environ["PATH"]}
        if payload is not None:
            path = Path(tmp) / "event.json"
            path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
            variables["GITHUB_EVENT_PATH"] = str(path)
        variables.update(env)
        return subprocess.run(
            ["bash", str(hook)], env=variables, capture_output=True, text=True, check=False
        )


def pull_request(head: str | None, fork: bool | None) -> dict:
    repo = None if head is None else {"full_name": head, "fork": fork}
    return {
        "pull_request": {"head": {"repo": repo}, "base": {"repo": {"full_name": REPOSITORY}}},
        "repository": {"full_name": REPOSITORY},
    }


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class JobStartedHookTest(unittest.TestCase):
    """The pool's own check of every job (scripts/ci-runner/container/job-started.sh,
    root-owned on the host and mounted read-only into each runner container). A pull
    request runs its merge commit's workflows, so a fork can rewrite them to ask for
    the pool's labels; this check, not the route job, is what refuses it."""

    def accepted(self, payload, repository: str | None = REPOSITORY, **env) -> bool:
        result = run_hook(payload, repository, **{"GITHUB_REPOSITORY": REPOSITORY, **env})
        if result.returncode:
            self.assertIn("::error::The nest-ci runner pool refuses this job", result.stdout)
        return result.returncode == 0

    def test_trusted_events_are_accepted(self) -> None:
        for branch in ("dev", "main", "release"):
            ref = f"refs/heads/{branch}"
            with self.subTest(branch=branch):
                self.assertTrue(
                    self.accepted({"ref": ref}, GITHUB_EVENT_NAME="push", GITHUB_REF=ref)
                )
        self.assertTrue(
            self.accepted(
                pull_request(REPOSITORY, False),
                GITHUB_EVENT_NAME="pull_request",
                GITHUB_REF="refs/pull/7/merge",
            )
        )
        for event in ("workflow_dispatch", "schedule"):
            with self.subTest(event=event):
                self.assertTrue(
                    self.accepted({}, GITHUB_EVENT_NAME=event, GITHUB_REF="refs/heads/feature")
                )

    def test_a_fork_pull_request_that_asks_for_the_pool_is_refused(self) -> None:
        # Its edited workflow says `runs-on: [self-hosted, nest-ci]`, so GitHub hands it
        # to a pool runner; the payload still names the fork.
        for head, fork in (
            ("someone/nest", True),
            ("someone/nest", False),
            (REPOSITORY, True),
            ("cerulean-works/nest2", False),
            ("CERULEAN-WORKS/nest", False),
            (None, None),  # a deleted fork
        ):
            with self.subTest(head=head, fork=fork):
                self.assertFalse(
                    self.accepted(
                        pull_request(head, fork),
                        GITHUB_EVENT_NAME="pull_request",
                        GITHUB_REF="refs/pull/7/merge",
                    )
                )

    def test_other_events_refs_and_repositories_are_refused(self) -> None:
        for event, ref in (
            ("push", "refs/heads/feature"),
            ("push", "refs/heads/dev-x"),
            ("push", "refs/tags/v0.1.0"),
            ("pull_request_target", "refs/heads/dev"),
            ("workflow_run", "refs/heads/dev"),
            ("merge_group", "refs/heads/dev"),
            ("repository_dispatch", "refs/heads/dev"),
            ("", "refs/heads/dev"),
        ):
            with self.subTest(event=event, ref=ref):
                payload = pull_request(REPOSITORY, False) | {"ref": ref}
                self.assertFalse(self.accepted(payload, GITHUB_EVENT_NAME=event, GITHUB_REF=ref))
        dev = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/dev"}
        self.assertFalse(self.accepted({}, **dev, GITHUB_REPOSITORY="someone/nest"))
        self.assertFalse(self.accepted({}, None, **dev))
        self.assertFalse(self.accepted({}, "", **dev))
        # The setting is a read-only file, not something a workflow's env could change.
        self.assertFalse(
            self.accepted(
                {}, **dev, GITHUB_REPOSITORY="someone/nest", NEST_CI_REPOSITORY="someone/nest"
            )
        )

    def test_it_fails_closed_on_a_missing_or_broken_payload(self) -> None:
        env = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_REF": "refs/pull/7/merge"}
        self.assertFalse(self.accepted(None, **env))
        self.assertFalse(self.accepted("{not json", **env))
        self.assertFalse(self.accepted("[]", **env))
        self.assertFalse(self.accepted({}, **env))


# Stand-ins for the commands lib.sh runs as root: each records its arguments.
STUBS = r"""
docker() {
    printf '%s\n' "docker $*" >> "$LOG"
    case $1 in network) [ "${STUB_NETWORK:-yes}" = yes ] ;; esac
}
github_api() {
    printf '%s\n' "github_api $1 $2" >> "$LOG"
    case $1 in
    POST) [ "${STUB_REFUSE:-no}" = no ] || return 22
        printf '{"runner": {"id": 4242}, "encoded_jit_config": "%s"}\n' "$STUB_JIT" ;;
    esac
}
# The test runs unprivileged; what root_dir checks is the mode and the link.
stat() { if [ "$2" = %u ]; then echo 0; else command stat "$@"; fi; }
"""


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class HostSideTest(unittest.TestCase):
    """What root does on the host for each job (lib.sh): one disposable runner
    container on sysbox-runc, with no host socket, no privilege and nothing of the
    host's mounted but the read-only entrypoint and job-started check; root writes
    only its own directories."""

    def run_lib(self, tmp: Path, script: str, **env: str) -> subprocess.CompletedProcess:
        (tmp / "conf").mkdir(exist_ok=True)
        image = "sha256:" + "a" * 64
        (tmp / "conf" / "image").write_text(image + "\n")
        (tmp / "log").touch()
        prelude = (
            f". {RUNNER_KIT / 'lib.sh'}\n{STUBS}\n"
            f"CONF_DIR={tmp}/conf image_path={tmp}/conf/image RUN_DIR={tmp}/run\n"
            f"INSTALL_DIR=/opt/nest-ci-runner REPOSITORY={REPOSITORY} RUNNER_SCOPE=repo\n"
            "CPUS_PER_RUNNER=8 MEMORY_GB_PER_RUNNER=12 PIDS_PER_RUNNER=16384\n"
            "REFUSED_RETRY_SECONDS=0\n"
        )
        return subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + prelude + script],
            env={
                "PATH": os.environ["PATH"],
                "LOG": str(tmp / "log"),
                "STUB_JIT": "SECRETJIT",
                **env,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def container_args(self) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_lib(Path(tmp), 'container_args 2\nprintf "%s\\n" "${args[@]}"')
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()

    def test_each_job_gets_an_unprivileged_disposable_sysbox_container(self) -> None:
        args = self.container_args()
        options = " ".join(args)
        for wanted in (
            "--rm",
            "--runtime sysbox-runc",
            "--name nest-ci-runner-2",
            "--network nest-ci-2",
            "--cpuset-cpus 8-15",
            "--memory 12g --memory-swap 12g",
            "--pids-limit 16384",
            "--entrypoint /opt/nest-ci/entrypoint.sh",
        ):
            self.assertIn(wanted, options)
        self.assertEqual(args[-1], "sha256:" + "a" * 64)
        for forbidden in (
            "--privileged",
            "docker.sock",
            "--cap-add",
            "--security-opt",
            "--device",
            "--volume",
            "-v",
            "--pid",
            "--ipc",
            "--userns",
            "--uts",
            "--network host",
            "--network=host",
            "--publish",
            "-p",
        ):
            self.assertNotIn(forbidden, args, forbidden)
            self.assertNotIn(forbidden + "=", options)
        # Its only view of the host: the entrypoint and the check, read-only.
        mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--mount"]
        self.assertEqual(
            mounts, ["type=bind,source=/opt/nest-ci-runner/container,target=/opt/nest-ci,readonly"]
        )
        # The registration is read from root's file, never on a command line.
        self.assertNotIn("ACTIONS_RUNNER_INPUT_JITCONFIG", options)
        self.assertIn("--env-file", args)

    def test_prepare_writes_only_new_root_only_files_and_ignores_planted_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = tmp / "run" / "2"
            run.mkdir(parents=True, mode=0o700)
            (tmp / "run").chmod(0o700)
            victim = tmp / "victim"
            victim.write_text("untouched\n")
            for name in ("env", "runner-id"):
                (run / name).symlink_to(victim)
            result = self.run_lib(tmp, "prepare_runner 2")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("SECRETJIT", result.stdout + result.stderr)
            self.assertEqual(victim.read_text(), "untouched\n")
            for name, content in (
                ("env", "ACTIONS_RUNNER_INPUT_JITCONFIG=SECRETJIT\n"),
                ("runner-id", "4242\n"),
            ):
                path = run / name
                self.assertFalse(path.is_symlink(), name)
                self.assertEqual(path.read_text(), content)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, name)
            self.assertEqual(sorted(p.name for p in run.iterdir()), ["env", "runner-id"])
            log = (tmp / "log").read_text().splitlines()
            # The previous container goes before anything else.
            self.assertEqual(log[0], "docker rm --force --volumes nest-ci-runner-2")
            self.assertIn(
                "github_api POST /repos/cerulean-works/nest/actions/runners/generate-jitconfig",
                log,
            )

    def test_prepare_refuses_directories_it_does_not_own_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            elsewhere = tmp / "elsewhere"
            elsewhere.mkdir()
            (tmp / "run").mkdir(mode=0o700)
            (tmp / "run" / "2").symlink_to(elsewhere)
            result = self.run_lib(tmp, "prepare_runner 2")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("is a symbolic link", result.stderr)
            self.assertEqual(list(elsewhere.iterdir()), [])
            (tmp / "run" / "2").unlink()
            (tmp / "run" / "2").mkdir(mode=0o777)
            (tmp / "run" / "2").chmod(0o777)
            result = self.run_lib(tmp, "prepare_runner 2")
            self.assertIn("writable by others than root", result.stderr)
            self.assertNotIn("github_api", (tmp / "log").read_text())

    def test_a_refused_registration_leaves_no_registration_behind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "run" / "2").mkdir(parents=True, mode=0o700)
            (tmp / "run").chmod(0o700)
            result = self.run_lib(tmp, "prepare_runner 2", STUB_REFUSE="yes")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("GitHub refused the registration", result.stderr)
            self.assertEqual(list((tmp / "run" / "2").iterdir()), [])

    def test_stop_removes_the_container_and_the_registration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = tmp / "run" / "2"
            run.mkdir(parents=True)
            (run / "env").write_text("ACTIONS_RUNNER_INPUT_JITCONFIG=x\n")
            (run / "runner-id").write_text("4242\n")
            result = self.run_lib(tmp, "stop_runner 2")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(run.iterdir()), [])
            self.assertEqual(
                (tmp / "log").read_text().splitlines(),
                [
                    "docker rm --force --volumes nest-ci-runner-2",
                    "github_api DELETE /repos/cerulean-works/nest/actions/runners/4242",
                ],
            )

    def test_the_unit_runs_root_owned_scripts_and_the_entrypoint_drops_root(self) -> None:
        unit = (RUNNER_KIT / "nest-ci-runner@.service").read_text()
        self.assertNotRegex(unit, r"(?m)^User=")
        for line in re.findall(r"(?m)^Exec\w+=(.*)$", unit):
            self.assertRegex(line, r"^/opt/nest-ci-runner/bin/runner-\w+\.sh %i$")
        entrypoint = (RUNNER_KIT / "container" / "entrypoint.sh").read_text()
        self.assertIn("ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/nest-ci/job-started.sh", entrypoint)
        self.assertRegex(
            entrypoint, r"exec setpriv --reuid=runner --regid=runner --init-groups ./run\.sh\n"
        )
        dockerfile = (RUNNER_KIT / "image" / "Dockerfile").read_text()
        self.assertRegex(dockerfile, r"ARG BASE_IMAGE=ubuntu:24\.04@sha256:[0-9a-f]{64}\n")
        self.assertIn("sha256sum --check", dockerfile)
        # The routed jobs need no sudo. The boundary is the container, whose root is an
        # unprivileged user on the host, not the runner user inside it.
        code = "\n".join(line for line in dockerfile.splitlines() if not line.startswith("#"))
        self.assertNotRegex(code, r"\bsudo\b")


class RunnerKitSecretsTest(unittest.TestCase):
    """The runner kit never traces, prints or logs a credential."""

    def scripts(self) -> list[Path]:
        found = sorted(p for p in RUNNER_KIT.rglob("*.sh"))
        self.assertTrue(found)
        return found

    def test_no_tracing_and_no_credential_in_output_or_arguments(self) -> None:
        # The variables that ever hold a token or a runner registration.
        secret = re.compile(
            r"\$\{?(pat|value|registration_token|ACTIONS_RUNNER_INPUT_\w+)\b"
            r"|encoded_jit_config"
        )
        for script in self.scripts():
            for number, line in enumerate(script.read_text().splitlines(), 1):
                code = "" if line.lstrip().startswith("#") else line
                where = f"{script.name}:{number}: {line.strip()}"
                self.assertNotRegex(code, r"set\s+-[a-wyz]*x|set\s+-o\s+xtrace|bash\s+-x", where)
                if not secret.search(code):
                    continue
                # Written only to a root-only file, never to the output or a log.
                if re.search(r"\b(echo|printf|logger|info|die|tee)\b|>&2", code):
                    self.assertRegex(
                        code, r'\| root_file "\$(credential_path|dir/env)"|printf -v ', where
                    )
                # On a command line, any local user could read it from /proc.
                self.assertIsNone(
                    re.search(r"\b(curl|config\.sh|run\.sh|runuser|setpriv|docker)\b", code), where
                )

    @unittest.skipUnless(shutil.which("shellcheck"), "needs shellcheck")
    def test_shellcheck(self) -> None:
        subprocess.run(
            ["shellcheck", "-x", "--source-path=SCRIPTDIR", *map(str, self.scripts())], check=True
        )


if __name__ == "__main__":
    unittest.main()
