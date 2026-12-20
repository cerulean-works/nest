"""
The Release workflow (`.github/workflows/release.yml`) and its publish checks
(`scripts/release/release_checks.py`), as `docs/source/releasing.md` describes them.

`prepare` pushes a branch and opens its pull request; `publish` runs only by hand, for one exact commit that
is the head of main, after every required workflow succeeded on it, and only its
`pypi` environment job can upload. These tests read the workflow as text (no YAML
parser is a dependency) and run the checks' logic on recorded API shapes.
"""

import importlib.util
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = WORKFLOWS / "release.yml"
RELEASING = ROOT / "docs" / "source" / "releasing.md"

CHECKS = ROOT / "scripts" / "release" / "release_checks.py"
# The Controller image runs the tests without the repository's workflows and scripts.
requires_repository = unittest.skipUnless(
    RELEASE.is_file() and RELEASING.is_file() and CHECKS.is_file(),
    "requires the repository's workflows, docs and release scripts",
)


def load_checks():
    spec = importlib.util.spec_from_file_location("release_checks", CHECKS)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checks: Any = load_checks() if CHECKS.is_file() else None

SHA = "0123456789abcdef0123456789abcdef01234567"


def block(text: str, key: str, indent: int) -> str:
    """The lines under `key:` at `indent` spaces, up to the next key at that indent."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line == f"{' ' * indent}{key}:")
    body = []
    for line in lines[start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return "\n".join(body)


def keys(text: str, indent: int) -> list[str]:
    return re.findall(rf"^ {{{indent}}}([\w-]+):", text, re.MULTILINE)


def jobs() -> dict[str, str]:
    text = block(RELEASE.read_text(), "jobs", 0)
    return {name: block(text, name, 2) for name in keys(text, 2)}


def runs_on_push_to_main(text: str) -> bool:
    push = re.search(r"^  push:\n((?:    .*\n|\n)*)", block(text, "on", 0) + "\n", re.MULTILINE)
    if not push:
        return False
    branches = re.search(r"branches: \[([^\]]*)\]", push.group(1))
    return bool(branches) and "main" in [b.strip() for b in branches.group(1).split(",")]


def run(name: str, **fields) -> dict:
    return {
        "id": 1,
        "name": name,
        "head_sha": SHA,
        "event": "push",
        "head_branch": "main",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-15T00:00:00Z",
    } | fields


def all_passed() -> list[dict]:
    return [run(name, id=i) for i, name in enumerate(checks.REQUIRED_WORKFLOWS)]


@requires_repository
class RequiredWorkflowsTests(unittest.TestCase):
    def test_every_workflow_that_runs_on_a_push_to_main_is_required(self):
        names = {}
        for path in sorted(WORKFLOWS.glob("*.yml")):
            text = path.read_text()
            if path != RELEASE and runs_on_push_to_main(text):
                (name,) = re.findall(r"^name: (.+)$", text, re.MULTILINE)
                names[name.strip()] = path.name
        self.assertTrue(names)
        self.assertEqual(set(checks.REQUIRED_WORKFLOWS), set(names), names)

    def test_all_successful_runs_allow_publishing(self):
        self.assertEqual(checks.required_run_problems(all_passed(), SHA), [])

    def test_a_missing_workflow_blocks(self):
        runs = [r for r in all_passed() if r["name"] != "Docs"]
        (problem,) = checks.required_run_problems(runs, SHA)
        self.assertIn("Docs: no run", problem)

    def test_skipped_neutral_failed_and_cancelled_runs_block(self):
        for conclusion in ("skipped", "neutral", "failure", "cancelled", "timed_out", None):
            with self.subTest(conclusion=conclusion):
                runs = [
                    r | {"conclusion": conclusion} if r["name"] == "Tests" else r
                    for r in all_passed()
                ]
                (problem,) = checks.required_run_problems(runs, SHA)
                self.assertIn("Tests:", problem)

    def test_an_unfinished_run_blocks(self):
        runs = [
            r | {"status": "in_progress", "conclusion": None} if r["name"] == "Console" else r
            for r in all_passed()
        ]
        (problem,) = checks.required_run_problems(runs, SHA)
        self.assertIn("in_progress", problem)

    def test_only_a_push_of_the_exact_commit_to_main_counts(self):
        for field, value in (
            ("head_sha", "f" * 40),
            ("event", "pull_request"),
            ("head_branch", "release-prep/v0.1.0a7"),
            ("event", "workflow_dispatch"),
        ):
            with self.subTest(field=field, value=value):
                runs = [r | {field: value} if r["name"] == "Tests" else r for r in all_passed()]
                (problem,) = checks.required_run_problems(runs, SHA)
                self.assertIn("Tests: no run", problem)

    def test_a_successful_run_rerun_since_counts_as_its_new_attempt(self):
        # A re-run keeps the run's ID and created_at; its status is the new attempt's.
        for status, conclusion in (("in_progress", None), ("completed", "failure")):
            with self.subTest(status=status, conclusion=conclusion):
                runs = [
                    r | {"status": status, "conclusion": conclusion, "run_attempt": 2}
                    if r["name"] == "Tests"
                    else r
                    for r in all_passed()
                ]
                (problem,) = checks.required_run_problems(runs, SHA)
                self.assertIn("Tests:", problem)

    def test_the_newest_run_of_a_workflow_decides(self):
        old_pass = run("Tests", id=1, created_at="2026-12-15T00:00:00Z")
        new_fail = run("Tests", id=2, created_at="2026-12-15T01:00:00Z", conclusion="failure")
        others = [r for r in all_passed() if r["name"] != "Tests"]
        (problem,) = checks.required_run_problems([old_pass, new_fail, *others], SHA)
        self.assertIn("run 2 concluded failure", problem)
        new_pass = run("Tests", id=3, created_at="2026-12-15T02:00:00Z")
        self.assertEqual(checks.required_run_problems([new_fail, new_pass, *others], SHA), [])


def tag_run(workflow: str, **fields) -> dict:
    return {
        "id": 10,
        "path": f".github/workflows/{workflow}",
        "head_branch": "v1.0",
        "head_sha": SHA,
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-15T00:00:00Z",
    } | fields


@requires_repository
class TagWorkflowTests(unittest.TestCase):
    def state(self, runs: list[dict]) -> tuple[str, int]:
        return checks.tag_workflow_state(runs, "docs.yml", "v1.0", SHA)

    def test_no_run_on_the_tag_is_missing(self):
        self.assertEqual(self.state([]), ("missing", 0))
        # Runs of the commit on main, of another workflow or of another tag don't count.
        for field, value in (
            ("head_branch", "main"),
            ("path", ".github/workflows/tests.yml"),
            ("head_sha", "f" * 40),
            ("event", "pull_request"),
        ):
            with self.subTest(field=field):
                self.assertEqual(
                    self.state([tag_run("docs.yml", **{field: value})]), ("missing", 0)
                )

    def test_the_newest_run_decides(self):
        failed = tag_run("docs.yml", id=1, conclusion="failure")
        self.assertEqual(self.state([failed]), ("failed", 1))
        running = tag_run(
            "docs.yml", id=2, created_at="2026-12-15T01:00:00Z", status="queued", conclusion=None
        )
        self.assertEqual(self.state([failed, running]), ("running", 2))
        passed = tag_run("docs.yml", id=3, created_at="2026-12-15T02:00:00Z")
        self.assertEqual(self.state([failed, running, passed]), ("success", 3))

    def test_a_pushed_tag_and_a_ref_qualified_path_count(self):
        run = tag_run("docs.yml", event="push", path=".github/workflows/docs.yml@refs/tags/v1.0")
        self.assertEqual(self.state([run]), ("success", 10))

    def test_skipped_or_cancelled_is_not_success(self):
        for conclusion in ("skipped", "cancelled", "neutral", "timed_out"):
            with self.subTest(conclusion=conclusion):
                run = tag_run("docs.yml", conclusion=conclusion)
                self.assertEqual(self.state([run])[0], "failed")


WHEEL, SDIST = "cerulean_nest-1.0-py3-none-any.whl", "cerulean_nest-1.0.tar.gz"


@requires_repository
class PyPIPlanTests(unittest.TestCase):
    LOCAL: ClassVar[dict[str, str]] = {WHEEL: "a" * 64, SDIST: "b" * 64}

    def pypi(self, **digests: str) -> dict:
        return {
            "urls": [
                {"filename": name, "digests": {"sha256": digest}}
                for name, digest in digests.items()
            ]
        }

    def test_a_new_release_uploads_every_file(self):
        self.assertEqual(checks.pypi_plan(self.LOCAL, None), (sorted(self.LOCAL), []))

    def test_files_pypi_has_with_the_same_sha256_are_skipped(self):
        pypi = self.pypi(**{WHEEL: self.LOCAL[WHEEL].upper()})
        self.assertEqual(checks.pypi_plan(self.LOCAL, pypi), ([SDIST], []))
        everything = self.pypi(**self.LOCAL)
        self.assertEqual(checks.pypi_plan(self.LOCAL, everything), ([], []))

    def test_a_file_pypi_has_with_another_sha256_fails(self):
        _, problems = checks.pypi_plan(self.LOCAL, self.pypi(**{WHEEL: "c" * 64}))
        (problem,) = problems
        self.assertIn(WHEEL, problem)

    def test_the_command_prints_nothing_to_upload_on_a_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            (dist / "SHA256SUMS").write_text("".join(f"{d}  {n}\n" for n, d in self.LOCAL.items()))
            (dist / "pypi.json").write_text(
                '{"urls": [{"filename": "cerulean_nest-1.0.tar.gz", "digests": {"sha256": "%s"}}]}'
                % ("c" * 64)
            )
            self.assertEqual(checks.main(["pypi-plan", tmp, str(dist / "pypi.json")]), 1)
            (dist / "empty.json").write_text("")
            self.assertEqual(checks.main(["pypi-plan", tmp, str(dist / "empty.json")]), 0)

    def test_the_release_records_every_digest(self):
        section = checks.digests_section(self.LOCAL)
        for name, digest in self.LOCAL.items():
            self.assertIn(f"| `{name}` | `{digest}` |", section)


@requires_repository
class WorkflowTests(unittest.TestCase):
    def test_every_action_in_every_workflow_is_pinned_to_a_commit_sha(self):
        """A branch or floating tag is mutable: only a local path or a full SHA may run."""
        pinned = re.compile(r"^[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}$")
        unpinned = []
        for path in sorted(WORKFLOWS.glob("*.y*ml")):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                match = re.match(r"^\s*(?:-\s+)?uses:\s*(\S+)", line)
                if not match:
                    continue
                ref = match.group(1).strip("\"'")
                if not (ref.startswith("./") or pinned.match(ref)):
                    unpinned.append(f"{path.name}:{number}: {ref}")
        self.assertEqual(unpinned, [])

    def test_it_runs_only_by_hand(self):
        self.assertEqual(keys(block(RELEASE.read_text(), "on", 0), 2), ["workflow_dispatch"])

    def test_prepare_pushes_a_release_branch_and_opens_its_pull_request(self):
        prepare = jobs()["prepare"]
        self.assertIn("if: inputs.action == 'prepare'", prepare)
        self.assertEqual(
            block(prepare, "permissions", 4).split(),
            ["contents:", "write", "pull-requests:", "write"],
        )
        (push,) = re.findall(r"git push .*", prepare)
        self.assertIn('"HEAD:refs/heads/$branch"', push)
        self.assertIn('branch="release-prep/v$NEXT"', prepare)
        (create,) = re.findall(r"gh pr create .*", prepare)
        self.assertIn('--base main --head "$branch"', create)

    def test_the_prepare_branch_prefix_does_not_collide_with_a_long_lived_branch(self):
        (prefix,) = re.findall(r'branch="([^"$]*)\$NEXT"', jobs()["prepare"])
        first = prefix.split("/")[0]
        self.assertIn("/", prefix)
        self.assertNotIn(first, {"main", "dev", "release"})

    def test_only_prepare_can_open_a_pull_request_and_none_can_approve_or_merge(self):
        text = RELEASE.read_text()
        holders = [name for name, job in jobs().items() if "pull-requests:" in job]
        self.assertEqual(holders, ["prepare"])
        self.assertEqual(re.findall(r"gh pr (\w+)", text), ["create"])

    def test_publish_starts_with_the_checks_of_the_exact_commit(self):
        verify = jobs()["verify"]
        self.assertIn("if: inputs.action == 'publish'", verify)
        self.assertIn("refs/heads/main", verify)
        self.assertIn('"$GITHUB_SHA" != "$SHA"', verify)
        self.assertIn('[ "$head" != "$SHA" ]', verify)
        self.assertIn('[ "$current" != "$VERSION" ]', verify)
        self.assertIn('required-runs "$SHA"', verify)
        self.assertIn("A tag is never moved", verify)

    def test_only_the_pypi_environment_job_can_upload(self):
        uploaders = [name for name, job in jobs().items() if "id-token: write" in job]
        self.assertEqual(uploaders, ["pypi"])
        pypi = jobs()["pypi"]
        self.assertRegex(pypi, r"environment:\n\s+name: pypi\n")
        self.assertIn("needs: [verify, build, check]", pypi)
        # The tag comes before the upload, and is created, never moved.
        self.assertLess(pypi.index("name: Tag the commit"), pypi.index("name: Publish"))
        self.assertIn("git/refs", pypi)
        self.assertNotIn("force", pypi)
        self.assertIn("pypi-plan", pypi)

    def test_the_approval_boundary_rechecks_main_and_the_required_workflows(self):
        pypi = jobs()["pypi"]
        self.assertIn("actions: read", pypi)
        tag = pypi.index("name: Tag the commit")
        self.assertLess(pypi.index('[ "$head" != "$SHA" ]'), tag)
        self.assertLess(pypi.index('required-runs "$SHA"'), tag)

    def test_the_github_release_comes_after_pypi(self):
        release = jobs()["github-release"]
        self.assertIn("needs: [verify, pypi]", release)
        self.assertIn("--verify-tag", release)
        self.assertIn('"$CHECKS" digests dist', release)
        # The tag's workflows are not started here, where an existing release would
        # skip them.
        self.assertNotIn("gh workflow run", release)

    def test_every_attempt_reconciles_and_waits_for_the_tag_workflows(self):
        job = jobs()["tag-workflows"]
        self.assertIn("needs: [verify, github-release]", job)
        self.assertNotIn("if:", job.split("steps:", 1)[0])
        self.assertIn("tag-workflow", job)
        self.assertIn('gh workflow run "$workflow" --ref "$tag"', job)
        # Fails visibly when a run it started fails, and only stops once all succeeded.
        self.assertIn("exit 1", job)
        self.assertIn('if [ "$waiting" -eq 0 ]; then', job)
        self.assertEqual(
            block(job, "permissions", 4).split(), ["contents:", "read", "actions:", "write"]
        )

    def test_builds_check_out_the_exact_commit(self):
        for name in ("build", "pypi", "github-release"):
            with self.subTest(job=name):
                self.assertIn("ref: ${{ needs.verify.outputs.sha }}", jobs()[name])

    def test_nothing_moves_or_deletes_a_tag(self):
        text = RELEASE.read_text()
        for forbidden in ("git tag -f", "--force", "git push --delete", "-X DELETE", "PATCH"):
            self.assertNotIn(forbidden, text)


@requires_repository
class DocsTests(unittest.TestCase):
    def test_releasing_names_the_required_workflows(self):
        section = RELEASING.read_text().split("## The Release workflow", 1)[1]
        for name in checks.REQUIRED_WORKFLOWS:
            self.assertIn(f"`{name}`", section)

    def test_releasing_leaves_the_environment_and_publisher_to_the_maintainer(self):
        section = RELEASING.read_text().split("## The Release workflow", 1)[1]
        self.assertIn("Set up by the maintainer", section)
        self.assertIn("does not\ncreate, change or check these settings", section)
        self.assertIn("no ruleset bypass", section)
        self.assertIn("Merging it publishes nothing", section)


if __name__ == "__main__":
    unittest.main()
