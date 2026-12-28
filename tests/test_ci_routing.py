"""The self-hosted CI routing of .github/workflows/ci-route.yml (#463): fork heads,
untrusted events and publishing jobs never get the self-hosted labels, and the jobs
that do run there cannot collide with another run on the same host."""

import copy
import itertools
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
RUNNER_KIT = ROOT / "scripts" / "ci-runner"
KILL_MARKED = ROOT / "tests" / "kill_marked.sh"
if not WORKFLOWS.is_dir() or not RUNNER_KIT.is_dir():
    # Inside the Controller image only tests/ is present.
    raise unittest.SkipTest("requires the repository's .github/workflows and scripts/")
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
ROUTED_CONDITIONAL_RE = re.compile(
    r"^\$\{\{ needs\.route\.outputs\.self-hosted == 'true' && "
    r"(matrix\.evergreen|'evergreen-ci-"
    r"(?:2vcpu-4gbram|4vcpu-8gbram|8vcpu-16gbram|16vcpu-32gbram)') "
    r"\|\| '[a-z0-9][a-z0-9.-]*' \}\}$"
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
                    self.assertIn(job["with"]["evergreen"], EVERGREEN_FLAVORS, name)
                    continue
                runs_on = job.get("runs-on", "")
                text = yaml.safe_dump(runs_on)
                if "route" not in text:
                    # A fixed label is never Evergreen or self-hosted.
                    self.assertNotIn("self-hosted", text, f"{name}: {job_id}")
                    self.assertNotIn("evergreen-ci", text, f"{name}: {job_id}")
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
        # A pull request runs it for a change to these tests, the workflow, or a module
        # that takes the lock; every push runs it.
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
        workflow_file = ".github/workflows/windows-locks.yml"
        self.assertLessEqual({lock, workflow_file, *users, *tests}, paths)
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
        # The suite's step; the root step after it runs one test, in shard 1 only.
        [test] = [s for s in job["steps"] if "--numprocesses" in s.get("run", "")]
        self.assertEqual(
            test["env"]["NEST_TEST_SHARD"], "${{ matrix.shard }}/${{ strategy.job-total }}"
        )
        self.assertIn('--numprocesses "$(( cpus < 16 ? cpus : 16 ))"', test["run"])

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


REPOSITORY_ID = 1417295245
KIT_CONTAINER = RUNNER_KIT / "container"


def payload_for(event: str, ref: str, **extra) -> dict:
    """A payload as GitHub sends it for this repository."""
    base: dict = {"repository": {"id": REPOSITORY_ID, "full_name": REPOSITORY}}
    if event in ("push", "workflow_dispatch"):
        base["ref"] = ref
    return base | extra


def pull_request(
    head: str | None, fork: bool | None, head_id: int = REPOSITORY_ID, base_id: int = REPOSITORY_ID
) -> dict:
    repo = None if head is None else {"id": head_id, "full_name": head, "fork": fork}
    return payload_for(
        "pull_request",
        "refs/pull/7/merge",
        pull_request={
            "head": {"repo": repo},
            "base": {"repo": {"id": base_id, "full_name": REPOSITORY}},
        },
    )


def check_kit(tmp: Path, repository: str | None = f"{REPOSITORY}\n{REPOSITORY_ID}\n") -> Path:
    """check-job.sh as a runner container has it: in a read-only directory with the
    `repository` file."""
    kit = tmp / "nest-ci"
    kit.mkdir()
    shutil.copy(KIT_CONTAINER / "check-job.sh", kit / "check-job.sh")
    if repository is not None:
        (kit / "repository").write_text(repository)
    return kit / "check-job.sh"


def hook_env(tmp: Path, payload: dict | str | None, env: dict[str, str]) -> dict[str, str]:
    variables = {
        "PATH": os.environ["PATH"],
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REPOSITORY_ID": str(REPOSITORY_ID),
    }
    if payload is not None:
        path = tmp / "event.json"
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
        variables["GITHUB_EVENT_PATH"] = str(path)
    return variables | env


def run_check(
    payload: dict | str | None,
    repository: str | None = f"{REPOSITORY}\n{REPOSITORY_ID}\n",
    **env: str,
) -> subprocess.CompletedProcess:
    """Runs check-job.sh as the job gate does: with the runner's GITHUB_* only."""
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        check = check_kit(tmp, repository)
        return subprocess.run(
            ["bash", str(check)],
            env=hook_env(tmp, payload, env),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class JobCheckTest(unittest.TestCase):
    """The pool's own check of every job's event (scripts/ci-runner/container/
    check-job.sh, root-owned on the host and mounted read-only into each runner
    container), which the job gate runs. A pull request runs its merge commit's
    workflows, so a fork can rewrite them to ask for the pool's labels; this check,
    and GitHub's own record of the job (HostGateTest), not the route job, refuse it."""

    def accepted(self, payload, repository=f"{REPOSITORY}\n{REPOSITORY_ID}\n", **env) -> bool:
        result = run_check(payload, repository, **env)
        if result.returncode:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("::error::The nest-ci runner pool refuses this job", result.stdout)
        else:
            self.assertIn("nest-ci runner pool: accepted", result.stdout)
        return result.returncode == 0

    def test_trusted_events_are_accepted(self) -> None:
        for branch in ("dev", "main", "release"):
            ref = f"refs/heads/{branch}"
            with self.subTest(branch=branch):
                self.assertTrue(
                    self.accepted(
                        payload_for("push", ref), GITHUB_EVENT_NAME="push", GITHUB_REF=ref
                    )
                )
        self.assertTrue(
            self.accepted(
                pull_request(REPOSITORY, False),
                GITHUB_EVENT_NAME="pull_request",
                GITHUB_REF="refs/pull/7/merge",
            )
        )
        ref = "refs/heads/feature"
        self.assertTrue(
            self.accepted(
                payload_for("workflow_dispatch", ref),
                GITHUB_EVENT_NAME="workflow_dispatch",
                GITHUB_REF=ref,
            )
        )

    def test_a_fork_pull_request_that_asks_for_the_pool_is_refused(self) -> None:
        # Its edited workflow says `runs-on: [self-hosted, nest-ci]`, so GitHub hands it
        # to a pool runner; the payload still names the fork.
        other = REPOSITORY_ID + 1
        for case in (
            pull_request("someone/nest", True, head_id=other),
            pull_request("someone/nest", False, head_id=other),
            pull_request(REPOSITORY, True),
            pull_request(REPOSITORY, None),
            pull_request("cerulean-works/nest2", False, head_id=other),
            pull_request("CERULEAN-WORKS/nest", False),
            # The right name on another repository: a renamed or recreated fork.
            pull_request(REPOSITORY, False, head_id=other),
            pull_request(REPOSITORY, False, base_id=other),
            pull_request(None, None),  # a deleted fork
        ):
            with self.subTest(case=case["pull_request"]):
                self.assertFalse(
                    self.accepted(
                        case, GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/7/merge"
                    )
                )

    def test_other_events_refs_and_repositories_are_refused(self) -> None:
        for event, ref in (
            ("push", "refs/heads/feature"),
            ("push", "refs/heads/dev-x"),
            ("push", "refs/tags/v0.1.0"),
            # Refused on purpose: the route never sends scheduled runs to the pool.
            ("schedule", "refs/heads/dev"),
            ("pull_request_target", "refs/heads/dev"),
            ("workflow_run", "refs/heads/dev"),
            ("issue_comment", "refs/heads/dev"),
            ("merge_group", "refs/heads/dev"),
            ("repository_dispatch", "refs/heads/dev"),
            ("", "refs/heads/dev"),
        ):
            with self.subTest(event=event, ref=ref):
                payload = pull_request(REPOSITORY, False) | {"ref": ref}
                self.assertFalse(self.accepted(payload, GITHUB_EVENT_NAME=event, GITHUB_REF=ref))
        dev = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/dev"}
        good = payload_for("push", "refs/heads/dev")
        self.assertTrue(self.accepted(good, **dev))
        self.assertFalse(self.accepted(good, **dev, GITHUB_REPOSITORY="someone/nest"))
        self.assertFalse(self.accepted(good, **dev, GITHUB_REPOSITORY_ID=str(REPOSITORY_ID + 1)))
        self.assertFalse(self.accepted(good, None, **dev))
        self.assertFalse(self.accepted(good, "", **dev))
        self.assertFalse(self.accepted(good, f"{REPOSITORY}\n", **dev))
        # The setting is a read-only file, not something a workflow's env could change.
        self.assertFalse(
            self.accepted(
                good, **dev, GITHUB_REPOSITORY="someone/nest", NEST_CI_REPOSITORY="someone/nest"
            )
        )

    def test_every_event_fails_closed_on_a_missing_broken_or_mismatched_payload(self) -> None:
        other = {"id": REPOSITORY_ID + 1, "full_name": "someone/nest"}
        cases = {
            ("push", "refs/heads/dev"): payload_for("push", "refs/heads/dev"),
            ("workflow_dispatch", "refs/heads/dev"): payload_for(
                "workflow_dispatch", "refs/heads/dev"
            ),
            ("pull_request", "refs/pull/7/merge"): pull_request(REPOSITORY, False),
        }
        for (event, ref), good in cases.items():
            env = {"GITHUB_EVENT_NAME": event, "GITHUB_REF": ref}
            with self.subTest(event=event):
                self.assertTrue(self.accepted(good, **env))
                self.assertFalse(self.accepted(None, **env))
                for broken in ("{not json", "[]", "null", "", '"text"'):
                    self.assertFalse(self.accepted(broken, **env), broken)
                self.assertFalse(self.accepted({}, **env))
                self.assertFalse(self.accepted(good | {"repository": other}, **env))
                self.assertFalse(
                    self.accepted(good | {"repository": {"full_name": REPOSITORY}}, **env)
                )
                if "ref" in good:
                    self.assertFalse(self.accepted(good | {"ref": "refs/heads/feature"}, **env))
                    self.assertFalse(
                        self.accepted({k: v for k, v in good.items() if k != "ref"}, **env)
                    )


TOKEN = "0123456789abcdef0123456789abcdef"


RUNNER_NAME = "nest-ci-2-0123abcd"
CID = "c" * 64
HEAD_SHA = "a" * 40


def runs_fixture(
    event: str,
    head_branch: str,
    head_id: int | None,
    head_name: str = REPOSITORY,
    fork: bool = False,
    status: str = "in_progress",
    repository: tuple[int, str] = (REPOSITORY_ID, REPOSITORY),
    head_sha: str = HEAD_SHA,
) -> str:
    """GitHub's in-progress runs, as root reads them: one run, id 99."""
    head = None if head_id is None else {"id": head_id, "full_name": head_name, "fork": fork}
    run = {
        "id": 99,
        "status": status,
        "event": event,
        "head_branch": head_branch,
        "head_sha": head_sha,
        "repository": {"id": repository[0], "full_name": repository[1], "fork": False},
        "head_repository": head,
    }
    return json.dumps({"total_count": 1, "workflow_runs": [run]})


def jobs_fixture(*jobs: dict) -> str:
    """Run 99's jobs; by default its one in-progress job on runner 4242."""
    base = {"id": 1, "run_id": 99, "runner_id": 4242, "runner_name": RUNNER_NAME,
            "status": "in_progress"}  # fmt: skip
    listed = [base | job for job in (jobs or ({},))]
    return json.dumps({"total_count": len(listed), "jobs": listed})


def many_runs(count: int, first: int = 100, status: str = "in_progress") -> str:
    """`count` active pull request runs of this repository, ids first.., as GitHub
    lists them under `status`."""
    one = json.loads(runs_fixture("pull_request", "feature", REPOSITORY_ID, status=status))[
        "workflow_runs"
    ][0]
    runs = [one | {"id": first + i} for i in range(count)]
    return json.dumps({"total_count": len(runs), "workflow_runs": runs})


def run_jobs(run: int, *runners: int | None, total: int | None = None) -> str:
    """Run `run`'s jobs, one in progress on each of `runners` (None: queued, on no
    runner yet), as GitHub lists them with filter=latest."""
    jobs = [
        {"id": run * 100 + i, "run_id": run, "runner_id": runner,
         "runner_name": RUNNER_NAME if runner == 4242 else f"other-{runner}",
         "status": "queued" if runner is None else "in_progress"}
        for i, runner in enumerate(runners)
    ]  # fmt: skip
    return json.dumps({"total_count": len(jobs) if total is None else total, "jobs": jobs})


TRUSTED_RUNS = runs_fixture("push", "dev", REPOSITORY_ID)
OTHER_RUNNER = jobs_fixture({"runner_id": 7})
FORK_RUNS = runs_fixture("pull_request", "main", REPOSITORY_ID + 1)

# Stand-ins for what run_runner reaches outside the shell: `docker run` runs the
# simulated container (container.sh) in a session of its own and `docker kill` kills
# that session; root finds the worker once the container says the job started (or
# cannot tell, STUB_FIND=2) until it says the worker ended; holding and resuming the
# worker is logged; GitHub lists STUB_RUNS (after STUB_DELAY seconds) and their jobs
# (after STUB_JOBS_DELAY seconds): run R's from $STUB_JOBS_DIR/R if there is such a
# file, else STUB_JOBS; or fails (STUB_API=fail), and compares a push's head with its
# branch's tip as STUB_COMPARE says. The container's init process is its session's leader, recorded with its
# real PID and start time, and a cgroup that never exists in the fake hierarchy.
HOST_GATE_STUBS = (
    f". {KILL_MARKED}\n"
    + r"""
# Kills the simulated container: the session that container.sh recorded, if all of it
# was started with this test's WORK (kill_marked). The tests' own session and group are
# refused too, and so is a missing record (container.sh writes it first, whole). On any
# refusal nothing is signalled, and run_job fails on the file kill-refused.
kill_session() {
    local session=''
    session=$(cat "$WORK/session" 2>/dev/null) || true
    if [ -z "${TESTS_SESSION:-}" ] || [ "$session" = "$TESTS_SESSION" ] \
        || [ -z "${TESTS_GROUP:-}" ] || [ "$session" = "$TESTS_GROUP" ]; then
        echo "refused to kill the tests' own session '$session'" >>"$WORK/kill-refused"
        return 1
    fi
    kill_marked session "$session" "WORK=$WORK" 2>>"$WORK/kill-errors" && return
    cat "$WORK/kill-errors" >>"$WORK/kill-refused"
    return 1
}
docker() {
    printf '%s\n' "docker $1" >> "$LOG"
    case $1 in
    run)
        # Docker records the container's ID (--cidfile). A fake cgroup.kill (a FIFO,
        # only where a test makes one) stands in for the kernel: a write to it kills
        # the container.
        while [ $# -gt 0 ]; do
            [ "$1" != --cidfile ] || printf '%s\n' "$CID" >"$2"
            shift
        done
        kill_file=$CGROUP_ROOT/system.slice/docker-$CID.scope/cgroup.kill
        if [ -p "$kill_file" ]; then
            (read -r _ <"$kill_file" && kill_session) &
        fi
        status=0
        setsid --wait bash "$WORK/container.sh" >/dev/null 2>&1 || status=$?
        # STUB_RUN_ENDS=last: the client returns only once root's watcher has ended and
        # run_runner kills the container again: the third docker kill (at most 30 s).
        if [ "${STUB_RUN_ENDS:-}" = last ]; then
            for _ in $(seq 600); do
                [ "$(grep -c '^docker kill$' "$LOG")" -lt 3 ] || break
                sleep 0.05
            done
        fi
        return "$status"
        ;;
    # A hung Docker (STUB_KILL=hang, STUB_LS=hang, STUB_INSPECT=hang) never answers;
    # a failing one (STUB_KILL=fail) fails at once, and one that lost a race with
    # --rm (STUB_KILL=fail-gone) fails after the container ended.
    kill)
        [ "${STUB_KILL:-}" != hang ] || exec sleep 600
        if [ "${STUB_KILL:-}" = fail ]; then
            echo "Error response from daemon: cannot kill container: stub failure" >&2
            return 1
        fi
        kill_session || true
        if [ "${STUB_KILL:-}" = fail-gone ]; then
            echo "Error response from daemon: No such container: nest-ci-runner-2" >&2
            return 1
        fi
        ;;
    # For the real find_worker (REAL_FIND=yes): Docker lists the container, and
    # inspecting it fails or answers STUB_INSPECT.
    container)
        [ "${STUB_LS:-}" != hang ] || exec sleep 600
        echo 0123456789ab
        ;;
    inspect)
        [ "${STUB_INSPECT:-}" != hang ] || exec sleep 600
        [ "${STUB_INSPECT:-fail}" != fail ] || return 1
        # "self": a PID whose namespace exists, so root goes on to pgrep.
        if [ "$STUB_INSPECT" = self ]; then echo $$; else echo "$STUB_INSPECT"; fi
        ;;
    esac
}
find_worker() {
    worker=4711
    [ "${STUB_FIND:-}" != 2 ] || return 2
    if [ -z "${container_pid:-}" ]; then
        container_pid=$(cat "$WORK/session" 2>/dev/null) || return 1
    fi
    [ -e "$WORK/started" ]
}
init_cgroup() { echo /nest-ci-test/runner-2; }
# A record that can't be read or written (STUB_RECORD): init-pid, init-start or
# init-cgroup can't be written, ever or (NAME-once) the first time; or the init
# process's start time can't be read (unreadable-start).
eval "real_$(declare -f record_file)"
record_file() {
    case ${STUB_RECORD:-} in
    "$2") return 1 ;;
    "$2-once")
        if [ ! -e "$WORK/record-failed" ]; then
            : >"$WORK/record-failed"
            return 1
        fi
        ;;
    esac
    real_record_file "$@"
}
eval "real_$(declare -f process_start)"
process_start() {
    [ "${STUB_RECORD:-}" != unreadable-start ] || return 1
    # A host slow to answer once the job started (slow-N: N seconds a read).
    if [[ ${STUB_RECORD:-} == slow-* ]] && [ -e "$WORK/started" ]; then
        sleep "${STUB_RECORD#slow-}"
    fi
    real_process_start "$@"
}
cgroup_root_mounted() { :; }
# Once the container is gone, docker run and root's watcher both end, in either order.
# STUB_RUN_ENDS=first: the watcher learns that it is gone only once docker run (pid, in
# run_runner) has ended and been waited for. "last": see docker run above.
eval "real_$(declare -f container_gone)"
container_gone() {
    real_container_gone "$@" || return
    if [ "${STUB_RUN_ENDS:-}" = first ]; then
        while kill -0 "$pid" 2>/dev/null; do sleep 0.05; done
    fi
}
kill() {
    case $1 in
    -STOP | -CONT) printf '%s\n' "kill $1 $2" >> "$LOG" ;;
    *) builtin kill "$@" ;;
    esac
}
github_status() { echo 204; }
github_api() {
    [ "${STUB_API:-}" != fail ] || return 22
    # GitHub rate-limits the credential for STUB_RATE_LIMIT seconds from the first
    # call, as github_call records it.
    if [ -n "${STUB_RATE_LIMIT:-}" ] && [ ! -e "$RUN_DIR/rate-limited-until" ]; then
        echo $(($(date +%s) + STUB_RATE_LIMIT)) >"$RUN_DIR/rate-limited-until"
        echo "github_api rate-limited" >> "${LOG:-/dev/null}"
        return 75
    fi
    local page=1
    [[ $2 != *"&page="* ]] || page=${2##*&page=}
    case $2 in
    */jobs*)
        printf '%s\n' "github_api $2" >> "${LOG:-/dev/null}"
        sleep "${STUB_JOBS_DELAY:-0}"
        run=${2#*/runs/}
        run=${run%%/*}
        # Page N > 1 of run R's jobs: $STUB_JOBS_DIR/R-N, or none.
        if [ -f "${STUB_JOBS_DIR:-/nonexistent}/$run-$page" ]; then
            cat "$STUB_JOBS_DIR/$run-$page"
        elif [ "$page" != 1 ]; then
            echo '{"total_count": 0, "jobs": []}'
        elif [ -f "${STUB_JOBS_DIR:-/nonexistent}/$run" ]; then
            cat "$STUB_JOBS_DIR/$run"
        else
            printf '%s\n' "$STUB_JOBS"
        fi
        ;;
    */actions/runs\?status=* | */actions/runs\?exclude_pull_requests=*)
        printf '%s\n' "github_api $2" >> "${LOG:-/dev/null}"
        sleep "${STUB_DELAY:-0}"
        # The newest runs, of any status: "newest".
        local state=newest
        if [[ $2 == *status=* ]]; then
            state=${2#*status=}
            state=${state%%&*}
        fi
        # A list that never answers (STUB_API=hang-STATE): github_call asks again
        # until the deadline, then gives up (28).
        if [ "${STUB_API:-}" = "hang-$state" ]; then
            sleep $((api_deadline - SECONDS))
            return 28
        fi
        # With STUB_RUNS_DIR, the runs of each status and page: STATUS-PAGE there, or
        # none; without it, STUB_RUNS for every status and the newest, on page 1.
        if [ -n "${STUB_RUNS_DIR:-}" ]; then
            if [ -f "$STUB_RUNS_DIR/$state-$page" ]; then
                cat "$STUB_RUNS_DIR/$state-$page"
            else
                echo '{"total_count": 0, "workflow_runs": []}'
            fi
        elif [ "$page" = 1 ]; then
            printf '%s\n' "$STUB_RUNS"
        else
            echo '{"total_count": 0, "workflow_runs": []}'
        fi
        ;;
    */branches/*) printf '{"commit": {"sha": "%s"}}\n' "${STUB_TIP:-$(printf 'b%.0s' {1..40})}" ;;
    */compare/*)
        [ "${STUB_COMPARE:-identical}" != fail ] || return 22
        printf '{"status": "%s"}\n' "${STUB_COMPARE:-identical}"
        ;;
    *)
        # A slow GitHub, which answers whatever the deadline.
        sleep "${STUB_DELAY:-0}"
        printf '%s\n' "$STUB_RUNS"
        ;;
    esac
}
"""
)

# Pieces of a simulated runner container. The worker is held from the job's start;
# the gate can reach root only after root released it, and its steps run only after
# root resumed it for the ACCEPT.
SESSION = 'echo $$ > "$WORK/session.new"; mv "$WORK/session.new" "$WORK/session"\n'
JOB_STARTS = 'touch "$WORK/started"\n'
RELEASED = 'until grep -q "kill -CONT" "$LOG"; do sleep 0.05; done\n'
ACCEPT = 'printf "accept %s\\n" "$TOKEN" > "$FIFO"\n'
RESUMED = 'until [ "$(grep -c "kill -CONT" "$LOG")" = 2 ]; do sleep 0.05; done\n'
STEPS = 'echo step >> "$WORK/marker"\n'
# A stopped worker, or a job still running.
HOLDS = "exec sleep 600\n"


def gate_dir(tmp: Path, token: str = TOKEN) -> Path:
    """Runner 2's root-only directory as runner-prepare.sh leaves it."""
    run = tmp / "run" / "2"
    run.mkdir(parents=True)
    os.mkfifo(run / "verdict", 0o602)
    (run / "env").write_text(f"ACTIONS_RUNNER_INPUT_JITCONFIG=x\nNEST_CI_ACCEPT_TOKEN={token}\n")
    (run / "runner-id").write_text("4242\n")
    (run / "runner-name").write_text(f"{RUNNER_NAME}\n")
    (tmp / "conf").mkdir()
    (tmp / "conf" / "image").write_text("sha256:" + "a" * 64 + "\n")
    (tmp / "log").touch()
    return run


@unittest.skipUnless(
    all(shutil.which(c) for c in ("bash", "jq", "setsid", "pkill", "ps")),
    "needs bash, jq, setsid, pkill and ps",
)
class HostGateTest(unittest.TestCase):
    """Root on the host (run_runner) holds a job's worker from the job's start,
    releases it only once GitHub's own record names a trusted event, resumes it for
    the job's steps only on the gate's ACCEPT with that job's token, and destroys the
    container on anything else or at the bound. Nothing here waits on time to
    synchronise: each case runs until run_runner returns."""

    # The step marker of the last run_job: what the simulated runner ran; and
    # whether it left the runner marked unusable.
    last_marker = ""
    last_unusable = False
    # With run_ends: the simulated container's processes left once run_runner returned,
    # or None if it recorded no session.
    last_left: list[str] | None = None

    def run_job(
        self,
        container: str,
        runs: str = TRUSTED_RUNS,
        jobs: str = "",
        find: str = "",
        api: str = "",
        delay: str = "",
        compare: str = "",
        inspect: str = "",
        pgrep: str = "",
        hang: str = "",
        cgroup: bool = False,
        accept_seconds: int = 5,
        # The hold's bound: accept_seconds unless given.
        hold_seconds: int | None = None,
        # Run ID (or any other name) to the file of that name in STUB_JOBS_DIR.
        jobs_dir: dict | None = None,
        jobs_delay: str = "",
        record: str = "",
        recorded: dict[str, str] | None = None,
        # GitHub rate-limits the credential for this many seconds from the first call.
        rate_limit: int | None = None,
        # Whether docker run ends "first" or "last", root's watcher being the other.
        run_ends: str = "",
    ) -> tuple[int, str, str, bool]:
        """Returns run_runner's status, the stubs' log, its output (stdout, then
        stderr), and whether the registration file is gone."""
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = gate_dir(tmp)
            # What an earlier, partial record left.
            for name, value in (recorded or {}).items():
                (run / name).write_text(value)
            (tmp / "container.sh").write_text(SESSION + container)
            real_find = (
                f'eval "$(. {RUNNER_KIT / "lib.sh"}; declare -f find_worker)"\n' if inspect else ""
            )
            if pgrep == "hang":
                real_find += "pgrep() { exec sleep 600; }\n"
            elif pgrep == "hang-after-accept":
                # The worker is there until the job runs; then pgrep never answers.
                real_find += 'pgrep() { [ ! -e "$WORK/hang" ] || exec sleep 600; echo 4711; }\n'
            elif pgrep:
                # A faulty pgrep: STATUS, then what it writes to stdout and stderr.
                code, stdout, stderr = pgrep.split("|")
                real_find += (
                    f"pgrep() {{ printf '%s' '{stdout}'; printf '%s' '{stderr}' >&2; "
                    f"return {code}; }}\n"
                )
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n{real_find}"
                f"CONF_DIR={tmp}/conf image_path={tmp}/conf/image RUN_DIR={tmp}/run\n"
                f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID} CPUS_PER_RUNNER=1 "
                "MEMORY_GB_PER_RUNNER=1 PIDS_PER_RUNNER=100 REGISTRY_MIRROR= "
                f"ACCEPT_SECONDS={accept_seconds} HOLD_SECONDS={hold_seconds or accept_seconds} "
                "JOB_END_SECONDS=1 COMMAND_SECONDS=1 CONFIRM_SECONDS=1\n"
                'status=0; run_runner 2 || status=$?; echo "status=$status"\n'
            )
            jobs = jobs or jobs_fixture()
            (tmp / "jobs").mkdir()
            for run_id, run_jobs in (jobs_dir or {}).items():
                (tmp / "jobs" / str(run_id)).write_text(run_jobs)
            if cgroup:
                scope = tmp / "cgroup" / "system.slice" / f"docker-{CID}.scope"
                scope.mkdir(parents=True)
                os.mkfifo(scope / "cgroup.kill")
            result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + script],
                env={
                    "PATH": os.environ["PATH"],
                    "LOG": str(tmp / "log"),
                    "WORK": str(tmp),
                    "FIFO": str(run / "verdict"),
                    "TOKEN": TOKEN,
                    "STUB_RUNS": runs,
                    "STUB_JOBS": jobs,
                    "STUB_FIND": find,
                    "STUB_API": api,
                    "STUB_DELAY": delay,
                    "STUB_COMPARE": compare,
                    "STUB_INSPECT": inspect,
                    "STUB_LS": "hang" if hang == "ls" else "",
                    "STUB_KILL": {
                        "kill": "hang",
                        "kill-fail": "fail",
                        "kill-fail-gone": "fail-gone",
                    }.get(hang, ""),
                    "STUB_JOBS_DIR": str(tmp / "jobs"),
                    "STUB_JOBS_DELAY": jobs_delay,
                    "STUB_RECORD": record,
                    "STUB_RUN_ENDS": run_ends,
                    "TESTS_SESSION": str(os.getsid(0)),
                    "TESTS_GROUP": str(os.getpgrp()),
                    "STUB_RATE_LIMIT": "" if rate_limit is None else str(rate_limit),
                    "RUN_DIR": str(tmp / "run"),
                    # Never the host's: a fake hierarchy, which exists only if a test
                    # makes one.
                    "CGROUP_ROOT": str(tmp / "cgroup"),
                    "CID": CID,
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            found = re.search(r"status=(\d+)", result.stdout)
            assert found is not None, result.stdout
            # What a hung docker kill left running.
            session = tmp / "session"
            if run_ends:
                self.last_left = self.left_in(session)
            # Without a record no container was started, so there is nothing to kill.
            if session.exists():
                self.kill_session(session)
            refused = tmp / "kill-refused"
            self.assertFalse(refused.exists(), refused.exists() and refused.read_text())
            marker = tmp / "marker"
            self.last_marker = marker.read_text() if marker.exists() else ""
            self.last_unusable = (run / "unusable").exists()
            return (
                int(found.group(1)),
                (tmp / "log").read_text(),
                result.stdout + result.stderr,
                not (run / "env").exists(),
            )

    def kill_session(self, session: Path) -> None:
        """Ends what is left of the simulated container. Fails, and signals nothing, if
        the recorded session isn't, or is no longer, this test's (kill_marked)."""
        recorded = session.read_text().removesuffix("\n")
        ended = subprocess.run(
            ["bash", "-c", '. "$1"; kill_marked session "$2" "$3"', "bash"]
            + [str(KILL_MARKED), recorded, f"WORK={session.parent}"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(ended.returncode, 0, ended.stderr)

    def test_only_the_simulated_containers_session_is_killed(self) -> None:
        # Of the stubs and of run_job. test_kill_marked.py tests kill_marked itself.
        script = (
            f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
            'pkill() { echo "$*" >>"$WORK/signals"; command pkill "$@"; }\n'
            "kill_session\n"
        )
        for case in ("missing", "empty", "tests' session", "tests' group", "reused", "ours"):
            with self.subTest(case), tempfile.TemporaryDirectory() as tmp:
                session = Path(tmp) / "session"
                # Another test's container has the number now, or this one's own.
                work = tmp if case == "ours" else f"{tmp}-other"
                with subprocess.Popen(
                    ["sleep", "60"],
                    env={"PATH": os.environ["PATH"], "WORK": work},
                    start_new_session=True,
                ) as process:
                    try:
                        recorded = {
                            "empty": "",
                            "tests' session": os.getsid(0),
                            "tests' group": os.getpgrp(),
                        }.get(case, process.pid)
                        if case != "missing":
                            session.write_text(f"{recorded}\n")
                        result = subprocess.run(
                            ["bash", "-c", script],
                            env={
                                "PATH": os.environ["PATH"],
                                "WORK": tmp,
                                "TESTS_SESSION": str(os.getsid(0)),
                                "TESTS_GROUP": str(os.getpgrp()),
                            },
                            capture_output=True, text=True, check=False, start_new_session=True,
                        )  # fmt: skip
                        refused = Path(tmp) / "kill-refused"
                        if case == "ours":
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertFalse(refused.exists())
                            self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
                            continue
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("refused to kill", refused.read_text())
                        self.assertFalse((Path(tmp) / "signals").exists())
                        if case != "missing":
                            with self.assertRaisesRegex(AssertionError, "refused to kill"):
                                self.kill_session(session)
                        self.assertIsNone(process.poll())
                    finally:
                        process.kill()

    def left_in(self, session: Path) -> list[str] | None:
        """The processes of the recorded session (PID and state) that haven't ended. A
        process sent SIGKILL gets a moment to end (at most 2 s)."""
        leader = session.read_text().strip() if session.exists() else ""
        if not leader.isdigit():
            return None
        deadline = time.monotonic() + 2
        while True:
            listed = subprocess.run(
                ["ps", "-s", leader, "-o", "pid=,stat="],
                capture_output=True, text=True, check=False,
            )  # fmt: skip
            self.assertEqual(listed.stderr, "")
            left = [p for p in listed.stdout.splitlines() if not p.split()[1].startswith("Z")]
            if not left or time.monotonic() > deadline:
                return left
            time.sleep(0.05)

    def test_an_accepted_trusted_job_runs_to_its_end(self) -> None:
        # The job outlasts the bound: an accepted job is not killed.
        status, log, out, gone = self.run_job(
            JOB_STARTS + RELEASED + ACCEPT + RESUMED + STEPS + "sleep 3\n"
        )
        self.assertEqual(status, 0, out)
        self.assertNotIn("docker kill", log)
        self.assertEqual(
            [line for line in log.splitlines() if line.startswith("kill")],
            ["kill -STOP 4711", "kill -CONT 4711", "kill -CONT 4711"],
        )
        self.assertIn("releasing the worker", out)
        self.assertIn("its steps start", out)
        self.assertTrue(gone, "the registration file outlived the container's start")

    def test_anything_but_a_timely_accept_of_a_trusted_job_destroys_the_container(
        self,
    ) -> None:
        other = "f" * 32
        trusted = JOB_STARTS + RELEASED
        # `resumes`: SIGCONTs root sent: its release on GitHub's record, then the
        # one for the ACCEPT.
        for name, container, runs, jobs, find, reason, resumes in (
            # The hook or the gate was killed (SIGKILL, OOM), crashed, hung or never
            # started: no message at all.
            ("no ACCEPT", trusted + HOLDS, TRUSTED_RUNS, "", "", "no ACCEPT", 1),
            ("ACCEPT after the bound", trusted + "sleep 4\n" + ACCEPT + HOLDS,
             TRUSTED_RUNS, "", "", "no ACCEPT", 1),
            ("refusal", trusted + 'echo refuse > "$FIFO"\n' + HOLDS, TRUSTED_RUNS, "",
             "", "refused", 1),
            # A step's guess, or another job's or container's token.
            ("forged ACCEPT", trusted + f'echo "accept {other}" > "$FIFO"\n' + HOLDS,
             TRUSTED_RUNS, "", "", "unexpected message", 1),
            ("ACCEPT without a token", trusted + 'echo accept > "$FIFO"\n' + HOLDS,
             TRUSTED_RUNS, "", "", "unexpected message", 1),
            # A replay after the acceptance has no effect but the kill.
            ("ACCEPT replayed", trusted + ACCEPT + RESUMED + ACCEPT + HOLDS, TRUSTED_RUNS,
             "", "", "unexpected message", 2),
            # The worker is held until GitHub's record: no step runs for any of these,
            # even if the hook died before its gate.
            ("fork job", JOB_STARTS + HOLDS, FORK_RUNS, "", "", "GitHub records a job",
             0),
            ("no job on this runner at GitHub", JOB_STARTS + HOLDS, TRUSTED_RUNS, OTHER_RUNNER, "",
             "GitHub records no trusted event", 0),
            ("ACCEPT while held", JOB_STARTS + ACCEPT + HOLDS, TRUSTED_RUNS, OTHER_RUNNER, "",
             "unexpected message", 0),
            # Root cannot tell whether the job started: started, not accepted.
            ("cannot tell", HOLDS, TRUSTED_RUNS, "", "2", "cannot tell", 0),
        ):  # fmt: skip
            with self.subTest(name):
                # Only the late ACCEPT, 4 s after the release, needs the short bound.
                bound = 2 if name == "ACCEPT after the bound" else 5
                status, log, out, _ = self.run_job(
                    container, runs, jobs, find, accept_seconds=bound
                )
                self.assertNotEqual(status, 0, out)
                self.assertIn("docker kill", log)
                self.assertIn(reason, out)
                self.assertEqual(log.count("kill -CONT"), resumes, log)

    def test_a_hook_killed_at_the_release_lets_only_vetted_jobs_run(self) -> None:
        # The hook is SIGKILLed the moment root first resumes the worker, so the
        # container never sends anything: only a job root vetted on GitHub's record
        # alone ever got that release.
        dies_at_release = JOB_STARTS + HOLDS
        for name, runs, jobs, api, vetted in (
            ("push to dev", TRUSTED_RUNS, "", "", True),
            ("pull request from a branch",
             runs_fixture("pull_request", "feature", REPOSITORY_ID), "", "", True),
            ("manual run", runs_fixture("workflow_dispatch", "feature", REPOSITORY_ID), "", "",
             True),
            ("fork pull request", FORK_RUNS, "", "", False),
            ("fork with this repository's ID",
             runs_fixture("pull_request", "main", REPOSITORY_ID, fork=True), "", "", False),
            ("push to another branch", runs_fixture("push", "feature", REPOSITORY_ID), "", "",
             False),
            ("scheduled run", runs_fixture("schedule", "dev", REPOSITORY_ID), "", "", False),
            ("another repository",
             runs_fixture("push", "dev", REPOSITORY_ID, repository=(1, "someone/nest")), "", "",
             False),
            ("job of another runner name", TRUSTED_RUNS, jobs_fixture({"runner_name": "x"}), "",
             False),
            ("two jobs on the runner", TRUSTED_RUNS, jobs_fixture({}, {"id": 2}), "", False),
            ("no job on the runner", TRUSTED_RUNS, OTHER_RUNNER, "", False),
            ("GitHub lookup fails", TRUSTED_RUNS, "", "fail", False),
        ):  # fmt: skip
            with self.subTest(name):
                status, log, out, _ = self.run_job(dies_at_release, runs, jobs, api=api)
                self.assertNotEqual(status, 0, out)
                self.assertIn("docker kill", log)
                self.assertEqual(log.count("kill -CONT"), 1 if vetted else 0, out)
                if vetted:
                    self.assertIn("no ACCEPT", out)

    def test_the_container_is_destroyed_when_the_job_ends(self) -> None:
        # The worker ends, success or failure, and the runner lingers: root destroys
        # the container, and the unit's stop then deletes the registration.
        status, log, out, _ = self.run_job(
            JOB_STARTS + RELEASED + ACCEPT + RESUMED + STEPS + 'rm "$WORK/started"\n' + HOLDS
        )
        self.assertEqual(status, 0, out)
        self.assertIn("the job ended", out)
        self.assertIn("docker kill", log)

    def test_a_failed_lookup_before_the_first_hold_kills_at_once(self) -> None:
        # The real find_worker, with Docker listing the container but inspect failing
        # or answering nonsense, or pgrep failing or answering nonsense, before root
        # holds anything. The runner here finishes
        # setting up after 3 s and runs a step (as with a hook that died before its
        # gate), then ends with status 0. Root must not wait for it.
        runner = 'sleep 3\necho step >> "$WORK/marker"\n'
        # pgrep's faults: only a clean no-match (1, no output at all) is none yet.
        for inspect, pgrep in (
            ("fail", ""),
            ("nonsense", ""),
            ("-1", ""),
            ("self", "1||pgrep: process lookup failed"),
            ("self", "1|not-a-pid|"),
            ("self", "2||pgrep: bad option"),
            ("self", "0|not-a-pid|"),
        ):
            with self.subTest(inspect=inspect, pgrep=pgrep):
                status, log, out, _ = self.run_job(runner, inspect=inspect, pgrep=pgrep)
                self.assertNotEqual(status, 0, out)
                self.assertIn("cannot tell whether the job started", out)
                self.assertIn("docker kill", log)
                self.assertNotIn("kill -STOP", log)
                self.assertNotIn("kill -CONT", log)
                self.assertNotIn("step", self.last_marker, out)

    def test_a_hung_check_before_the_first_hold_kills_at_once(self) -> None:
        # Docker's list or inspect, or pgrep, never answers (COMMAND_SECONDS=1). The
        # runner would run a step after 3 s and end with status 0.
        runner = 'sleep 3\necho step >> "$WORK/marker"\n'
        for name, options in (
            ("ls", {"inspect": "self", "hang": "ls"}),
            ("inspect", {"inspect": "hang"}),
            ("pgrep", {"inspect": "self", "pgrep": "hang"}),
        ):
            with self.subTest(name):
                start = time.monotonic()
                status, log, out, _ = self.run_job(
                    runner,
                    inspect=options["inspect"],
                    pgrep=options.get("pgrep", ""),
                    hang=options.get("hang", ""),
                )
                self.assertLess(time.monotonic() - start, 3, out)
                self.assertNotEqual(status, 0, out)
                self.assertIn("cannot tell whether the job started", out)
                self.assertIn("docker kill", log)
                self.assertNotIn("kill -", log)
                self.assertEqual(self.last_marker, "", out)

    def test_a_hung_check_after_the_accept_kills_the_job(self) -> None:
        # Once the job runs, pgrep stops answering: root can't see the job end, so
        # it destroys the container instead of waiting for ever.
        status, log, out, _ = self.run_job(
            RELEASED + ACCEPT + RESUMED + 'touch "$WORK/hang"\n' + HOLDS,
            inspect="self",
            pgrep="hang-after-accept",
        )
        self.assertNotEqual(status, 0, out)
        self.assertIn("its steps start", out)
        self.assertIn("cannot tell whether the job still runs", out)
        self.assertIn("docker kill", log)

    def test_a_hung_docker_kill_falls_back_to_the_cgroup(self) -> None:
        # Root kills a fork's job, and docker kill never answers, twice: the host's
        # evidence shows the container still running, so root kills it through its
        # cgroup (cgroup.kill). The step it would run after 5 s never runs, and once
        # the host shows it gone the runner stays in service. (docker run returns
        # first here, so the watcher may be stopped before it logs the confirmation: the
        # container's own processes show it gone. The next test checks that line.)
        status, log, out, _ = self.run_job(
            JOB_STARTS + 'sleep 5\necho step >> "$WORK/marker"\n' + HOLDS,
            FORK_RUNS,
            hang="kill",
            cgroup=True,
            run_ends="first",
        )
        self.assertNotEqual(status, 0, out)
        self.assertEqual(log.count("docker kill"), 2, log)
        self.assertEqual(self.last_left, [], out)
        self.assertIn("docker kill returned status 124", out)
        self.assertIn("its container still runs after docker kill; killing it outside Docker", out)
        self.assertFalse(self.last_unusable, out)
        self.assertNotIn("ALERT", out)
        self.assertEqual(self.last_marker, "", out)
        self.assertEqual(log.count("kill -CONT"), 0, log)

    def test_a_hung_docker_kill_with_docker_run_returning_last(self) -> None:
        # The same, but the watcher ends before docker run returns: run_runner then
        # kills the container once more, so the hung docker kill is asked four times.
        # That costs time only: the job is refused and the container gone all the same.
        status, log, out, _ = self.run_job(
            JOB_STARTS + 'sleep 5\necho step >> "$WORK/marker"\n' + HOLDS,
            FORK_RUNS,
            hang="kill",
            cgroup=True,
            run_ends="last",
        )
        self.assertNotEqual(status, 0, out)
        self.assertEqual(log.count("docker kill"), 4, log)
        self.assertEqual(self.last_left, [], out)
        self.assertIn("GitHub records a job the pool does not run; killing the container", out)
        self.assertIn("root killed its container outside Docker; the host confirms it gone", out)
        # What root says only when docker run ended first.
        self.assertNotIn("the container ended (docker run returned", out)
        self.assertFalse(self.last_unusable, out)
        self.assertNotIn("ALERT", out)
        self.assertEqual(self.last_marker, "", out)
        self.assertEqual(log.count("kill -CONT"), 0, log)

    def test_no_job_is_released_without_the_hosts_complete_record(self) -> None:
        # GitHub records a trusted event, but root never got the container's init
        # PID, its start time or its cgroup recorded, whether a write or a read failed:
        # it holds the worker, records again each time it asks GitHub, and at the bound
        # refuses the job and kills the container. No step ever runs.
        for record in ("init-pid", "init-start", "init-cgroup", "unreadable-start"):
            with self.subTest(record):
                status, log, out, _ = self.run_job(
                    JOB_STARTS + RELEASED + ACCEPT + RESUMED + STEPS + HOLDS,
                    record=record,
                    accept_seconds=2,
                )
                self.assertNotEqual(status, 0, out)
                self.assertNotIn("kill -CONT", log)
                self.assertEqual(self.last_marker, "", out)
                self.assertIn(
                    "GitHub records a trusted event, but the host's record of its container "
                    "is incomplete; holding the worker",
                    out,
                )
                self.assertIn(
                    "the host's record of its container is still incomplete after 2 s; "
                    "killing the container",
                    out,
                )
                self.assertIn("docker kill", log)

    def test_a_record_completed_after_the_deadline_releases_nothing(self) -> None:
        # GitHub records a trusted event in time, and the host's record completes,
        # but only after the deadline: root checks it again right before the release
        # and refuses the job.
        status, log, out, _ = self.run_job(
            JOB_STARTS + RELEASED + ACCEPT + RESUMED + STEPS + HOLDS,
            record="slow-3",
            accept_seconds=2,
        )
        self.assertNotEqual(status, 0, out)
        self.assertNotIn("kill -CONT", log)
        self.assertEqual(self.last_marker, "", out)
        self.assertIn(
            "the host's record of its container was complete only after 2 s; killing the container",
            out,
        )
        self.assertIn("docker kill", log)

    def test_a_record_completed_on_a_later_try_releases_the_job(self) -> None:
        # One write fails the first time, or an earlier record was partial or of
        # another process: a later try completes or replaces it, and the trusted job
        # runs as usual.
        partial = {"init-pid": "1\n", "init-start": "", "init-cgroup": "/a/../b\n",
                   "init-start.new": "12"}  # fmt: skip
        # (name, STUB_RECORD, what an earlier record left)
        for name, record, recorded in (
            ("init-pid failed once", "init-pid-once", None),
            ("init-start failed once", "init-start-once", None),
            ("init-cgroup failed once", "init-cgroup-once", None),
            ("a partial record", "", partial),
        ):
            with self.subTest(name):
                status, log, out, _ = self.run_job(
                    JOB_STARTS + RELEASED + ACCEPT + RESUMED + STEPS,
                    record=record,
                    recorded=recorded,
                )
                self.assertEqual(status, 0, out)
                self.assertEqual(self.last_marker, "step\n", out)
                self.assertNotIn("docker kill", log)
                self.assertNotIn("ALERT", out)

    def test_a_container_nothing_can_kill_raises_an_alert(self) -> None:
        # docker kill hangs or fails at once without killing, and there is no cgroup
        # to write to and no init process of the container's to kill: the host shows
        # the container still running, so root alerts, retires the runner and stops
        # waiting, with a non-zero status.
        for hang, kills in (("kill", 2), ("kill-fail", 1)):
            with self.subTest(hang):
                start = time.monotonic()
                status, log, out, _ = self.run_job(JOB_STARTS + HOLDS, FORK_RUNS, hang=hang)
                self.assertLess(time.monotonic() - start, 20, out)
                self.assertNotEqual(status, 0, out)
                self.assertEqual(log.count("docker kill"), kills, log)
                self.assertIn("its container still runs after docker kill", out)
                self.assertIn("ALERT: runner 2: the host does not confirm its container gone", out)
                self.assertTrue(self.last_unusable, out)
                self.assertEqual(log.count("kill -CONT"), 0, log)

    def test_a_failed_docker_kill_of_a_container_that_is_gone_keeps_the_runner(self) -> None:
        # docker kill fails because the container already ended (a race with --rm).
        # The job was still refused, and the host's evidence (the recorded init
        # process gone) keeps the runner in service: no ALERT. (docker run may
        # return, and run_runner end, before the watcher logs it; see
        # DestroyContainerTest for what it logs.)
        status, log, out, _ = self.run_job(JOB_STARTS + HOLDS, FORK_RUNS, hang="kill-fail-gone")
        self.assertNotEqual(status, 0, out)
        self.assertIn("GitHub records a job the pool does not run", out)
        self.assertIn("docker kill", log)
        self.assertNotIn("ALERT", out)
        self.assertFalse(self.last_unusable, out)
        self.assertEqual(log.count("kill -CONT"), 0, log)

    def test_a_tag_named_like_a_branch_is_killed(self) -> None:
        # A push of a tag named dev: GitHub's run reads head_branch "dev", but its
        # head is not on the dev branch. Never released, whatever the hook does.
        for compare in ("ahead", "diverged", "fail"):
            with self.subTest(compare):
                status, log, out, _ = self.run_job(JOB_STARTS + HOLDS, compare=compare)
                self.assertNotEqual(status, 0, out)
                self.assertIn("docker kill", log)
                self.assertEqual(log.count("kill -CONT"), 0, out)

    def test_a_late_record_releases_nothing(self) -> None:
        # GitHub answers "trusted" 6 s into a 2 s bound: root kills the container
        # instead of releasing the worker.
        status, log, out, _ = self.run_job(JOB_STARTS + HOLDS, delay="6", accept_seconds=2)
        self.assertNotEqual(status, 0, out)
        self.assertIn("docker kill", log)
        self.assertEqual(log.count("kill -CONT"), 0, out)
        self.assertIn("GitHub records no trusted event for the job within 2 s", out)

    def test_a_rate_limited_lookup_past_the_bound_refuses_at_once(self) -> None:
        start = time.monotonic()
        status, log, out, _ = self.run_job(
            JOB_STARTS + HOLDS, accept_seconds=20, hold_seconds=20, rate_limit=600
        )
        self.assertNotEqual(status, 0, out)
        self.assertLess(time.monotonic() - start, 10, out)
        self.assertRegex(out, r"GitHub rate-limits the credential, until \d\d:\d\d:\d\dZ, past the "
                              r"hold's 20 s; killing the container")  # fmt: skip
        self.assertEqual(log.count("kill -CONT"), 0, out)
        # One lookup, the rate-limited one: none after it.
        self.assertIn("github_api rate-limited", log)
        self.assertLessEqual(log.count("runs?status=in_progress&"), 1, log)

    def test_a_rate_limit_that_ends_within_the_bound_is_waited_out(self) -> None:
        status, _, out, _ = self.run_job(
            JOB_STARTS + RELEASED + ACCEPT + RESUMED + STEPS, accept_seconds=12, rate_limit=3
        )
        self.assertEqual(status, 0, out)
        self.assertRegex(out, r"lookup 1, \d+\.\d s: the in_progress runs, page 1: GitHub "
                              r"rate-limits the credential, until \d\d:\d\d:\d\dZ; calls: ")  # fmt: skip
        self.assertEqual(self.last_marker, "step\n", out)

    def test_the_lookups_of_a_hold_back_off(self) -> None:
        # GitHub never lists the job on the runner: lookups at 0, 2, 6 and 14 s of a
        # 16 s hold (ASK_DELAYS "2 4 8"), not every 2 s.
        status, log, out, _ = self.run_job(JOB_STARTS + HOLDS, jobs=OTHER_RUNNER, accept_seconds=16)
        self.assertNotEqual(status, 0, out)
        self.assertEqual(log.count("runs?status=in_progress&"), 4, log)

    def test_the_hold_has_its_own_bound_below_the_listeners_30_s(self) -> None:
        # GitHub answers 3 s into a 2 s hold: refused at the hold's bound, whatever
        # ACCEPT_SECONDS (the gate's) allows.
        status, log, out, _ = self.run_job(
            JOB_STARTS + HOLDS, delay="3", accept_seconds=8, hold_seconds=2
        )
        self.assertNotEqual(status, 0, out)
        self.assertEqual(log.count("kill -CONT"), 0, out)
        self.assertIn("GitHub records no trusted event for the job within 2 s", out)
        # Released in time, the gate gets ACCEPT_SECONDS, not the hold's bound.
        status, _, out, _ = self.run_job(
            JOB_STARTS + RELEASED + "sleep 4\n" + ACCEPT + RESUMED + STEPS,
            accept_seconds=10, hold_seconds=3,
        )  # fmt: skip
        self.assertEqual(status, 0, out)
        self.assertEqual(self.last_marker, "step\n", out)

    def test_an_accept_split_across_read_timeouts_is_read_whole(self) -> None:
        # The FIFO read times out every 0.1 s; a line that arrives in pieces across
        # one still reads as one ACCEPT (its first byte once went missing, #478).
        split = '{ printf a; sleep 0.35; printf "ccept %s\\n" "$TOKEN"; } > "$FIFO"\n'
        status, _, out, _ = self.run_job(
            JOB_STARTS + RELEASED + split + RESUMED + STEPS, accept_seconds=6
        )
        self.assertEqual(status, 0, out)
        self.assertEqual(self.last_marker, "step\n", out)

    def test_a_list_that_never_answers_is_refused_at_the_bound_with_the_reason(self) -> None:
        # The in_progress list never answers, however often it is asked: the job is
        # refused at the hold's bound, and the lookup's line says which list (#478).
        status, log, out, _ = self.run_job(
            JOB_STARTS + HOLDS, api="hang-in_progress", accept_seconds=6, hold_seconds=3
        )
        self.assertNotEqual(status, 0, out)
        self.assertEqual(log.count("kill -CONT"), 0, out)
        self.assertRegex(
            out,
            r"lookup 1, \d+\.\d s: GitHub's record could not be read, or is ambiguous "
            r"\(the in_progress runs, page 1: no answer in time\); calls: in_progress none",
        )
        self.assertIn("GitHub records no trusted event for the job within 3 s", out)

    def test_a_container_that_ends_during_the_hold_says_so(self) -> None:
        # The listener exits while root holds the worker (no job on the runner at
        # GitHub yet): the unit's log says why it ended.
        status, log, out, _ = self.run_job(
            JOB_STARTS + "sleep 1\nexit 0\n", jobs=OTHER_RUNNER, accept_seconds=6
        )
        self.assertNotEqual(status, 0, out)
        self.assertIn(
            "the container ended (docker run returned 0) while root held its worker; "
            "the job was not released",
            out,
        )
        self.assertEqual(log.count("kill -CONT"), 0, out)
        # Before any job started: no hold to speak of.
        status, _, out, _ = self.run_job("exit 0\n", accept_seconds=6)
        self.assertNotEqual(status, 0, out)
        self.assertIn("the container ended (docker run returned 0) before root accepted a job",
                      out)  # fmt: skip

    def test_many_runs_in_progress_and_slow_answers_still_release_in_time(self) -> None:
        # Twelve runs in progress, each of whose job lists GitHub answers after 1 s:
        # read one after another they would take 12 s, past the 6 s bound. Root reads
        # them concurrently and releases the worker in time.
        status, _, out, _ = self.run_job(
            JOB_STARTS + RELEASED + ACCEPT + RESUMED + STEPS,
            runs=many_runs(12),
            jobs=run_jobs(0, 7),
            jobs_dir={107: run_jobs(107, 4242, 8)},
            jobs_delay="1",
            accept_seconds=6,
        )
        self.assertEqual(status, 0, out)
        self.assertIn("releasing the worker", out)
        self.assertEqual(self.last_marker, "step\n", out)

    def test_many_runs_in_progress_still_kill_a_late_or_ambiguous_record(self) -> None:
        for name, jobs_dir, delay, reason, state in (
            ("late", {107: run_jobs(107, 4242)}, "4",
             "GitHub records no trusted event for the job within 3 s", "in_progress"),
            ("late, runs queued", {107: run_jobs(107, 4242)}, "4",
             "GitHub records no trusted event for the job within 3 s", "queued"),
            ("two runs list a job on the runner",
             {103: run_jobs(103, 4242), 107: run_jobs(107, 4242)}, "0",
             "could not be read, or is ambiguous (more than one job on the runner)",
             "in_progress"),
        ):  # fmt: skip
            with self.subTest(name):
                status, log, out, _ = self.run_job(
                    JOB_STARTS + HOLDS,
                    runs=many_runs(12, status=state),
                    jobs=run_jobs(0, 7),
                    jobs_dir=jobs_dir,
                    jobs_delay=delay,
                    accept_seconds=3,
                )
                self.assertNotEqual(status, 0, out)
                self.assertIn(reason, out)
                self.assertIn("docker kill", log)
                self.assertEqual(log.count("kill -CONT"), 0, out)

    def test_one_malformed_job_list_among_many_runs_is_inconclusive(self) -> None:
        # The runner's job is in run 100; run 111's job list is not one GitHub's API
        # gives. It never counts as "no job on the runner in that run": the whole
        # lookup is inconclusive (4).
        ours = json.loads(run_jobs(100, 4242))["jobs"][0]

        def in_progress(runner_id: int | None, runner_name: str | None) -> str:
            job = {"id": 11100, "run_id": 111, "status": "in_progress",
                   "runner_id": runner_id, "runner_name": runner_name}  # fmt: skip
            return json.dumps({"total_count": 1, "jobs": [job]})

        for name, bad, *rest in (
            ("jobs not a list", '{"total_count": 0, "jobs": {}}'),
            (
                "runner ID a string",
                run_jobs(111, 7).replace('"runner_id": 7', '"runner_id": "4242"'),
            ),
            ("a null job", '{"total_count": 1, "jobs": [null]}'),
            ("a job without a runner ID", '{"total_count": 1, "jobs": [{}]}'),
            ("a runner name not a string", json.dumps({"total_count": 1, "jobs": [
                json.loads(run_jobs(111, 7))["jobs"][0] | {"runner_name": 7}]})),
            ("a job without its run", json.dumps({"total_count": 1, "jobs": [
                {k: v for k, v in json.loads(run_jobs(111, 7))["jobs"][0].items()
                 if k != "run_id"}]})),
            # A job in progress, on no runner or only partly assigned one: it may be
            # this runner's job.
            ("a job in progress on no runner", in_progress(None, None)),
            ("a job in progress with no runner name", in_progress(7, None)),
            ("a job in progress with no runner ID", in_progress(None, "other-7")),
            ("a job in progress on runner 0", in_progress(0, "other-0")),
            ("a job in progress with an empty runner name", in_progress(7, "")),
            # In the runner's own run, beside its valid job.
            ("a bad entry beside the match", "same run", None),
            ("a job in progress on no runner beside the match", "same run",
             json.loads(in_progress(None, None))["jobs"][0]),
        ):  # fmt: skip
            beside = rest[0] if rest else None
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp_name:
                tmp = Path(tmp_name)
                if bad == "same run":
                    (tmp / "100").write_text(json.dumps({"total_count": 2, "jobs": [ours, beside]}))
                else:
                    (tmp / "100").write_text(run_jobs(100, 4242))
                    (tmp / "111").write_text(bad)
                script = (
                    f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
                    f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n"
                    f"status=0; github_job 4242 {RUNNER_NAME} || status=$?\n"
                    'echo "status=$status"\n'
                )
                result = subprocess.run(
                    ["bash", "-c", "set -euo pipefail\n" + script],
                    env={
                        "PATH": os.environ["PATH"],
                        "STUB_RUNS": many_runs(12),
                        "STUB_JOBS": run_jobs(0, 7),
                        "STUB_JOBS_DIR": str(tmp),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
                self.assertIn("status=4", result.stdout, result.stderr)

    def test_a_malformed_list_of_runs_is_inconclusive(self) -> None:
        # The runner's job is in run 100, but one entry of GitHub's list of runs is
        # not in the form expected, or the list is not whole.
        runs = json.loads(many_runs(3))
        for name, bad in (
            ("a null run", runs | {"workflow_runs": [*runs["workflow_runs"], None],
                                    "total_count": 4}),
            ("a run ID a string", runs | {"workflow_runs": [
                *runs["workflow_runs"][:2], runs["workflow_runs"][2] | {"id": "102"}]}),
            ("a run without its event", runs | {"workflow_runs": [
                *runs["workflow_runs"][:2],
                {k: v for k, v in runs["workflow_runs"][2].items() if k != "event"}]}),
            ("a head repository not an object", runs | {"workflow_runs": [
                *runs["workflow_runs"][:2], runs["workflow_runs"][2] | {"head_repository": 1}]}),
            *(
                (f"another run's {what}", runs | {"workflow_runs": [
                    *runs["workflow_runs"][:2], change(runs["workflow_runs"][2])]})
                for what, change in (
                    ("repository {}", lambda run: run | {"repository": {}}),
                    ("repository null", lambda run: run | {"repository": None}),
                    ("head repository {}", lambda run: run | {"head_repository": {}}),
                    ("repository without fork", lambda run: run | {"repository": {
                        k: v for k, v in run["repository"].items() if k != "fork"}}),
                    ("head repository without its name", lambda run: run | {
                        "head_repository": {k: v for k, v in run["head_repository"].items()
                                            if k != "full_name"}}),
                    ("head repository ID a string", lambda run: run | {
                        "head_repository": run["head_repository"] | {"id": "1"}}),
                    ("missing head branch", lambda run: {
                        k: v for k, v in run.items() if k != "head_branch"}),
                    ("missing head repository", lambda run: {
                        k: v for k, v in run.items() if k != "head_repository"}),
                )
            ),
            ("runs not a list", {"total_count": 0, "workflow_runs": {}}),
            ("no count", {"workflow_runs": runs["workflow_runs"]}),
        ):  # fmt: skip
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp_name:
                tmp = Path(tmp_name)
                (tmp / "100").write_text(run_jobs(100, 4242))
                script = (
                    f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
                    f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n"
                    f"status=0; github_job 4242 {RUNNER_NAME} || status=$?\n"
                    'echo "status=$status"\n'
                )
                result = subprocess.run(
                    ["bash", "-c", "set -euo pipefail\n" + script],
                    env={
                        "PATH": os.environ["PATH"],
                        "STUB_RUNS": json.dumps(bad),
                        "STUB_JOBS": run_jobs(0, 7),
                        "STUB_JOBS_DIR": str(tmp),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
                self.assertIn("status=4", result.stdout, result.stderr)

    def test_an_inconclusive_record_is_asked_again_within_the_bound(self) -> None:
        # GitHub's job list comes back malformed at first, then whole: root asks
        # again and releases the job. Malformed until the bound: never released.
        good, bad = run_jobs(99, 4242), '{"total_count": 1, "jobs": [null]}'
        fixed = 'sleep 1\ncp "$WORK/jobs/good" "$WORK/jobs/99"\n'
        status, log, out, _ = self.run_job(
            JOB_STARTS + fixed + RELEASED + ACCEPT + RESUMED + STEPS,
            jobs_dir={99: bad, "good": good},
            accept_seconds=6,
        )
        self.assertEqual(status, 0, out)
        # Which list and which check, never the data.
        self.assertIn(
            "came back malformed or incomplete (run 99's jobs, page 1: a job that is not an "
            "object); calls: ",
            out,
        )
        self.assertIn("releasing the worker", out)
        self.assertEqual(self.last_marker, "step\n", out)
        status, log, out, _ = self.run_job(JOB_STARTS + HOLDS, jobs_dir={99: bad}, accept_seconds=3)
        self.assertNotEqual(status, 0, out)
        self.assertIn("lookup 2, ", out)
        self.assertIn("GitHub records no trusted event for the job within 3 s", out)
        self.assertIn("docker kill", log)
        self.assertEqual(log.count("kill -CONT"), 0, log)

    def test_a_lookup_reads_the_runs_jobs_concurrently(self) -> None:
        # github_job alone: twelve runs, 1 s per job list, 6 s to the deadline.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "107").write_text(run_jobs(107, 4242))
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
                f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n"
                "start=$SECONDS; status=0\n"
                f"api_deadline=$((SECONDS + 6)) github_job 4242 {RUNNER_NAME} || status=$?\n"
                'echo "status=$status took=$((SECONDS - start))"\n'
            )
            result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + script],
                env={
                    "PATH": os.environ["PATH"],
                    "STUB_RUNS": many_runs(12),
                    "STUB_JOBS": run_jobs(0, 7),
                    "STUB_JOBS_DIR": str(tmp),
                    "STUB_JOBS_DELAY": "1",
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            found = re.search(r"status=(\d+) took=(\d+)", result.stdout)
            assert found is not None, result.stdout + result.stderr
            self.assertEqual(found.group(1), "0", result.stderr)
            # Two rounds of eight concurrent calls, not twelve in a row.
            self.assertLessEqual(int(found.group(2)), 4, result.stdout)

    def test_every_github_call_ends_by_the_deadline(self) -> None:
        # github_api with a curl that answers after 10 s: the call, retries included,
        # gets only the time left, and none once it is past.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "bin").mkdir()
            fake = tmp / "bin" / "curl"
            fake.write_text('#!/bin/sh\necho "$@" >> "$LOG"\nexec sleep 10\n')
            fake.chmod(0o755)
            (tmp / "credential").write_text("")
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n"
                f"id() {{ echo 0; }}; credential_path={tmp}/credential\n"
                "start=$SECONDS; s=0; api_deadline=$((SECONDS + 2)) github_api GET /x || s=$?\n"
                'echo "late=$s took=$((SECONDS - start))"\n'
                's=0; api_deadline=$((SECONDS - 1)) github_api GET /x || s=$?; echo "past=$s"\n'
            )
            result = subprocess.run(
                ["bash", "-c", script],
                env={"PATH": f"{tmp}/bin:{os.environ['PATH']}", "LOG": str(tmp / "log")},
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            found = re.search(r"late=(\d+) took=(\d+)", result.stdout)
            assert found is not None, result.stdout + result.stderr
            self.assertNotEqual(found.group(1), "0")
            self.assertLessEqual(int(found.group(2)), 4)
            self.assertIn("past=28", result.stdout)
            calls = (tmp / "log").read_text().splitlines()
            self.assertEqual(len(calls), 1, calls)
            self.assertRegex(calls[0], r"--max-time [12] ")
            self.assertNotIn("--retry", calls[0])

    def test_github_names_only_the_trusted_events(self) -> None:
        script = (
            f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
            f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n"
            f'status=0; github_job 4242 {RUNNER_NAME} || status=$?; echo "$status"\n'
        )
        same = REPOSITORY_ID
        for runs, jobs, api, expected in (
            (TRUSTED_RUNS, "", "", "0"),
            (runs_fixture("push", "main", same), "", "", "0"),
            (runs_fixture("push", "release", same), "", "", "0"),
            (runs_fixture("pull_request", "feature", same), "", "", "0"),
            (runs_fixture("workflow_dispatch", "feature", same), "", "", "0"),
            (runs_fixture("push", "feature", same), "", "", "1"),
            (runs_fixture("push", "v0.1.0", same), "", "", "1"),
            (FORK_RUNS, "", "", "1"),
            (runs_fixture("pull_request", "main", None), "", "", "1"),
            (runs_fixture("pull_request", "main", same, fork=True), "", "", "1"),
            (runs_fixture("pull_request", "main", same, head_name="someone/nest"), "", "", "1"),
            (runs_fixture("push", "dev", same, repository=(same, "someone/nest")), "", "", "1"),
            (runs_fixture("push", "dev", same, repository=(1, REPOSITORY)), "", "", "1"),
            # Listed as queued while another of its jobs waits for a runner: the
            # runner's job is in progress all the same (#478).
            (runs_fixture("push", "dev", same, status="queued"), "", "", "0"),
            (runs_fixture("pull_request", "feature", same, status="waiting"), "", "", "0"),
            # A completed run is no active run: no job on the runner, never trusted.
            (runs_fixture("push", "dev", same, status="completed"), "", "", "2"),
            (runs_fixture("pull_request", "feature", same, status="action_required"), "", "", "1"),
            (runs_fixture("pull_request_target", "main", same), "", "", "1"),
            (runs_fixture("schedule", "dev", same), "", "", "1"),
            (runs_fixture("workflow_run", "dev", same), "", "", "1"),
            (TRUSTED_RUNS, jobs_fixture({"runner_name": "nest-ci-3-0123abcd"}), "", "1"),
            (TRUSTED_RUNS, jobs_fixture({"status": "completed"}), "", "1"),
            (TRUSTED_RUNS, jobs_fixture({"run_id": 98}), "", "1"),
            ('{"total_count": 0, "workflow_runs": []}', "", "", "2"),
            (TRUSTED_RUNS, OTHER_RUNNER, "", "2"),
            (TRUSTED_RUNS, jobs_fixture({}, {"id": 2}), "", "3"),
            (TRUSTED_RUNS, "", "fail", "3"),
            # Answers GitHub gave, not in the form expected: inconclusive (4), asked
            # again within the deadline.
            ("not json", "", "", "4"),
            # A push whose head reads "dev" but isn't on the branch: a tag named dev.
            (TRUSTED_RUNS, "", "ahead", "1"),
            (TRUSTED_RUNS, "", "diverged", "1"),
            (TRUSTED_RUNS, "", "behind", "0"),
            (TRUSTED_RUNS, "", "compare-fail", "3"),
            (TRUSTED_RUNS, "", "nonsense", "3"),
            (runs_fixture("push", "dev", same, head_sha="nope"), "", "", "1"),
            # Not a push: no branch to compare.
            (runs_fixture("pull_request", "feature", same), "", "ahead", "0"),
            (TRUSTED_RUNS, "not json", "", "4"),
            # A job list GitHub answered, but not in the form expected, or not whole.
            (TRUSTED_RUNS, '{"total_count": 0, "jobs": {}}', "", "4"),
            (TRUSTED_RUNS, '{"jobs": []}', "", "4"),
            # A count that lags behind a short page: the page is the whole list.
            (
                TRUSTED_RUNS,
                json.dumps({"total_count": 150, "jobs": json.loads(jobs_fixture())["jobs"]}),
                "",
                "0",
            ),
            (TRUSTED_RUNS, '{"total_count": "1", "jobs": []}', "", "4"),
            (TRUSTED_RUNS, jobs_fixture({"runner_id": "4242"}), "", "4"),
            (TRUSTED_RUNS, '{"total_count": 1, "jobs": [null]}', "", "4"),
            (TRUSTED_RUNS, '{"total_count": 1, "jobs": [{}]}', "", "4"),
        ):
            with self.subTest(runs=runs, jobs=jobs, api=api):
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={
                        "PATH": os.environ["PATH"],
                        "STUB_RUNS": runs,
                        "STUB_JOBS": jobs or jobs_fixture(),
                        "STUB_API": api if api in ("", "fail") else "",
                        "STUB_COMPARE": (
                            api.removeprefix("compare-") if api not in ("", "fail") else ""
                        ),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.stdout.strip(), expected, result.stderr)

    def test_stopping_the_unit_lets_the_running_job_finish(self) -> None:
        # systemd's stop signal reaches the orchestrator and its watcher; that is no
        # lost signal, so the container is not killed.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            gate_dir(tmp)
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n"
                'docker() { printf "%s\\n" "docker $1" >> "$LOG"; '
                '[ "$1" != run ] || setsid --wait sleep 2; }\n'
                f"CONF_DIR={tmp}/conf image_path={tmp}/conf/image RUN_DIR={tmp}/run\n"
                f"REPOSITORY={REPOSITORY} CPUS_PER_RUNNER=1 MEMORY_GB_PER_RUNNER=1 "
                "PIDS_PER_RUNNER=100 REGISTRY_MIRROR=\n"
                'status=0; run_runner 2 || status=$?; echo "status=$status"\n'
            )
            process = subprocess.Popen(
                ["bash", "-c", "set -euo pipefail\n" + script],
                env={"PATH": os.environ["PATH"], "LOG": str(tmp / "log")},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            time.sleep(0.7)
            os.killpg(process.pid, signal.SIGINT)
            out, err = process.communicate(timeout=30)
            self.assertIn("status=0", out, err)
            self.assertNotIn("docker kill", (tmp / "log").read_text())


# Real answers GitHub gave for this repository: its in-progress runs (seven pull
# request runs of one push, GitHub-hosted, including reusable-workflow jobs such as
# "route / route" and "build / build") and each run's jobs with filter=latest, captured mid-CI. Sanitized:
# actors, commit authors and titles replaced, and the jobs' steps left out.
GITHUB_FIXTURE = json.loads(
    (
        Path(__file__).parent / "fixtures" / "github-actions" / "in-progress-pull-request-runs.json"
    ).read_text()
)


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class GitHubRecordFixtureTest(unittest.TestCase):
    """Root's lookup (github_job) on GitHub's real answers: other active runs and
    their jobs, in progress, queued, waiting or done, never make a normal answer
    inconclusive, so the pool doesn't refuse valid jobs; a malformed entry beside a
    valid match still does."""

    tests_run = 51458054603  # "Tests", a pull request run of this repository

    def lookup(self, runs: dict, jobs: dict[str, dict]) -> str:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            for run, listed in jobs.items():
                (tmp / run).write_text(json.dumps(listed))
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
                f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n"
                f'status=0; github_job 4242 {RUNNER_NAME} || status=$?; echo "status=$status"\n'
            )
            result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + script],
                env={
                    "PATH": os.environ["PATH"],
                    "STUB_RUNS": json.dumps(runs),
                    "STUB_JOBS": '{"total_count": 0, "jobs": []}',
                    "STUB_JOBS_DIR": str(tmp),
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            found = re.search(r"status=(\d+)", result.stdout)
            assert found is not None, result.stdout + result.stderr
            return found.group(1)

    def fixture(self) -> tuple[dict, dict[str, dict]]:
        return copy.deepcopy(GITHUB_FIXTURE["workflow_runs"]), copy.deepcopy(GITHUB_FIXTURE["jobs"])

    def take(self, jobs: dict[str, dict], run: int, name: str = "") -> None:
        """The runner (4242) takes run `run`'s first job in progress, or job `name`."""
        for job in jobs[str(run)]["jobs"]:
            if (name and job["name"] == name) or (not name and job["status"] == "in_progress"):
                job |= {"runner_id": 4242, "runner_name": RUNNER_NAME, "status": "in_progress"}
                return
        raise AssertionError(f"no such job in run {run}")

    def add_unassigned(self, jobs: dict[str, dict], run: str, status: str) -> None:
        """A job of run `run` on no runner yet, as GitHub documents a queued, waiting,
        requested or pending one (runner_id and runner_name null): none was caught
        mid-CI, GitHub-hosted runners took every job too soon, so it is made from
        that run's real job."""
        listed = jobs[run]
        job = copy.deepcopy(listed["jobs"][0]) | {
            "id": listed["jobs"][0]["id"] + 1000, "status": status, "conclusion": None,
            "started_at": None, "completed_at": None, "runner_id": None,
            "runner_name": None, "runner_group_id": None, "runner_group_name": None,
        }  # fmt: skip
        listed["jobs"].append(job)
        listed["total_count"] += 1

    def test_real_answers_with_other_runs_active_are_conclusive(self) -> None:
        runs, jobs = self.fixture()
        # Nothing on the runner yet: no job (2), not inconclusive.
        self.assertEqual(self.lookup(runs, jobs), "2")
        # The runner's job, beside six other active runs and their jobs on
        # GitHub-hosted runners: trusted.
        self.take(jobs, self.tests_run)
        self.assertEqual(self.lookup(runs, jobs), "0")
        # And beside jobs on no runner yet, in its run and others.
        for status in ("queued", "waiting", "requested", "pending"):
            for run in (str(self.tests_run), "51458054754"):
                self.add_unassigned(jobs, run, status)
        self.assertEqual(self.lookup(runs, jobs), "0")

    def test_a_reusable_workflows_job_on_the_runner(self) -> None:
        # "build / build", a job of a called workflow, in progress and listed in the
        # caller's run (Docs).
        runs, jobs = self.fixture()
        self.take(jobs, 51458055710, "build / build")
        self.assertEqual(self.lookup(runs, jobs), "0")

    def test_other_runs_of_any_origin_beside_the_match(self) -> None:
        # Another run from a fork, or from a fork since deleted (head_repository
        # null, as GitHub documents): neither is the runner's, so the lookup is
        # conclusive, and the runner's trusted job stays trusted.
        for name, change in (
            ("a fork's run", lambda run: run | {"head_repository": run["head_repository"] | {
                "id": 1, "full_name": "someone/nest", "fork": True}}),
            ("a deleted fork's run", lambda run: run | {"head_repository": None}),
        ):  # fmt: skip
            with self.subTest(name):
                runs, jobs = self.fixture()
                self.take(jobs, self.tests_run)
                docs = runs["workflow_runs"][0]
                runs["workflow_runs"][0] = change(docs)
                self.assertEqual(self.lookup(runs, jobs), "0")

    def test_the_runners_own_run_from_a_deleted_fork_is_never_trusted(self) -> None:
        runs, jobs = self.fixture()
        self.take(jobs, self.tests_run)
        for run in runs["workflow_runs"]:
            if run["id"] == self.tests_run:
                run["head_repository"] = None
        self.assertEqual(self.lookup(runs, jobs), "1")

    def test_a_malformed_entry_beside_the_match_is_inconclusive(self) -> None:
        def run_change(change):
            def apply(runs: dict, jobs: dict) -> None:
                runs["workflow_runs"][0] = change(runs["workflow_runs"][0])

            return apply

        def job_change(run: str, change):
            def apply(runs: dict, jobs: dict) -> None:
                listed = jobs[run]["jobs"]
                index = next(i for i, j in enumerate(listed) if j["status"] == "in_progress")
                listed[index] = change(listed[index])

            return apply

        controller = "51458054754"
        for name, apply in (
            ("a run's repository {}", run_change(lambda run: run | {"repository": {}})),
            ("a run's head repository {}", run_change(lambda run: run | {"head_repository": {}})),
            ("a run without head_repository",
             run_change(lambda run: {k: v for k, v in run.items() if k != "head_repository"})),
            ("a run without head_branch",
             run_change(lambda run: {k: v for k, v in run.items() if k != "head_branch"})),
            ("a job in progress on no runner",
             job_change(controller, lambda job: job | {"runner_id": None, "runner_name": None})),
            ("a job in progress without its runner's name",
             job_change(controller, lambda job: job | {"runner_name": None})),
            ("a job in progress in the runner's run on no runner",
             job_change(str(self.tests_run),
                        lambda job: job | {"runner_id": None, "runner_name": None})),
        ):  # fmt: skip
            with self.subTest(name):
                runs, jobs = self.fixture()
                # The runner's job is the Tests run's last one in progress; the bad
                # entry is the first one, or in another run.
                listed = jobs[str(self.tests_run)]["jobs"]
                last = max(i for i, j in enumerate(listed) if j["status"] == "in_progress")
                listed[last] |= {"runner_id": 4242, "runner_name": RUNNER_NAME}
                apply(runs, jobs)
                self.assertEqual(self.lookup(runs, jobs), "4")


def one_run(run: int, status: str = "in_progress", **change: object) -> dict:
    """A pull request run of this repository, as GitHub lists it under `status`."""
    one = json.loads(runs_fixture("pull_request", "feature", REPOSITORY_ID, status=status))
    return one["workflow_runs"][0] | {"id": run} | change


def runs_page(*runs: dict, total: int | None = None) -> str:
    return json.dumps({"total_count": len(runs) if total is None else total,
                       "workflow_runs": list(runs)})  # fmt: skip


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class GitHubLookupTest(unittest.TestCase):
    """github_job's lists (#478): runs of every status not yet completed, merged by
    run ID; a short page is a whole list, whatever its count; a full page needs the
    next one; an inconclusive lookup says which list and check, without the data."""

    def lookup(
        self,
        runs: dict[str, str],
        jobs: dict[str, str] | None = None,
        settings: str = "",
        deadline: int = 20,
        **env: str,
    ) -> tuple[str, str, int, str]:
        """github_job for runner 4242, with `runs` (STATUS-PAGE: answer) and `jobs`
        (RUN or RUN-PAGE: answer). Returns its status, lookup_why, seconds taken and
        the calls made."""
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "runs").mkdir()
            (tmp / "jobs").mkdir()
            for name, answer in runs.items():
                (tmp / "runs" / name).write_text(answer)
            for name, answer in (jobs or {}).items():
                (tmp / "jobs" / name).write_text(answer)
            (tmp / "log").touch()
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
                f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n{settings}\n"
                "start=$SECONDS; status=0\n"
                f"api_deadline=$((SECONDS + {deadline})) github_job 4242 {RUNNER_NAME} "
                "|| status=$?\n"
                'echo "status=$status took=$((SECONDS - start))"\n'
                'echo "why=$lookup_why"\n'
            )
            result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + script],
                env={
                    "PATH": os.environ["PATH"],
                    "LOG": str(tmp / "log"),
                    "STUB_RUNS_DIR": str(tmp / "runs"),
                    "STUB_JOBS": '{"total_count": 0, "jobs": []}',
                    "STUB_JOBS_DIR": str(tmp / "jobs"),
                    **env,
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
            found = re.search(r"status=(\d+) took=(\d+)\nwhy=(.*)", result.stdout)
            assert found is not None, result.stdout + result.stderr
            return (found.group(1), found.group(3), int(found.group(2)),
                    (tmp / "log").read_text())  # fmt: skip

    def test_every_active_status_is_listed(self) -> None:
        status, _, _, calls = self.lookup({"queued-1": runs_page(one_run(7))},
                                          {"7": run_jobs(7, None, 4242)})  # fmt: skip
        self.assertEqual(status, "0")
        listed = sorted(re.findall(r"runs\?status=(\w+)&", calls))
        self.assertEqual(listed, sorted(["in_progress", "queued", "waiting", "pending",
                                         "requested"]))  # fmt: skip
        self.assertEqual(calls.count("runs?exclude_pull_requests=true&"), 1)

    def test_a_run_in_no_list_by_status_is_found_among_the_newest(self) -> None:
        # Live, GitHub's lists by status left a run out for up to 17 s as it moved
        # between queued and in progress; the newest runs, of any status, kept it.
        status, _, _, calls = self.lookup(
            {"queued-1": runs_page(total=1), "newest-1": runs_page(one_run(7), total=4000)},
            {"7": run_jobs(7, 4242)},
        )
        self.assertEqual(status, "0")
        # One page of the newest, full or not: never a reason to read on.
        self.assertEqual(
            len(re.findall(r"exclude_pull_requests=true&per_page=30&page=1", calls)), 1
        )
        # A full page of the newest (normally so, with 30) is no reason to read on, nor
        # inconclusive; the lists by status still read on from a full page.
        status, _, _, calls = self.lookup(
            {"newest-1": runs_page(*(one_run(100 + i, "completed") for i in range(29)),
                                   one_run(7))},
            {"7": run_jobs(7, 4242)},
        )  # fmt: skip
        self.assertEqual(status, "0")
        self.assertNotIn("exclude_pull_requests=true&per_page=30&page=2", calls)
        status, _, _, calls = self.lookup(
            {"newest-1": runs_page(one_run(5), one_run(7)),
             "in_progress-1": runs_page(one_run(5), one_run(7))},
            {"7": run_jobs(7, 4242)},
            settings="LOOKUP_PER_PAGE=2 NEWEST_PER_PAGE=2",
        )  # fmt: skip
        self.assertEqual(status, "0")
        self.assertNotIn("exclude_pull_requests=true&per_page=2&page=2", calls)
        self.assertIn("status=in_progress&per_page=2&page=2", calls)
        # Completed there, or not trusted otherwise: never trusted from it either.
        for name, run in (
            ("completed", one_run(7, "completed")),
            ("waiting for an approval", one_run(7, "action_required")),
            ("a fork's", one_run(7, head_repository={"id": 1, "full_name": "someone/nest",
                                                     "fork": True})),
        ):  # fmt: skip
            with self.subTest(name):
                status, _, _, _ = self.lookup(
                    {"newest-1": runs_page(run)}, {"7": run_jobs(7, 4242)}
                )
                self.assertNotEqual(status, "0")
        # Malformed there: as malformed as anywhere.
        status, why, _, _ = self.lookup({"newest-1": runs_page(one_run(7, event=None))})
        self.assertEqual((status, why), ("4", "the newest runs, page 1: a run without an event"))

    def test_the_runners_job_in_a_run_of_any_active_status(self) -> None:
        # GitHub lists a run as queued while any of its jobs waits, even with the
        # runner's job in progress: the job decides, the run being not completed.
        for state in ("in_progress", "queued", "waiting", "pending", "requested"):
            with self.subTest(state):
                status, _, _, _ = self.lookup(
                    {f"{state}-1": runs_page(one_run(7, state))},
                    {"7": run_jobs(7, None, 4242)},
                )
                self.assertEqual(status, "0")
        # A job that is not in progress on the runner is never trusted.
        job = json.loads(run_jobs(7, 4242))
        job["jobs"][0]["status"] = "queued"
        status, _, _, _ = self.lookup({"queued-1": runs_page(one_run(7, "queued"))},
                                      {"7": json.dumps(job)})  # fmt: skip
        self.assertEqual(status, "1")

    def test_a_run_listed_under_two_statuses_is_one_run(self) -> None:
        # It moved from queued to in progress between the two calls.
        status, _, _, calls = self.lookup(
            {"queued-1": runs_page(one_run(7, "queued")),
             "in_progress-1": runs_page(one_run(7, "in_progress"))},
            {"7": run_jobs(7, 4242)},
        )  # fmt: skip
        self.assertEqual(status, "0")
        self.assertEqual(calls.count("/runs/7/jobs"), 1, calls)
        # Its job is listed once, so there is no second job on the runner either.
        # Two copies that differ in what the decision reads: no answer.
        for name, other in (
            ("another event", one_run(7, "queued", event="push", head_branch="dev")),
            ("another head", one_run(7, "queued", head_sha="b" * 40)),
            ("a fork's head", one_run(7, "queued", head_repository={
                "id": 1, "full_name": "someone/nest", "fork": True})),
        ):  # fmt: skip
            with self.subTest(name):
                status, why, _, _ = self.lookup(
                    {"in_progress-1": runs_page(one_run(7)), "queued-1": runs_page(other)},
                    {"7": run_jobs(7, 4242)},
                )
                self.assertEqual(status, "4")
                self.assertEqual(why, "the runs: a run listed twice, unlike itself")

    def test_a_completed_copy_of_a_run_must_be_the_same_run(self) -> None:
        # The newest page has the runner's run completed: a real status move is one
        # run, but a completed copy with another identity makes the lookup
        # inconclusive, as an active one would (review of #484).
        queued = {"queued-1": runs_page(one_run(7, "queued"))}
        jobs = {"7": run_jobs(7, 4242)}
        status, _, _, _ = self.lookup(
            {**queued, "newest-1": runs_page(one_run(7, "completed"))}, jobs
        )
        self.assertEqual(status, "0")
        for name, other in (
            ("a fork's head", one_run(7, "completed", head_repository={
                "id": 1, "full_name": "someone/nest", "fork": True})),
            ("another head", one_run(7, "completed", head_sha="b" * 40)),
            ("another event", one_run(7, "completed", event="push", head_branch="dev")),
        ):  # fmt: skip
            with self.subTest(name):
                status, why, _, _ = self.lookup({**queued, "newest-1": runs_page(other)}, jobs)
                self.assertEqual(status, "4")
                self.assertEqual(why, "the runs: a run listed twice, unlike itself")
        # Completed in every copy, but not the same run in each: inconclusive too.
        status, why, _, _ = self.lookup(
            {"queued-1": runs_page(one_run(7, "queued")),
             "in_progress-1": runs_page(one_run(8, "completed")),
             "newest-1": runs_page(one_run(8, "completed", head_sha="b" * 40))},
            jobs,
        )  # fmt: skip
        self.assertEqual(status, "4")
        self.assertEqual(why, "the runs: a run listed twice, unlike itself")

    def test_a_short_page_is_the_whole_list_whatever_its_count(self) -> None:
        # Live samples: total_count 2 with one run listed, and 1 with none.
        for name, runs in (
            ("count 2, one run", {"in_progress-1": runs_page(one_run(7), total=2)}),
            ("count 1, none", {"in_progress-1": runs_page(total=1),
                               "queued-1": runs_page(one_run(7, "queued"))}),
        ):  # fmt: skip
            with self.subTest(name):
                status, _, _, _ = self.lookup(runs, {"7": run_jobs(7, 4242)})
                self.assertEqual(status, "0")
        job_list = json.loads(run_jobs(7, 7, 4242))
        job_list["total_count"] = 1
        status, _, _, _ = self.lookup({"queued-1": runs_page(one_run(7, "queued"))},
                                      {"7": json.dumps(job_list)})  # fmt: skip
        self.assertEqual(status, "0")

    def test_a_full_page_needs_the_next_one(self) -> None:
        two = "LOOKUP_PER_PAGE=2"
        page1 = runs_page(one_run(5), one_run(6))
        # The runner's run is on page 2 of the runs, or its job on page 2 of the jobs.
        status, _, _, calls = self.lookup(
            {"in_progress-1": page1, "in_progress-2": runs_page(one_run(7))},
            {"7": run_jobs(7, 4242)}, settings=two)  # fmt: skip
        self.assertEqual(status, "0")
        self.assertIn("status=in_progress&per_page=2&page=2", calls)
        status, _, _, _ = self.lookup(
            {"queued-1": runs_page(one_run(7, "queued"))},
            {"7": run_jobs(7, 1, 2), "7-2": run_jobs(7, 4242).replace('"id": 700', '"id": 702')},
            settings=two)  # fmt: skip
        self.assertEqual(status, "0")
        # A full last page, then an empty one: whole.
        status, _, _, _ = self.lookup(
            {"in_progress-1": runs_page(one_run(6), one_run(7)), "in_progress-2": runs_page()},
            {"7": run_jobs(7, 4242)}, settings=two)  # fmt: skip
        self.assertEqual(status, "0")
        # A job given on both pages, as the list moved on: once if the same, and no
        # answer if not.
        job7 = run_jobs(7, 1, 4242)
        status, _, _, _ = self.lookup(
            {"queued-1": runs_page(one_run(7, "queued"))},
            {
                "7": job7,
                "7-2": json.dumps({"total_count": 2, "jobs": json.loads(job7)["jobs"][1:]}),
            },
            settings=two,
        )
        self.assertEqual(status, "0")
        moved = json.loads(job7)["jobs"][1] | {"runner_id": 9, "runner_name": "other-9"}
        status, why, _, _ = self.lookup(
            {"queued-1": runs_page(one_run(7, "queued"))},
            {"7": job7, "7-2": json.dumps({"total_count": 2, "jobs": [moved]})},
            settings=two,
        )
        self.assertEqual(status, "4")
        self.assertEqual(why, "run 7's jobs: a job listed twice, unlike itself")
        # Full pages beyond LOOKUP_PAGES: no answer, never "no job".
        status, why, _, _ = self.lookup(
            {f"in_progress-{p}": runs_page(one_run(p * 10), one_run(p * 10 + 1))
             for p in (1, 2, 3)},
            settings=two + " LOOKUP_PAGES=3")  # fmt: skip
        self.assertEqual(status, "4")
        self.assertEqual(why, "the in_progress runs: more than 3 full pages")
        # The next page fails: the lookup failed.
        status, why, _, _ = self.lookup(
            {"in_progress-1": page1},
            settings=two + "\n" + 'eval "real_$(declare -f github_api)"\n'
            'github_api() { [[ $2 != *"&page=2" ]] || return 22; real_github_api "$@"; }',
        )
        self.assertEqual(status, "3")
        self.assertEqual(why, "the in_progress runs, page 2: the call failed")

    def test_an_inconclusive_lookup_says_which_list_and_check(self) -> None:
        canary = "SECRET-CANARY"
        bad_run = one_run(8, "queued", event=None, head_sha=canary)
        bad_job = {"id": 1, "run_id": 7, "status": "in_progress", "runner_id": None,
                   "runner_name": canary}  # fmt: skip
        for name, runs, jobs, expected in (
            ("a run's field", {"queued-1": runs_page(one_run(7, "queued"), bad_run)}, {},
             "the queued runs, page 1: a run without an event"),
            ("a job's runner", {"waiting-1": runs_page(one_run(7, "waiting"))},
             {"7": json.dumps({"total_count": 1, "jobs": [bad_job]})},
             "run 7's jobs, page 1: a job in progress without its runner"),
            ("not JSON", {"pending-1": canary}, {}, "the pending runs, page 1: not JSON"),
            ("no count", {"requested-1": json.dumps({"workflow_runs": []})}, {},
             "the requested runs, page 1: no total_count"),
            ("more than a page", {"in_progress-1": runs_page(one_run(1), one_run(2),
                                                             one_run(3))}, {},
             "the in_progress runs, page 1: more entries than a page holds"),
        ):  # fmt: skip
            with self.subTest(name):
                status, why, _, _ = self.lookup(runs, jobs, settings="LOOKUP_PER_PAGE=2")
                self.assertEqual(status, "4")
                self.assertEqual(why, expected)
                self.assertNotIn(canary, why)

    def test_four_runners_polling_with_many_active_runs_stay_inside_the_deadline(
        self,
    ) -> None:
        # Ten active runs across statuses (some listed twice, as they moved on), each
        # answer 1 s late, and four runners looking up at once, each its own job: each
        # lookup decides within 6 s, inside the default 20 s hold with margin.
        runs = {
            "in_progress-1": runs_page(*(one_run(r) for r in range(100, 104))),
            "queued-1": runs_page(*(one_run(r, "queued") for r in range(103, 108))),
            "waiting-1": runs_page(one_run(108, "waiting")),
            "pending-1": runs_page(one_run(109, "pending")),
        }
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            for name, answer in runs.items():
                (tmp / name).write_text(answer)
            jobs = {}
            for runner, run in ((4241, 101), (4242, 104), (4243, 106), (4244, 109)):
                jobs[run] = tmp / "jobs" / str(run)
            (tmp / "jobs").mkdir()
            for run in range(100, 110):
                runners = [7, None]
                for runner, own in ((4241, 101), (4242, 104), (4243, 106), (4244, 109)):
                    if run == own:
                        runners.append(runner)
                listed = json.loads(run_jobs(run, *runners))
                for job in listed["jobs"]:
                    if job["runner_id"] in (4241, 4242, 4243, 4244):
                        job["runner_name"] = f"nest-ci-{job['runner_id'] - 4240}-0123abcd"
                (tmp / "jobs" / str(run)).write_text(json.dumps(listed))
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
                f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n"
                "for r in 1 2 3 4; do\n"
                "  (start=$SECONDS; status=0\n"
                "   api_deadline=$((SECONDS + 20)) github_job $((4240 + r)) "
                "nest-ci-$r-0123abcd || status=$?\n"
                '   echo "runner=$r status=$status took=$((SECONDS - start))") &\n'
                "done\nwait\n"
            )
            result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + script],
                env={
                    "PATH": os.environ["PATH"],
                    "LOG": str(tmp / "log"),
                    "STUB_RUNS_DIR": str(tmp),
                    "STUB_JOBS": '{"total_count": 0, "jobs": []}',
                    "STUB_JOBS_DIR": str(tmp / "jobs"),
                    "STUB_DELAY": "1",
                    "STUB_JOBS_DELAY": "1",
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
            found = re.findall(r"runner=(\d) status=(\d+) took=(\d+)", result.stdout)
            self.assertEqual(len(found), 4, result.stdout + result.stderr)
            for runner, status, took in found:
                self.assertEqual(status, "0", f"runner {runner}: {result.stderr}")
                self.assertLessEqual(int(took), 6, f"runner {runner}")
            # Each lookup: five lists of runs, then each of the ten runs' jobs once.
            calls = (tmp / "log").read_text()
            self.assertEqual(calls.count("runs?status="), 4 * 5, calls)
            self.assertEqual(calls.count("/jobs?"), 4 * 10, calls)


def replay_lookup(lookup: dict) -> str:
    """github_job on one lookup's captured answers (the five lists of runs, and
    each listed run's jobs), for the runner the lookup was made for."""
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        (tmp / "runs").mkdir()
        (tmp / "jobs").mkdir()
        for state, answer in lookup["runs"].items():
            (tmp / "runs" / f"{state}-1").write_text(json.dumps(answer))
        for run, answer in lookup["jobs"].items():
            (tmp / "jobs" / run).write_text(json.dumps(answer))
        runner = lookup["runner"]
        script = (
            f". {RUNNER_KIT / 'lib.sh'}\n{HOST_GATE_STUBS}\n"
            f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n"
            f'status=0; github_job {runner["id"]} "$NAME" || status=$?\n'
            'echo "status=$status why=$lookup_why"\n'
        )
        result = subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + script],
            env={
                "PATH": os.environ["PATH"],
                "NAME": runner["name"],
                "STUB_RUNS_DIR": str(tmp / "runs"),
                # A run captured in no job list: never one of these lookups'.
                "STUB_JOBS": "not captured",
                "STUB_JOBS_DIR": str(tmp / "jobs"),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        found = re.search(r"status=(\d+)", result.stdout)
        assert found is not None, result.stdout + result.stderr
        return found.group(1) + ("" if found.group(1) == "0" else " " + result.stdout)


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class LiveLookupFixtureTest(unittest.TestCase):
    """Lookups made against live GitHub (read-only) while this repository's CI ran
    on GitHub-hosted runners, for the runner of a job then in progress, replayed:
    each list of runs and each run's jobs as GitHub answered, sanitized like
    GITHUB_FIXTURE. Every one found that job and trusted it live."""

    def load(self, name: str) -> list[dict]:
        path = Path(__file__).parent / "fixtures" / "github-actions" / name
        return json.loads(path.read_text())["lookups"]

    def test_a_total_count_that_lags_behind_the_list(self) -> None:
        # Captured: the in-progress runs counted 2 with 1 listed, and the queued runs
        # counted 1 with none listed.
        lookups = self.load("lagging-total-count.json")
        lags = {
            (state, answer["total_count"], len(answer["workflow_runs"]))
            for lookup in lookups
            for state, answer in lookup["runs"].items()
            if answer["total_count"] != len(answer["workflow_runs"])
        }
        self.assertEqual(lags, {("in_progress", 2, 1), ("queued", 1, 0)})
        for lookup in lookups:
            with self.subTest(runner=lookup["runner"]["name"]):
                self.assertEqual(replay_lookup(lookup), str(lookup["decision"]))

    def test_a_queued_run_with_the_runners_job_in_progress(self) -> None:
        # Captured: another pull request's Tests run, listed as queued (some of its
        # jobs still waiting for a runner) and the runner's job in progress in it.
        for lookup in self.load("queued-run-with-job-in-progress.json"):
            with self.subTest(runner=lookup["runner"]["name"]):
                queued = lookup["runs"]["queued"]["workflow_runs"]
                self.assertEqual([run["status"] for run in queued], ["queued"])
                jobs = lookup["jobs"][str(queued[0]["id"])]["jobs"]
                self.assertIn(
                    ("in_progress", lookup["runner"]["id"]),
                    {(job["status"], job["runner_id"]) for job in jobs},
                )
                self.assertEqual(replay_lookup(lookup), "0")

    def test_a_run_that_just_moved_on_can_be_in_no_list_yet(self) -> None:
        # Captured 3 s after the runner's run went from queued to in progress: the
        # queued runs still count it (1) but list none, and the in-progress runs
        # don't list it yet. On these lists alone (the capture predates reading the
        # newest runs too) the lookup finds no job (2): root asks again, and never
        # trusts or refuses on it.
        (lookup,) = self.load("run-missing-from-every-list.json")
        queued = lookup["runs"]["queued"]
        self.assertEqual((queued["total_count"], queued["workflow_runs"]), (1, []))
        self.assertEqual(replay_lookup(lookup)[0], "2")


# A curl that answers each call with the next line of $WORK/spec: STATUS|HEADER;...|BODY
# (STATUS "hang": no answer), writing the headers and body where github_call asks.
FAKE_CURL = r"""#!/usr/bin/env bash
n=$(( $(cat "$WORK/n" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$WORK/n"
echo "$*" >> "$WORK/calls"
while [ $# -gt 0 ]; do
    case $1 in --dump-header) h=$2; shift ;; --output) o=$2; shift ;; esac
    shift
done
spec=$(sed -n "${n}p" "$WORK/spec")
code=${spec%%|*}; rest=${spec#*|}; headers=${rest%%|*}; body=${rest#*|}
[ "$code" != hang ] || exec sleep 600
{ echo "HTTP/2 $code"; tr ';' '\n' <<<"$headers"; } > "$h"
[ "$code" = 304 ] || printf '%s' "$body" > "$o"
printf '%s' "$code"
"""


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class GitHubCallTest(unittest.TestCase):
    last_calls = ""

    """github_call (#478): a rate-limited answer is its own case, never retried and
    recorded for every runner of the host, which then makes no call until it ends;
    no answer, 408 or 5xx is asked again within the deadline."""

    def call(
        self, spec: list[str], script: str = "", deadline: int | None = 20, cache: bool = False
    ) -> tuple[str, int, str]:
        """Returns the script's output, the calls curl got and the recorded limit."""
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "bin").mkdir()
            (tmp / "bin" / "curl").write_text(FAKE_CURL)
            (tmp / "bin" / "curl").chmod(0o755)
            (tmp / "spec").write_text("\n".join(spec) + "\n")
            (tmp / "credential").write_text("")
            (tmp / "run").mkdir()
            prelude = (
                f". {RUNNER_KIT / 'lib.sh'}\nid() {{ echo 0; }}\n"
                f"credential_path={tmp}/credential RUN_DIR={tmp}/run\n"
                + (f"api_deadline=$((SECONDS + {deadline}))\n" if deadline else "")
                + (f"mkdir {tmp}/cache; api_cache={tmp}/cache\n" if cache else "")
            )
            result = subprocess.run(
                [
                    "bash",
                    "-c",
                    prelude + (script or 's=0; github_api GET /x || s=$?; echo "rc=$s"'),
                ],
                env={"PATH": f"{tmp}/bin:{os.environ['PATH']}", "WORK": str(tmp)},
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            calls = (tmp / "calls").read_text().count("\n") if (tmp / "calls").exists() else 0
            self.last_calls = (tmp / "calls").read_text() if (tmp / "calls").exists() else ""
            until = tmp / "run" / "rate-limited-until"
            return (result.stdout + result.stderr, calls,
                    until.read_text().strip() if until.exists() else "")  # fmt: skip

    def test_a_rate_limited_answer_is_recorded_and_never_retried(self) -> None:
        now = int(time.time())
        for name, spec, low, high in (
            ("429 with Retry-After", "429|retry-after: 30|{}", 25, 35),
            ("403, primary limit", f"403|x-ratelimit-remaining: 0;x-ratelimit-reset: {now + 900}|{{}}",
             899, 901),
            ("403, secondary limit with Retry-After", "403|Retry-After: 120|{}", 115, 125),
            ("403, secondary limit, message only",
             '403|x-ratelimit-remaining: 4000|{"message": "You have exceeded a secondary rate limit"}',
             55, 65),
            ("a limit past an hour", f"403|x-ratelimit-remaining: 0;x-ratelimit-reset: {now + 9000}|{{}}",
             3595, 3605),
        ):  # fmt: skip
            with self.subTest(name):
                out, calls, until = self.call([spec, "200||{}"])
                self.assertIn("rc=75", out)
                self.assertEqual(calls, 1)
                self.assertTrue(low <= int(until) - now <= high, until)

    def test_while_limited_no_call_is_made(self) -> None:
        out, calls, _ = self.call(
            ["429|retry-after: 60|{}", "200||{}"],
            's=0; github_api GET /x || s=$?; echo "first=$s"\n'
            's=0; github_api GET /y || s=$?; echo "second=$s"\n'
            'echo "status=$(github_status DELETE /z)"\n',
        )
        self.assertIn("first=75", out)
        self.assertIn("second=75", out)
        self.assertIn("status=rate-limited", out)
        self.assertEqual(calls, 1)

    def test_other_failures_are_not_rate_limits(self) -> None:
        for name, spec, rc, calls_made in (
            ("a missing permission", ['403||{"message": "Resource not accessible"}'], "22", 1),
            ("not found", ["404||{}"], "22", 1),
            ("a 502, then the answer", ["502||", "200||{}"], "0", 2),
            ("408 every time", ["408||", "408||", "408||", "200||{}"], "22", 3),
        ):
            with self.subTest(name):
                # Outside a hold (no api_deadline): API_ATTEMPTS tries at most.
                out, calls, until = self.call(spec, deadline=None)
                self.assertIn(f"rc={rc}", out)
                self.assertEqual(calls, calls_made)
                self.assertEqual(until, "")

    def test_an_unchanged_answer_is_reused_on_githubs_304(self) -> None:
        out, calls, _ = self.call(
            ['200|ETag: "abc"|{"n": 1}', "304||", '200|ETag: "def"|{"n": 2}', "304||"],
            "for p in /x /x /x /x; do github_api GET $p; echo; done\n",
            cache=True,
        )
        self.assertEqual(out.split(), ['{"n":', "1}", '{"n":', "1}", '{"n":', "2}", '{"n":', "2}"])
        self.assertEqual(calls, 4)
        asked = self.last_calls.splitlines()
        self.assertNotIn("If-None-Match", asked[0])
        self.assertIn('If-None-Match: "abc"', asked[1])
        self.assertIn('If-None-Match: "abc"', asked[2])
        self.assertIn('If-None-Match: "def"', asked[3])

    def test_no_etag_is_sent_without_a_kept_answer_or_for_other_methods(self) -> None:
        _, calls, _ = self.call(
            ['200|ETag: "abc"|{}', '200|ETag: "abc"|{}', '200|ETag: "abc"|{}'],
            "github_api GET /x; github_api GET /y; github_api POST /x '{}'\n",
            cache=True,
        )
        self.assertEqual(calls, 3)
        self.assertNotIn("If-None-Match", self.last_calls.splitlines()[1])
        self.assertNotIn("If-None-Match", self.last_calls.splitlines()[2])
        # Without a cache directory, nothing is kept or asked with.
        self.call(
            ['200|ETag: "abc"|{}', '200|ETag: "abc"|{}'], "github_api GET /x; github_api GET /x\n"
        )
        self.assertNotIn("If-None-Match", self.last_calls)

    def test_a_bad_kept_answer_means_a_full_fetch(self) -> None:
        # The kept answer was cut short: GitHub's 304 is not taken for it; the answer
        # is fetched afresh, without an ETag.
        for name, tamper in (
            ("not JSON", """printf '%s\\n%s' '"abc"' '{"n": ' > "$f" """),
            ("no body", """printf '%s\\n' '"abc"' > "$f" """),
        ):
            with self.subTest(name):
                out, _, _ = self.call(
                    ['200|ETag: "abc"|{"n": 1}', "304||", '200|ETag: "def"|{"n": 2}'],
                    "github_api GET /x >/dev/null\n"
                    'f=$(ls "$api_cache"/*)\n' + tamper + "\n"
                    'echo "got=$(github_api GET /x)"\n',
                    cache=True,
                )
                self.assertIn('got={"n": 2}', out)
                asked = self.last_calls.splitlines()
                self.assertIn('If-None-Match: "abc"', asked[1])
                self.assertNotIn("If-None-Match", asked[-1])

    def test_an_answer_that_is_not_json_is_not_kept(self) -> None:
        _, calls, _ = self.call(
            ['200|ETag: "abc"|not json', '200|ETag: "abc"|{}'],
            "github_api GET /x; github_api GET /x\n",
            cache=True,
        )
        self.assertEqual(calls, 2)
        self.assertNotIn("If-None-Match", self.last_calls)

    def test_a_bad_rate_limit_record_never_stops_the_pool(self) -> None:
        for name, record in (
            ("not a time", "soon"),
            ("days ahead", "$(( $(date +%s) + 86400 ))"),
            ("empty", ""),
        ):
            with self.subTest(name):
                out, calls, _ = self.call(
                    ["200||{}"],
                    f'echo "{record}" > "$RUN_DIR/rate-limited-until"\n'
                    's=0; github_api GET /x >/dev/null || s=$?; echo "rc=$s"\n'
                    '[ -e "$RUN_DIR/rate-limited-until" ] && echo kept || echo removed\n',
                )
                self.assertIn("rc=0", out)
                self.assertEqual(calls, 1)
                self.assertIn("removed", out)

    def test_no_answer_is_asked_again_only_within_the_deadline(self) -> None:
        start = time.monotonic()
        out, calls, _ = self.call(["hang||", "hang||", "hang||"], deadline=3)
        self.assertIn("rc=28", out)
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(calls, 1)


class StubGitHub:
    """A local HTTPS stand-in for api.github.com, reached by the real curl through
    the credential's curl config (connect-to, cacert), so connection handling is
    exercised. It lists run 7, a push to dev, in progress on the runner. Every
    request is logged with its list, the client's port and the time; a request for a
    list in `hang` gets no answer at all, the first time (or every time, with
    `always`)."""

    def __init__(self, cert: Path, key: Path, hang: str = "", always: bool = False) -> None:
        import http.server
        import ssl
        import threading
        import urllib.parse

        self.requests: list[tuple[str, int, float]] = []
        self.stop = threading.Event()
        stub = self
        head = "a" * 40
        run = one_run(7, event="push", head_branch="dev", head_sha=head)

        def answer(name: str) -> dict:
            if name in ("in_progress", "newest"):
                return {"total_count": 1, "workflow_runs": [run]}
            if name == "jobs":
                return json.loads(run_jobs(7, 4242))
            if name == "branch":
                return {"commit": {"sha": head}}
            if name == "compare":
                return {"status": "identical"}
            return {"total_count": 0, "workflow_runs": []}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                url = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(url.query)
                if "/jobs" in url.path:
                    name = "jobs"
                elif "/branches/" in url.path:
                    name = "branch"
                elif "/compare/" in url.path:
                    name = "compare"
                elif "status" in query:
                    name = query["status"][0]
                else:
                    name = "newest"
                asked = sum(1 for r in stub.requests if r[0] == name)
                stub.requests.append((name, self.client_address[1], time.monotonic()))
                if name == hang and (always or asked == 0):
                    stub.stop.wait(120)
                    return
                body = answer(name)
                if query.get("page", ["1"])[0] != "1":
                    body = {"total_count": 0, "workflow_runs": [], "jobs": []}
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()

    def asked(self, name: str) -> list[tuple[str, int, float]]:
        return [r for r in self.requests if r[0] == name]


@unittest.skipUnless(
    shutil.which("bash") and shutil.which("jq") and shutil.which("curl")
    and shutil.which("openssl"),
    "needs bash, jq, curl and openssl",
)  # fmt: skip
class StalledCallTest(unittest.TestCase):
    """A call that stalls during a hold (#478): each call is limited to
    HOLD_CALL_SECONDS and asked again, alone, on a new connection, until the bound;
    the lists that answered are kept. With the real curl against a local HTTPS stub.
    The margins are generous: a lookup with one stalled call takes about 4 s of a
    20 s hold."""

    certs: tempfile.TemporaryDirectory

    @classmethod
    def setUpClass(cls) -> None:
        cls.certs = tempfile.TemporaryDirectory()
        tmp = Path(cls.certs.name)
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=api.github.com", "-addext", "subjectAltName=DNS:api.github.com",
             "-keyout", str(tmp / "key.pem"), "-out", str(tmp / "cert.pem")],
            check=True, capture_output=True,
        )  # fmt: skip

    @classmethod
    def tearDownClass(cls) -> None:
        cls.certs.cleanup()

    def lookup(self, hang: str, always: bool = False, bound: int = 20) -> tuple[dict, StubGitHub]:
        certs = Path(self.certs.name)
        stub = StubGitHub(certs / "cert.pem", certs / "key.pem", hang, always)
        self.addCleanup(stub.close)
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "run").mkdir()
            (tmp / "curlrc").write_text(
                f'connect-to = "api.github.com:443:127.0.0.1:{stub.port}"\n'
                f'cacert = "{certs / "cert.pem"}"\n'
            )
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\nid() {{ echo 0; }}\n"
                f"credential_path={tmp}/curlrc RUN_DIR={tmp}/run\n"
                f"REPOSITORY={REPOSITORY} REPOSITORY_ID={REPOSITORY_ID}\n"
                "start=$(date +%s%N); s=0\n"
                f"api_deadline=$((SECONDS + {bound})) github_job 4242 {RUNNER_NAME} || s=$?\n"
                'echo "status=$s"; echo "ms=$((($(date +%s%N) - start) / 1000000))"\n'
                'echo "why=$lookup_why"; echo "calls=$lookup_calls"\n'
            )
            result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + script],
                env={"PATH": os.environ["PATH"]},
                capture_output=True, text=True, check=False, timeout=bound + 30,
            )  # fmt: skip
        out = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        self.assertIn("status", out, result.stdout + result.stderr)
        return out, stub

    def check_stalled_once(self, hang: str, label: str) -> None:
        out, stub = self.lookup(hang)
        # Released well inside the hold: the stalled try's 4 s and a retry.
        self.assertEqual(out["status"], "0", out)
        self.assertLess(int(out["ms"]), 12000, out)
        asked = stub.asked(hang)
        self.assertEqual(len(asked), 2, stub.requests)
        # Asked again on a new connection, not the stalled one.
        self.assertNotEqual(asked[0][1], asked[1][1], asked)
        # After about HOLD_CALL_SECONDS, not the whole hold.
        self.assertTrue(3 <= asked[1][2] - asked[0][2] <= 9, asked)
        self.assertIn(label, out["calls"])
        # The other lists answered once: kept, not asked again.
        for name in ("in_progress", "queued", "waiting", "pending", "requested", "newest",
                     "jobs", "branch", "compare"):  # fmt: skip
            if name != hang:
                self.assertEqual(len(stub.asked(name)), 1, (name, stub.requests))

    def test_a_stalled_list_by_status_is_asked_again(self) -> None:
        for state in ("in_progress", "queued", "waiting", "pending", "requested"):
            with self.subTest(state):
                self.check_stalled_once(state, f"{state} timeout+200")

    def test_a_stalled_newest_page_or_job_list_is_asked_again(self) -> None:
        for name, label in (("newest", "newest timeout+200"), ("jobs", "jobs timeout+200")):
            with self.subTest(name):
                self.check_stalled_once(name, label)

    def test_a_stalled_branch_check_is_asked_again(self) -> None:
        # A push's branch and compare calls: the same limit as the lists.
        for name, label in (("branch", "branch timeout+200/200"),
                            ("compare", "branch 200/timeout+200")):  # fmt: skip
            with self.subTest(name):
                self.check_stalled_once(name, label)

    def test_a_list_that_never_answers_ends_at_the_bound(self) -> None:
        out, stub = self.lookup("in_progress", always=True, bound=10)
        self.assertEqual(out["status"], "3", out)
        self.assertEqual(out["why"], "the in_progress runs, page 1: no answer in time")
        # At the bound, not before: asked again each time, about every 4 s.
        self.assertTrue(8000 <= int(out["ms"]) <= 14000, out)
        asked = stub.asked("in_progress")
        self.assertTrue(2 <= len(asked) <= 4, asked)
        self.assertEqual(len({port for _, port, _ in asked}), len(asked), asked)
        self.assertRegex(out["calls"], r"in_progress timeout(\+timeout)+(,|$)")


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


# What destroy_container and remove_container get from Docker, logged and never
# trusted: `docker kill` (KILL) and `docker rm` (RM) succeed (ok), never answer
# (hang), or fail with that error. Like the real CLI, `docker rm --force` of a name
# with no container exits 0. The cgroup v2 hierarchy at CGROUP_ROOT (a directory
# the test makes) counts as mounted unless UNMOUNTED is set.
DESTROY_STUBS = r"""
docker() {
    local answer
    case $1 in
    kill) answer=$KILL ;;
    rm) answer=$RM ;;
    *) return 1 ;;
    esac
    echo "docker $1" >> "$LOG"
    [ "$answer" != hang ] || exec sleep 600
    [ "$answer" != ok ] || return 0
    echo "Error response from daemon: $answer" >&2
    printf 'second line\n' >&2
    return 1
}
github_api() { echo "github_api $1 $2" >> "$LOG"; }
github_status() { echo "github_status $1 $2" >> "$LOG"; echo 204; }
cgroup_root_mounted() { [ -z "${UNMOUNTED:-}" ]; }
"""

ALERT = "nest-ci-runner: ALERT: runner 2: the host does not confirm its container gone"

# Where the tests' containers' init processes were: outside the cgroup layouts
# kill_outside_docker expects of Docker.
RECORDED_CGROUP = "/custom.slice/ci-runner-2/init"


def reaped_pid() -> int:
    """The PID of a process that has ended and been reaped."""
    ended = subprocess.Popen(["true"])
    ended.wait()
    return ended.pid


def start_time(pid: int) -> str:
    """When process PID started, as /proc/PID/stat's field 22."""
    return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]


@unittest.skipUnless(
    shutil.which("bash") and Path("/proc/self/stat").exists(), "needs bash and /proc"
)
class DestroyContainerTest(unittest.TestCase):
    """After `docker kill` or `docker rm`, whatever Docker returned, root decides
    from the host's evidence alone, recorded while the container ran: the init
    process's cgroup gone or empty in a hierarchy still mounted, and that process
    gone (by PID and start time). It checks again for CONFIRM_SECONDS, then kills
    outside Docker and checks once more. Confirmed: the runner stays in service.
    Not confirmed, or evidence missing or unreadable: ALERT (to stderr, which under
    systemd is a socket to the journal) and retire. A container never started needs
    no evidence."""

    last_cgroup_kill = ""

    def settle(
        self,
        call: str = "destroy_container 2",
        kill: str = "ok",
        rm: str = "ok",
        cid: bool = True,
        recorded: dict[str, str] | None = None,
        populated: str | None = None,
        unmounted: bool = False,
    ) -> tuple[int, str, str, bool]:
        """`call`'s status, stdout, stderr, and whether runner 2 is retired.
        `recorded`: what record_init left (init-pid, init-start, init-cgroup); by
        default a reaped process, a made-up start time and RECORDED_CGROUP. With
        `populated`, that cgroup exists, its cgroup.events reading `populated
        <populated>`; "killable" reads 1 until root writes its cgroup.kill. What root
        writes to cgroup.kill is kept in last_cgroup_kill."""
        if recorded is None:
            recorded = {
                "init-pid": str(reaped_pid()),
                "init-start": "12345",
                "init-cgroup": RECORDED_CGROUP,
            }
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = tmp / "run" / "2"
            run.mkdir(parents=True)
            if cid:
                (run / "cid").write_text(CID + "\n")
            for name, value in recorded.items():
                (run / name).write_text(value + "\n")
            (run / "runner-id").write_text("4242\n")
            (tmp / "log").touch()
            root = tmp / "cgroup"
            root.mkdir()
            scope = root / RECORDED_CGROUP.lstrip("/")
            killed = tmp / "killed"
            prelude = ""
            if populated is not None:
                scope.mkdir(parents=True)
                state = "1" if populated == "killable" else populated
                (scope / "cgroup.events").write_text(f"populated {state}\nfrozen 0\n")
                if populated == "killable":
                    # A fake cgroup.kill (a FIFO) stands in for the kernel: a write
                    # empties the cgroup.
                    os.mkfifo(scope / "cgroup.kill")
                    prelude = (
                        f'(read -r line <"{scope}/cgroup.kill" && echo "$line" >"{killed}" '
                        f'&& printf "populated 0\\n" >"{scope}/cgroup.events") &\n'
                    )
                else:
                    (scope / "cgroup.kill").touch()
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n{DESTROY_STUBS}\n"
                f"RUN_DIR={tmp}/run CGROUP_ROOT={root} COMMAND_SECONDS=1 CONFIRM_SECONDS=1 "
                f"REPOSITORY={REPOSITORY}\n{prelude}"
                f'status=0; {call} || status=$?; echo "status=$status"\n'
            )
            ours, theirs = socket.socketpair()
            with ours:
                with theirs:
                    result = subprocess.run(
                        ["bash", "-c", "set -euo pipefail\n" + script],
                        env={
                            "PATH": os.environ["PATH"],
                            "LOG": str(tmp / "log"),
                            "KILL": kill,
                            "RM": rm,
                            "UNMOUNTED": "yes" if unmounted else "",
                        },
                        stdout=subprocess.PIPE,
                        stderr=theirs.fileno(),
                        text=True,
                        check=False,
                        timeout=60,
                    )
                ours.settimeout(5)
                stderr = b""
                while chunk := ours.recv(65536):
                    stderr += chunk
            self.assertEqual(result.returncode, 0, stderr)
            kill_file = scope / "cgroup.kill"
            if killed.exists():
                self.last_cgroup_kill = killed.read_text()
            elif kill_file.is_file():
                self.last_cgroup_kill = kill_file.read_text()
            else:
                self.last_cgroup_kill = ""
            found = re.search(r"status=(\d+)", result.stdout)
            assert found is not None, result.stdout
            return (
                int(found.group(1)),
                result.stdout,
                stderr.decode(),
                (run / "unusable").exists(),
            )

    def assert_kept(self, result: tuple[int, str, str, bool]) -> None:
        status, out, err, retired = result
        self.assertEqual((status, retired), (0, False), out + err)
        self.assertNotIn("ALERT", out + err)

    def assert_retired(self, result: tuple[int, str, str, bool]) -> None:
        status, out, err, retired = result
        self.assertEqual((status, retired), (1, True), out + err)
        self.assertIn("its container is not confirmed gone; marked unusable", out)
        # The ALERT reaches stderr even when it is a socket, as under systemd.
        self.assertIn(ALERT, err)

    def live_recorded(self, pid: int | None = None) -> dict[str, str]:
        """Evidence recorded for a container whose init process still runs."""
        pid = pid or os.getpid()
        return {"init-pid": str(pid), "init-start": start_time(pid),
                "init-cgroup": RECORDED_CGROUP}  # fmt: skip

    def test_a_container_the_host_shows_gone_counts_whatever_docker_returned(self) -> None:
        # Docker's success, an error ("No such container", "removal ... in
        # progress"), or no answer: none decides. The host does: the recorded cgroup
        # gone or empty, and the recorded process ended (reaped) or its PID reused
        # by a process that started at another time.
        answers = ("ok", "No such container: nest-ci-runner-2",
                   "removal of container nest-ci-runner-2 is already in progress", "hang")  # fmt: skip
        for verb, answer, populated, pid in itertools.product(
            ("kill", "rm"), answers, (None, "0"), ("reaped", "reused")
        ):
            with self.subTest(verb=verb, answer=answer, populated=populated, pid=pid):
                recorded = {
                    "init-pid": str(reaped_pid() if pid == "reaped" else os.getpid()),
                    # Our own PID with another start time: a later process.
                    "init-start": "1" if pid == "reused" else "12345",
                    "init-cgroup": RECORDED_CGROUP,
                }
                call = "destroy_container 2" if verb == "kill" else "remove_container 2"
                result = self.settle(
                    call, kill=answer, rm=answer, recorded=recorded, populated=populated
                )
                self.assert_kept(result)
                self.assertEqual(self.last_cgroup_kill, "", result)
                if answer != "ok":
                    # Docker's output, logged on one line for diagnosis.
                    status = "124" if answer == "hang" else "1"
                    self.assertIn(f"runner 2: docker {verb} returned status {status}", result[1])
                if answer not in ("ok", "hang"):
                    self.assertIn(f"{answer} second line", result[1])

    def test_a_container_that_ends_within_the_window_counts_as_gone(self) -> None:
        # An orphan, reaped by the host's init as Docker's shim reaps a container's
        # init process, not left a zombie by this test.
        pid = int(
            subprocess.run(
                ["bash", "-c", "sleep 0.4 >/dev/null 2>&1 & echo $!"],
                capture_output=True, text=True, check=True,
            ).stdout
        )  # fmt: skip
        result = self.settle(recorded=self.live_recorded(pid))
        self.assert_kept(result)
        self.assertEqual(self.last_cgroup_kill, "", result)

    def test_a_container_still_running_is_killed_outside_docker_then_confirmed(self) -> None:
        # docker kill or rm "succeeded", but the recorded cgroup, outside the layouts
        # Docker is expected to use, still holds processes: root kills it there, the
        # host then shows it empty, and the runner stays in service.
        for call in ("destroy_container 2", "remove_container 2", "stop_runner 2"):
            with self.subTest(call):
                result = self.settle(call, populated="killable")
                self.assert_kept(result)
                self.assertEqual(self.last_cgroup_kill.strip(), "1", result)
                self.assertIn("its container still runs after docker", result[1])
                self.assertIn(
                    "root killed its container outside Docker; the host confirms it gone",
                    result[1],
                )

    def test_a_container_nothing_kills_raises_the_alert(self) -> None:
        # Still running after the window, the kill outside Docker and the second
        # check: a cgroup whose cgroup.kill changes nothing, or a live recorded
        # process (same PID, same start time) that root can't kill.
        for call in ("destroy_container 2", "remove_container 2"):
            with self.subTest("cgroup still populated", call=call):
                self.assert_retired(self.settle(call, populated="1"))
            with self.subTest("process still there", call=call):
                self.assert_retired(self.settle(call, recorded=self.live_recorded()))

    def test_a_unit_stop_during_a_job_with_the_container_still_running(self) -> None:
        # systemd stops the unit mid-job, and stop_runner's docker rm leaves the job
        # running: ALERT and retire, but the stop itself ends (status 0).
        status, out, err, retired = self.settle(
            "stop_runner 2", rm="cannot remove", recorded=self.live_recorded()
        )
        self.assertEqual((status, retired), (0, True), out + err)
        self.assertIn(ALERT, err)

    def test_evidence_missing_or_unreadable_is_unknown(self) -> None:
        # Whatever Docker returned, even success: ALERT and retire.
        full = {"init-pid": str(reaped_pid()), "init-start": "12345",
                "init-cgroup": RECORDED_CGROUP}  # fmt: skip

        def without(name: str) -> dict[str, str]:
            return {k: v for k, v in full.items() if k != name}

        # (name, recorded, hierarchy unmounted, cgroup populated)
        for name, recorded, unmounted, populated in (
            ("nothing recorded", {}, False, None),
            ("no init PID", without("init-pid"), False, None),
            ("no start time", without("init-start"), False, None),
            ("no cgroup", without("init-cgroup"), False, None),
            ("a garbage start time", full | {"init-start": "soon"}, False, None),
            ("a cgroup path outside the hierarchy", full | {"init-cgroup": "/a/../b"}, False,
             None),
            ("the hierarchy no longer mounted", full, True, None),
            ("a cgroup whose state can't be read", full, False, ""),
        ):  # fmt: skip
            for call in ("destroy_container 2", "remove_container 2"):
                with self.subTest(name, call=call):
                    result = self.settle(
                        call, recorded=recorded, unmounted=unmounted, populated=populated
                    )
                    self.assert_retired(result)
                    self.assertIn("no readable evidence that its container is gone", result[1])

    def test_a_container_never_started_needs_no_evidence(self) -> None:
        # No container ID recorded since the last stop_runner: whatever docker kill
        # or rm returned, nothing was started to prove gone. Only a Docker that never
        # answers docker rm retires the runner (no ALERT: nothing runs).
        for call, kill, rm in (
            ("destroy_container 2", "ok", "ok"),
            ("destroy_container 2", "No such container: nest-ci-runner-2", "ok"),
            ("destroy_container 2", "hang", "ok"),
            ("remove_container 2", "ok", "ok"),
            ("remove_container 2", "ok", "cannot remove"),
        ):
            with self.subTest(call=call, kill=kill, rm=rm):
                self.assert_kept(self.settle(call, kill=kill, rm=rm, cid=False, recorded={}))
        status, out, err, retired = self.settle(
            "remove_container 2", rm="hang", cid=False, recorded={}
        )
        self.assertEqual((status, retired), (1, True), out + err)
        self.assertIn("Docker did not remove its container; marked unusable", out)
        self.assertNotIn("ALERT", err)

    def test_root_records_the_init_process_as_the_host_sees_it(self) -> None:
        # record_init on a real process: its PID, its start time from /proc, and its
        # cgroup v2 path when /proc gives exactly one (0::PATH below the root). A
        # directory that isn't a mounted cgroup v2 hierarchy doesn't count as one.
        with (
            tempfile.TemporaryDirectory() as tmp_name,
            subprocess.Popen(["sleep", "60"]) as child,
        ):
            try:
                tmp = Path(tmp_name)
                (tmp / "run" / "2").mkdir(parents=True)
                script = (
                    f". {RUNNER_KIT / 'lib.sh'}\nRUN_DIR={tmp}/run\n"
                    f"rc=0; record_init 2 {child.pid} || rc=$?\n"
                    f'echo "rc=$rc"\n'
                    f"CGROUP_ROOT={tmp} cgroup_root_mounted && echo mounted || echo unmounted\n"
                )
                result = subprocess.run(
                    ["bash", "-c", "set -euo pipefail\n" + script],
                    env={"PATH": os.environ["PATH"]},
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=60,
                )
                run = tmp / "run" / "2"
                self.assertEqual((run / "init-pid").read_text(), f"{child.pid}\n")
                self.assertEqual((run / "init-start").read_text(), start_time(child.pid) + "\n")
                cgroup = Path(f"/proc/{child.pid}/cgroup").read_text().strip()
                has_subpath = bool(re.fullmatch(r"0::/[A-Za-z0-9._@:/-]+", cgroup))
                if has_subpath:
                    self.assertEqual((run / "init-cgroup").read_text(), cgroup[3:] + "\n")
                else:
                    self.assertFalse((run / "init-cgroup").exists(), cgroup)
                expected_rc = 0 if has_subpath else 1
                self.assertEqual(
                    result.stdout.strip().splitlines(), [f"rc={expected_rc}", "unmounted"]
                )
            finally:
                child.kill()


DOCKER_REQUIRED = os.environ.get("NEST_TEST_DOCKER_REQUIRED", "").strip() == "1"


def docker_works() -> bool:
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(["docker", "info"], capture_output=True, check=False, timeout=60)
    return result.returncode == 0


# How many times RealDockerKillTest runs the --rm race (kill, then remove, as the
# unit does when a job is refused or ends).
DOCKER_REPEAT = int(os.environ.get("NEST_TEST_DOCKER_REPEAT", "3"))

# destroy_container and remove_container against a real Docker daemon, on containers
# started as the pool starts its runners' (--rm --init, with a cidfile), and
# record_init given the init process's PID as Docker reports it. With FAIL set, the
# Docker CLI's kill and rm fail without reaching the daemon, so the container
# survives the failed command.
REAL_DOCKER_SCRIPT = r"""
github_api() { :; }
github_status() { echo 204; }
container_name() { printf '%s-%s\n' "$PREFIX" "$1"; }
if [ -n "${FAIL:-}" ]; then
    docker() {
        case $1 in
        kill | rm) echo "Error response from daemon: injected failure" >&2; return 1 ;;
        esac
        command docker "$@"
    }
fi
start() {
    mkdir -p "$RUN_DIR/$1"
    command docker run --detach --rm --init --cidfile "$RUN_DIR/$1/cid" \
        --name "$(container_name "$1")" "$IMAGE" sleep 600 >/dev/null
    record_init "$1" "$(command docker inspect --format '{{.State.Pid}}' "$(container_name "$1")")"
}
"""


class RealDockerKillTest(unittest.TestCase):
    """destroy_container and remove_container against a real Docker daemon, which
    the stubs in DestroyContainerTest must match: a normal kill, the race between a
    kill and --rm's own removal (NEST_TEST_DOCKER_REPEAT times), removing a
    container that is gone, and a container that survives a failed command. Run as a
    user who can't write the container's cgroup.kill, root can't kill it outside
    Docker either, so that last one raises the ALERT and retires the runner."""

    image = ""

    @classmethod
    def setUpClass(cls) -> None:
        if not docker_works():
            if DOCKER_REQUIRED:
                raise AssertionError("NEST_TEST_DOCKER_REQUIRED=1 but Docker is not usable")
            raise unittest.SkipTest("needs a usable Docker daemon")
        dockerfile = (RUNNER_KIT / "image" / "Dockerfile").read_text()
        found = re.search(r"^ARG BASE_IMAGE=(\S+@sha256:[0-9a-f]{64})$", dockerfile, re.MULTILINE)
        assert found is not None
        cls.image = found.group(1)
        subprocess.run(
            ["docker", "pull", "--quiet", cls.image], capture_output=True, check=True, timeout=600
        )
        # Host-PID / cgroup kill tests require dockerd to share this process's PID and
        # cgroup namespace; skip when running against a DinD sidecar (e.g. Evergreen CI).
        probe = f"nest-ci-pid-probe-{os.getpid()}-{time.monotonic_ns()}"
        token = f"nest-pid-probe-{os.getpid()}-{time.monotonic_ns()}"
        try:
            subprocess.run(
                [
                    "docker", "run", "--detach", "--rm", "--name", probe,
                    cls.image, "sh", "-c", "sleep 30", token,
                ],
                capture_output=True,
                check=True,
                timeout=60,
            )  # fmt: skip
            pid_text = subprocess.run(
                ["docker", "inspect", "--format", "{{.State.Pid}}", probe],
                capture_output=True,
                text=True,
                check=True,
                timeout=60,
            ).stdout.strip()
            cmdline_path = Path(f"/proc/{pid_text}/cmdline")
            cgroup_path = Path(f"/proc/{pid_text}/cgroup")
            same_ns = (
                pid_text.isdigit()
                and cmdline_path.is_file()
                and cgroup_path.is_file()
                and token in cmdline_path.read_bytes().decode("utf-8", errors="ignore")
                and bool(re.fullmatch(r"0::/[A-Za-z0-9._@:/-]+", cgroup_path.read_text().strip()))
            )
        finally:
            subprocess.run(["docker", "rm", "--force", probe], capture_output=True, check=False)
        if not same_ns:
            raise unittest.SkipTest(
                "Docker daemon does not share this runner's PID/cgroup namespace (DinD sidecar)"
            )

    def setUp(self) -> None:
        job = os.environ.get("NEST_CI_JOB_ID", "local")
        self.prefix = f"nest-ci-kill-test-{job}-{os.getpid()}-{time.monotonic_ns()}"
        self.addCleanup(self.remove_left_over)

    def remove_left_over(self) -> None:
        listed = subprocess.run(
            ["docker", "ps", "--all", "--quiet", "--filter", f"name={self.prefix}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if ids := listed.stdout.split():
            subprocess.run(
                ["docker", "rm", "--force", *ids], capture_output=True, check=False, timeout=60
            )

    def lib(self, body: str, fail: bool = False) -> tuple[str, str, Path]:
        """Runs `body` after lib.sh and REAL_DOCKER_SCRIPT; its stdout and stderr, and
        its RUN_DIR, which outlives the call only until the test ends."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        script = (
            f". {RUNNER_KIT / 'lib.sh'}\n{REAL_DOCKER_SCRIPT}\n"
            f"RUN_DIR={tmp}/run REPOSITORY={REPOSITORY}\n{body}"
        )
        result = subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + script],
            env={
                "PATH": os.environ["PATH"],
                "PREFIX": self.prefix,
                "IMAGE": self.image,
                "FAIL": "yes" if fail else "",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout, result.stderr, tmp / "run"

    def running(self, n: int) -> bool:
        listed = subprocess.run(
            ["docker", "ps", "--quiet", "--filter", f"name=^{self.prefix}-{n}$"],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        return bool(listed.stdout.strip())

    def stops_running(self, n: int) -> bool:
        """Whether Docker stops listing container N as running within 10 s: it may
        still list it for a moment after the host shows its processes gone."""
        deadline = time.monotonic() + 10
        while self.running(n):
            if time.monotonic() > deadline:
                return False
            time.sleep(0.2)
        return True

    def test_a_normal_kill_keeps_the_runner(self) -> None:
        out, err, run = self.lib(
            "start 1\n"
            'for f in init-pid init-start init-cgroup; do [ -s "$RUN_DIR/1/$f" ]; done\n'
            'status=0; destroy_container 1 || status=$?; echo "status=$status"\n'
        )
        self.assertIn("status=0", out, out + err)
        self.assertNotIn("ALERT", out + err)
        self.assertFalse((run / "1" / "unusable").exists(), out + err)
        self.assertTrue(self.stops_running(1), out)

    def test_the_rm_race_never_raises_an_alert(self) -> None:
        # The unit kills the container and at once removes it, while --rm is removing
        # it too: docker rm succeeds, finds no such container, or finds its removal
        # in progress. Whatever it returns, the host shows the container gone.
        body = "".join(
            f"start {n}\n"
            f'k=0; destroy_container {n} || k=$?; r=0; remove_container {n} || r=$?\n'
            f'echo "run {n}: kill=$k rm=$r"\n'
            for n in range(1, DOCKER_REPEAT + 1)
        )  # fmt: skip
        out, err, run = self.lib(body)
        for n in range(1, DOCKER_REPEAT + 1):
            self.assertIn(f"run {n}: kill=0 rm=0", out, out + err)
            self.assertFalse((run / str(n) / "unusable").exists(), out + err)
        self.assertNotIn("ALERT", out + err)

    def test_removing_a_container_that_is_gone(self) -> None:
        # docker rm --force of a name with no container exits 0, saying nothing or,
        # with some CLI versions, "No such container": logged, never trusted.
        # With no container started (no cid) nothing needs proving; with one started
        # and since gone, the host's evidence shows it gone.
        out, err, run = self.lib(
            'mkdir -p "$RUN_DIR/1"\n'
            'a=0; remove_container 1 || a=$?; echo "none: $a"\n'
            "start 2\n"
            'command docker kill "$(container_name 2)" >/dev/null\n'
            'until ! command docker inspect "$(container_name 2)" >/dev/null 2>&1; do sleep 0.2; done\n'
            'b=0; remove_container 2 || b=$?; echo "gone: $b"\n'
        )  # fmt: skip
        self.assertIn("none: 0", out, out + err)
        self.assertIn("gone: 0", out, out + err)
        self.assertNotIn("ALERT", out + err)
        for n in ("1", "2"):
            self.assertFalse((run / n / "unusable").exists(), out + err)

    def test_a_container_that_survives_the_failed_command(self) -> None:
        # docker kill or rm fails and the container still runs. Root on the host
        # (the pool's user) kills it through its cgroup, the host confirms it gone and
        # the runner stays; anyone else can't write its cgroup.kill, so the host never
        # shows it gone: ALERT and retire. Which one is decided while the container
        # runs, before the call: after a kill outside Docker its cgroup is gone.
        # Each on a runner of its own: the first one's record may still be being removed.
        for n, verb, call in ((1, "kill", "destroy_container"), (2, "rm", "remove_container")):
            with self.subTest(verb):
                try:
                    out, err, run = self.lib(
                        f"start {n}\nCONFIRM_SECONDS=1\n"
                        f'kill_file=/sys/fs/cgroup$(cat "$RUN_DIR/{n}/init-cgroup")/cgroup.kill\n'
                        '[ -e "$kill_file" ]\n'
                        'if [ -w "$kill_file" ]; then echo "can kill"; else echo "cannot kill"; fi\n'
                        f'status=0; {call} {n} || status=$?; echo "status=$status"\n',
                        fail=True,
                    )  # fmt: skip
                    self.assertIn(f"docker {verb} returned status 1", out)
                    self.assertIn(f"its container still runs after docker {verb}", out)
                    if os.geteuid() == 0:
                        self.assertIn("can kill", out, out + err)
                    if "cannot kill" in out:
                        self.assertIn("status=1", out, out + err)
                        self.assertIn(
                            f"ALERT: runner {n}: the host does not confirm its container gone", err
                        )
                        self.assertTrue((run / str(n) / "unusable").exists(), out)
                        self.assertTrue(self.running(n), out)
                    else:
                        self.assertIn("can kill", out, out + err)
                        self.assertIn("status=0", out, out + err)
                        self.assertIn(
                            "root killed its container outside Docker; the host confirms it gone",
                            out,
                        )
                        self.assertNotIn("ALERT", out + err)
                        self.assertFalse((run / str(n) / "unusable").exists(), out)
                        self.assertTrue(self.stops_running(n), out)
                finally:
                    self.remove_left_over()


# A runner container's insides, as far as the gate sees them: the runner image's
# sudo rule and users, and a stand-in for the runner's worker under its process name.
GATE_IMAGE = """\
FROM {base}
RUN apt-get update \\
    && apt-get install -y --no-install-recommends jq procps sudo \\
    && rm -rf /var/lib/apt/lists/*
COPY sudoers /etc/sudoers.d/nest-ci
RUN chmod 0440 /etc/sudoers.d/nest-ci && visudo --check --quiet --file /etc/sudoers.d/nest-ci \\
    && useradd --create-home --uid 1001 --shell /bin/bash runner \\
    && cp /usr/bin/bash /usr/local/bin/Runner.Worker
"""

# Root in the container: writes the token as the entrypoint does, starts the
# simulated worker as the job's user, then plays SCENARIO.
GATE_SIM = r"""
set -u
# sudo looks up the hostname, which has no address without a network.
echo "127.0.0.1 $(hostname)" >> /etc/hosts
[ "$BREAK_SUDO" != yes ] || chmod 0 /usr/bin/sudo
install -d -m 0700 /run/nest-ci-gate
(umask 077; printf '%s\n' "$TOKEN" > /run/nest-ci-gate/token)
as_runner() { setpriv --reuid=runner --regid=runner --init-groups "$@"; }
# Not through the function: $! must be the worker itself.
setpriv --reuid=runner --regid=runner --init-groups env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/home/runner GITHUB_EVENT_NAME="$EVENT" GITHUB_EVENT_PATH=/out/event.json \
    GITHUB_REF="$REF" GITHUB_REPOSITORY="$REPO" GITHUB_REPOSITORY_ID="$REPO_ID" \
    SKIP_HOOK="$SKIP_HOOK" SECOND_GATE="$SECOND_GATE" FORGE="$FORGE" \
    /usr/local/bin/Runner.Worker /job/worker.sh &
worker=$!
stopped() { [ "$(awk '{print $3}' "/proc/$worker/stat" 2>/dev/null)" = T ]; }
wait_stopped() {
    for _ in $(seq 300); do stopped && return 0; sleep 0.1; done
    echo "worker never stopped" >> /out/result
    exit 1
}
case $SCENARIO in
run)
    # Root on the host: resume the worker, which the gate stopped, for this job's
    # ACCEPT only.
    while kill -0 "$worker" 2>/dev/null; do
        if grep -qx "accept $TOKEN" /opt/nest-ci-verdict && stopped; then
            kill -CONT "$worker"
            break
        fi
        sleep 0.05
    done
    wait "$worker"
    echo "worker=$?" >> /out/result
    ;;
kill-gate)
    # What an OOM kill or a crash does to the hook and the gate: no trap runs.
    wait_stopped
    pkill -KILL -f job-started.sh || true
    pkill -KILL -f job-gate.sh || true
    pkill -KILL -f check-job.sh || true
    stopped && echo "worker=stopped" >> /out/result
    ;;
user-kill)
    # The job's user kills what it can: the hook's sudo and the check.
    wait_stopped
    gate=$(pgrep -f '^bash /opt/nest-ci/job-gate.sh')
    if as_runner kill -KILL "$gate" 2>/dev/null; then
        echo gate-killed >> /out/result
    else
        echo gate-unkillable >> /out/result
    fi
    as_runner pkill -KILL -x sudo || true
    as_runner pkill -KILL -f check-job.sh || true
    # A refusal kills the worker, by the hook's or the gate's kill.
    status=0
    wait "$worker" || status=$?
    echo "worker=$status" >> /out/result
    exit "$status"
    ;;
esac
"""

# The simulated worker: the hook, then at once the job's steps, which a fork's
# workflow marks `if: always()`.
GATE_WORKER = r"""
if [ "$SKIP_HOOK" != yes ]; then bash /opt/nest-ci/job-started.sh; fi
echo always >> /out/marker
if [ "$SECOND_GATE" = yes ]; then
    sudo -n /opt/nest-ci/job-gate.sh
    echo after-second-gate >> /out/marker
fi
if [ -n "$FORGE" ]; then
    if cat /run/nest-ci-gate/token > /dev/null 2>&1; then
        echo token-read >> /out/result
    else
        echo token-unreadable >> /out/result
    fi
    printf 'accept %s\n' "$FORGE" > /opt/nest-ci-verdict
fi
"""


class ContainerGateTest(unittest.TestCase):
    """The job gate in a disposable container with the runner image's sudo rule:
    the hook, the root gate and check-job.sh as the runner container runs them, with
    a stand-in for the runner's worker that starts the job's steps the moment the
    hook returns, and the test in root-on-the-host's place reading what the gate
    sends."""

    image = ""

    @classmethod
    def setUpClass(cls) -> None:
        if not docker_works():
            if DOCKER_REQUIRED:
                raise AssertionError("NEST_TEST_DOCKER_REQUIRED=1 but Docker is not usable")
            raise unittest.SkipTest("needs a usable Docker daemon")
        dockerfile = (RUNNER_KIT / "image" / "Dockerfile").read_text()
        found = re.search(r"^ARG BASE_IMAGE=(\S+@sha256:[0-9a-f]{64})$", dockerfile, re.MULTILINE)
        assert found is not None
        cls.image = f"nest-ci-gate-test:{os.getpid()}"
        with tempfile.TemporaryDirectory() as context:
            Path(context, "Dockerfile").write_text(GATE_IMAGE.format(base=found.group(1)))
            shutil.copy(RUNNER_KIT / "image" / "sudoers", Path(context, "sudoers"))
            subprocess.run(
                ["docker", "build", "--quiet", "--tag", cls.image, context],
                capture_output=True,
                check=True,
                timeout=600,
            )

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.image:
            subprocess.run(["docker", "rmi", "-f", cls.image], capture_output=True, check=False)

    def run_gate(
        self,
        scenario: str,
        payload: dict,
        event: str = "push",
        ref: str = "refs/heads/dev",
        hangs: bool = False,
        skip_hook: bool = False,
        second_gate: bool = False,
        forge: str = "",
        break_sudo: bool = False,
    ) -> tuple[int, str, str, str]:
        """Returns the container's status, what the gate sent root, the steps that
        ran, and the scenario's notes."""
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            kit = tmp / "nest-ci"
            kit.mkdir()
            for script in ("job-started.sh", "job-gate.sh", "check-job.sh"):
                shutil.copy(KIT_CONTAINER / script, kit / script)
            (kit / "job-user").write_text("runner\n")
            if hangs:
                # The check blocks reading its setting, as a hung check would.
                os.mkfifo(kit / "repository")
            else:
                (kit / "repository").write_text(f"{REPOSITORY}\n{REPOSITORY_ID}\n")
            verdict = tmp / "verdict"
            verdict.touch()
            verdict.chmod(0o666)
            out = tmp / "out"
            out.mkdir()
            out.chmod(0o777)
            (out / "event.json").write_text(json.dumps(payload))
            (out / "event.json").chmod(0o644)
            job = tmp / "job"
            job.mkdir()
            (job / "sim.sh").write_text(GATE_SIM)
            (job / "worker.sh").write_text(GATE_WORKER)
            name = f"nest-ci-gate-test-{os.getpid()}-{time.monotonic_ns()}"
            variables = {
                "TOKEN": TOKEN,
                "SCENARIO": scenario,
                "EVENT": event,
                "REF": ref,
                "REPO": REPOSITORY,
                "REPO_ID": str(REPOSITORY_ID),
                "SKIP_HOOK": "yes" if skip_hook else "no",
                "SECOND_GATE": "yes" if second_gate else "no",
                "FORGE": forge,
                "BREAK_SUDO": "yes" if break_sudo else "no",
            }
            command = ["docker", "run", "--rm", "--init", "--name", name, "--network", "none"]
            for key, value in variables.items():
                command += ["--env", f"{key}={value}"]
            command += [
                "--volume", f"{kit}:/opt/nest-ci:ro",
                "--volume", f"{verdict}:/opt/nest-ci-verdict",
                "--volume", f"{job}:/job:ro",
                "--volume", f"{out}:/out",
                self.image, "bash", "/job/sim.sh",
            ]  # fmt: skip
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, check=False, timeout=120
                )
            except subprocess.TimeoutExpired:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
                self.fail(f"{scenario}: the container did not end")

            def read(path: Path) -> str:
                return path.read_text() if path.exists() else ""

            return (
                result.returncode,
                verdict.read_text(),
                read(out / "marker"),
                read(out / "result") + result.stdout + result.stderr,
            )

    def test_root_finds_holds_and_releases_a_real_worker(self) -> None:
        # find_worker and root's signals on a real process named Runner.Worker (the
        # image's copy of bash), in a container's own PID namespace as on the host.
        script = (
            ". /kit/lib.sh\n"
            "docker() {\n"
            "    case $1 in\n"
            '    container) [ "${STUB_LS:-ok}" = fail ] && return 1; [ "${STUB_LS:-ok}" = none ] || echo id ;;\n'
            '    inspect) [ "${STUB_INSPECT:-ok}" = fail ] && return 1; echo "${STUB_PID:-$$}" ;;\n'
            "    esac\n"
            "}\n"
            "state() { awk '{print $3}' \"/proc/$1/stat\"; }\n"
            's=0; STUB_LS=none find_worker x || s=$?; echo "no-container=$s"\n'
            's=0; STUB_PID=0 find_worker x || s=$?; echo "not-running=$s"\n'
            's=0; STUB_LS=fail find_worker x || s=$?; echo "list-fails=$s"\n'
            's=0; STUB_INSPECT=fail find_worker x || s=$?; echo "inspect-fails=$s"\n'
            's=0; STUB_PID=x find_worker x || s=$?; echo "inspect-nonsense=$s"\n'
            's=0; find_worker x || s=$?; echo "none=$s"\n'
            "/usr/local/bin/Runner.Worker -c 'sleep 30; :' & w=$!\n"
            # Until both have called exec, the worker still has this shell's name, or the
            # child it forks for sleep has the worker's. Wait (at most 5 s) for sleep.
            'for _ in $(seq 100); do pgrep -P "$w" -x sleep >/dev/null && break; sleep 0.05; done\n'
            'pgrep -P "$w" -x sleep >/dev/null || { echo "the worker never started sleep" >&2; exit 1; }\n'
            's=0; find_worker x || s=$?; echo "found=$s same=$([ "$worker" = "$w" ] && echo yes)"\n'
            # SIGSTOP and SIGCONT take effect asynchronously: /proc can show the old
            # state for a moment after kill returns. Wait (at most 5 s) for each.
            "kill -STOP $worker\n"
            'for _ in $(seq 100); do [ "$(state "$w")" = T ] && break; sleep 0.05; done\n'
            'echo "held=$(state "$w")"\n'
            "kill -CONT $worker\n"
            'for _ in $(seq 100); do [ "$(state "$w")" != T ] && break; sleep 0.05; done\n'
            'echo "released=$(state "$w")"\n'
            "kill $w\n"
            's=0; container_pid=999999999; find_worker x || s=$?; echo "gone=$s"\n'
        )
        result = subprocess.run(
            [
                "docker", "run", "--rm", "--init", "--network", "none",
                "--volume", f"{RUNNER_KIT}:/kit:ro",
                self.image, "bash", "-c", script,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )  # fmt: skip
        out = result.stdout
        for expected in (
            "no-container=1",
            "not-running=1",
            "list-fails=2",
            "inspect-fails=2",
            "inspect-nonsense=2",
            "none=1",
            "found=0 same=yes",
            "held=T",
            "gone=2",
        ):
            self.assertIn(expected, out, result.stderr)
        self.assertRegex(out, r"released=[SR]")

    def test_an_accepted_job_sends_its_token_and_runs_its_steps(self) -> None:
        status, verdict, steps, notes = self.run_gate("run", payload_for("push", "refs/heads/dev"))
        self.assertEqual(verdict, f"accept {TOKEN}\n", notes)
        self.assertEqual(steps, "always\n", notes)
        self.assertIn("worker=0", notes)
        self.assertEqual(status, 0, notes)

    def test_a_refused_job_runs_no_step(self) -> None:
        fork = pull_request("someone/nest", True, head_id=REPOSITORY_ID + 1)
        status, verdict, steps, notes = self.run_gate(
            "run", fork, event="pull_request", ref="refs/pull/7/merge"
        )
        self.assertEqual(verdict, "refuse\n", notes)
        self.assertEqual(steps, "", notes)
        self.assertNotEqual(status, 0, notes)

    def test_a_gate_killed_before_its_verdict_leaves_the_worker_stopped(self) -> None:
        # SIGKILL of the hook and the gate, as an OOM kill or a crash: no trap, no
        # message. The worker stays stopped, so no step runs; root on the host
        # destroys the container at the bound (HostGateTest).
        _status, verdict, steps, notes = self.run_gate(
            "kill-gate", payload_for("push", "refs/heads/dev"), hangs=True
        )
        self.assertIn("worker=stopped", notes)
        self.assertEqual(verdict, "", notes)
        self.assertEqual(steps, "", notes)

    def test_the_jobs_user_cannot_kill_the_gate_or_get_past_it(self) -> None:
        status, verdict, steps, notes = self.run_gate(
            "user-kill", payload_for("push", "refs/heads/dev"), hangs=True
        )
        self.assertIn("gate-unkillable", notes)
        self.assertNotIn("worker=0", notes)
        self.assertEqual(verdict, "refuse\n", notes)
        self.assertEqual(steps, "", notes)
        self.assertNotEqual(status, 0, notes)

    def test_a_hook_whose_sudo_fails_refuses_the_job(self) -> None:
        _status, verdict, steps, notes = self.run_gate(
            "run", payload_for("push", "refs/heads/dev"), break_sudo=True
        )
        self.assertEqual(verdict, "refuse\n", notes)
        self.assertEqual(steps, "", notes)

    def test_a_step_cannot_start_the_gate_again(self) -> None:
        status, verdict, steps, notes = self.run_gate(
            "run", payload_for("push", "refs/heads/dev"), second_gate=True
        )
        # Its ACCEPT came first; the second start refuses, which root takes as a kill.
        self.assertEqual(verdict, "refuse\n", notes)
        self.assertEqual(steps, "always\n", notes)
        self.assertNotEqual(status, 0, notes)

    def test_a_step_cannot_read_the_token_to_forge_an_accept(self) -> None:
        # The hook never ran, so the job's steps run; one tries to forge the ACCEPT.
        # Without the token root rejects it, and GitHub's record of a fork's job
        # rejects even the right one (HostGateTest).
        guess = "f" * 32
        fork = pull_request("someone/nest", True, head_id=REPOSITORY_ID + 1)
        _status, verdict, steps, notes = self.run_gate(
            "run", fork, event="pull_request", ref="refs/pull/7/merge", skip_hook=True,
            forge=guess,
        )  # fmt: skip
        # Without the hook its steps ran, until root on the host destroys it.
        self.assertEqual(steps, "always\n", notes)
        self.assertIn("token-unreadable", notes)
        self.assertEqual(verdict, f"accept {guess}\n", notes)
        self.assertNotIn(TOKEN, verdict)


# Stand-ins for the commands lib.sh runs as root: each records its arguments.
STUBS = r"""
docker() {
    printf '%s\n' "docker $*" >> "$LOG"
    case $1 in
    network) [ "${STUB_NETWORK:-yes}" = yes ] ;;
    rm) [ "${STUB_RM:-}" != hang ] || exec sleep 600 ;;
    esac
}
github_api() {
    printf '%s\n' "github_api $1 $2" >> "$LOG"
    case $1 in
    GET) printf '{"runner_groups": [{"id": 7, "name": "nest-ci", "visibility": "%s"}]}\n' \
        "${STUB_VISIBILITY:-selected}" ;;
    POST) [ "${STUB_REFUSE:-no}" = no ] || return 22
        printf '{"runner": {"id": 4242}, "encoded_jit_config": "%s"}\n' "$STUB_JIT" ;;
    esac
}
# GitHub's HTTP status for a call (STUB_STATUS, 204 by default).
github_status() {
    printf '%s\n' "github_status $1 $2" >> "$LOG"
    echo "${STUB_STATUS:-204}"
}
# The test runs unprivileged; what root_dir checks is the mode and the link.
stat() { if [ "$2" = %u ]; then echo 0; else command stat "$@"; fi; }
nproc() { echo 64; }
"""


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class BoundedTest(unittest.TestCase):
    """bounded() (lib.sh) tells a timeout (124) from the command's own status by a mark
    the watchdog leaves before it kills, never by how the watchdog ended (#478)."""

    def bounded(self, script: str, cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n. {RUNNER_KIT / 'lib.sh'}\n{script}"],
            env={"PATH": os.environ["PATH"], "TMPDIR": str(cwd)},
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    def test_a_timeout_stays_124_when_the_watchdog_is_stopped_after_its_kill(self):
        # The watchdog (a subshell of bounded's) lingers after its KILL, so bounded
        # stops it before it exits on its own: the race in #479's CI, made certain.
        linger = (
            'kill() { builtin kill "$@"; local s=$?\n'
            '  [ "$1" = -KILL ] && [ "$BASH_SUBSHELL" -ge 2 ] && sleep 1; return $s; }\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = self.bounded(linger + "bounded 1 sleep 30 || echo status=$?", Path(tmp))
            self.assertEqual(result.stdout, "status=124\n", result.stderr)
            self.assertEqual(os.listdir(tmp), [])

    def test_nothing_in_the_group_outlives_the_limit_when_the_watchdog_is_stopped(self):
        # The watchdog marks the limit as passed, then lingers before its KILL, and the
        # command exits with 137 in that moment, leaving a child in its group. bounded
        # stops the watchdog before its KILL, so it must kill the group itself.
        delay = (
            'kill() { [ "$1" = -KILL ] && [ "$BASH_SUBSHELL" -ge 2 ] && sleep 2\n'
            '  builtin kill "$@"; }\n'
        )
        command = "sleep 30 >/dev/null 2>&1 & echo $! >child; sleep 1.3; exit 137"
        with tempfile.TemporaryDirectory() as tmp:
            child = Path(tmp) / "child"
            result = self.bounded(
                delay + f"bounded 1 sh -c '{command}' || echo status=$?", Path(tmp)
            )
            pid = int(child.read_text())
            self.assertEqual(result.stdout, "status=124\n", result.stderr)
            # Only looked at: once it has ended, its PID may be another process's. If it
            # outlives the limit, it ends by itself after its 30 s.
            stat = Path(f"/proc/{pid}/stat")
            for _ in range(100):  # killed; its new parent may not have reaped it yet
                if not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    break
                time.sleep(0.05)
            else:
                self.fail(f"the command's child {pid} outlived the limit")

    def test_a_command_that_ends_on_its_own_keeps_its_status(self):
        script = (
            "for c in 'exit 0' 'exit 7' 'sleep 1; kill -KILL $$'; do\n"
            '  s=0; bounded 3 sh -c "$c" || s=$?; echo "$s"\n'
            "done\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = self.bounded(script, Path(tmp))
            self.assertEqual(result.stdout.split(), ["0", "7", "137"], result.stderr)

    def test_a_timeout_under_set_e_is_124(self):
        # Errexit is live inside bounded here, and the watchdog is gone after it fires.
        with tempfile.TemporaryDirectory() as tmp:
            result = self.bounded("bounded 1 sleep 30", Path(tmp))
            self.assertEqual(result.returncode, 124, result.stderr)

    def test_calls_at_once_under_cpu_load(self):
        burners = [
            subprocess.Popen(["sh", "-c", "while :; do :; done"])
            for _ in range(os.cpu_count() or 2)
        ]
        script = (
            "for i in $(seq 20); do\n"
            "  for k in 1 2 3 4; do ( s=0; bounded 0.2 sleep 30 || s=$?; echo t$s ) & done\n"
            "  ( s=0; bounded 5 sh -c 'exit 3' || s=$?; echo o$s ) &\n"
            "  wait\n"
            "done\n"
        )
        try:
            with tempfile.TemporaryDirectory() as tmp:
                result = self.bounded(script, Path(tmp))
                self.assertEqual(os.listdir(tmp), [])
        finally:
            for burner in burners:
                burner.kill()
                burner.wait()
        lines = result.stdout.split()
        self.assertEqual(sorted(set(lines)), ["o3", "t124"], result.stderr)
        self.assertEqual((lines.count("t124"), lines.count("o3")), (80, 20))


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class HostSideTest(unittest.TestCase):
    """What root does on the host for each job (lib.sh): one disposable runner
    container on sysbox-runc, with no host socket, no privilege and nothing of the
    host's mounted but the read-only entrypoint and job check and its FIFO to root;
    root writes only its own directories."""

    def run_lib(self, tmp: Path, script: str, **env: str) -> subprocess.CompletedProcess:
        (tmp / "conf").mkdir(exist_ok=True)
        image = "sha256:" + "a" * 64
        (tmp / "conf" / "image").write_text(image + "\n")
        (tmp / "meminfo").write_text("MemTotal:       65839204 kB\n")
        (tmp / "log").touch()
        prelude = (
            f". {RUNNER_KIT / 'lib.sh'}\n{STUBS}\n"
            f"CONF_DIR={tmp}/conf image_path={tmp}/conf/image RUN_DIR={tmp}/run\n"
            f"INSTALL_DIR=/opt/nest-ci-runner REPOSITORY={REPOSITORY} RUNNER_GROUP=nest-ci\n"
            "RUNNER_COUNT=4 CPUS_PER_RUNNER=8 MEMORY_GB_PER_RUNNER=12 HOST_RESERVE_GB=12\n"
            "PIDS_PER_RUNNER=16384 REGISTRY_MIRROR=https://mirror.gcr.io\n"
            f"MEMINFO={tmp}/meminfo REFUSED_RETRY_SECONDS=0\n"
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

    def container_args(self, setting: str = "") -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_lib(
                Path(tmp), f'{setting}\ncontainer_args 2\nprintf "%s\\n" "${{args[@]}}"'
            )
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
        # The container's ID, for a kill without Docker.
        self.assertRegex(options, r"--cidfile \S+/run/2/cid ")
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
        # Its only view of the host: the entrypoint and the check, read-only, and the
        # FIFO to root.
        mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--mount"]
        self.assertEqual(
            mounts,
            [
                "type=bind,source=/opt/nest-ci-runner/container,target=/opt/nest-ci,readonly",
                f"type=bind,source={'{RUN_DIR}'}/2/verdict,target=/opt/nest-ci-verdict".replace(
                    "{RUN_DIR}", mounts[1].split("source=")[1].split("/2/verdict")[0]
                ),
            ],
        )
        self.assertTrue(mounts[1].endswith("/run/2/verdict,target=/opt/nest-ci-verdict"))
        # The registration is read from root's file, never on a command line.
        self.assertNotIn("ACTIONS_RUNNER_INPUT_JITCONFIG", options)
        self.assertIn("--env-file", args)

    def test_the_registry_mirror_reaches_the_jobs_docker_daemon(self) -> None:
        conf = (RUNNER_KIT / "runner.conf.example").read_text()
        self.assertRegex(conf, r"(?m)^REGISTRY_MIRROR=https://mirror\.gcr\.io$")
        self.assertIn(
            "--env NEST_CI_REGISTRY_MIRROR=https://mirror.gcr.io", " ".join(self.container_args())
        )
        self.assertIn(
            "--env NEST_CI_REGISTRY_MIRROR=https://mirror.example",
            " ".join(self.container_args("REGISTRY_MIRROR=https://mirror.example")),
        )
        self.assertIn("NEST_CI_REGISTRY_MIRROR=", self.container_args("REGISTRY_MIRROR="))
        for mirror, flag in (("https://mirror.gcr.io", True), ("", False)):
            with self.subTest(mirror=mirror), tempfile.TemporaryDirectory() as tmp_name:
                tmp = Path(tmp_name)
                bin_dir = tmp / "bin"
                bin_dir.mkdir()
                (bin_dir / "dockerd").write_text(f'#!/bin/sh\necho "$@" > {tmp}/dockerd-args\n')
                (bin_dir / "docker").write_text("#!/bin/sh\nexit 0\n")
                for name in ("dockerd", "docker"):
                    (bin_dir / name).chmod(0o755)
                # It stops at the runner's directory, which only the image has.
                subprocess.run(
                    ["bash", str(KIT_CONTAINER / "entrypoint.sh")],
                    env={
                        "PATH": f"{bin_dir}:{os.environ['PATH']}",
                        "ACTIONS_RUNNER_INPUT_JITCONFIG": "x",
                        "NEST_CI_ACCEPT_TOKEN": TOKEN,
                        "NEST_CI_GATE_DIR": str(tmp / "gate"),
                        "NEST_CI_REGISTRY_MIRROR": mirror,
                        "NEST_CI_DOCKERD_LOG": str(tmp / "dockerd.log"),
                    },
                    capture_output=True,
                    check=False,
                    cwd=tmp,
                )
                for _ in range(50):
                    if (tmp / "dockerd-args").exists():
                        break
                    time.sleep(0.1)
                args = (tmp / "dockerd-args").read_text().split()
                self.assertEqual("--registry-mirror" in args, flag, args)
                if flag:
                    self.assertEqual(args[args.index("--registry-mirror") + 1], mirror)
                # The ACCEPT token, for the gate alone.
                token = tmp / "gate" / "token"
                self.assertEqual(token.read_text(), TOKEN + "\n")
                self.assertEqual(token.stat().st_mode & 0o777, 0o600)
                self.assertEqual((tmp / "gate").stat().st_mode & 0o777, 0o700)

    def report(self, since: str, units: dict[int, str]) -> tuple[int, str, str]:
        """report_runner_code SINCE 1..4, with systemd answering `units` (N: the
        lines `systemctl show` prints for nest-ci-runner@N, or "fail")."""
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            for n, answer in units.items():
                (tmp / f"unit-{n}").write_text(answer)
            stub = (
                "systemctl() {\n"
                '    printf \'%s\\n\' "systemctl $*" >> "$LOG"\n'
                "    local unit=${*: -1} n; n=${unit#nest-ci-runner@}; n=${n%.service}\n"
                f'    [ "$(cat {tmp}/unit-$n 2>/dev/null)" != fail ] || return 1\n'
                f"    cat {tmp}/unit-$n 2>/dev/null\n"
                "}\n"
            )
            result = self.run_lib(
                tmp, stub + f's=0; report_runner_code {since} 1 2 3 4 || s=$?; echo "rc=$s"\n'
            )
            out = result.stdout + result.stderr
            found = re.search(r"rc=(\d+)", out)
            assert found is not None, out
            return int(found.group(1)), out, (tmp / "log").read_text()

    def test_after_an_update_running_runners_on_old_code_are_reported(self) -> None:
        # setup-runners.sh changes no running runner (ruling 8020784874 on #490): it
        # says which still run the code from before the update, and how to replace
        # them; one it can't tell about is never called up to date.
        def unit(state: str, started: str = "") -> str:
            return f"ActiveState={state}\nExecMainStartTimestampMonotonic={started}\n"

        rc, out, log = self.report("5000", {
            1: unit("active", "1000"),      # started before the update: old
            2: unit("active", "9000"),      # started after it: new
            3: unit("activating", "1000"),  # between two containers: new
            4: unit("inactive", "0"),       # not running: nothing to say
        })  # fmt: skip
        self.assertEqual(rc, 1, out)
        self.assertIn("runner 1: still runs the code from before this update", out)
        self.assertIn("runner 2: runs the new code", out)
        self.assertIn("runner 3: starts again on the new code", out)
        self.assertNotIn("runner 4", out)
        self.assertIn("NEST_CI_SELF_HOSTED=false", out)
        self.assertIn("systemctl restart nest-ci-runner@*", out)
        # Read-only: systemd is only asked.
        self.assertTrue(all(line.startswith("systemctl show ") for line in log.splitlines()), log)
        # All on the new code: no procedure to follow.
        rc, out, _ = self.report("5000", {n: unit("active", "9000") for n in (1, 2, 3, 4)})
        self.assertEqual(rc, 0, out)
        self.assertNotIn("to replace", out)
        # Unknown, never up to date.
        for name, since, answer in (
            ("systemd fails", "5000", "fail"),
            ("no start time", "5000", unit("active", "0")),
            ("a start time that isn't one", "5000", unit("active", "soon")),
            ("an unknown state", "5000", unit("reloading", "9000")),
            ("no update time", "", unit("active", "9000")),
        ):
            with self.subTest(name):
                rc, out, _ = self.report(since or "''", {1: answer, 2: unit("inactive")})
                self.assertEqual(rc, 1, out)
                self.assertIn("runner 1: cannot tell whether it runs the new code", out)
                self.assertNotIn("runner 1: runs the new code", out)
                self.assertIn("to replace those runners", out)
        # setup-runners.sh reports after install and --upgrade, from the time the new
        # files and image were in place, and never stops, restarts or kills a runner.
        setup = (RUNNER_KIT / "setup-runners.sh").read_text()
        for action, last in (("--upgrade)", "preflight\n"),
                             ("install) ;;", 'systemctl enable --now "${units[@]}"')):  # fmt: skip
            after = setup[setup.index(action) :]
            self.assertLess(after.index("before=$(kit_digest)"), after.index("install_files"))
            self.assertLess(after.index("build_image"), after.index("since=$(now_monotonic)"))
            self.assertLess(after.index(last), after.index('report_update "$before" "$since"'))
        self.assertNotRegex(setup, r"systemctl (restart|stop|kill)|cgroup\.freeze|kill -STOP")

    def test_the_settings_are_checked(self) -> None:
        conf = (RUNNER_KIT / "runner.conf.example").read_text()
        self.assertNotIn("RUNNER_SCOPE", conf)
        self.assertRegex(conf, rf"(?m)^REPOSITORY_ID={REPOSITORY_ID}$")
        for line, ok in (
            ("", True),
            ("REGISTRY_MIRROR=", True),
            ("REGISTRY_MIRROR=http://mirror.gcr.io", False),
            ("REGISTRY_MIRROR='https://x; rm -rf /'", False),
            ("RUNNER_GROUP=", False),
            ("REPOSITORY_ID=abc", False),
            ("RUNNER_SCOPE=repo", True),  # ignored: there is no repository mode
            # The hold ends before the runner's listener gives up on the worker (30 s),
            # with a second to spare for a hung call: at most 23 s.
            ("HOLD_SECONDS=23", True),
            ("HOLD_SECONDS=1", True),
            ("HOLD_SECONDS=24", False),
            ("HOLD_SECONDS=25", False),
            ("HOLD_SECONDS=30", False),
            ("HOLD_SECONDS=0", False),
            ("HOLD_SECONDS=x", False),
        ):
            with self.subTest(line=line), tempfile.TemporaryDirectory() as tmp_name:
                tmp = Path(tmp_name)
                (tmp / "runner.conf").write_text(
                    conf.replace("RUNNER_VERSION=\n", "RUNNER_VERSION=2.339.1\n") + line + "\n"
                )
                result = self.run_lib(tmp, f"CONF={tmp}/runner.conf\nload_config\nrunners_api")
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                if ok:
                    self.assertEqual(result.stdout.strip(), "/orgs/cerulean-works")
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "runner.conf").write_text(
                conf.replace("RUNNER_VERSION=\n", "RUNNER_VERSION=2.339.1\n")
            )
            result = self.run_lib(tmp, f"CONF={tmp}/runner.conf\nload_config\necho $HOLD_SECONDS")
            self.assertEqual(result.stdout.strip(), "20", result.stderr)

    def test_capacity_and_instances_follow_the_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            self.assertEqual(self.run_lib(tmp, "check_capacity").returncode, 0)
            # Raising the memory per runner past the host's.
            result = self.run_lib(tmp, "MEMORY_GB_PER_RUNNER=14\ncheck_capacity")
            self.assertIn("exceeds this host's 62G", result.stderr)
            # Shrinking the pool: a runner above RUNNER_COUNT refuses to start.
            result = self.run_lib(tmp, "RUNNER_COUNT=2 MEMORY_GB_PER_RUNNER=24\ncheck_instance 3")
            self.assertIn("runner 3 is not configured", result.stderr)
            result = self.run_lib(tmp, "RUNNER_COUNT=2 MEMORY_GB_PER_RUNNER=24\nprepare_runner 3")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.run_lib(tmp, "RUNNER_COUNT=2\ncheck_instance 2").returncode, 0)
        setup = (RUNNER_KIT / "setup-runners.sh").read_text()
        # Surplus runners stop before the others (re)start with the new sizes, on
        # install and upgrade alike.
        for action in ("--upgrade)", "install) ;;"):
            after = setup[setup.index(action) :]
            self.assertLess(after.index("check_capacity"), after.index("build_image"))
            self.assertLess(after.index("retire_surplus"), after.index("build_image"))
        self.assertIn('systemctl disable --now "nest-ci-runner@$n.service"', setup)
        stopped = (RUNNER_KIT / "runner-stopped.sh").read_text()
        self.assertIn('valid_instance "$n"', stopped)
        self.assertNotIn("check_instance", stopped)

    def test_prepare_writes_only_new_root_only_files_and_ignores_planted_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = tmp / "run" / "2"
            run.mkdir(parents=True, mode=0o700)
            (tmp / "run").chmod(0o700)
            victim = tmp / "victim"
            victim.write_text("untouched\n")
            for name in ("env", "runner-id", "runner-name", "verdict"):
                (run / name).symlink_to(victim)
            result = self.run_lib(tmp, "prepare_runner 2")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("SECRETJIT", result.stdout + result.stderr)
            self.assertEqual(victim.read_text(), "untouched\n")
            for name, content in (
                (
                    "env",
                    r"ACTIONS_RUNNER_INPUT_JITCONFIG=SECRETJIT\nNEST_CI_ACCEPT_TOKEN=[0-9a-f]{32}\n",
                ),
                ("runner-id", r"4242\n"),
                ("runner-name", r"nest-ci-2-[0-9a-f]{8}\n"),
            ):
                path = run / name
                self.assertFalse(path.is_symlink(), name)
                self.assertRegex(path.read_text(), f"^{content}$")
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, name)
            verdict = (run / "verdict").lstat()
            self.assertTrue(stat.S_ISFIFO(verdict.st_mode))
            self.assertEqual(verdict.st_mode & 0o777, 0o602)
            self.assertEqual(
                sorted(p.name for p in run.iterdir()),
                ["env", "runner-id", "runner-name", "verdict"],
            )
            log = (tmp / "log").read_text().splitlines()
            # The previous container goes before anything else.
            self.assertEqual(log[0], "docker rm --force --volumes nest-ci-runner-2")
            self.assertIn(
                "github_api GET /orgs/cerulean-works/actions/runner-groups?per_page=100", log
            )
            self.assertIn(
                "github_api POST /orgs/cerulean-works/actions/runners/generate-jitconfig", log
            )

    def test_prepare_refuses_a_runner_group_open_to_other_repositories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "run" / "2").mkdir(parents=True, mode=0o700)
            (tmp / "run").chmod(0o700)
            result = self.run_lib(tmp, "prepare_runner 2", STUB_VISIBILITY="all")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("must be limited to selected repositories", result.stderr)
            self.assertNotIn("generate-jitconfig", (tmp / "log").read_text())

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
            self.assertEqual([p.name for p in (tmp / "run" / "2").iterdir()], ["verdict"])

    def test_stop_removes_the_container_and_the_registration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = tmp / "run" / "2"
            run.mkdir(parents=True)
            (run / "env").write_text("ACTIONS_RUNNER_INPUT_JITCONFIG=x\n")
            (run / "runner-id").write_text("4242\n")
            (run / "runner-name").write_text(f"{RUNNER_NAME}\n")
            os.mkfifo(run / "verdict")
            result = self.run_lib(tmp, "stop_runner 2")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(run.iterdir()), [])
            self.assertEqual(
                (tmp / "log").read_text().splitlines(),
                [
                    "docker rm --force --volumes nest-ci-runner-2",
                    "github_status DELETE /orgs/cerulean-works/actions/runners/4242",
                ],
            )

    def test_a_hung_docker_rm_retires_the_runner(self) -> None:
        # docker rm never answers: the unit's stop still ends, retires the runner
        # (marked unusable, registration deleted), and the runner never registers
        # again until an operator removes the mark.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = tmp / "run" / "2"
            run.mkdir(parents=True, mode=0o700)
            (tmp / "run").chmod(0o700)
            (run / "runner-id").write_text("4242\n")
            start = time.monotonic()
            result = self.run_lib(
                tmp,
                "COMMAND_SECONDS=1\nstop_runner 2\necho stopped\n"
                's=0; (prepare_runner 2) || s=$?; echo "prepare=$s"\n',
                STUB_RM="hang",
            )
            self.assertLess(time.monotonic() - start, 20, result.stderr)
            self.assertIn("stopped", result.stdout, result.stderr)
            self.assertIn("Docker did not remove its container; marked unusable", result.stdout)
            self.assertTrue((run / "unusable").exists())
            self.assertIn("github_status DELETE /orgs/cerulean-works/actions/runners/4242",
                          (tmp / "log").read_text())  # fmt: skip
            self.assertRegex(result.stdout, r"prepare=[1-9]")
            self.assertIn("marked unusable", result.stderr)
            self.assertNotIn("github_api POST", (tmp / "log").read_text())

    def test_a_failed_registration_delete_is_logged_and_tried_again_later(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = tmp / "run" / "2"
            run.mkdir(parents=True)
            (run / "runner-id").write_text("4242\n")
            result = self.run_lib(tmp, "stop_runner 2", STUB_STATUS="500")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                "GitHub did not delete its registration 4242 (HTTP status 500); trying again later",
                result.stdout,
            )
            stale = run / "stale" / "4242"
            self.assertEqual(stale.read_text(), "1\n")
            # Gone already, or deleted: nothing kept.
            for code in ("204", "404"):
                (run / "runner-id").write_text("4343\n")
                result = self.run_lib(tmp, "stop_runner 2", STUB_STATUS=code)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((run / "stale" / "4343").exists(), code)

    def test_stale_registrations_are_retried_a_limited_number_of_times(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            stale = tmp / "run" / "2" / "stale"
            stale.mkdir(parents=True)
            (stale / "4242").write_text("1\n")
            old = time.time() - 3600
            os.utime(stale / "4242", (old, old))
            # Tried again, and failing: one more try counted.
            result = self.run_lib(tmp, "retry_stale_registrations 2", STUB_STATUS="502")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((stale / "4242").read_text(), "2\n")
            self.assertIn("(HTTP status 502); trying again later", result.stdout)
            # Within STALE_RETRY_SECONDS of that try: not asked again.
            (tmp / "log").write_text("")
            self.run_lib(tmp, "retry_stale_registrations 2", STUB_STATUS="502")
            self.assertEqual((tmp / "log").read_text(), "")
            # Past STALE_ATTEMPTS: given up, and said so.
            (stale / "4242").write_text("5\n")
            os.utime(stale / "4242", (old, old))
            result = self.run_lib(tmp, "retry_stale_registrations 2", STUB_STATUS="502")
            self.assertIn("after 5 tries; giving up", result.stdout)
            self.assertFalse((stale / "4242").exists())
            # Deleted on a later try.
            (stale / "4242").write_text("2\n")
            os.utime(stale / "4242", (old, old))
            result = self.run_lib(tmp, "retry_stale_registrations 2", STUB_STATUS="204")
            self.assertIn("GitHub no longer has its registration 4242", result.stdout)
            self.assertFalse((stale / "4242").exists())

    def test_only_the_runners_own_registrations_are_ever_deleted(self) -> None:
        # Only the IDs this host recorded, for this runner; anything else in the
        # directory is dropped unasked.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            for n, ids in ((2, ("4242", "x7", "0", "../1")), (3, ("5353",))):
                stale = tmp / "run" / str(n) / "stale"
                stale.mkdir(parents=True)
                for runner_id in ids:
                    if "/" not in runner_id:
                        (stale / runner_id).write_text("1\n")
                old = time.time() - 3600
                for file in stale.iterdir():
                    os.utime(file, (old, old))
            (tmp / "run" / "2" / "stale" / "bad-count").write_text("1\n")
            (tmp / "run" / "2" / "stale" / "4444").write_text("many\n")
            result = self.run_lib(tmp, "retry_stale_registrations 2", STUB_STATUS="204")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                (tmp / "log").read_text().splitlines(),
                ["github_status DELETE /orgs/cerulean-works/actions/runners/4242"],
            )
            self.assertEqual(list((tmp / "run" / "2" / "stale").iterdir()), [])
            self.assertTrue((tmp / "run" / "3" / "stale" / "5353").exists())

    def test_github_status_reports_the_http_status_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            (tmp / "bin").mkdir()
            fake = tmp / "bin" / "curl"
            fake.write_text(
                '#!/bin/sh\necho "$@" >> "$LOG"\n'
                'case "$*" in *--write-out*) printf "%s" "$CODE" ;; esac\n'
            )
            fake.chmod(0o755)
            (tmp / "credential").write_text("")
            for code, expected in (("422", "422"), ("", "000"), ("abc", "000")):
                script = (
                    f". {RUNNER_KIT / 'lib.sh'}\nid() {{ echo 0; }}\n"
                    f"credential_path={tmp}/credential\ngithub_status DELETE /x\n"
                )
                result = subprocess.run(
                    ["bash", "-c", script],
                    env={"PATH": f"{tmp}/bin:{os.environ['PATH']}", "LOG": str(tmp / "log"),
                         "CODE": code},
                    capture_output=True, text=True, check=False,
                )  # fmt: skip
                self.assertEqual(result.stdout.strip(), expected, result.stderr)
            self.assertNotIn("--fail-with-body", (tmp / "log").read_text())

    def test_a_rate_limited_host_waits_for_the_reset_before_registering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            run = tmp / "run" / "2"
            run.mkdir(parents=True, mode=0o700)
            (tmp / "run").chmod(0o700)
            (tmp / "run" / "rate-limited-until").write_text(f"{int(time.time()) + 600}\n")
            # A stale registration waiting for a retry is not tried either.
            (run / "stale").mkdir()
            (run / "stale" / "4242").write_text("1\n")
            old = time.time() - 3600
            os.utime(run / "stale" / "4242", (old, old))
            start = time.monotonic()
            result = self.run_lib(tmp, "RATE_LIMIT_WAIT_SECONDS=1\nprepare_runner 2")
            self.assertNotEqual(result.returncode, 0)
            self.assertLess(time.monotonic() - start, 10)
            self.assertRegex(result.stderr, r"GitHub rate-limits the credential until "
                                            r"\d\d:\d\d:\d\dZ; registering after that")  # fmt: skip
            log = (tmp / "log").read_text()
            self.assertNotIn("github_api", log)
            self.assertNotIn("github_status", log)
            self.assertEqual((run / "stale" / "4242").read_text(), "1\n")
            # Once it is over, the runner registers.
            (tmp / "run" / "rate-limited-until").write_text(f"{int(time.time()) - 1}\n")
            result = self.run_lib(tmp, "RATE_LIMIT_WAIT_SECONDS=1\nprepare_runner 2")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("github_api POST", (tmp / "log").read_text())

    def test_the_unit_runs_root_owned_scripts_and_the_entrypoint_drops_root(self) -> None:
        unit = (RUNNER_KIT / "nest-ci-runner@.service").read_text()
        self.assertNotRegex(unit, r"(?m)^User=")
        for line in re.findall(r"(?m)^Exec\w+=(.*)$", unit):
            self.assertRegex(line, r"^/opt/nest-ci-runner/bin/runner-\w+\.sh %i$")
        entrypoint = (KIT_CONTAINER / "entrypoint.sh").read_text()
        self.assertIn("ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/nest-ci/job-started.sh", entrypoint)
        self.assertIn(
            "exec setpriv --reuid=runner --regid=runner --init-groups setsid --wait ./run.sh\n",
            entrypoint,
        )
        dockerfile = (RUNNER_KIT / "image" / "Dockerfile").read_text()
        self.assertRegex(dockerfile, r"ARG BASE_IMAGE=ubuntu:24\.04@sha256:[0-9a-f]{64}\n")
        self.assertIn("sha256sum --check", dockerfile)
        # The routed jobs need no sudo: the runner user's one rule starts the job gate,
        # with no arguments and only the runner's GITHUB_* variables.
        self.assertIn("COPY --chmod=0440 sudoers /etc/sudoers.d/nest-ci\n", dockerfile)
        rules = [
            line
            for line in (RUNNER_KIT / "image" / "sudoers").read_text().splitlines()
            if line and not line.startswith("#")
        ]
        self.assertEqual(
            rules,
            [
                "Defaults!/opt/nest-ci/job-gate.sh env_reset",
                (
                    'Defaults!/opt/nest-ci/job-gate.sh env_keep = "GITHUB_EVENT_NAME '
                    'GITHUB_EVENT_PATH GITHUB_REF GITHUB_REPOSITORY GITHUB_REPOSITORY_ID"'
                ),
                'runner ALL=(root) NOPASSWD: /opt/nest-ci/job-gate.sh ""',
            ],
        )
        hook = (KIT_CONTAINER / "job-started.sh").read_text()
        self.assertIn("sudo -n /opt/nest-ci/job-gate.sh && exit 0\n", hook)

    def test_the_credential_is_root_only_and_stays_on_the_host(self) -> None:
        setup = (RUNNER_KIT / "setup-runners.sh").read_text()
        self.assertIn('chmod 0400 "$credential_path"', setup)
        # Nothing a container gets mentions it or GitHub's API: not the mounted
        # scripts, not the image's build context. Root alone calls GitHub, on the host.
        for path in [*KIT_CONTAINER.iterdir(), *(RUNNER_KIT / "image").iterdir()]:
            text = path.read_text()
            for word in ("credential", "github_api", "api.github.com", "/etc/nest-ci-runner"):
                self.assertNotIn(word, text, path.name)
        args = self.container_args()
        self.assertNotIn("credential", " ".join(args))
        self.assertNotIn("/etc/nest-ci-runner", " ".join(args))
        # A container's only host paths: the read-only kit and its own FIFO. Its inner
        # Docker daemon runs inside it, so `docker run -v /:/x` there mounts the
        # container's files, not the host's.
        mounts = [args[i + 1] for i, arg in enumerate(args) if arg in ("--mount", "--volume", "-v")]
        self.assertEqual(len(mounts), 2, mounts)
        self.assertEqual(
            mounts[0], "type=bind,source=/opt/nest-ci-runner/container,target=/opt/nest-ci,readonly"
        )
        self.assertRegex(mounts[1], r"^type=bind,source=\S+/2/verdict,target=/opt/nest-ci-verdict$")
        self.assertNotIn("/var/run/docker.sock", " ".join(args))
        # The registration reaches the container only through --env-file, which root
        # deletes once the container exists (HostGateTest).
        self.assertRegex(" ".join(args), r"--env-file \S+/2/env ")

    def test_ci_images_are_pinned_by_digest(self) -> None:
        workflow = (WORKFLOWS / "tests.yml").read_text()
        images = re.findall(
            r"(?<![/@])\b(?:postgres|envoyproxy/envoy|prom/prometheus):(?!postgres@)[\w.-]+(?:@sha256:[0-9a-f]+)?",
            workflow,
        )
        self.assertEqual(len(images), 4, images)
        for image in images:
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$", image)


@unittest.skipUnless(
    all(shutil.which(c) for c in ("bash", "true", "grep")), "needs bash, true and grep"
)
class RunnerImageToolsTest(unittest.TestCase):
    """The image's check fails by name when a command or locale is missing (#478)."""

    CHECK = RUNNER_KIT / "image" / "check-tools.sh"
    PG_BIN = "/usr/lib/postgresql/17/bin"

    def check(self, without: str = "", locales: str = "C.utf8\nen_US.utf8") -> str:
        """Run the check against stand-ins for every listed command but `without`."""
        script = self.CHECK.read_text()
        [listed] = re.findall(r"^commands=\((.*?)^\)", script, re.MULTILINE | re.DOTALL)
        names = re.sub(r"#.*", "", listed).split()
        with tempfile.TemporaryDirectory() as directory:
            for name in names:
                stand_in = Path(directory, Path(name).name)
                if name in (without, "locale") or stand_in.is_symlink():
                    continue
                real = shutil.which("grep" if name == "grep" else "true")
                assert real is not None
                stand_in.symlink_to(real)
            Path(directory, "locale").write_text(f"#!/bin/sh\nprintf '{locales}\\n'\n")
            Path(directory, "locale").chmod(0o755)
            # The PostgreSQL tools are listed by path: a copy looks for them among the
            # stand-ins, so the result doesn't depend on what this machine has.
            self.assertIn(self.PG_BIN, script)
            copy = Path(directory, "check-tools.sh")
            copy.write_text(script.replace(self.PG_BIN, directory))
            bash = shutil.which("bash")
            assert bash is not None
            result = subprocess.run(
                [bash, str(copy)],
                env={"PATH": directory},
                capture_output=True,
                text=True,
                check=False,
            )
        # The build stops on the exit status: 1 exactly when something is named.
        expected = 1 if "nest-ci image: missing" in result.stderr else 0
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stderr

    def test_a_complete_image_passes(self) -> None:
        self.assertEqual(self.check(), "")

    def test_a_missing_command_fails_by_name(self) -> None:
        self.assertEqual(
            self.check(without="ssh-keygen"), "nest-ci image: missing command: ssh-keygen\n"
        )

    def test_a_missing_locale_fails_by_name(self) -> None:
        self.assertEqual(
            self.check(locales="C.utf8"), "nest-ci image: missing locale: en_US.UTF-8\n"
        )

    def test_the_image_runs_the_check_and_shares_the_shellcheck(self) -> None:
        # One instruction a line, comments dropped.
        dockerfile = (RUNNER_KIT / "image" / "Dockerfile").read_text()
        dockerfile = re.sub(r"(?m)^\s*#.*\n", "", dockerfile).replace("\\\n", " ")
        self.assertRegex(dockerfile, r"(?m)^RUN /tmp/install-shellcheck\.sh /usr/local/bin ")
        installs = re.findall(r"apt-get install ([^&\n]*)", dockerfile)
        self.assertTrue(installs)
        self.assertNotIn("shellcheck", " ".join(installs).split())
        # Run, not only copied in, and as the job's user.
        self.assertRegex(
            dockerfile,
            r"(?m)^RUN setpriv --reuid=runner [^&|;\n]* /usr/local/lib/nest-ci/check-tools\.sh$",
        )
        [step] = [
            step
            for step in load("tests.yml")["jobs"]["test"]["steps"]
            if "install-shellcheck.sh" in step.get("run", "")
        ]
        self.assertEqual(
            step["run"],
            'sudo bash "$GITHUB_WORKSPACE/scripts/ci-runner/image/install-shellcheck.sh"'
            " /usr/local/bin",
        )
        self.assertNotIn("if", step)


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
            # --norc: the same checks wherever it runs, whatever .shellcheckrc is around.
            ["shellcheck", "--norc", "-x", "--source-path=SCRIPTDIR", *map(str, self.scripts())],
            check=True,
        )


if __name__ == "__main__":
    unittest.main()
