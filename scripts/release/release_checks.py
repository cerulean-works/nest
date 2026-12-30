"""
The publish checks of the Release workflow (`.github/workflows/release.yml`).

Standard library only: the workflow runs it with `uv run --no-project`, including in
the job that holds the PyPI upload token, so it installs nothing.

    release_checks.py required-runs <sha> <runs.json>
        Fails unless every workflow in `REQUIRED_WORKFLOWS` has a run for the push of
        `<sha>` to main whose conclusion is `success`. `<runs.json>` is the
        `workflow_runs` list of `GET /repos/{repo}/actions/runs?head_sha=<sha>`.

    release_checks.py pypi-plan <dist dir> <pypi.json>
        Prints the files of `<dist dir>/SHA256SUMS` that PyPI does not have yet, one
        per line. A file PyPI already has is skipped if its sha256 matches and fails
        the run if it does not. `<pypi.json>` is PyPI's JSON for the release
        (`/pypi/<project>/<version>/json`), or an empty file if PyPI has no such
        release yet.

    release_checks.py tag-workflow <workflow file> <tag> <sha> <runs.json>
        Prints the state of the newest run of `<workflow file>` (e.g. docs.yml) on the
        tag `<tag>` at `<sha>`, then its run ID: `success`, `running`, `failed` or
        `missing` (no run, ID 0).

    release_checks.py digests <dist dir>
        Prints the Markdown section that records the files' sha256 digests in the
        GitHub Release.
"""

import json
import sys
from pathlib import Path

REQUIRED_WORKFLOWS = (
    "Tests",
    "Windows locks",
    "Code Quality",
    "Console",
    "Docs",
    "Controller container",
    "Deployment smokes",
    "HPC runtime image",
    "Deploy images",
)
"""The `name:` of every workflow that must have passed on the commit to publish it.
Every workflow that runs on a push to main is listed (tests/test_release_workflow.py
checks this); a missing, unfinished, skipped, neutral or failed run blocks publishing."""

BRANCH = "main"


def required_run_problems(runs: list[dict], sha: str, required=REQUIRED_WORKFLOWS) -> list[str]:
    """Why the runs on `sha` do not allow publishing it; empty if they do."""
    problems = []
    for name in required:
        mine = [
            run
            for run in runs
            if run.get("name") == name
            and run.get("head_sha") == sha
            and run.get("event") == "push"
            and run.get("head_branch") == BRANCH
        ]
        if not mine:
            problems.append(f"{name}: no run for the push of {sha} to {BRANCH}")
            continue
        # The newest run (and, within it, its newest attempt) is the one that counts.
        run = max(mine, key=lambda r: (r.get("created_at") or "", r.get("id") or 0))
        status, conclusion = run.get("status"), run.get("conclusion")
        if status != "completed":
            problems.append(f"{name}: run {run.get('id')} is {status}")
        elif conclusion != "success":
            problems.append(f"{name}: run {run.get('id')} concluded {conclusion}")
    return problems


def tag_workflow_state(runs: list[dict], workflow: str, tag: str, sha: str) -> tuple[str, int]:
    """The newest run of `workflow` (a file in .github/workflows) on `tag` at `sha`:
    (`success` | `running` | `failed` | `missing`, its ID or 0)."""
    mine = [
        run
        for run in runs
        if (run.get("path") or "").split("@", 1)[0] == f".github/workflows/{workflow}"
        and run.get("head_branch") == tag
        and run.get("head_sha") == sha
        and run.get("event") in ("push", "workflow_dispatch")
    ]
    if not mine:
        return "missing", 0
    run = max(mine, key=lambda r: (r.get("created_at") or "", r.get("id") or 0))
    if run.get("status") != "completed":
        return "running", run["id"]
    return ("success" if run.get("conclusion") == "success" else "failed"), run["id"]


def read_sums(dist: Path) -> dict[str, str]:
    """`SHA256SUMS`, as file name -> sha256."""
    sums = {}
    for line in (dist / "SHA256SUMS").read_text().splitlines():
        if line.strip():
            digest, name = line.split(maxsplit=1)
            sums[name.lstrip("*")] = digest.lower()
    return sums


def pypi_plan(local: dict[str, str], pypi: dict | None) -> tuple[list[str], list[str]]:
    """(files to upload, problems). A file PyPI has must have the same sha256."""
    published = {
        file["filename"]: file["digests"]["sha256"].lower() for file in (pypi or {}).get("urls", [])
    }
    upload, problems = [], []
    for name, digest in sorted(local.items()):
        if name not in published:
            upload.append(name)
        elif published[name] != digest:
            problems.append(f"{name}: PyPI has sha256 {published[name]}, this build {digest}")
    return upload, problems


def digests_section(local: dict[str, str]) -> str:
    rows = "\n".join(f"| `{name}` | `{digest}` |" for name, digest in sorted(local.items()))
    return (
        "## Files\n\n"
        "The sha256 digests of the files published to PyPI and attached here "
        "(also in `SHA256SUMS`):\n\n"
        f"| File | sha256 |\n| --- | --- |\n{rows}\n"
    )


def main(argv: list[str]) -> int:
    match argv:
        case ["required-runs", sha, runs_file]:
            runs = json.loads(Path(runs_file).read_text())
            problems = required_run_problems(runs, sha)
            for name in REQUIRED_WORKFLOWS:
                print(f"required: {name}")
        case ["pypi-plan", dist, pypi_file]:
            text = Path(pypi_file).read_text().strip()
            local = {n: d for n, d in read_sums(Path(dist)).items() if n != "SHA256SUMS"}
            upload, problems = pypi_plan(local, json.loads(text) if text else None)
            if not problems:
                print("\n".join(upload))
        case ["tag-workflow", workflow, tag, sha, runs_file]:
            state, run_id = tag_workflow_state(
                json.loads(Path(runs_file).read_text()), workflow, tag, sha
            )
            print(state, run_id)
            return 0
        case ["digests", dist]:
            print(digests_section(read_sums(Path(dist))))
            return 0
        case _:
            print(__doc__, file=sys.stderr)
            return 2
    for problem in problems:
        print(f"::error::{problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
