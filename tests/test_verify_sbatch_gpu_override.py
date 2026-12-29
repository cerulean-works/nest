"""Tests for scripts/verify-sbatch-gpu-override.py against fake Slurm tools.

The script is run as a subprocess with a temporary PATH containing only stand-in
`sbatch`, `scontrol` and `scancel` executables. The stand-ins record every call
and simulate acceptance, refusal, scheduling output and failures through state
files; no real cluster or Slurm command is contacted.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "verify-sbatch-gpu-override.py"
if not SCRIPT.is_file():
    pytest.skip("requires the repository's scripts/", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("verify_sbatch_gpu_override", SCRIPT)
assert _spec is not None and _spec.loader is not None
script = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = script
_spec.loader.exec_module(script)

PRIVATE_HOST = "login-sentinel.private.invalid"
PRIVATE_ACCOUNT = "acct-sentinel-9384"
PRIVATE_PATH = "/private/sentinel/run"
PRIVATE_SENTINELS = (PRIVATE_HOST, PRIVATE_ACCOUNT, PRIVATE_PATH)

REQUIRED_CASES = (
    "no GPU request",
    "--gpus=1",
    "--gpus-per-node=1",
    "--gpus-per-task=1",
    "--gpus-per-socket=1",
    "--gres=gpu:1",
    "--gres=shard:1",
    "--gres=mps:50",
    "--tres-per-task=gres/gpu=1",
    "-G 1",
    "-G1",
    "--mem-per-gpu=10G",
    "--cpus-per-gpu=4",
)
REQUIRED_CANDIDATES = {
    "--gres=none",
    "--gpus=0",
    "--gpus-per-node=0",
    "--gres=none --gpus=0",
    "--gres=none --gpus-per-node=0",
    "--gpus=0 --gpus-per-node=0",
}

STUB_TEMPLATE = r'''"""Stand-in Slurm tools for tests/test_verify_sbatch_gpu_override.py."""

import json
import os
import re
import sys
from pathlib import Path

STATE = Path(os.environ["FAKE_SLURM_STATE"])
PRIVATE_HOST = "__PRIVATE_HOST__"
PRIVATE_ACCOUNT = "__PRIVATE_ACCOUNT__"
PRIVATE_PATH = "__PRIVATE_PATH__"
CANDIDATE_FLAGS = ("--gres=none", "--gpus=0", "--gpus-per-node=0")


def load_config():
    path = STATE / "config.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def append_call(record):
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "calls.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def listed(rule, value):
    return rule == "all" or value in rule


def script_case(path):
    text = Path(path).read_text(encoding="utf-8")
    directive = None
    for line in text.splitlines():
        if line.startswith("#SBATCH "):
            directive = line[len("#SBATCH "):].strip()
    return text, directive or "no GPU request"


def candidate_label(argv):
    return " ".join(token for token in argv if token in CANDIDATE_FLAGS)


def private_error(tool, detail):
    return (
        f"{tool}: error: {detail} on {PRIVATE_HOST} account {PRIVATE_ACCOUNT} "
        f"path {PRIVATE_PATH}"
    )


def sbatch(argv, config):
    script_path = argv[-1] if argv else ""
    try:
        text, case = script_case(script_path)
    except OSError:
        text, case = "", "no GPU request"
    candidate = candidate_label(argv)
    pair = [case, candidate]
    admitted = True
    reason = None
    if config.get("refuse_all"):
        admitted = False
        reason = "refused all"
    elif pair in config.get("refuse_pairs", []):
        admitted = False
        reason = "refused pair"
    elif candidate in config.get("refuse_candidates", []):
        admitted = False
        reason = "refused candidate"
    elif case in config.get("refuse_cases", []):
        admitted = False
        reason = "refused case"
    record = {
        "tool": "sbatch",
        "argv": argv,
        "case": case,
        "candidate": candidate,
        "script": text,
        "accepted": admitted,
        "job_id": None,
    }
    if not admitted:
        append_call(record)
        print(private_error("sbatch", reason or "refused"), file=sys.stderr)
        sys.exit(1)
    if pair in config.get("malformed_job_id_pairs", []):
        append_call(record)
        print(f"not-a-job-id {PRIVATE_HOST} {PRIVATE_PATH} {PRIVATE_ACCOUNT}")
        sys.exit(0)
    jobs_dir = STATE / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    existing = [int(path.stem) for path in jobs_dir.glob("*.json")]
    job_id = config.get("next_job_id", 1001) + len(existing)
    tres_by_case = config.get("tres_by_case", {})
    default_tres = config.get("default_tres", "cpu=1,mem=1G,node=1")
    tres = tres_by_case.get(case, default_tres)
    held = "--hold" in argv
    job = {
        "job_id": job_id,
        "case": case,
        "candidate": candidate,
        "tres": tres,
        "state": "PENDING" if held else "RUNNING",
        "held": held,
    }
    (jobs_dir / f"{job_id}.json").write_text(
        json.dumps(job, sort_keys=True), encoding="utf-8"
    )
    record["job_id"] = job_id
    append_call(record)
    print(f"{job_id}{config.get('cluster_suffix', '')}")
    sys.exit(0)


def scontrol(argv, config):
    record = {"tool": "scontrol", "argv": argv, "job_id": None, "ok": False}
    if len(argv) != 3 or argv[:2] != ["show", "job"]:
        append_call(record)
        print(private_error("scontrol", "unsupported command"), file=sys.stderr)
        sys.exit(1)
    job_id = argv[2]
    record["job_id"] = job_id
    job_path = STATE / "jobs" / f"{job_id}.json"
    if not re.fullmatch(r"[0-9]+", job_id) or not job_path.exists():
        append_call(record)
        print(private_error("scontrol", "unknown job"), file=sys.stderr)
        sys.exit(1)
    if listed(config.get("scontrol_fail_for", []), job_id):
        append_call(record)
        print(private_error("scontrol", "lookup failed"))
        sys.exit(1)
    job = json.loads(job_path.read_text(encoding="utf-8"))
    if listed(config.get("scontrol_missing_tres_for", []), job_id):
        tres_line = ""
    elif listed(config.get("scontrol_malformed_tres_for", []), job_id):
        tres_line = f"ReqTRES={PRIVATE_HOST},{PRIVATE_PATH}"
    else:
        tres_line = f"ReqTRES={job.get('tres', '')}"
    lines = [
        f"JobId={job_id} JobName=survey",
        f"   UserId=operator(1000) GroupId=staff(1000) Account={PRIVATE_ACCOUNT}",
        f"   JobState={job.get('state', 'PENDING')} Reason=JobHeldUser",
        f"   NodeList={PRIVATE_HOST}",
        f"   WorkDir={PRIVATE_PATH}",
        f"   Command={PRIVATE_PATH}/survey.sbatch",
    ]
    if tres_line:
        lines.append(f"   {tres_line}")
    record["ok"] = True
    append_call(record)
    print("\n".join(lines))
    sys.exit(0)


def scancel(argv, config):
    record = {"tool": "scancel", "argv": argv, "job_id": None, "ok": False}
    if len(argv) != 1 or not re.fullmatch(r"[0-9]+", argv[0]):
        append_call(record)
        print(private_error("scancel", "bad job id"), file=sys.stderr)
        sys.exit(1)
    job_id = argv[0]
    record["job_id"] = job_id
    job_path = STATE / "jobs" / f"{job_id}.json"
    if not job_path.exists():
        append_call(record)
        print(private_error("scancel", "unknown job"), file=sys.stderr)
        sys.exit(1)
    if listed(config.get("scancel_fail_for", []), job_id):
        append_call(record)
        print(private_error("scancel", "cancellation failed"), file=sys.stderr)
        sys.exit(1)
    job = json.loads(job_path.read_text(encoding="utf-8"))
    job["state"] = "CANCELLED"
    job_path.write_text(json.dumps(job, sort_keys=True), encoding="utf-8")
    record["ok"] = True
    append_call(record)
    sys.exit(0)


def run(tool):
    argv = sys.argv[1:]
    config = load_config()
    if tool == "sbatch":
        sbatch(argv, config)
    elif tool == "scontrol":
        scontrol(argv, config)
    elif tool == "scancel":
        scancel(argv, config)
    else:
        sys.exit(2)
'''
STUB = (
    STUB_TEMPLATE.replace("__PRIVATE_HOST__", PRIVATE_HOST)
    .replace("__PRIVATE_ACCOUNT__", PRIVATE_ACCOUNT)
    .replace("__PRIVATE_PATH__", PRIVATE_PATH)
)


def write_fake_tools(bin_dir: Path, tools: tuple[str, ...]) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "slurm_stub.py").write_text(STUB, encoding="utf-8")
    for tool in tools:
        wrapper = bin_dir / tool
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
            "from slurm_stub import run\n"
            f"run({tool!r})\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)


class Outcome:
    def __init__(
        self,
        returncode: int,
        stdout: str,
        stderr: str,
        calls: list[dict[str, Any]],
        state: Path,
    ):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls = calls
        self.state = state


def run_check(
    base: Path,
    *,
    config: dict[str, Any] | None = None,
    args: tuple[str, ...] = ("--approved",),
    tools: tuple[str, ...] = ("sbatch", "scontrol", "scancel"),
) -> Outcome:
    bin_dir = base / "bin"
    state = base / "state"
    state.mkdir(parents=True, exist_ok=True)
    write_fake_tools(bin_dir, tools)
    (state / "config.json").write_text(json.dumps(config or {}), encoding="utf-8")
    env = {
        "PATH": str(bin_dir),
        "FAKE_SLURM_STATE": str(state),
        "HOME": str(base),
        "LC_ALL": "C.UTF-8",
    }
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    calls_path = state / "calls.jsonl"
    calls: list[dict[str, Any]] = []
    if calls_path.exists():
        for line in calls_path.read_text(encoding="utf-8").splitlines():
            if line:
                calls.append(json.loads(line))
    return Outcome(completed.returncode, completed.stdout, completed.stderr, calls, state)


def parse_table(stdout: str) -> list[dict[str, str]]:
    lines = stdout.splitlines()
    assert lines[0] == "| Case | Command-line candidate | Result | ReqTRES |"
    assert lines[1] == "| --- | --- | --- | --- |"
    rows: list[dict[str, str]] = []
    for line in lines[2:]:
        assert line.startswith("| ") and line.endswith(" |")
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        assert len(cells) == 4, line
        rows.append(dict(zip(("case", "candidate", "result", "tres"), cells)))
    return rows


def assert_no_private(outcome: Outcome, base: Path | None = None) -> None:
    for sentinel in PRIVATE_SENTINELS:
        assert sentinel not in outcome.stdout
        assert sentinel not in outcome.stderr
    assert "nest-gpu-override-" not in outcome.stdout
    assert "nest-gpu-override-" not in outcome.stderr
    if base is not None:
        assert str(base) not in outcome.stdout
        assert str(base) not in outcome.stderr


def jobs_in(state: Path) -> list[dict[str, Any]]:
    jobs_dir = state / "jobs"
    if not jobs_dir.exists():
        return []
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(jobs_dir.glob("*.json"), key=lambda item: int(item.stem))
    ]


def test_full_matrix_holds_reads_cancels_and_prints_sanitized_table(tmp_path: Path) -> None:
    refused_pairs = [
        ["--gpus=1", "--gres=none"],
        ["--gres=mps:50", "--gpus=0 --gpus-per-node=0"],
    ]
    tres_by_case = {
        "no GPU request": "cpu=1,mem=1G,node=1,billing=1",
        "--gpus=1": "cpu=1,mem=1G,node=1,gres/gpu=1",
        "--gres=shard:1": "cpu=1,mem=1G,node=1,gres/shard=1",
        "--tres-per-task=gres/gpu=1": "cpu=1,mem=1G,node=1,gres/gpu=1",
    }
    config = {
        "refuse_pairs": refused_pairs,
        "tres_by_case": tres_by_case,
        "cluster_suffix": ";cluster-sentinel.internal",
    }
    outcome = run_check(tmp_path, config=config)

    assert outcome.returncode == 0
    assert_no_private(outcome, tmp_path)
    rows = parse_table(outcome.stdout)
    expected_pairs = [
        (case.label, " ".join(candidate))
        for case in script.CASES
        for candidate in script.CANDIDATES
    ]
    assert [(row["case"], row["candidate"]) for row in rows] == expected_pairs
    assert len(rows) == len(script.CASES) * len(script.CANDIDATES) == 90
    assert {row["case"] for row in rows} >= set(REQUIRED_CASES)
    assert {row["candidate"] for row in rows} == REQUIRED_CANDIDATES
    for row in rows:
        pair = [row["case"], row["candidate"]]
        if pair in refused_pairs:
            assert row["result"] == "refused"
            assert row["tres"] == "-"
        else:
            assert row["result"] == "accepted"
            assert row["tres"] == tres_by_case.get(row["case"], "cpu=1,mem=1G,node=1")

    sbatch_calls = [call for call in outcome.calls if call["tool"] == "sbatch"]
    assert len(sbatch_calls) == len(rows)
    assert [(call["case"], call["candidate"]) for call in sbatch_calls] == expected_pairs
    for call in sbatch_calls:
        assert "--hold" in call["argv"]
        assert "--parsable" in call["argv"]
        assert call["argv"][-1].endswith(".sbatch")
    baseline_scripts = [call["script"] for call in sbatch_calls if call["case"] == "no GPU request"]
    assert baseline_scripts and all("#SBATCH" not in text for text in baseline_scripts)
    nonbaseline_scripts = [
        call["script"] for call in sbatch_calls if call["case"] != "no GPU request"
    ]
    assert nonbaseline_scripts and all("#SBATCH " in text for text in nonbaseline_scripts)

    accepted_calls = [call for call in sbatch_calls if call["accepted"]]
    refused_calls = [call for call in sbatch_calls if not call["accepted"]]
    accepted_ids = [call["job_id"] for call in accepted_calls]
    assert len(accepted_ids) == len(rows) - len(refused_pairs)
    assert all(isinstance(job_id, int) for job_id in accepted_ids)
    assert len(refused_calls) == len(refused_pairs)
    assert all(call["job_id"] is None for call in refused_calls)

    scontrol_calls = [call for call in outcome.calls if call["tool"] == "scontrol"]
    scancel_calls = [call for call in outcome.calls if call["tool"] == "scancel"]
    assert [call["job_id"] for call in scontrol_calls] == [str(job_id) for job_id in accepted_ids]
    assert [call["job_id"] for call in scancel_calls] == [str(job_id) for job_id in accepted_ids]
    assert all(call["ok"] for call in scontrol_calls + scancel_calls)
    assert len(outcome.calls) == len(sbatch_calls) + 2 * len(accepted_ids)
    for call in scontrol_calls:
        assert call["argv"] == ["show", "job", call["job_id"]]
        assert call["job_id"].isdigit()
    for call in scancel_calls:
        assert call["argv"] == [call["job_id"]]
        assert call["job_id"].isdigit()

    for index, call in enumerate(outcome.calls):
        if call["tool"] == "sbatch" and call["accepted"]:
            assert outcome.calls[index + 1]["tool"] == "scontrol"
            assert outcome.calls[index + 1]["job_id"] == str(call["job_id"])
            assert outcome.calls[index + 2]["tool"] == "scancel"
            assert outcome.calls[index + 2]["job_id"] == str(call["job_id"])
    assert "cluster-sentinel.internal" not in outcome.stdout
    assert "cluster-sentinel.internal" not in outcome.stderr

    jobs = jobs_in(outcome.state)
    assert len(jobs) == len(accepted_ids)
    assert all(job["held"] for job in jobs)
    assert all(job["state"] == "CANCELLED" for job in jobs)
    assert not any(job["state"] == "RUNNING" for job in jobs)


def test_all_refusals_are_reported_without_lookup_or_cancel(tmp_path: Path) -> None:
    outcome = run_check(tmp_path, config={"refuse_all": True})

    assert outcome.returncode == 0
    assert_no_private(outcome, tmp_path)
    rows = parse_table(outcome.stdout)
    assert len(rows) == 90
    assert all(row["result"] == "refused" and row["tres"] == "-" for row in rows)
    sbatch_calls = [call for call in outcome.calls if call["tool"] == "sbatch"]
    assert len(sbatch_calls) == 90
    assert all("--hold" in call["argv"] and not call["accepted"] for call in sbatch_calls)
    assert [call for call in outcome.calls if call["tool"] != "sbatch"] == []
    assert jobs_in(outcome.state) == []


def test_unreadable_tres_still_cancels_every_job_and_exits_nonzero(tmp_path: Path) -> None:
    config = {
        "scontrol_fail_for": ["1001"],
        "scontrol_missing_tres_for": ["1002"],
        "scontrol_malformed_tres_for": ["1003"],
    }
    outcome = run_check(tmp_path, config=config)

    assert outcome.returncode == 1
    assert_no_private(outcome, tmp_path)
    rows = parse_table(outcome.stdout)
    assert len(rows) == 90
    assert [row["result"] for row in rows[:4]] == ["accepted"] * 4
    assert [row["tres"] for row in rows[:4]] == [
        "unknown",
        "unknown",
        "unknown",
        "cpu=1,mem=1G,node=1",
    ]
    assert all(row["result"] == "accepted" for row in rows)
    assert all(row["tres"] == "cpu=1,mem=1G,node=1" for row in rows[3:])
    accepted_ids = [str(index) for index in range(1001, 1091)]
    scontrol_calls = [call for call in outcome.calls if call["tool"] == "scontrol"]
    scancel_calls = [call for call in outcome.calls if call["tool"] == "scancel"]
    assert [call["job_id"] for call in scontrol_calls] == accepted_ids
    assert [call["job_id"] for call in scancel_calls] == accepted_ids
    assert all(call["ok"] for call in scancel_calls)
    jobs = jobs_in(outcome.state)
    assert len(jobs) == 90
    assert all(job["state"] == "CANCELLED" for job in jobs)


def test_scancel_failure_stops_further_submissions_and_exits_nonzero(tmp_path: Path) -> None:
    outcome = run_check(tmp_path, config={"scancel_fail_for": ["1001"]})

    assert outcome.returncode == 1
    assert_no_private(outcome, tmp_path)
    rows = parse_table(outcome.stdout)
    assert len(rows) == 1
    assert rows[0] == {
        "case": "no GPU request",
        "candidate": "--gres=none",
        "result": "accepted",
        "tres": "cpu=1,mem=1G,node=1",
    }
    assert [call["tool"] for call in outcome.calls] == ["sbatch", "scontrol", "scancel"]
    assert outcome.calls[-1]["ok"] is False
    jobs = jobs_in(outcome.state)
    assert len(jobs) == 1
    assert jobs[0]["held"] is True
    assert jobs[0]["state"] == "PENDING"


def test_malformed_job_id_is_never_passed_to_other_tools(tmp_path: Path) -> None:
    config = {"malformed_job_id_pairs": [["no GPU request", "--gres=none"]]}
    outcome = run_check(tmp_path, config=config)

    assert outcome.returncode == 1
    assert_no_private(outcome, tmp_path)
    rows = parse_table(outcome.stdout)
    assert rows == [
        {
            "case": "no GPU request",
            "candidate": "--gres=none",
            "result": "accepted",
            "tres": "unknown",
        }
    ]
    assert [call["tool"] for call in outcome.calls] == ["sbatch"]
    assert outcome.calls[0]["job_id"] is None


def test_missing_approval_and_missing_tools_refuse_before_submitting(tmp_path: Path) -> None:
    unapproved = run_check(tmp_path / "unapproved", args=())
    assert unapproved.returncode == 2
    assert unapproved.calls == []
    assert "approval" in unapproved.stderr.lower()
    assert "Nothing was submitted" in unapproved.stderr
    assert_no_private(unapproved, tmp_path / "unapproved")

    for missing in ("sbatch", "scontrol", "scancel"):
        tools = tuple(tool for tool in ("sbatch", "scontrol", "scancel") if tool != missing)
        outcome = run_check(tmp_path / f"missing-{missing}", tools=tools)
        assert outcome.returncode == 2
        assert outcome.calls == []
        assert missing in outcome.stderr
        assert "Nothing was submitted" in outcome.stderr


def test_help_documents_approval_and_manual_use_without_submitting(tmp_path: Path) -> None:
    outcome = run_check(tmp_path, args=("--help",))

    assert outcome.returncode == 0
    assert outcome.calls == []
    assert "--approved" in outcome.stdout
    assert "approval" in outcome.stdout.lower()
    assert "tests or CI" in outcome.stdout
    assert "scontrol show job" in " ".join(outcome.stdout.split())
    assert "--hold" in outcome.stdout


def test_site_options_are_passed_to_sbatch_but_never_printed(tmp_path: Path) -> None:
    config = {"scancel_fail_for": ["1001"]}
    outcome = run_check(
        tmp_path,
        config=config,
        args=(
            "--approved",
            "--partition",
            "cpu-partition",
            "--account",
            "site-account",
            "--qos",
            "cpu-qos",
        ),
    )

    assert outcome.returncode == 1
    assert outcome.calls[0]["tool"] == "sbatch"
    argv = outcome.calls[0]["argv"]
    assert argv[:6] == [
        "--parsable",
        "--hold",
        "--partition=cpu-partition",
        "--account=site-account",
        "--qos=cpu-qos",
        "--gres=none",
    ]
    assert argv[6].endswith(".sbatch")
    assert len(argv) == 7
    for value in ("cpu-partition", "site-account", "cpu-qos"):
        assert value not in outcome.stdout
        assert value not in outcome.stderr


def test_parsable_job_id_parsing() -> None:
    assert script.parse_job_id("123\n") == 123
    assert script.parse_job_id("123;cluster.example\n") == 123
    assert script.parse_job_id(" 123 ") == 123
    for bad in (
        "",
        "Submitted batch job 123",
        "not-a-job-id",
        "0",
        "-1",
        "00123",
        "123;host\nwarning",
        "123 ;host",
        "1" * 21,
    ):
        assert script.parse_job_id(bad) is None, bad


def test_req_tres_parsing() -> None:
    output = (
        "JobId=7 JobName=survey\n"
        "   Account=secret\n"
        "   NodeList=secret\n"
        "   ReqTRES=cpu=1,mem=1G,node=1,gres/gpu=0\n"
    )
    assert script.parse_tres(output) == "cpu=1,mem=1G,node=1,gres/gpu=0"
    assert script.parse_tres("JobId=7 ReqTRES=cpu=1,gres/gpu:a100=1") == "cpu=1,gres/gpu:a100=1"
    for bad in (
        "JobId=7",
        "ReqTRES=host.example",
        "ReqTRES=/private/path",
        "ReqTRES=cpu=1,,node=1",
        "ReqTRES=cpu=1, bad=2",
        "ReqTRES=cpu=1\nReqTRES=cpu=2",
        f"ReqTRES=cpu=1,mem={'1' * 200}",
    ):
        assert script.parse_tres(bad) is None, bad


def test_cases_cover_cpu_only_gpu_request_families() -> None:
    from nest.backends.slurm import batch_script_gpu_requests, batch_script_unsupported_directive

    for case in script.CASES:
        text = case.script()
        if case.label == "no GPU request":
            assert batch_script_gpu_requests(text) == ()
            assert batch_script_unsupported_directive(text) is None
        else:
            assert batch_script_gpu_requests(text), case.label
