"""TEMPORARY (#478): turn one workflow job's run steps into a shell script."""

import json
import pathlib
import shlex
import sys

import yaml

workflow, job_name, matrix_json, out = sys.argv[1:]
matrix = json.loads(matrix_json)
out = pathlib.Path(out)
out.mkdir(parents=True, exist_ok=True)
data = yaml.safe_load(pathlib.Path(workflow).read_text())
job = data["jobs"][job_name]

if matrix.get("group"):
    matrix = next(i for i in job["strategy"]["matrix"]["include"] if i["group"] == matrix["group"])


def expand(value):
    """The expressions these two jobs use, as shell text inside double quotes."""
    value = str(value)
    replacements = {
        "${{ matrix.python-version }}": "3.14",
        "${{ matrix.shard }}": str(matrix.get("shard", "")),
        "${{ matrix.group }}": matrix.get("group", ""),
        "${{ strategy.job-total }}": "4",
        "${{ github.run_id }}": "$GITHUB_RUN_ID",
        "${{ github.run_attempt }}": "$GITHUB_RUN_ATTEMPT",
        "${{ job.services.postgres.ports['5432'] }}": "$PG_PORT",
        "${{ needs.route.outputs.self-hosted != 'true' && '--with-deps' || '' }}": "",
        "${{ matrix.script }}": matrix.get("script", ""),
        "${{ matrix.title }}": matrix.get("title", ""),
    }
    for old, new in replacements.items():
        value = value.replace(old, new)
    assert "${{" not in value, value
    return value


def exports(env):
    return "".join(f'export {name}="{expand(value)}"\n' for name, value in (env or {}).items())


lines = ["set -u", exports(job.get("env")), "failed=0"]
for number, step in enumerate(job["steps"]):
    condition = str(step.get("if", ""))
    if "run" not in step or "self-hosted != 'true'" in condition:
        continue
    path = out / f"step-{number}.sh"
    path.write_text(exports(step.get("env")) + expand(step["run"]))
    title = shlex.quote(expand(step.get("name", path.name)))
    guard = "" if "always()" in condition else '[ "$failed" = 0 ] && '
    lines.append(
        f"{guard}{{ echo '::group::'{title}; bash -e /tmp/job/{path.name} "
        f"|| {{ failed=1; echo FAILED: {title}; }}; echo '::endgroup::'; "
        'while IFS= read -r line; do export "${line?}"; done < "$GITHUB_ENV"; }'
    )
lines.append('echo "job result: failed=$failed"; exit "$failed"')
(out / "job.sh").write_text("\n".join(lines) + "\n")
print((out / "job.sh").read_text())
