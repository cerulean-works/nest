"""The self-hosted CI routing of .github/workflows/ci-route.yml (#463): fork heads,
untrusted events and publishing jobs never get the self-hosted labels, and the jobs
that do run there cannot collide with another run on the same host."""

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
if not WORKFLOWS.is_dir():
    # Inside the Controller image only tests/ is present.
    raise unittest.SkipTest("requires the repository's .github/workflows")
try:
    import yaml
except ImportError:  # pragma: no cover - depends on the environment
    raise unittest.SkipTest("requires PyYAML (the dev dependency group)") from None

EVERGREEN_FLAVORS = {
    "evergreen-ci-2vcpu-4gbram",
    "evergreen-ci-4vcpu-8gbram",
    "evergreen-ci-8vcpu-16gbram",
    "evergreen-ci-16vcpu-32gbram",
}
DEFAULT_EVERGREEN = "evergreen-ci-4vcpu-8gbram"
REPOSITORY = "cerulean-works/nest"
# The only jobs that may run on Evergreen. Adding one is a reviewed change here.
ROUTED = {
    "tests.yml": {"test"},
    "code-quality.yml": {"lint"},
    "console.yml": {"console"},
    "controller-image.yml": {"smoke", "test"},
}
ROUTE_ENV = {
    "ENABLED": "${{ vars.NEST_CI_EVERGREEN }}",
    "EVENT": "${{ github.event_name }}",
    "REF": "${{ github.ref }}",
    "REPOSITORY": "${{ github.repository }}",
    "HEAD_REPOSITORY": "${{ github.event.pull_request.head.repo.full_name }}",
    "HOSTED": "${{ inputs.hosted }}",
    "EVERGREEN": "${{ inputs.evergreen }}",
}
ROUTED_RUNS_ON = "${{ fromJSON(needs.route.outputs.runs-on) }}"
HOSTED = r"ubuntu-(?:latest|[0-9.]+)"
ROUTED_CONDITIONAL_RE = re.compile(
    r"^\$\{\{ needs\.route\.outputs\.self-hosted == 'true' && "
    r"(matrix\.evergreen|'evergreen-ci-"
    r"(?:2vcpu-4gbram|4vcpu-8gbram|8vcpu-16gbram|16vcpu-32gbram)') "
    rf"\|\| '{HOSTED}' \}}\}}$"
)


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

    def route(
        self,
        enabled="",
        event="push",
        ref="refs/heads/dev",
        head=None,
        hosted="h",
        evergreen=DEFAULT_EVERGREEN,
    ):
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
                "EVERGREEN": evergreen,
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
        self.assertEqual(values["self-hosted"], "true" if runs_on == evergreen else "false")
        return runs_on

    def test_trusted_events_use_evergreen_by_default_and_honour_the_toggle(self) -> None:
        trusted = [
            {"event": "push", "ref": "refs/heads/dev"},
            {"event": "push", "ref": "refs/heads/main"},
            {"event": "push", "ref": "refs/heads/release"},
            {"event": "pull_request", "ref": "refs/pull/7/merge", "head": REPOSITORY},
            {"event": "workflow_dispatch", "ref": "refs/heads/feature"},
        ]
        for case in trusted:
            with self.subTest(**case):
                for on in ("", "true"):
                    self.assertEqual(self.route(enabled=on, **case), DEFAULT_EVERGREEN, on)
                for off in ("false", "TRUE", "1", "yes", " true"):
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
            for enabled in ("", "true", "dispatch"):
                with self.subTest(enabled=enabled, **case):
                    self.assertEqual(self.route(enabled=enabled, **case), "h")

    def test_dispatch_mode_moves_only_manual_runs(self) -> None:
        self.assertEqual(
            self.route(enabled="dispatch", event="workflow_dispatch"), DEFAULT_EVERGREEN
        )
        self.assertEqual(self.route(enabled="dispatch", event="push"), "h")
        self.assertEqual(self.route(enabled="dispatch", event="pull_request", head=REPOSITORY), "h")

    def test_the_hosted_and_evergreen_labels_are_passed_through_and_checked(self) -> None:
        self.assertEqual(self.route(enabled="false", hosted="ubuntu-24.04"), "ubuntu-24.04")
        for flavor in EVERGREEN_FLAVORS:
            self.assertEqual(self.route(evergreen=flavor), flavor)
        for bad in ("", "self-hosted\nx", 'a"b', "Ubuntu"):
            with self.subTest(bad_hosted=bad), self.assertRaises(subprocess.CalledProcessError):
                self.route(hosted=bad)
        for bad in ("", "self-hosted", "evergreen-ci-32vcpu-64gbram", "ubuntu-latest"):
            with self.subTest(bad_evergreen=bad), self.assertRaises(subprocess.CalledProcessError):
                self.route(evergreen=bad)


class WorkflowRoutingTest(unittest.TestCase):
    def test_the_route_reads_the_event_from_github_not_from_inputs(self) -> None:
        self.assertEqual(route_step()["env"], ROUTE_ENV)
        route = load("ci-route.yml")
        self.assertEqual(list(route["on"]), ["workflow_call"])
        self.assertEqual(route["permissions"], {})
        self.assertEqual(route["jobs"]["route"]["permissions"], {})
        self.assertEqual(route["jobs"]["route"]["runs-on"], "ubuntu-24.04")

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
                    self.assertIn(job["with"]["evergreen"], EVERGREEN_FLAVORS, name)
                    self.assertRegex(job["with"]["hosted"], f"^{HOSTED}$", name)
                    continue
                runs_on = job.get("runs-on", "")
                text = yaml.safe_dump(runs_on)
                if "route" not in text:
                    # Every other job names a GitHub-hosted label, never an expression.
                    if "uses" not in job:
                        self.assertIn(
                            runs_on,
                            ("ubuntu-latest", "ubuntu-24.04", "windows-2025"),
                            f"{name}: {job_id}",
                        )
                    continue
                found.setdefault(name, set()).add(job_id)
                if runs_on != ROUTED_RUNS_ON:
                    self.assertRegex(str(runs_on), ROUTED_CONDITIONAL_RE, f"{name}: {job_id}")
                    if "matrix.evergreen" in str(runs_on):
                        entries = job["strategy"]["matrix"]["include"]
                        self.assertTrue(entries, f"{name}: {job_id}")
                        for entry in entries:
                            self.assertIn(
                                entry.get("evergreen"),
                                EVERGREEN_FLAVORS,
                                f"{name}: {job_id} ({entry.get('group')})",
                            )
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

    def test_the_windows_job_is_hosted_and_read_only(self) -> None:
        workflow = load("windows-locks.yml")
        job = workflow["jobs"]["windows-locks"]
        self.assertEqual(job["runs-on"], "windows-2025")
        self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertNotIn("needs", job)
        self.assertNotIn("secrets", str(job))
        run = " ".join(step.get("run", "") for step in job["steps"])
        self.assertEqual(
            re.findall(r"tests/\S+", run),
            ["tests/test_file_lock.py", "tests/test_credentials_lock.py"],
        )
        # A pull request runs it for a change to these tests, the workflow, a module that
        # takes the lock or that the tests import; every push runs it.
        paths = set(workflow["on"]["pull_request"]["paths"])
        self.assertEqual([path for path in paths if not (ROOT / path).is_file()], [])
        lock = "src/nest/file_lock.py"
        users = {
            str(path.relative_to(ROOT))
            for path in (ROOT / "src" / "nest").rglob("*.py")
            if re.search(r"(?m)^\s*(from|import) .*\bfile_lock\b", path.read_text())
        }
        self.assertIn("src/nest/login.py", users)
        tests = {"tests/test_file_lock.py", "tests/test_credentials_lock.py"}
        imported = set()
        for test in tests:
            for node in ast.walk(ast.parse((ROOT / test).read_text())):
                if isinstance(node, ast.ImportFrom) and node.module == "nest":
                    imported |= {f"src/nest/{name.name}.py" for name in node.names}
                elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("nest."):
                    imported.add(f"src/{(node.module or '').replace('.', '/')}.py")
        self.assertIn("src/nest/cli.py", imported)
        shared = {"tests/conftest.py", "uv.lock", ".github/workflows/windows-locks.yml"}
        self.assertLessEqual({lock, *users, *tests, *imported, *shared}, paths)
        self.assertNotIn("paths", workflow["on"]["push"])
        self.assertIn("dev", workflow["on"]["push"]["branches"])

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
                    self.assertNotIn("evergreen-ci", text)

    def test_the_shard_count_is_one_setting(self) -> None:
        job = load("tests.yml")["jobs"]["test"]
        matrix = job["strategy"]["matrix"]
        self.assertEqual(len(matrix["python-version"]), 1, "job-total counts shards only")
        # One job on Evergreen, which reports the coverage itself; shards on GitHub's
        # runners, whose coverage another job combines.
        self.assertEqual(
            matrix["shard"],
            "${{ fromJSON(needs.route.outputs.self-hosted == 'true' && '[1]' || '[1, 2, 3, 4]') }}",
        )
        coverage = load("tests.yml")["jobs"]["coverage"]
        self.assertEqual(coverage["if"], "needs.route.outputs.self-hosted != 'true'")
        [alone] = [s for s in job["steps"] if "coverage report" in s.get("run", "")]
        self.assertEqual(alone["if"], "strategy.job-total == 1")
        self.assertIn("/${{ strategy.job-total }})", job["name"])
        [test] = [s for s in job["steps"] if "--numprocesses" in s.get("run", "")]
        self.assertEqual(
            test["env"]["NEST_TEST_SHARD"], "${{ matrix.shard }}/${{ strategy.job-total }}"
        )
        self.assertIn('--numprocesses "${WORKERS:-$(nproc)}"', test["run"])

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

    def test_ci_images_are_pinned_by_digest(self) -> None:
        workflow = (WORKFLOWS / "tests.yml").read_text()
        images = re.findall(
            r"(?<![/@])\b(?:postgres|envoyproxy/envoy|prom/prometheus):(?!postgres@)[\w.-]+(?:@sha256:[0-9a-f]+)?",
            workflow,
        )
        self.assertEqual(len(images), 4, images)
        for image in images:
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$", image)


class CoveragePathsTest(unittest.TestCase):
    """The coverage job combines data from shards that ran in checkouts at other
    paths (#478): the project's coverage settings record paths that don't depend on
    where the checkout is."""

    PROBE = "def probe(x):\n    if x:\n        return 1\n    return 2\n"

    def measure(self, root: Path, shard: int, arg: int, pyproject: str) -> Path:
        (root / "src" / "nest").mkdir(parents=True)
        (root / "src" / "nest" / "probe.py").write_text(self.PROBE)
        (root / "pyproject.toml").write_text(pyproject)
        (root / "run.py").write_text(
            f"import sys\nsys.path.insert(0, 'src/nest')\nimport probe\nprobe.probe({arg})\n"
        )
        data = root / f".coverage.shard-{shard}"
        subprocess.run(
            [sys.executable, "-m", "coverage", "run", "--source=src/nest", "run.py"],
            cwd=root, env={**os.environ, "COVERAGE_FILE": str(data)}, check=True,
            capture_output=True,
        )  # fmt: skip
        return data

    def combine(self, pyproject: str) -> subprocess.CompletedProcess:
        """Two shards, in checkouts at two different paths since removed, combined
        and reported in a third, as the coverage job does."""
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            combined = tmp / "combine"
            combined.mkdir()
            for shard, arg in ((1, 1), (2, 0)):
                root = tmp / f"_work-{shard}" / "nest" / "nest"
                data = self.measure(root, shard, arg, pyproject)
                shutil.copy(data, combined / data.name)
                shutil.rmtree(tmp / f"_work-{shard}")
            (combined / "src" / "nest").mkdir(parents=True)
            (combined / "src" / "nest" / "probe.py").write_text(self.PROBE)
            (combined / "pyproject.toml").write_text(pyproject)
            env = {**os.environ}
            env.pop("COVERAGE_FILE", None)
            subprocess.run(
                [sys.executable, "-m", "coverage", "combine", ".coverage.shard-1",
                 ".coverage.shard-2"], cwd=combined, env=env, check=True, capture_output=True,
            )  # fmt: skip
            return subprocess.run(
                [sys.executable, "-m", "coverage", "report", "--show-missing"],
                cwd=combined, env=env, capture_output=True, text=True, check=False,
            )  # fmt: skip

    def test_data_from_two_checkouts_combines_in_a_third(self) -> None:
        project = (Path(__file__).parent.parent / "pyproject.toml").read_text()
        result = self.combine(project)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Both shards' lines, merged into one file: every line ran in one or the other.
        self.assertRegex(result.stdout, r"src/nest/probe\.py\s+4\s+0\s+100%")

    def test_without_the_setting_the_combined_data_has_no_source(self) -> None:
        # The failure the coverage job had: the check above would catch its return.
        project = (Path(__file__).parent.parent / "pyproject.toml").read_text()
        result = self.combine(project.replace("relative_files = true", "relative_files = false"))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("No source for code", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
