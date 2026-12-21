"""The self-hosted CI routing of .github/workflows/ci-route.yml (#463): fork heads,
untrusted events and publishing jobs never get the self-hosted labels, and the jobs
that do run there cannot collide with another run on the same host."""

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


class RunnerKitSecretsTest(unittest.TestCase):
    """The runner kit never traces, prints or logs a credential."""

    def scripts(self) -> list[Path]:
        found = sorted(p for p in RUNNER_KIT.iterdir() if p.suffix in (".sh", ""))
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
                        code, r'> "\$(credential_path|RUN_DIR/\$n/handoff)"|printf -v ', where
                    )
                # On a command line, any local user could read it from /proc.
                self.assertIsNone(re.search(r"\b(curl|config\.sh|run\.sh|runuser)\b", code), where)

    @unittest.skipUnless(shutil.which("shellcheck"), "needs shellcheck")
    def test_shellcheck(self) -> None:
        subprocess.run(
            ["shellcheck", "-x", "--source-path=SCRIPTDIR", *map(str, self.scripts())], check=True
        )


if __name__ == "__main__":
    unittest.main()
