"""The self-hosted CI routing of .github/workflows/ci-route.yml (#463): fork heads,
untrusted events and publishing jobs never get the self-hosted labels, and the jobs
that do run there cannot collide with another run on the same host."""

import getpass
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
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


def hook_kit(
    tmp: Path,
    repository: str | None = f"{REPOSITORY}\n{REPOSITORY_ID}\n",
    job_user: str | None = None,
    kill_wait: str = "0",
) -> Path:
    """The job check as a runner container has it: in a read-only directory with the
    `repository` file, and the FIFO to root next to that directory."""
    kit = tmp / "nest-ci"
    kit.mkdir()
    shutil.copy(KIT_CONTAINER / "job-started.sh", kit / "job-started.sh")
    if repository is not None:
        (kit / "repository").write_text(repository)
    if job_user is not None:
        (kit / "job-user").write_text(job_user + "\n")
    (kit / "kill-wait-seconds").write_text(kill_wait + "\n")
    (tmp / "nest-ci-verdict").touch()
    return kit / "job-started.sh"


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


def run_hook(
    payload: dict | str | None,
    repository: str | None = f"{REPOSITORY}\n{REPOSITORY_ID}\n",
    **env: str,
) -> tuple[subprocess.CompletedProcess, str]:
    """Runs job-started.sh as the runner would, in a session of its own, as the job's
    user; returns its result and what it sent root through the FIFO. A refused job
    never returns: the check kills itself (SIGKILL, status 137)."""
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        hook = hook_kit(tmp, repository, job_user=getpass.getuser())
        result = subprocess.run(
            ["setsid", "--wait", "bash", str(hook)],
            env=hook_env(tmp, payload, env),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        return result, (tmp / "nest-ci-verdict").read_text()


@unittest.skipUnless(
    all(shutil.which(c) for c in ("bash", "jq", "setsid", "pkill", "ps")),
    "needs bash, jq, setsid, pkill and ps",
)
class JobStartedHookTest(unittest.TestCase):
    """The pool's own check of every job (scripts/ci-runner/container/job-started.sh,
    root-owned on the host and mounted read-only into each runner container). A pull
    request runs its merge commit's workflows, so a fork can rewrite them to ask for
    the pool's labels; this check, not the route job, is what refuses it."""

    def accepted(self, payload, repository=f"{REPOSITORY}\n{REPOSITORY_ID}\n", **env) -> bool:
        result, verdict = run_hook(payload, repository, **env)
        if result.returncode:
            # A refusal never returns: it tells root to kill the container, and is
            # killed.
            self.assertIn(result.returncode, (-9, 137), result.stderr)
            self.assertIn("::error::The nest-ci runner pool refuses this job", result.stdout)
            self.assertEqual(verdict, "x")
        else:
            self.assertEqual(verdict, "")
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


@unittest.skipUnless(
    all(shutil.which(c) for c in ("bash", "jq", "setsid", "pkill", "ps")),
    "needs bash, jq, setsid, pkill and ps",
)
class RefusedJobIsKilledTest(unittest.TestCase):
    """A hook that returns, even failing, lets the runner run `if: always()` and
    `if: failure()` steps, so a refused job's check never returns: it asks root to kill
    the container and blocks, and kills its own user's processes if root hasn't within
    a moment. The runner is simulated by a session that runs the check and then, at
    once, the job's steps. (In the container the check kills every process of its
    user; that runs only from the container's /opt/nest-ci mount, so here the check
    kills its own session. ContainerFallbackTest runs the container's kill in a
    disposable container.)"""

    # What a runner session does: the job check, then the job's steps, which a
    # fork's workflow marks `if: always()` and `if: failure()`.
    SESSION = r"""
echo $$ > "$WORK/session"
if [ "${CLEAR_ENV:-no}" = yes ]; then env -i /bin/bash "$HOOK" || true; else bash "$HOOK" || true; fi
echo "if: always()" >> "$WORK/sentinel"
echo "if: failure()" >> "$WORK/sentinel"
"""

    def run_job(
        self, payload: dict, job_user: str | None, kill_wait: str = "0", clear_env: str = "no"
    ) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            hook = hook_kit(tmp, job_user=job_user, kill_wait=kill_wait)
            fifo = tmp / "run" / "2" / "verdict"
            fifo.parent.mkdir(parents=True)
            os.mkfifo(fifo, 0o602)
            # The container's view of the FIFO.
            (tmp / "nest-ci-verdict").unlink()
            (tmp / "nest-ci-verdict").symlink_to(fifo)
            (tmp / "session.sh").write_text(self.SESSION)
            (tmp / "log").touch()
            (tmp / "conf").mkdir()
            (tmp / "conf" / "image").write_text("sha256:" + "a" * 64 + "\n")
            # `docker run` starts the simulated runner in a session of its own;
            # `docker kill` kills that session, as removing the container would.
            stubs = r"""
docker() {
    printf '%s\n' "docker $1" >> "$LOG"
    case $1 in
    run) setsid --wait bash "$WORK/session.sh" ;;
    kill) pkill -KILL -s "$(cat "$WORK/session")" ;;
    esac
}
"""
            script = (
                f". {RUNNER_KIT / 'lib.sh'}\n{stubs}\n"
                f"CONF_DIR={tmp}/conf image_path={tmp}/conf/image RUN_DIR={tmp}/run\n"
                f"REPOSITORY={REPOSITORY} CPUS_PER_RUNNER=1 MEMORY_GB_PER_RUNNER=1 "
                "PIDS_PER_RUNNER=100 REGISTRY_MIRROR=\n"
                'status=0; run_runner 2 || status=$?; echo "status=$status"\n'
            )
            env = hook_env(tmp, payload, {})
            env |= {
                "LOG": str(tmp / "log"),
                "WORK": str(tmp),
                "HOOK": str(hook),
                "CLEAR_ENV": clear_env,
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_REF": "refs/pull/7/merge",
            }
            result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            found = re.search(r"status=(\d+)", result.stdout)
            assert found is not None, result.stdout
            sentinel = tmp / "sentinel"
            return (
                int(found.group(1)),
                sentinel.read_text() if sentinel.exists() else "",
                (tmp / "log").read_text(),
            )

    def test_no_step_of_a_refused_job_runs(self) -> None:
        fork = pull_request("someone/nest", False, head_id=REPOSITORY_ID + 1)
        me = getpass.getuser()
        for job_user, kill_wait, clear_env in (
            # Root kills it while the check blocks.
            (None, "30", "no"),
            # Root doesn't: the check kills its own user's processes.
            (me, "0", "no"),
            # Either way with the check's environment cleared: no GITHUB_* at all.
            (None, "30", "yes"),
            (me, "0", "yes"),
        ):
            with self.subTest(job_user=job_user, kill_wait=kill_wait, clear_env=clear_env):
                status, sentinel, log = self.run_job(fork, job_user, kill_wait, clear_env)
                # No marker of a next step, ever.
                self.assertEqual(sentinel, "")
                self.assertNotEqual(status, 0)
                self.assertIn("docker kill", log)

    def test_a_refused_check_never_returns(self) -> None:
        # Neither root nor its own kill acts (no reader, no job user): it blocks.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            hook = hook_kit(tmp)
            process = subprocess.Popen(
                ["setsid", "bash", str(hook)],
                env=hook_env(
                    tmp,
                    payload_for("push", "refs/heads/feature"),
                    {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/feature"},
                ),
                stdout=subprocess.DEVNULL,
            )
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    process.wait(timeout=3)
                self.assertEqual((tmp / "nest-ci-verdict").read_text(), "x")
            finally:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()

    def test_an_accepted_job_runs_its_steps_and_is_not_killed(self) -> None:
        status, sentinel, log = self.run_job(
            pull_request(REPOSITORY, False), job_user=getpass.getuser()
        )
        self.assertEqual(sentinel, "if: always()\nif: failure()\n")
        self.assertEqual(status, 0)
        self.assertNotIn("docker kill", log)

    def test_a_check_that_does_not_finish_kills_too(self) -> None:
        # Interrupted before its verdict (here while it waits for its setting), the
        # check kills as a refusal does: every exit but an acceptance kills.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            hook = hook_kit(tmp, repository=None, job_user=getpass.getuser())
            os.mkfifo(hook.parent / "repository")
            (tmp / "session.sh").write_text(
                f'bash "{hook}" & echo $! > "{tmp}/hook"; wait\n'
                f'echo "if: always()" >> "{tmp}/sentinel"\n'
            )
            process = subprocess.Popen(
                ["setsid", "--wait", "bash", str(tmp / "session.sh")],
                env=hook_env(tmp, payload_for("push", "refs/heads/dev"), {}),
            )
            for _ in range(50):
                if (tmp / "hook").exists() and (tmp / "hook").read_text().strip():
                    break
                time.sleep(0.1)
            time.sleep(0.3)
            os.kill(int((tmp / "hook").read_text()), signal.SIGTERM)
            process.wait(timeout=30)
            self.assertEqual((tmp / "nest-ci-verdict").read_text(), "x")
            self.assertFalse((tmp / "sentinel").exists())

    def test_the_kill_needs_no_environment_and_covers_the_whole_container(self) -> None:
        hook = (KIT_CONTAINER / "job-started.sh").read_text()
        self.assertNotIn("NEST_CI_SESSION", hook)
        self.assertIn("trap '[ \"$verdict\" = accepted ] || kill_job' EXIT", hook)
        kill = hook[hook.index("kill_own_processes() {") : hook.index("trap '[ ")]
        # Root is told first, since the kill takes the check with it; then the check
        # blocks, and never returns.
        self.assertLess(kill.index("-verdict"), kill.index("kill_own_processes\n"))
        self.assertTrue(kill.rstrip().endswith("while :; do sleep 3600; done\n}"))
        self.assertIn('if [ "$here" = /opt/nest-ci ]; then\n        # In the container', kill)
        self.assertEqual(hook.count("verdict=accepted"), 1)
        self.assertTrue(
            hook.rstrip().endswith('echo "nest-ci runner pool: accepted $event on $ref"')
        )
        setup = (RUNNER_KIT / "setup-runners.sh").read_text()
        self.assertIn("printf 'runner\\n' > \"$INSTALL_DIR/container/job-user\"", setup)

    def test_stopping_the_unit_lets_the_running_job_finish(self) -> None:
        # systemd's stop signal reaches the orchestrator and its watcher; that is no
        # lost signal, so the container is not killed.
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            fifo = tmp / "run" / "2" / "verdict"
            fifo.parent.mkdir(parents=True)
            os.mkfifo(fifo, 0o602)
            (tmp / "conf").mkdir()
            (tmp / "conf" / "image").write_text("sha256:" + "a" * 64 + "\n")
            (tmp / "log").touch()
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


DOCKER_REQUIRED = os.environ.get("NEST_TEST_DOCKER_REQUIRED", "").strip() == "1"


def docker_works() -> bool:
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(["docker", "info"], capture_output=True, check=False, timeout=60)
    return result.returncode == 0


class ContainerFallbackTest(unittest.TestCase):
    """The check's local fallback as it runs in a runner container: from the
    /opt/nest-ci mount, as the job's unprivileged user, with no root watcher on the
    FIFO. It must kill every process of that user, the simulated runner included, so
    no later step runs. It runs in a disposable container with its own user and PID
    namespace, never as the test's own user."""

    # The runner stand-in: a background process of the job's user, the check, then
    # the job's next steps at once.
    JOB = r"""
sleep 300 &
if [ "$1" = cleared ]; then env -i /bin/bash /opt/nest-ci/job-started.sh || true
else GITHUB_REPOSITORY=someone/nest GITHUB_REPOSITORY_ID=1 bash /opt/nest-ci/job-started.sh || true
fi
echo "if: always()" >> /out/sentinel
echo "if: failure()" >> /out/sentinel
"""

    def setUp(self) -> None:
        if not docker_works():
            if DOCKER_REQUIRED:
                self.fail("NEST_TEST_DOCKER_REQUIRED=1 but Docker is not usable")
            self.skipTest("needs a usable Docker daemon")
        dockerfile = (RUNNER_KIT / "image" / "Dockerfile").read_text()
        found = re.search(r"^ARG BASE_IMAGE=(\S+@sha256:[0-9a-f]{64})$", dockerfile, re.MULTILINE)
        assert found is not None
        self.image = found.group(1)

    def test_the_fallback_kills_every_process_of_the_job_user(self) -> None:
        for environment in ("cleared", "refused"):
            with self.subTest(environment=environment), tempfile.TemporaryDirectory() as tmp_name:
                tmp = Path(tmp_name)
                # The base image's unprivileged user stands in for `runner`.
                hook_kit(tmp, job_user="ubuntu", kill_wait="0")
                (tmp / "nest-ci-verdict").chmod(0o666)
                out = tmp / "out"
                out.mkdir()
                out.chmod(0o777)
                (tmp / "job.sh").write_text(self.JOB)
                name = f"nest-ci-fallback-test-{os.getpid()}-{environment}"
                command = [
                    "docker", "run", "--rm", "--name", name, "--init",
                    "--network", "none", "--user", "ubuntu", "--pids-limit", "64",
                    "--volume", f"{tmp / 'nest-ci'}:/opt/nest-ci:ro",
                    "--volume", f"{tmp / 'nest-ci-verdict'}:/opt/nest-ci-verdict",
                    "--volume", f"{tmp / 'job.sh'}:/job.sh:ro",
                    "--volume", f"{out}:/out",
                    self.image, "bash", "/job.sh", environment,
                ]  # fmt: skip
                try:
                    result = subprocess.run(
                        command, capture_output=True, text=True, check=False, timeout=180
                    )
                except subprocess.TimeoutExpired:
                    subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
                    self.fail("the fallback did not end the job")
                self.assertIn(
                    "::error::The nest-ci runner pool refuses this job",
                    result.stdout,
                    result.stderr,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((tmp / "nest-ci-verdict").read_text(), "x")
                self.assertFalse((out / "sentinel").exists())


# Stand-ins for the commands lib.sh runs as root: each records its arguments.
STUBS = r"""
docker() {
    printf '%s\n' "docker $*" >> "$LOG"
    case $1 in network) [ "${STUB_NETWORK:-yes}" = yes ] ;; esac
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
# The test runs unprivileged; what root_dir checks is the mode and the link.
stat() { if [ "$2" = %u ]; then echo 0; else command stat "$@"; fi; }
nproc() { echo 64; }
"""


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
            for name in ("env", "runner-id", "verdict"):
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
            verdict = (run / "verdict").lstat()
            self.assertTrue(stat.S_ISFIFO(verdict.st_mode))
            self.assertEqual(verdict.st_mode & 0o777, 0o602)
            self.assertEqual(sorted(p.name for p in run.iterdir()), ["env", "runner-id", "verdict"])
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
            os.mkfifo(run / "verdict")
            result = self.run_lib(tmp, "stop_runner 2")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(run.iterdir()), [])
            self.assertEqual(
                (tmp / "log").read_text().splitlines(),
                [
                    "docker rm --force --volumes nest-ci-runner-2",
                    "github_api DELETE /orgs/cerulean-works/actions/runners/4242",
                ],
            )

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
        # The routed jobs need no sudo. The boundary is the container, whose root is an
        # unprivileged user on the host, not the runner user inside it.
        code = "\n".join(line for line in dockerfile.splitlines() if not line.startswith("#"))
        self.assertNotRegex(code, r"\bsudo\b")

    def test_the_credential_is_root_only_and_stays_on_the_host(self) -> None:
        setup = (RUNNER_KIT / "setup-runners.sh").read_text()
        self.assertIn('chmod 0400 "$credential_path"', setup)
        for script in KIT_CONTAINER.iterdir():
            self.assertNotIn("credential", script.read_text(), script.name)
        self.assertNotIn("credential", " ".join(self.container_args()))

    def test_ci_images_are_pinned_by_digest(self) -> None:
        workflow = (WORKFLOWS / "tests.yml").read_text()
        images = re.findall(
            r"(?<![/@])\b(?:postgres|envoyproxy/envoy|prom/prometheus):(?!postgres@)[\w.-]+(?:@sha256:[0-9a-f]+)?",
            workflow,
        )
        self.assertEqual(len(images), 4, images)
        for image in images:
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$", image)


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
