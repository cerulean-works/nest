"""Tests for scripts/verify-sbatch-gpu-override.py against fake Slurm tools.

Every test uses a temporary PATH with only stand-in `sbatch`, `scontrol`,
`scancel` and `squeue` executables. The stand-ins record calls and simulate
acceptance, refusals, hangs, signals and failures through state files; no real
cluster or Slurm command is contacted.
"""

from __future__ import annotations

import importlib.util
import json
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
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
TOOLS = ("sbatch", "scontrol", "scancel", "squeue")

STUB = r"""#!__PYTHON__
import json, os, sys, time
from pathlib import Path
S = Path(os.environ["FAKE_SLURM_STATE"]); TOOL = Path(sys.argv[0]).name
ARGV = sys.argv[1:]; HOST, ACCOUNT, SECRET_PATH = "__HOST__", "__ACCOUNT__", "__PATH__"
WATCH = ("SLURM_CONF", "SLURM_JOB_ID", "SLURM_JOB_NAME", "SBATCH_GRES",
         "SBATCH_GPUS", "SBATCH_GPUS_PER_NODE", "SBATCH_WAIT", "SALLOC_TEST",
         "SRUN_TEST", "SCANCEL_STATE", "SCANCEL_NAME", "SCONTROL_TEST", "SQUEUE_FORMAT")
CFG = json.loads((S / "config.json").read_text()); CALLS = S / "calls.jsonl"; JOBS = S / "jobs"
def prior():
    return [json.loads(x) for x in CALLS.read_text().splitlines() if x.strip()] if CALLS.exists() else []
def record(**extra):
    rec = {"tool": TOOL, "argv": ARGV, "env": {k: os.environ[k] for k in WATCH if k in os.environ}}
    rec.update(extra)
    with CALLS.open("a") as f: f.write(json.dumps(rec) + "\n")
def nth(): return sum(r["tool"] == TOOL for r in prior()) + 1
def active(spec, case=None, cand=None):
    if not spec: return False
    if spec is True: return True
    if not isinstance(spec, dict): return False
    return (("nth" not in spec or nth() == spec["nth"]) and
            ("min_nth" not in spec or nth() >= spec["min_nth"]) and
            ("case" not in spec or case == spec["case"]) and
            ("candidate" not in spec or cand == spec["candidate"]))
def spec_get(spec, key, default): return spec.get(key, default) if isinstance(spec, dict) else default
def fail(msg):
    print(f"{TOOL}: error: {msg} (sentinel {HOST}/{ACCOUNT}/{SECRET_PATH})", file=sys.stderr)
    sys.exit(1)
def refusal_text(reason, case, cand):
    exact = {
        "gres": "sbatch: error: Batch job submission failed: Requested node configuration is not available",
        "option": f"sbatch: error: invalid option '{cand or case}'",
        "limit": "sbatch: error: Batch job submission failed: Job violates accounting/QOS policy (job submit limit, user's size and/or time limits)",
        "site": "sbatch: error: Batch job submission failed: Invalid account or account/partition combination specified",
    }
    return exact.get(reason, f"sbatch: error: {reason} (sentinel {HOST}/{ACCOUNT}/{SECRET_PATH})")
def case_of(path):
    try: text = Path(path).read_text()
    except OSError: return "no GPU request"
    return next((l[8:].strip() for l in text.splitlines() if l.startswith("#SBATCH ")), "no GPU request")
def cand_of(argv): return " ".join(a for a in argv if a in ("--gres=none", "--gpus=0", "--gpus-per-node=0"))
def refusal(case, cand):
    for row in CFG.get("accept_pairs", []):
        if row[0] == case and row[1] == cand: return None
    for row in CFG.get("refuse_pairs", []):
        if row[0] == case and row[1] == cand: return row[2] if len(row) > 2 else CFG.get("refuse_reason", "gres")
    if cand and CFG.get("refuse_all_candidates"):
        return CFG["refuse_all_candidates"] if isinstance(CFG["refuse_all_candidates"], str) else "gres"
    if case in CFG.get("refuse_cases", {}): return CFG["refuse_cases"][case]
    if CFG.get("refuse_all"): return CFG["refuse_all"] if isinstance(CFG["refuse_all"], str) else "gres"
def jobs(): return [json.loads(p.read_text()) for p in sorted(JOBS.glob("*.json"))]
def save(job): (JOBS / f"{job['id']}.json").write_text(json.dumps(job))
def cluster_args():
    return ([a.split("=", 1)[1] for a in ARGV if a.startswith("--clusters=")],
            [a for a in ARGV if not a.startswith("--clusters=")])
def load_job(text):
    if not text.isdigit(): fail("invalid job id")
    path = JOBS / f"{text}.json"
    if not path.exists(): fail("unknown job")
    job = json.loads(path.read_text()); opts, _ = cluster_args()
    if (job.get("cluster") or None) != (opts[0] if opts else None): fail("unknown job for cluster")
    return job
def derived(case):
    tres = CFG.get("default_tres", "cpu=1,mem=1G,node=1"); fields = {}
    if case != "no GPU request" and CFG.get("derive_gpu", True) and case not in CFG.get("hide_gpu_cases", []):
        if "shard" in case: tres += ",gres/shard=1"
        elif "mps" in case: tres += ",gres/mps=50" if "mps:50" in case else ",gres/mps=25"
        elif "mem-per-gpu" in case: fields["MemPerTres"] = "gres/gpu:10G"
        elif "cpus-per-gpu" in case: fields["CpusPerTres"] = "gres/gpu:4"
        else: tres += ",gres/gpu=1"
    fields.update(CFG.get("fields_by_case", {}).get(case, {}))
    return CFG.get("tres_by_case", {}).get(case, tres), fields
def do_sbatch():
    case = case_of(ARGV[-1] if ARGV else ""); cand = cand_of(ARGV)
    name = next((a.split("=", 1)[1] for a in ARGV if a.startswith("--job-name=")), "")
    reason = refusal(case, cand)
    job_id = CFG.get("next_job_id", 1001) + len(jobs()); suffix = CFG.get("cluster_suffix", "")
    tres, fields = derived(case)
    job = {"id": job_id, "case": case, "candidate": cand, "job_name": name, "state": "PENDING",
           "held": "--hold" in ARGV, "cluster": suffix.lstrip(";") or None, "tres": tres, "fields": fields}
    if reason:
        queued = bool(CFG.get("queue_on_refusal"))
        if queued: save(job)
        record(case=case, candidate=cand, job_id=job_id if queued else None,
               accepted=queued, job_name=name, refused=reason)
        print(refusal_text(reason, case, cand), file=sys.stderr); sys.exit(1)
    if [case, cand] in CFG.get("malformed_id_pairs", []):
        record(case=case, candidate=cand, job_id=None, accepted=False, job_name=name)
        print(f"not-a-job-id {HOST} {ACCOUNT}"); sys.exit(0)
    save(job); rec = dict(case=case, candidate=cand, job_id=job_id, accepted=True, job_name=name)
    if active(CFG.get("hang_sbatch"), case, cand):
        record(**rec, hanging=True)
        if spec_get(CFG["hang_sbatch"], "print_id", True): print(f"{job_id}{suffix}", flush=True)
        (S / "hang_sbatch").write_text(str(job_id)); time.sleep(spec_get(CFG["hang_sbatch"], "sleep", 30))
        print(f"{job_id}{suffix}"); sys.exit(0)
    if [case, cand] in CFG.get("fail_after_queue_pairs", []):
        record(**rec, ok=False)
        print(CFG.get("queue_fail_message", f"sbatch: error: unknown failure (sentinel {HOST}/{ACCOUNT}/{SECRET_PATH})"), file=sys.stderr)
        sys.exit(1)
    if [case, cand] in CFG.get("id_then_fail_pairs", []):
        record(**rec, ok=False); print(f"{job_id}{suffix}", flush=True); fail("unexpected failure")
    record(**rec, ok=True); print(f"{job_id}{suffix}"); sys.exit(0)
def do_scontrol():
    _, rest = cluster_args()
    if len(rest) != 3 or rest[:2] != ["show", "job"]: record(ok=False); fail("bad scontrol arguments")
    job = load_job(rest[2])
    if job["state"] == "CANCELLED" and CFG.get("scontrol_invalid_job_after_cancel"):
        record(job_id=job["id"], state=job["state"], ok=False, gone=True)
        print("slurm_load_jobs error: Invalid job id specified", file=sys.stderr); sys.exit(1)
    if job["state"] == "CANCELLED" and CFG.get("scontrol_garbage_after_cancel"):
        record(job_id=job["id"], state=job["state"], ok=True, garbage=True)
        print("garbage\nJobState=CANCELLED"); sys.exit(0)
    hanging = active(CFG.get("hang_scontrol"), job["case"], job["candidate"])
    if hanging:
        record(job_id=job["id"], state=job["state"], hanging=True)
        (S / "hang_scontrol").write_text(str(job["id"])); time.sleep(spec_get(CFG["hang_scontrol"], "sleep", 30))
    if CFG.get("scontrol_fail") or job["id"] in CFG.get("scontrol_fail_for", []):
        if not hanging: record(job_id=job["id"], state=job["state"], ok=False)
        fail("scontrol failure")
    if not hanging: record(job_id=job["id"], state=job["state"], ok=True)
    field = CFG.get("tres_field", "ReqTRES")
    bad = [job["case"], job["candidate"]] in CFG.get("bad_tres_pairs", [])
    lines = [f"JobId={job['id']} JobName={job['job_name']}",
             "   SubmitLine=sbatch --parsable --hold /tmp/path with space/case.sbatch",
             f"   JobState={job['state']} Reason=None",
             f"   {field}={HOST if bad else job['tres']}"]
    lines.extend(f"{k}={v}" for k, v in job.get("fields", {}).items())
    lines.append(f"Account={ACCOUNT} Command={SECRET_PATH} NodeList={HOST}"); print("\n".join(lines)); sys.exit(0)
def do_scancel():
    _, rest = cluster_args()
    if len(rest) != 1: record(ok=False); fail("bad scancel arguments")
    job = load_job(rest[0])
    if active(CFG.get("hang_scancel"), job["case"], job["candidate"]):
        record(job_id=job["id"], ok=False, hanging=True)
        (S / "hang_scancel").write_text(str(job["id"])); time.sleep(spec_get(CFG["hang_scancel"], "sleep", 30))
    elif CFG.get("delay_scancel"):
        record(job_id=job["id"], ok=False, delay=True); (S / "delay_scancel").write_text(str(job["id"]))
        time.sleep(float(CFG["delay_scancel"])); job["state"] = "CANCELLED"; save(job); sys.exit(0)
    elif CFG.get("scancel_fail") or job["id"] in CFG.get("scancel_fail_for", []):
        record(job_id=job["id"], ok=False); fail("scancel failed")
    elif CFG.get("scancel_noop"):
        record(job_id=job["id"], ok=True, noop=True); sys.exit(0)
    else: record(job_id=job["id"], ok=True)
    job["state"] = "CANCELLED"; save(job); sys.exit(0)
def do_squeue():
    name = next((a.split("=", 1)[1] for a in ARGV if a.startswith("--name=")), None)
    if "--me" not in ARGV or not name: record(ok=False); fail("bad squeue arguments")
    if CFG.get("squeue_fail"): record(ok=False); fail("squeue failure")
    if CFG.get("squeue_empty"): record(ok=True, name=name); sys.exit(0)
    record(ok=True, name=name, garbage=bool(CFG.get("squeue_garbage")))
    if CFG.get("squeue_garbage"): print("not-a-job-id")
    suffix = CFG.get("cluster_suffix", "")
    for job in sorted(jobs(), key=lambda j: j["id"]):
        if job.get("job_name") == name and job["state"] != "CANCELLED":
            print(f"{job['id']}{suffix if job.get('cluster') else ''}")
    sys.exit(0)
{"sbatch": do_sbatch, "scontrol": do_scontrol, "scancel": do_scancel, "squeue": do_squeue}[TOOL]()
"""
STUB_TEXT = (
    STUB.replace("__PYTHON__", sys.executable)
    .replace("__HOST__", PRIVATE_HOST)
    .replace("__ACCOUNT__", PRIVATE_ACCOUNT)
    .replace("__PATH__", PRIVATE_PATH)
)


@dataclass
class Outcome:
    returncode: int
    stdout: str
    stderr: str
    state: Path

    def calls(self, tool: str | None = None) -> list[dict[str, Any]]:
        path = self.state / "calls.jsonl"
        if not path.exists():
            return []
        records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        return [rec for rec in records if tool is None or rec["tool"] == tool]

    def jobs(self) -> list[dict[str, Any]]:
        return [json.loads(p.read_text()) for p in sorted((self.state / "jobs").glob("*.json"))]


def prepare(
    base: Path,
    config: dict[str, Any] | None = None,
    tools: tuple[str, ...] = TOOLS,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    base.mkdir(parents=True, exist_ok=True)
    state = base / "state"
    jobs = state / "jobs"
    jobs.mkdir(parents=True)
    (state / "config.json").write_text(json.dumps(config or {}), encoding="utf-8")
    (state / "calls.jsonl").write_text("", encoding="utf-8")
    bin_dir = base / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "slurm-stub"
    stub.write_text(STUB_TEXT, encoding="utf-8")
    stub.chmod(0o755)
    for tool in tools:
        (bin_dir / tool).symlink_to(stub.name)
    env = {
        "PATH": str(bin_dir),
        "FAKE_SLURM_STATE": str(state),
        "HOME": str(base),
        "LC_ALL": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
    }
    if extra_env:
        env.update(extra_env)
    return env


def run_check(
    base: Path,
    config: dict[str, Any] | None = None,
    args: tuple[str, ...] = ("--approved", "--timeout", "5"),
    tools: tuple[str, ...] = TOOLS,
    extra_env: dict[str, str] | None = None,
    timeout: float = 120,
) -> Outcome:
    env = prepare(base, config=config, tools=tools, extra_env=extra_env)
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=base,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return Outcome(completed.returncode, completed.stdout, completed.stderr, base / "state")


def start_check(
    base: Path,
    config: dict[str, Any] | None = None,
    args: tuple[str, ...] = ("--approved", "--timeout", "10"),
) -> tuple[subprocess.Popen[str], Path]:
    env = prepare(base, config=config)
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), *args],
        cwd=base,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc, base / "state"


def finish(proc: subprocess.Popen[str], state: Path, timeout: float = 15) -> Outcome:
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
        raise
    return Outcome(proc.returncode, stdout, stderr, state)


def wait_for(path: Path, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path.name}")


def table_rows(stdout: str) -> list[dict[str, str]]:
    lines = [line for line in stdout.splitlines() if line.startswith("|")]
    assert len(lines) >= 2, stdout
    header = [cell.strip() for cell in lines[0].strip("|").split("|")]
    assert header == ["Case", "Command-line candidate", "Result", "Reason", "TRES", "GPU TRES"]
    rows = []
    for line in lines[2:]:
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        assert len(cells) == 6, line
        rows.append(dict(zip(header, cells, strict=True)))
    return rows


def assert_no_private(outcome: Outcome) -> None:
    for sentinel in PRIVATE_SENTINELS:
        assert sentinel not in outcome.stdout
        assert sentinel not in outcome.stderr
    assert "Traceback" not in outcome.stdout
    assert "Traceback" not in outcome.stderr


def run_name_from(outcome: Outcome) -> str:
    calls = outcome.calls("sbatch")
    assert calls
    names = {call["job_name"] for call in calls}
    assert len(names) == 1
    name = names.pop()
    assert name.startswith("nest-gpu-check-")
    assert len(name) == len("nest-gpu-check-") + 8
    return name


def block_later_cases(*keep: str) -> dict[str, str]:
    return {
        case.label: "option"
        for case in script.CASES
        if case.label != "no GPU request" and case.label not in keep
    }


def test_timeout_after_queued_job_with_printed_id_stops_and_cancels(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={"hang_sbatch": {"case": "no GPU request", "candidate": "", "print_id": True}},
        args=("--approved", "--timeout", "2"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 1
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    assert "A held job may remain" not in outcome.stderr
    assert "Job recovery command" not in outcome.stderr
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Command-line candidate"] == ""
    assert rows[0]["Result"] == "could not tell"
    assert rows[0]["Reason"] == "other"
    assert not list(tmp_path.glob("slurm-*.out"))
    assert_no_private(outcome)


def test_timeout_after_queued_job_without_id_finds_job_by_name(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={"hang_sbatch": {"case": "no GPU request", "candidate": "", "print_id": False}},
        args=("--approved", "--timeout", "2"),
    )

    assert outcome.returncode == 1
    sbatch_calls = outcome.calls("sbatch")
    assert len(sbatch_calls) == 1
    name = sbatch_calls[0]["job_name"]
    squeue = outcome.calls("squeue")
    assert len(squeue) == 1
    assert "--me" in squeue[0]["argv"]
    assert f"--name={name}" in squeue[0]["argv"]
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    assert "A held job may remain" not in outcome.stderr
    assert "Job recovery command" not in outcome.stderr
    assert_no_private(outcome)


def test_sbatch_id_on_stdout_with_exit_one_stops_and_cancels(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={"id_then_fail_pairs": [["no GPU request", ""]]},
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 1
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    assert "A held job may remain" not in outcome.stderr
    assert "Job recovery command" not in outcome.stderr
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Command-line candidate"] == ""
    assert rows[0]["Result"] == "could not tell"
    assert rows[0]["Reason"] == "other"
    assert_no_private(outcome)


def test_sbatch_failure_classification_is_conservative() -> None:
    result = script.CommandResult
    cases = [
        (result(1, "", "AssocMaxSubmitJobLimit on host"), "unclear", "limit"),
        (result(1, "", "Invalid account on host"), "unclear", "site"),
        (result(1, "", "invalid partition name"), "unclear", "site"),
        (result(1, "", "missing time limit"), "unclear", "site"),
        (result(1, "", "missing account"), "unclear", "site"),
        (result(1, "", "missing partition"), "unclear", "site"),
        (result(1, "", "Socket timed out"), "unclear", "site"),
        (result(1, "", "invalid option '--gpus=0'"), "refused", "option"),
        (
            result(
                1,
                "",
                "sbatch: error: Batch job submission failed: Requested node configuration is not available",
            ),
            "refused",
            "gres",
        ),
        (
            result(
                1,
                "",
                "sbatch: error: Batch job submission failed: Invalid Trackable RESource (TRES) specification",
            ),
            "refused",
            "gres",
        ),
        (
            result(
                1,
                "",
                "sbatch: error: Batch job submission failed: Invalid generic resource (gres) specification",
            ),
            "refused",
            "gres",
        ),
        (
            result(
                1,
                "",
                "sbatch: error: --gpus-per-task or --tres-per-task used without either --gpus or -n/--ntasks is not allowed.",
            ),
            "refused",
            "option",
        ),
        (
            result(1, "", "sbatch: error: gres/gpu:1 was mentioned in an unknown error --gpus"),
            "unclear",
            "other",
        ),
        (
            result(
                1,
                "",
                "Batch job submission failed: Socket timed out on send/recv operation --gpus=0",
            ),
            "unclear",
            "site",
        ),
        (result(1, "", "unexpected site failure"), "unclear", "other"),
        (
            result(
                1,
                "",
                "sbatch: error: Batch job submission failed: Requested node configuration is not available\n"
                "site filter: extra warning line",
            ),
            "refused",
            "gres",
        ),
        (
            result(
                1,
                "",
                "sbatch: error: Batch job submission failed: Some unknown refusal text\n"
                "site filter: extra warning line",
            ),
            "unclear",
            "other",
        ),
        (
            result(1, "", "sbatch: error: Batch job submission failed: Some unknown refusal text"),
            "unclear",
            "other",
        ),
        (
            result(
                1,
                "",
                "sbatch: error: Batch job submission failed: Invalid generic resource (gres) specification\n"
                "sbatch: error: Batch job submission failed: Requested node configuration is not available",
            ),
            "unclear",
            "other",
        ),
        (
            result(
                1, "", "sbatch: error: invalid option '--gpus=0'\nsite filter: extra warning line"
            ),
            "refused",
            "option",
        ),
    ]
    for command, kind, reason in cases:
        got = script._classify_submit(command)
        assert (got.result, got.reason, got.job) == (kind, reason, None), command
    accepted = script._classify_submit(result(0, "123\n", ""))
    assert (accepted.result, accepted.job) == ("accepted", script.JobRef(123))
    id_then_fail = script._classify_submit(result(1, "123\n", "invalid option '--gpus=0'"))
    assert (id_then_fail.result, id_then_fail.job) == ("unclear", script.JobRef(123))
    cluster = script._classify_submit(result(1, "123;cluster.example\n", "Socket timed out"))
    assert (cluster.result, cluster.job) == ("unclear", script.JobRef(123, "cluster.example"))
    assert script._classify_submit(result(0, "", "")).result == "unclear"
    assert script._classify_submit(result(0, "Submitted batch job 1", "")).result == "unclear"
    assert script._classify_submit(result(None, "123\n", "", True)).job == script.JobRef(123)
    assert script._classify_submit(result(None, "", "")).result == "unclear"
    assert script._classify_submit(result(-9, "", "")).result == "unclear"


def test_batch_failure_line_decides_before_limit_and_site_text() -> None:
    result = script.CommandResult
    known = (
        "sbatch: error: Batch job submission failed: Requested node configuration is not available"
    )
    unknown = "sbatch: error: Batch job submission failed: Some unknown refusal text"
    cases = [
        (result(1, "", known + "\nAssocMaxSubmitJobLimit on host"), "refused", "gres"),
        (result(1, "", known + "\nInvalid account on host"), "refused", "gres"),
        (result(1, "", unknown + "\nAssocMaxSubmitJobLimit on host"), "unclear", "other"),
        (result(1, "", unknown + "\nInvalid account on host"), "unclear", "other"),
        (
            result(
                1,
                "",
                "sbatch: error: Batch job submission failed: Job violates accounting/QOS policy "
                "(job submit limit, user's size and/or time limits)",
            ),
            "unclear",
            "limit",
        ),
        (
            result(
                1,
                "",
                "sbatch: error: Batch job submission failed: Invalid account or "
                "account/partition combination specified",
            ),
            "unclear",
            "site",
        ),
    ]
    for command, kind, reason in cases:
        got = script._classify_submit(command)
        assert (got.result, got.reason) == (kind, reason), command


@pytest.mark.parametrize("reason", ("limit", "site", "other"))
def test_limit_site_and_unknown_errors_are_could_not_tell_and_stop(
    tmp_path: Path, reason: str
) -> None:
    outcome = run_check(
        tmp_path,
        config={"refuse_pairs": [["no GPU request", "--gres=none", reason]]},
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 2  # baseline control, then one candidate
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Result"] == "could not tell"
    assert rows[0]["Reason"] == reason
    assert "refused" not in rows[0]["Result"]
    assert "scancel" in outcome.stderr  # recovery command for the run's job name
    assert_no_private(outcome)


@pytest.mark.parametrize("reason", ("limit", "site", "other", "gres", "option"))
def test_plain_script_without_override_not_accepted_exits_one(tmp_path: Path, reason: str) -> None:
    outcome = run_check(
        tmp_path,
        config={"refuse_pairs": [["no GPU request", "", reason]]},
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 1
    assert outcome.jobs() == []
    rows = table_rows(outcome.stdout)
    if reason in ("limit", "site", "other"):
        assert len(rows) == 1
        assert rows[0]["Command-line candidate"] == ""
        assert rows[0]["Result"] == "could not tell"
        assert rows[0]["Reason"] == reason
    else:
        assert rows == []
        assert "without an override was refused" in outcome.stderr
    assert_no_private(outcome)


def test_baseline_without_gpu_marks_that_cases_rows_and_exits_one(tmp_path: Path) -> None:
    config = {
        "hide_gpu_cases": ["--gpus=1"],
        "refuse_all_candidates": "gres",
        "refuse_cases": block_later_cases("--gpus=1"),
    }
    outcome = run_check(tmp_path, config=config)

    assert outcome.returncode == 1
    rows = table_rows(outcome.stdout)
    assert len(rows) == 90
    gpu_rows = [row for row in rows if row["Case"] == "--gpus=1"]
    assert len(gpu_rows) == 6
    assert all(row["Result"] == "could not tell" for row in gpu_rows)
    assert all(row["Reason"] == "baseline" for row in gpu_rows)
    gpu_calls = [call for call in outcome.calls("sbatch") if call["case"] == "--gpus=1"]
    assert len(gpu_calls) == 1  # only the control job, no override candidates
    assert gpu_calls[0]["candidate"] == ""
    assert all(job["state"] == "CANCELLED" for job in outcome.jobs())
    assert_no_private(outcome)


def test_unreadable_tres_stops_and_still_cancels_the_job(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={"bad_tres_pairs": [["no GPU request", "--gres=none"]]},
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 2
    jobs = outcome.jobs()
    assert len(jobs) == 2
    assert all(job["state"] == "CANCELLED" for job in jobs)
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Result"] == "could not tell"
    assert rows[0]["Reason"] == "other"
    assert_no_private(outcome)


@pytest.mark.parametrize("config_key", ("scancel_noop", "scancel_fail"))
def test_cancel_that_does_not_work_retries_confirms_and_reports_recovery(
    tmp_path: Path, config_key: str
) -> None:
    outcome = run_check(
        tmp_path,
        config={config_key: True},
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 1
    assert len(outcome.calls("scancel")) == 3
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "PENDING"
    assert "A held job may remain" in outcome.stderr
    assert str(jobs[0]["id"]) in outcome.stderr
    assert f"scancel {jobs[0]['id']}" in outcome.stderr
    assert_no_private(outcome)


def test_hanging_scancel_times_out_retries_and_reports_recovery(tmp_path: Path) -> None:
    started = time.monotonic()
    outcome = run_check(
        tmp_path,
        config={"hang_scancel": {"sleep": 30}},
        args=("--approved", "--timeout", "2"),
    )

    assert outcome.returncode == 1
    assert time.monotonic() - started < 20
    assert len(outcome.calls("sbatch")) == 1
    assert len(outcome.calls("scancel")) == 3
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "PENDING"
    assert f"scancel {jobs[0]['id']}" in outcome.stderr
    assert "A held job may remain" in outcome.stderr
    assert_no_private(outcome)


def test_hanging_scontrol_read_times_out_and_job_is_cancelled(tmp_path: Path) -> None:
    started = time.monotonic()
    outcome = run_check(
        tmp_path,
        config={"hang_scontrol": {"nth": 1, "sleep": 30}},
        args=("--approved", "--timeout", "2"),
    )

    assert outcome.returncode == 1
    assert time.monotonic() - started < 20
    assert len(outcome.calls("sbatch")) == 1
    assert len(outcome.calls("scancel")) == 1
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Command-line candidate"] == ""
    assert rows[0]["Result"] == "could not tell"
    assert rows[0]["Reason"] == "other"
    assert_no_private(outcome)


def test_hanging_cancel_confirmation_times_out_and_reports_recovery(tmp_path: Path) -> None:
    started = time.monotonic()
    outcome = run_check(
        tmp_path,
        config={"hang_scontrol": {"min_nth": 2, "sleep": 30}},
        args=("--approved", "--timeout", "2"),
    )

    assert outcome.returncode == 1
    assert time.monotonic() - started < 20
    assert len(outcome.calls("sbatch")) == 1
    assert len(outcome.calls("scancel")) == 3
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    assert "A held job may remain" in outcome.stderr
    assert f"scancel {jobs[0]['id']}" in outcome.stderr
    assert_no_private(outcome)


def test_malformed_job_id_is_never_passed_to_other_tools(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={"malformed_id_pairs": [["no GPU request", ""]]},
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 1
    assert outcome.calls("scontrol") == []
    assert outcome.calls("scancel") == []
    assert len(outcome.calls("squeue")) == 1
    assert outcome.jobs() == []
    assert "squeue --me --name=" in outcome.stderr
    assert 'scancel --user="$USER" --name=' in outcome.stderr
    assert_no_private(outcome)


def test_failed_name_lookup_prints_recovery_and_stops(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={
            "hang_sbatch": {"case": "no GPU request", "candidate": "", "print_id": False},
            "squeue_fail": True,
        },
        args=("--approved", "--timeout", "2"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 1
    assert len(outcome.calls("squeue")) == 1
    assert outcome.calls("scancel") == []
    assert outcome.jobs()[0]["state"] == "PENDING"
    assert "A held job may remain" in outcome.stderr
    assert 'scancel --user="$USER" --name=' in outcome.stderr
    assert_no_private(outcome)


@pytest.mark.parametrize("sig", (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
@pytest.mark.parametrize("phase", ("sbatch", "scontrol"))
def test_signal_stops_cleanly_and_prints_rows_so_far(tmp_path: Path, sig: int, phase: str) -> None:
    if phase == "sbatch":
        config = {"hang_sbatch": {"nth": 3, "print_id": False, "sleep": 30}}
        marker = "hang_sbatch"
    else:
        config = {"hang_scontrol": {"nth": 5, "sleep": 30}}
        marker = "hang_scontrol"
    proc, state = start_check(tmp_path, config=config)
    wait_for(state / marker)
    proc.send_signal(sig)
    outcome = finish(proc, state)

    assert outcome.returncode == 128 + sig
    assert len(outcome.calls("sbatch")) == 3
    jobs = outcome.jobs()
    assert len(jobs) == 3
    assert all(job["state"] == "CANCELLED" for job in jobs)
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Case"] == "no GPU request"
    assert rows[0]["Command-line candidate"] == "--gres=none"
    assert rows[0]["Result"] == "accepted"
    assert_no_private(outcome)


def test_second_signal_during_cancel_does_not_break_cleanup(tmp_path: Path) -> None:
    config = {
        "hang_scontrol": {"nth": 1, "sleep": 30},
        "delay_scancel": 0.6,
    }
    proc, state = start_check(tmp_path, config=config)
    wait_for(state / "hang_scontrol")
    proc.send_signal(signal.SIGTERM)
    wait_for(state / "delay_scancel")
    proc.send_signal(signal.SIGINT)
    outcome = finish(proc, state)

    assert outcome.returncode == 128 + signal.SIGTERM
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    assert len(outcome.calls("scancel")) == 1
    assert "| Case | Command-line candidate | Result | Reason | TRES | GPU TRES |" in outcome.stdout
    assert_no_private(outcome)


def test_signal_with_unconfirmed_cancel_prints_job_recovery(tmp_path: Path) -> None:
    config = {
        "hang_sbatch": {"case": "no GPU request", "candidate": "", "print_id": False, "sleep": 30},
        "scancel_noop": True,
    }
    proc, state = start_check(tmp_path, config=config)
    wait_for(state / "hang_sbatch")
    proc.send_signal(signal.SIGTERM)
    outcome = finish(proc, state)

    assert outcome.returncode == 128 + signal.SIGTERM
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "PENDING"
    assert str(jobs[0]["id"]) in outcome.stderr
    assert f"scancel {jobs[0]['id']}" in outcome.stderr
    assert "A held job may remain" in outcome.stderr
    assert_no_private(outcome)


def test_exception_between_submit_and_cancel_still_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = prepare(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    def boom(_job: object, _timeout: float) -> None:
        raise RuntimeError("simulated read failure")

    monkeypatch.setattr(script, "_read_job", boom)
    code = script.main(["--approved", "--timeout", "5"])
    captured = capsys.readouterr()
    outcome = Outcome(code, captured.out, captured.err, tmp_path / "state")

    assert code == 1
    assert len(outcome.calls("sbatch")) == 1
    assert len(outcome.calls("scancel")) == 1
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    assert "Site check failed before completion" in outcome.stderr
    assert "RuntimeError" not in outcome.stderr
    assert "| Case | Command-line candidate | Result | Reason | TRES | GPU TRES |" in outcome.stdout
    assert_no_private(outcome)


def test_main_catches_unexpected_exception_and_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = prepare(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    def fail(_timeout: float, _site_args: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(script, "_check", fail)
    assert script.main(["--approved"]) == 1
    err = capsys.readouterr().err
    assert "Site check failed before completion" in err
    assert "RuntimeError" not in err

    def interrupt(_timeout: float, _site_args: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(script, "_check", interrupt)
    assert script.main(["--approved"]) == 130
    err = capsys.readouterr().err
    assert "Interrupted" in err


def test_main_catches_stop_cleans_up_and_prints_name_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = prepare(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    job = {
        "id": 1001,
        "case": "no GPU request",
        "candidate": "",
        "job_name": "x",
        "state": "PENDING",
        "held": True,
        "cluster": None,
        "tres": "cpu=1",
        "fields": {},
    }
    (tmp_path / "state" / "jobs" / "1001.json").write_text(json.dumps(job), encoding="utf-8")

    def stop(_timeout: float, _site_args: object) -> int:
        run = script.Run("nest-gpu-check-stop-test", 5, ())
        run.started = True
        run.current = script.JobRef(1001)
        script.__dict__["_active_run"] = run
        raise script._Stop(signal.SIGTERM)

    monkeypatch.setattr(script, "_check", stop)
    assert script.main(["--approved", "--timeout", "5"]) == 128 + signal.SIGTERM
    captured = capsys.readouterr()
    outcome = Outcome(0, captured.out, captured.err, tmp_path / "state")
    jobs = outcome.jobs()
    assert jobs[0]["state"] == "CANCELLED"
    assert "List jobs: squeue --me --name=nest-gpu-check-stop-test" in outcome.stderr
    assert 'Cancel jobs: scancel --user="$USER" --name=nest-gpu-check-stop-test' in outcome.stderr
    assert "Traceback" not in outcome.stderr


@pytest.mark.parametrize("bad", ("nan", "inf", "-inf", "0", "-1"))
def test_non_finite_or_non_positive_timeout_is_refused_before_submitting(
    tmp_path: Path, bad: str
) -> None:
    outcome = run_check(
        tmp_path,
        args=("--approved", "--timeout", bad),
    )

    assert outcome.returncode == 2
    assert outcome.calls() == []
    assert "timeout" in outcome.stderr


def test_missing_approval_and_missing_tools_refuse_before_submitting(tmp_path: Path) -> None:
    unapproved = run_check(tmp_path / "unapproved", args=())
    assert unapproved.returncode == 2
    assert unapproved.calls() == []
    assert "approval" in unapproved.stderr.lower()
    assert "Nothing was submitted" in unapproved.stderr
    assert_no_private(unapproved)

    for missing in TOOLS:
        tools = tuple(tool for tool in TOOLS if tool != missing)
        outcome = run_check(tmp_path / f"missing-{missing}", tools=tools)
        assert outcome.returncode == 2
        assert outcome.calls() == []
        assert missing in outcome.stderr
        assert "Nothing was submitted" in outcome.stderr


def test_help_documents_approval_and_manual_use_without_submitting(tmp_path: Path) -> None:
    outcome = run_check(tmp_path, args=("--help",))

    assert outcome.returncode == 0
    assert outcome.calls() == []
    assert "--approved" in outcome.stdout
    assert "approval" in outcome.stdout.lower()
    assert "tests or CI" in outcome.stdout
    assert "scontrol show job" in " ".join(outcome.stdout.split())
    assert "--hold" in outcome.stdout


def test_site_options_are_passed_to_sbatch_but_never_printed(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={"refuse_pairs": [["no GPU request", "", "option"]]},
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
    calls = outcome.calls("sbatch")
    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert "--parsable" in argv
    assert "--hold" in argv
    assert "--output=/dev/null" in argv
    assert "--time=00:01:00" in argv
    assert any(arg.startswith("--job-name=nest-gpu-check-") for arg in argv)
    for value in ("--partition=cpu-partition", "--account=site-account", "--qos=cpu-qos"):
        assert value in argv
    assert argv[-1].endswith(".sbatch")
    assert argv.index("--partition=cpu-partition") < argv.index("--qos=cpu-qos") < len(argv) - 1
    for value in ("cpu-partition", "site-account", "cpu-qos"):
        assert value not in outcome.stdout
        assert value not in outcome.stderr
    assert_no_private(outcome)


def test_environment_is_scrubbed_for_every_tool(tmp_path: Path) -> None:
    leak = "leak-sentinel-value"
    extra_env = {
        "SLURM_CONF": "/private/sentinel/slurm.conf",
        "SLURM_JOB_ID": leak,
        "SLURM_JOB_NAME": leak,
        "SBATCH_GRES": leak,
        "SBATCH_GPUS": leak,
        "SBATCH_GPUS_PER_NODE": leak,
        "SBATCH_WAIT": leak,
        "SALLOC_TEST": leak,
        "SRUN_TEST": leak,
        "SCANCEL_STATE": leak,
        "SCANCEL_NAME": leak,
        "SCONTROL_TEST": leak,
        "SQUEUE_FORMAT": leak,
    }
    outcome = run_check(
        tmp_path,
        config={
            "hang_sbatch": {"case": "no GPU request", "candidate": "", "print_id": False},
        },
        args=("--approved", "--timeout", "2"),
        extra_env=extra_env,
    )

    assert outcome.returncode == 1
    calls = outcome.calls()
    assert {call["tool"] for call in calls} == {"sbatch", "squeue", "scancel", "scontrol"}
    allowed = {"SLURM_CONF"}
    for call in calls:
        assert call["env"].get("SLURM_CONF") == "/private/sentinel/slurm.conf"
        assert set(call["env"]) == allowed, call
    assert leak not in outcome.stdout
    assert leak not in outcome.stderr
    assert "/private/sentinel/slurm.conf" not in outcome.stdout
    assert "/private/sentinel/slurm.conf" not in outcome.stderr
    assert_no_private(outcome)


def test_cluster_suffix_is_passed_to_read_cancel_and_confirm(tmp_path: Path) -> None:
    config = {
        "cluster_suffix": ";cluster.example",
        "refuse_all_candidates": "gres",
        "refuse_cases": block_later_cases(),
    }
    outcome = run_check(tmp_path, config=config, args=("--approved", "--timeout", "5"))

    assert outcome.returncode == 1
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["cluster"] == "cluster.example"
    assert jobs[0]["state"] == "CANCELLED"
    for call in outcome.calls("scontrol") + outcome.calls("scancel"):
        assert "--clusters=cluster.example" in call["argv"], call
        assert not any(";cluster.example" in arg for arg in call["argv"]), call
    assert_no_private(outcome)


def test_cluster_suffix_is_in_the_recovery_command(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={"cluster_suffix": ";cluster.example", "scancel_noop": True},
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["cluster"] == "cluster.example"
    assert f"scancel --clusters=cluster.example {jobs[0]['id']}" in outcome.stderr
    assert_no_private(outcome)


def test_tres_field_and_all_gpu_family_fields_are_shown(tmp_path: Path) -> None:
    extra_fields = {
        "TresPerJob": "gres/gpu:1",
        "TresPerNode": "gres/gpu:1",
        "TresPerSocket": "gres/gpu:1",
        "TresPerTask": "gres/gpu:1",
        "CpusPerTres": "gres/gpu:4",
        "MemPerTres": "gres/gpu:10G",
    }
    config = {
        "tres_field": "TRES",
        "fields_by_case": {"--gres=gpu:1": extra_fields},
        "accept_pairs": [["--gres=gpu:1", "--gres=none"]],
        "refuse_all_candidates": "gres",
        "refuse_cases": block_later_cases("--gres=gpu:1"),
    }
    outcome = run_check(tmp_path, config=config, args=("--approved", "--timeout", "5"))

    assert outcome.returncode == 1
    rows = table_rows(outcome.stdout)
    assert len(rows) == 90
    accepted = [
        row for row in rows if row["Case"] == "--gres=gpu:1" and row["Result"] == "accepted"
    ]
    assert len(accepted) == 1
    row = accepted[0]
    assert row["TRES"] == "cpu=1,mem=1G,node=1,gres/gpu=1"
    for field, value in extra_fields.items():
        assert f"{field}={value}" in row["GPU TRES"]
    assert "TRES=gres/gpu=1" in row["GPU TRES"]
    assert_no_private(outcome)


def test_all_candidates_refused_is_not_success_and_does_not_cancel_candidates(
    tmp_path: Path,
) -> None:
    outcome = run_check(
        tmp_path,
        config={"refuse_all_candidates": "gres"},
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    rows = table_rows(outcome.stdout)
    assert len(rows) == 90
    assert all(row["Result"] == "refused" for row in rows)
    assert all(row["Reason"] == "gres" for row in rows)
    assert len(outcome.calls("sbatch")) == 15 + 90
    jobs = outcome.jobs()
    assert len(jobs) == 15  # only the no-override controls
    assert all(job["state"] == "CANCELLED" for job in jobs)
    assert len(outcome.calls("scancel")) == 15
    assert len(outcome.calls("scontrol")) == 30
    assert len(outcome.calls("squeue")) == 90  # lookup after every refusal
    assert_no_private(outcome)


def test_full_matrix_holds_one_job_at_a_time_and_prints_sanitized_table(
    tmp_path: Path,
) -> None:
    config = {
        "refuse_pairs": [
            ["--gres=gpu:1", "--gres=none", "gres"],
            ["--gpus=1", "--gpus=0", "option"],
        ]
    }
    outcome = run_check(tmp_path, config=config, args=("--approved", "--timeout", "5"))

    assert outcome.returncode == 0
    rows = table_rows(outcome.stdout)
    assert len(rows) == 90
    refused = [row for row in rows if row["Result"] == "refused"]
    assert len(refused) == 2
    assert {row["Reason"] for row in refused} == {"gres", "option"}
    accepted = [row for row in rows if row["Result"] == "accepted"]
    assert len(accepted) == 88
    assert all(row["Result"] in {"accepted", "refused"} for row in rows)
    assert all("could not tell" not in row["Result"] for row in rows)
    mem = [row for row in accepted if row["Case"] == "--mem-per-gpu=10G"]
    cpus = [row for row in accepted if row["Case"] == "--cpus-per-gpu=4"]
    assert mem and all("MemPerTres=gres/gpu:10G" in row["GPU TRES"] for row in mem)
    assert cpus and all("CpusPerTres=gres/gpu:4" in row["GPU TRES"] for row in cpus)
    assert_no_private(outcome)

    name = run_name_from(outcome)
    assert f"Run job name: {name}" in outcome.stderr
    assert f"squeue --me --name={name}" in outcome.stderr
    assert f'scancel --user="$USER" --name={name}' in outcome.stderr
    for case_label in ("no GPU request", "--gpus-per-task=1", "--gpus-per-socket=1"):
        assert any(row["Case"] == case_label for row in rows)

    calls = outcome.calls()
    i = 0
    accepted_jobs = 0
    while i < len(calls):
        call = calls[i]
        if call["tool"] == "sbatch":
            argv = call["argv"]
            assert "--hold" in argv
            assert "--parsable" in argv
            assert "--output=/dev/null" in argv
            assert "--time=00:01:00" in argv
            assert f"--job-name={name}" in argv
            if call["accepted"]:
                accepted_jobs += 1
                job_id = call["job_id"]
                assert calls[i + 1]["tool"] == "scontrol"
                assert calls[i + 1]["job_id"] == job_id
                assert calls[i + 1]["state"] == "PENDING"
                assert calls[i + 2]["tool"] == "scancel"
                assert calls[i + 2]["job_id"] == job_id
                assert calls[i + 2]["ok"] is True
                assert calls[i + 3]["tool"] == "scontrol"
                assert calls[i + 3]["job_id"] == job_id
                assert calls[i + 3]["state"] == "CANCELLED"
                i += 4
                continue
        i += 1
    assert i == len(calls)
    assert accepted_jobs == 15 + 88
    jobs = outcome.jobs()
    assert len(jobs) == 15 + 88
    assert all(job["state"] == "CANCELLED" for job in jobs)
    assert all(job["held"] for job in jobs)
    assert not list(tmp_path.glob("slurm-*.out"))


def test_wide_gpu_named_error_is_not_a_refusal_and_queued_job_is_cleaned(
    tmp_path: Path,
) -> None:
    outcome = run_check(
        tmp_path,
        config={
            "fail_after_queue_pairs": [["no GPU request", ""]],
            "queue_fail_message": "sbatch: error: gres/gpu:1 failed while parsing --gpus",
        },
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 1
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Case"] == "no GPU request"
    assert rows[0]["Command-line candidate"] == ""
    assert rows[0]["Result"] == "could not tell"
    assert rows[0]["Reason"] == "other"
    assert "A held job may remain" not in outcome.stderr
    assert_no_private(outcome)


def test_exact_refusal_still_looks_up_and_cancels_a_queued_job(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={
            "queue_on_refusal": True,
            "refuse_pairs": [["no GPU request", "--gres=none", "gres"]],
        },
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("sbatch")) == 2
    jobs = outcome.jobs()
    assert len(jobs) == 2
    assert all(job["state"] == "CANCELLED" for job in jobs)
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Command-line candidate"] == "--gres=none"
    assert rows[0]["Result"] == "could not tell"
    assert rows[0]["Reason"] == "gres"
    assert "A held job may remain" not in outcome.stderr
    assert_no_private(outcome)


def test_signal_with_empty_squeue_listing_reports_recovery(tmp_path: Path) -> None:
    config = {
        "hang_sbatch": {"case": "no GPU request", "candidate": "", "print_id": False},
        "squeue_empty": True,
    }
    proc, state = start_check(tmp_path, config=config)
    wait_for(state / "hang_sbatch")
    proc.send_signal(signal.SIGTERM)
    outcome = finish(proc, state)

    assert outcome.returncode == 128 + signal.SIGTERM
    assert len(outcome.calls("sbatch")) == 1
    assert len(outcome.calls("squeue")) == 1
    assert outcome.jobs()[0]["state"] == "PENDING"
    assert "A held job may remain" in outcome.stderr
    assert "List jobs: squeue --me --name=" in outcome.stderr
    assert 'Cancel jobs: scancel --user="$USER" --name=' in outcome.stderr
    assert_no_private(outcome)


def test_signal_with_failed_squeue_reports_recovery(tmp_path: Path) -> None:
    config = {
        "hang_sbatch": {"case": "no GPU request", "candidate": "", "print_id": False},
        "squeue_fail": True,
    }
    proc, state = start_check(tmp_path, config=config)
    wait_for(state / "hang_sbatch")
    proc.send_signal(signal.SIGHUP)
    outcome = finish(proc, state)

    assert outcome.returncode == 128 + signal.SIGHUP
    assert len(outcome.calls("squeue")) == 1
    assert outcome.jobs()[0]["state"] == "PENDING"
    assert "A held job may remain" in outcome.stderr
    assert "List jobs: squeue --me --name=" in outcome.stderr
    assert 'Cancel jobs: scancel --user="$USER" --name=' in outcome.stderr
    assert_no_private(outcome)


def test_unclear_with_known_id_and_failed_squeue_reports_name_and_cancels(
    tmp_path: Path,
) -> None:
    outcome = run_check(
        tmp_path,
        config={
            "hang_sbatch": {
                "case": "no GPU request",
                "candidate": "",
                "print_id": True,
            },
            "squeue_fail": True,
        },
        args=("--approved", "--timeout", "2"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("squeue")) == 1
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    assert "A held job may remain" in outcome.stderr
    assert "List jobs: squeue --me --name=" in outcome.stderr
    assert 'Cancel jobs: scancel --user="$USER" --name=' in outcome.stderr
    assert "Job recovery command" not in outcome.stderr
    assert_no_private(outcome)


def test_signal_during_name_lookup_cleans_up_known_job_id(tmp_path: Path) -> None:
    driver = (
        "import importlib.util, pathlib, sys, time\n"
        "spec = importlib.util.spec_from_file_location('verify', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['verify'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "def lookup(run):\n"
        "    marker = pathlib.Path('in_lookup')\n"
        "    if not marker.exists():\n"
        "        marker.write_text('1')\n"
        "        time.sleep(30)\n"
        "    return []\n"
        "mod._lookup_by_name = lookup\n"
        "sys.exit(mod.main(['--approved', '--timeout', '5']))\n"
    )
    env = prepare(
        tmp_path,
        config={"id_then_fail_pairs": [["no GPU request", ""]], "scancel_noop": True},
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", driver, str(SCRIPT)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    wait_for(tmp_path / "in_lookup", timeout=30)
    proc.send_signal(signal.SIGTERM)
    outcome = finish(proc, tmp_path / "state", timeout=20)

    assert outcome.returncode == 128 + signal.SIGTERM
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "PENDING"
    cancels = outcome.calls("scancel")
    assert len(cancels) == 3
    assert all(call["job_id"] == jobs[0]["id"] for call in cancels)
    assert f"scancel {jobs[0]['id']}" in outcome.stderr
    assert "A held job may remain" in outcome.stderr
    assert_no_private(outcome)


def test_garbage_scontrol_output_is_not_cancel_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_run(argv: tuple[str, ...], _timeout: float) -> script.CommandResult:
        calls.append(argv[0])
        if argv[0] == "scancel":
            return script.CommandResult(0, "", "")
        return script.CommandResult(0, "garbage\nJobState=CANCELLED\n", "")

    monkeypatch.setattr(script, "_run", fake_run)
    monkeypatch.setattr(script.time, "sleep", lambda _seconds: None)
    assert script._cancel_and_confirm(script.JobRef(7), 5) is False
    assert calls == ["scancel", "scontrol"] * 3


def test_garbage_squeue_lines_are_not_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        script,
        "_run",
        lambda _argv, _timeout: script.CommandResult(0, "not-a-job-id\n123\n", ""),
    )
    run = script.Run("nest-gpu-check-00000000", 5, ())
    assert script._lookup_by_name(run) is None


def test_failed_squeue_lookup_is_not_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        script,
        "_run",
        lambda _argv, _timeout: script.CommandResult(1, "", "squeue failure"),
    )
    run = script.Run("nest-gpu-check-00000000", 5, ())
    assert script._lookup_by_name(run) is None


def test_invalid_job_id_response_counts_as_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_run(argv: tuple[str, ...], _timeout: float) -> script.CommandResult:
        calls.append(argv[0])
        if argv[0] == "scancel":
            return script.CommandResult(0, "", "")
        return script.CommandResult(1, "", "slurm_load_jobs error: Invalid job id specified\n")

    monkeypatch.setattr(script, "_run", fake_run)
    assert script._cancel_and_confirm(script.JobRef(7), 5) is True
    assert calls == ["scancel", "scontrol"]


def test_failed_squeue_after_refusal_is_not_no_job(tmp_path: Path) -> None:
    outcome = run_check(
        tmp_path,
        config={
            "refuse_pairs": [["no GPU request", "--gres=none", "gres"]],
            "squeue_fail": True,
        },
        args=("--approved", "--timeout", "5"),
    )

    assert outcome.returncode == 1
    assert len(outcome.calls("squeue")) == 1
    rows = table_rows(outcome.stdout)
    assert len(rows) == 1
    assert rows[0]["Result"] == "could not tell"
    assert rows[0]["Reason"] == "gres"
    assert "A held job may remain" in outcome.stderr
    assert "List jobs: squeue --me --name=" in outcome.stderr
    assert 'Cancel jobs: scancel --user="$USER" --name=' in outcome.stderr
    assert_no_private(outcome)


def test_running_state_is_not_cancel_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_run(argv: tuple[str, ...], _timeout: float) -> script.CommandResult:
        calls.append(argv[0])
        if argv[0] == "scancel":
            return script.CommandResult(0, "", "")
        return script.CommandResult(0, "JobId=7 JobName=x\n   JobState=RUNNING Reason=None\n", "")

    monkeypatch.setattr(script, "_run", fake_run)
    monkeypatch.setattr(script.time, "sleep", lambda _seconds: None)
    assert script._cancel_and_confirm(script.JobRef(7), 5) is False
    assert calls == ["scancel", "scontrol"] * 3


def test_run_job_name_is_unique_per_run(tmp_path: Path) -> None:
    names = []
    for index in range(2):
        outcome = run_check(
            tmp_path / f"run-{index}",
            config={"refuse_pairs": [["no GPU request", "", "option"]]},
            args=("--approved", "--timeout", "5"),
        )
        assert outcome.returncode == 1
        calls = outcome.calls("sbatch")
        assert len(calls) == 1
        names.append(calls[0]["job_name"])
    assert len(set(names)) == 2
    for name in names:
        assert name.startswith("nest-gpu-check-")
        assert len(name) == len("nest-gpu-check-") + 8


def test_signal_during_table_printing_prints_table_and_exits_signal_code(
    tmp_path: Path,
) -> None:
    driver = (
        "import importlib.util, pathlib, sys, time\n"
        "spec = importlib.util.spec_from_file_location('verify', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['verify'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "original = mod._print_table\n"
        "def slow_print(rows):\n"
        "    pathlib.Path('table_ready').write_text('1')\n"
        "    time.sleep(1.0)\n"
        "    original(rows)\n"
        "mod._print_table = slow_print\n"
        "sys.exit(mod.main(['--approved', '--timeout', '5']))\n"
    )
    env = prepare(
        tmp_path,
        config={
            "refuse_cases": block_later_cases("no GPU request"),
            "refuse_all_candidates": "gres",
            "accept_pairs": [["no GPU request", "--gres=none"]],
        },
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", driver, str(SCRIPT)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    wait_for(tmp_path / "table_ready", timeout=30)
    proc.send_signal(signal.SIGTERM)
    outcome = finish(proc, tmp_path / "state", timeout=20)

    assert outcome.returncode == 128 + signal.SIGTERM
    rows = table_rows(outcome.stdout)
    assert len(rows) == 90
    assert "Traceback" not in outcome.stderr
    assert_no_private(outcome)


def test_check_flushes_table_and_keeps_signals_deferred(tmp_path: Path) -> None:
    driver = (
        "import importlib.util, json, os, signal, sys\n"
        "from pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('verify', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['verify'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "class Out:\n"
        "    def __init__(self):\n"
        "        self.text = ''\n"
        "        self.flushed_after_table = False\n"
        "    def write(self, value):\n"
        "        self.text += value\n"
        "    def flush(self):\n"
        "        self.flushed_after_table = '| case |' in self.text.lower()\n"
        "out = Out()\n"
        "sys.stdout = out\n"
        "def matrix(run):\n"
        "    run.rows.append(mod.Row('case', 'candidate', 'accepted'))\n"
        "mod._run_matrix = matrix\n"
        "original = mod._print_table\n"
        "def table(rows):\n"
        "    original(rows)\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "mod._print_table = table\n"
        "code = mod._check(5, ())\n"
        "Path('check_result.json').write_text(json.dumps({"
        "'code': code, 'flushed': out.flushed_after_table, "
        "'deferred': mod._defer_signals, 'text': out.text}))\n"
    )
    subprocess.run(
        [sys.executable, "-c", driver, str(SCRIPT)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    result = json.loads((tmp_path / "check_result.json").read_text(encoding="utf-8"))
    assert result["code"] == 128 + signal.SIGTERM
    assert result["flushed"] is True
    assert result["deferred"] is True
    assert "| case | candidate | accepted | - | - | - |" in result["text"]


def test_signal_during_error_cleanup_still_cancels_job_and_prints_table(
    tmp_path: Path,
) -> None:
    driver = (
        "import importlib.util, json, os, sys\n"
        "from pathlib import Path\n"
        "spec = importlib.util.spec_from_file_location('verify', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['verify'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "state = Path(os.environ['FAKE_SLURM_STATE'])\n"
        "job = {'id': 1001, 'case': 'no GPU request', 'candidate': '', "
        "'job_name': 'x', 'state': 'PENDING', 'held': True, 'cluster': None, "
        "'tres': 'cpu=1', 'fields': {}}\n"
        "(state / 'jobs' / '1001.json').write_text(json.dumps(job))\n"
        "def broken(run):\n"
        "    run.started = True\n"
        "    run.current = mod.JobRef(1001)\n"
        "    raise RuntimeError('simulated matrix error')\n"
        "mod._run_matrix = broken\n"
        "sys.exit(mod.main(['--approved', '--timeout', '5']))\n"
    )
    env = prepare(tmp_path, config={"delay_scancel": 1.0})
    proc = subprocess.Popen(
        [sys.executable, "-c", driver, str(SCRIPT)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    wait_for(tmp_path / "state" / "delay_scancel", timeout=30)
    proc.send_signal(signal.SIGTERM)
    outcome = finish(proc, tmp_path / "state", timeout=20)

    assert outcome.returncode == 128 + signal.SIGTERM
    jobs = outcome.jobs()
    assert len(jobs) == 1
    assert jobs[0]["state"] == "CANCELLED"
    assert "Site check failed before completion" in outcome.stderr
    assert "A held job may remain" not in outcome.stderr
    assert "| Case | Command-line candidate | Result | Reason | TRES | GPU TRES |" in outcome.stdout
    assert "Traceback" not in outcome.stderr
    assert_no_private(outcome)


def test_parsable_job_id_parsing() -> None:
    assert script.parse_job_id("123\n") == script.JobRef(123)
    assert script.parse_job_id("123;cluster.example\n") == script.JobRef(123, "cluster.example")
    assert script.parse_job_id(" 123 ") == script.JobRef(123)
    ref = script.parse_job_id("123;cluster.example\n")
    assert ref is not None
    assert ref.cluster_args == ("--clusters=cluster.example",)
    assert ref.show_argv == ("scontrol", "--clusters=cluster.example", "show", "job", "123")
    assert ref.cancel_argv == ("scancel", "--clusters=cluster.example", "123")
    assert ref.cancel_command == "scancel --clusters=cluster.example 123"
    plain = script.parse_job_id("123")
    assert plain is not None
    assert plain.show_argv == ("scontrol", "show", "job", "123")
    assert plain.cancel_command == "scancel 123"
    for bad in (
        "",
        "Submitted batch job 123",
        "not-a-job-id",
        "0",
        "-1",
        "00123",
        "123;host\nwarning",
        "123 ;host",
        "123;",
        "123;bad/host",
        "1" * 21,
    ):
        assert script.parse_job_id(bad) is None, bad


def test_tres_job_and_state_parsing() -> None:
    output = (
        "JobId=7 JobName=survey\n"
        "   Account=secret\n"
        "   NodeList=secret\n"
        "   JobState=PENDING Reason=None\n"
        "   ReqTRES=cpu=1,mem=1G,node=1,gres/gpu=0\n"
    )
    data = script._parse_job(output)
    assert data is not None
    assert data.tres == "cpu=1,mem=1G,node=1,gres/gpu=0"
    assert script._parse_job("JobId=7 ReqTRES=cpu=1,gres/gpu:a100=1") == script.JobData(
        "cpu=1,gres/gpu:a100=1", ("ReqTRES=gres/gpu:a100=1",)
    )
    old_slurm = "JobId=7 TRES=cpu=1,mem=1G,gres/gpu=1\nJobState=CANCELLED\n"
    assert script._parse_job(old_slurm) == script.JobData(
        "cpu=1,mem=1G,gres/gpu=1", ("TRES=gres/gpu=1",)
    )
    old_gres = "JobId=7 TRES=cpu=1,mem=1G,node=1,gres:gpu:1\nJobState=CANCELLED\n"
    assert script._parse_job(old_gres) == script.JobData(
        "cpu=1,mem=1G,node=1,gres:gpu:1", ("TRES=gres:gpu:1",)
    )
    old_field = script._parse_job(
        "JobId=7 ReqTRES=cpu=1\nJobState=PENDING\nTresPerNode=gres:gpu:1\n"
    )
    assert old_field == script.JobData("cpu=1", ("TresPerNode=gres:gpu:1",))
    fields = (
        "JobId=7 ReqTRES=cpu=1,gres/gpu=1\n"
        "JobState=PENDING\n"
        "TresPerJob=gres/gpu:1\n"
        "TresPerNode=gres/gpu:1\n"
        "TresPerSocket=gres/gpu:1\n"
        "TresPerTask=gres/gpu:1\n"
        "CpusPerTres=gres/gpu:4\n"
        "MemPerTres=gres/gpu:10G\n"
    )
    data = script._parse_job(fields)
    assert data is not None
    assert data.tres == "cpu=1,gres/gpu=1"
    assert data.gpu_items == (
        "ReqTRES=gres/gpu=1",
        "TresPerJob=gres/gpu:1",
        "TresPerNode=gres/gpu:1",
        "TresPerSocket=gres/gpu:1",
        "TresPerTask=gres/gpu:1",
        "CpusPerTres=gres/gpu:4",
        "MemPerTres=gres/gpu:10G",
    )
    for bad in (
        "JobId=7",
        "ReqTRES=host.example",
        "ReqTRES=/private/path",
        "ReqTRES=cpu=1,,node=1",
        "ReqTRES=cpu=1, bad=2",
        "ReqTRES=cpu=1\nReqTRES=cpu=2",
        f"ReqTRES=cpu=1,mem={'1' * 200}",
        "ReqTRES=cpu=1\nTresPerNode=bad,,x",
    ):
        assert script._parse_job(bad) is None, bad
    job = script.JobRef(7)
    submit_line = (
        "JobId=7 JobName=survey\n"
        "   SubmitLine=sbatch --parsable --hold /tmp/with space/case.sbatch\n"
        "   JobState=CANCELLED Reason=None\n"
        "   ReqTRES=cpu=1\n"
    )
    assert script._confirmed_cancelled(submit_line, job) is True
    assert script._confirmed_cancelled(output, job) is False
    for bad in (
        "JobId=7",
        "JobId=7\nJobState=RUNNING\n",
        "JobId=7\nJobState=PENDING\nJobState=RUNNING\n",
        "JobId=7\nJobId=7\nJobState=CANCELLED\n",
        "JobState=CANCELLED\nJobId=7\n",
        "JobId=8\nJobState=CANCELLED\n",
        "JobId=7\nJobState=NOT SAFE\n",
        "JobId=7\nJobState=bad-state\n",
        "JobId=7\nJobState=NOT=CANCELLED\n",
    ):
        assert script._confirmed_cancelled(bad, job) is False, bad


def test_task_and_socket_cases_include_required_companion_directives() -> None:
    scripts = {case.label: case.script() for case in script.CASES}
    for label in (
        "--gpus-per-task=1",
        "--tres-per-task=gres/gpu=1",
        "--tres-per-task=gres/shard=1",
        "--tres-per-task=gres/mps=25",
    ):
        assert "#SBATCH --ntasks=1" in scripts[label], label
    assert "#SBATCH --sockets-per-node=1" in scripts["--gpus-per-socket=1"]


def test_cases_cover_cpu_only_gpu_request_families() -> None:
    from nest.backends.slurm import batch_script_gpu_requests, batch_script_unsupported_directive

    for case in script.CASES:
        text = case.script()
        if case.label == "no GPU request":
            assert batch_script_gpu_requests(text) == ()
            assert batch_script_unsupported_directive(text) is None
        else:
            assert batch_script_gpu_requests(text), case.label
