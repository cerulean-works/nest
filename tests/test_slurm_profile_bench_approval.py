"""Approval-gated submission, budget rules and sacct reconciliation of the Slurm
launch-setting benchmark (benchmarks/slurm-profiles), against FakeHpc. No real
Slurm or container command runs: `sbatch`, `srun`, `sacct`, `scontrol`,
`apptainer` and `uv` are FakeHpc's shims."""

import copy
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fake_hpc import FakeHpc

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "benchmarks" / "slurm-profiles"
HARNESS = BENCH / "nest_bench.py"

if not HARNESS.is_file():
    raise unittest.SkipTest("requires the repository's benchmarks/")

spec = importlib.util.spec_from_file_location("nest_bench_approval", HARNESS)
assert spec is not None and spec.loader is not None
bench = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bench
spec.loader.exec_module(bench)

PLATFORM = "example-gpu"
CANDIDATE: dict = {}
CANDIDATE_RUNNER: dict = {}


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


PACKAGES = {"demo-math": "1.2.3"}
"""The packages the benchmark lock of the tests names for the job's platform, and the
environment holds."""
TARGET = {"platform": "x86_64-manylinux_2_39", "python": "3.14"}
"""The platform and Python version the tests plan the lock's packages for."""
ELSEWHERE = "sys_platform == 'win32'"
"""A marker of a package that the target does not install."""

LOCK_HEAD = (
    'version = 1\n\nrequires-python = ">=3.9"\n\n[[package]]\nname = "bench"\nversion = "0"\n'
    'source = { virtual = "." }\n'
)


def lock_text(packages, markers=None):
    """
    A `uv.lock` whose project is virtual and depends on `packages` (`name: version`). As
    in a real lock, a package is installed only because the project depends on it;
    `markers` gives the marker of a dependency that is installed only where it holds.
    """
    requirements = "".join(
        f'    {{ name = "{name}"'
        + (f', marker = "{markers[name]}"' if markers and name in markers else "")
        + " },\n"
        for name in packages
    )
    return (
        LOCK_HEAD
        + (f"dependencies = [\n{requirements}]\n" if requirements else "")
        + "".join(
            f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            for name, version in packages.items()
        )
    )


def venv_of(environment):
    """A new, empty virtual environment of this Python at `environment`."""
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(environment)],
        check=True,
        capture_output=True,
    )


def install(environment, packages):
    """Puts into the venv at `environment` one distribution per name: version."""
    import site

    # An interpreter may name more than one place; the proof reads them all.
    site_packages = site.getsitepackages(prefixes=[str(environment)])[0]
    for name, version in packages.items():
        info = Path(site_packages) / f"{name.replace('-', '_')}-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        # As an installer writes it: the distribution's own files, each listed.
        (info / "RECORD").write_text(f"{info.name}/METADATA,,\n{info.name}/RECORD,,\n")


def package_whose_import_leaves_a_trace(environment: Path, name="torch", *, whole=True) -> Path:
    """Installs into the environment a package `name` that, when imported, writes
    a file next to itself; returns that file. Its module is in the `RECORD`, as an
    installer writes it, so the distribution is whole."""
    import site

    folder = Path(site.getsitepackages(prefixes=[str(environment)])[0])
    if whole:  # `whole=False`: the distribution is installed already, as the plan names it
        install(environment, {name: "0.0.0"})
    module = folder / name / "__init__.py"
    code = (
        "from pathlib import Path\nPath(__file__).with_name('imported').write_text('imported\\n')\n"
    )
    module.parent.mkdir()
    module.write_text(code)
    record = folder / f"{name}-0.0.0.dist-info" / "RECORD"
    digest = hashlib.sha256(code.encode()).hexdigest()
    record.write_text(
        record.read_text() + f"{name}/__init__.py,sha256:{digest},{len(code.encode())}\n"
    )
    return module.with_name("imported")


def make_candidate(directory, packages=None, *, installed=None, markers=None):
    """
    A candidate, and a runner whose image file and lock exist on disk: the runner
    starts `apptainer` (FakeHpc's shim) with the image, and uv (the shim) starts
    the interpreter in the lock's project, whose environment is a venv of this
    Python. The lock names `packages` (PACKAGES by default), with the markers of
    `markers`, and the environment holds `installed` (by default `packages`).
    """
    directory = Path(directory)
    packages = PACKAGES if packages is None else packages
    environment = directory / "environment"
    environment.mkdir(parents=True, exist_ok=True)
    (environment / "pyproject.toml").write_text('[project]\nname = "bench"\nversion = "0"\n')
    venv_of(environment / ".venv")
    install(environment / ".venv", packages if installed is None else installed)
    image = directory / "runtime.sif"
    image.write_bytes(b"fake image\n")
    lock = environment / "uv.lock"
    lock.write_text(lock_text(packages, markers))
    candidate = {"nest_commit": "a" * 40, "runtime_image": "sha256:" + "c" * 64}
    runner = {
        "container": "apptainer",
        "image": {"path": str(image), "sha256": sha256_of(image)},
        "environment_lock": {"path": str(lock), "sha256": sha256_of(lock)},
        # The interpreter uv starts in that environment is this Python.
        "interpreter_sha256": sha256_of(Path(sys.executable).resolve()),
        "target": dict(TARGET),
    }
    return candidate, runner


@pytest.fixture(scope="session")
def tools(tmp_path_factory):
    """FakeHpc's tools directory, whose `uv` answers the two commands planning asks."""
    return FakeHpc(
        tmp_path_factory.mktemp("tools"), nvidia_driver=False, project_checkout=False
    ).controller_settings()


@pytest.fixture(autouse=True)
def uv_of_the_tools(tools, monkeypatch):
    """Planning runs uv, so the shim is first on `PATH` of every test; where the
    shim reads the lock and what it says about the platform are the tools' own."""
    for name, value in tools.items():
        monkeypatch.setenv(name, value)


def unit_proof(plan):
    """What one rank's proof establishes for a plan, without a job having run."""
    lock = plan["runner"]["environment_lock"]
    return {
        "image": {"sha256": plan["runner"]["image"]["sha256"]},
        "environment_lock": {"sha256": lock["sha256"]},
        "environment": {"prefix": str(Path(lock["path"]).parent / ".venv")},
    }


def unit_reconcile(plan, approval, ledger, rows):
    """`reconcile_accounting` after a run whose jobs each proved their runtime."""
    proofs = {
        entry["index"]: bench.proof_summary([unit_proof(plan), unit_proof(plan)], [])
        for entry in ledger["entries"]
    }
    return bench.reconcile_accounting(plan, approval, ledger, rows, proofs=proofs)


@pytest.fixture(autouse=True, scope="session")
def _candidate_files(tmp_path_factory):
    candidate, runner = make_candidate(tmp_path_factory.mktemp("candidate"))
    CANDIDATE.update(candidate)
    CANDIDATE_RUNNER.update(runner)


def profile():
    value = json.loads((BENCH / "profiles" / "nano4-h200.json").read_text())
    value["platform"] = PLATFORM
    value["description"] = "Placeholder Platform for tests."
    value["applicability"] = {"partition": {"value": "gpu-partition", "origin": "assumed"}}
    return bench.validate_profile(value)


def matrix(**changes):
    value = {
        "schema": bench.MATRIX_SCHEMA,
        "name": "example-binding",
        "profile": "profile.json",
        "candidate": dict(CANDIDATE),
        "allocation": {
            "partition": "gpu-partition",
            "account": "bench-account",
            "nodes": 1,
            "gpus_per_node": 2,
            "cpus_per_task": 2,
            "memory": "8G",
            "time": "00:10:00",
        },
        "runner": copy.deepcopy(CANDIDATE_RUNNER),
        "workloads": [{"name": "probe"}],
        "variants": [
            {"name": "native", "srun": {}},
            {"name": "cores", "srun": {"cpu_bind": "cores"}},
        ],
        "baseline": "native",
        "jobs": 2,
        "rounds": 1,
        "warmup": 0,
        "trials": 1,
        "budget": {"max_jobs": 2, "max_gpu_hours": 1},
    }
    value.update(changes)
    return value


def plan_of(value=None):
    return bench.build_plan(
        value or matrix(), profile(), harness_sha256="0" * 64, packages=PACKAGES
    )


def approval_of(plan, **changes):
    fields = {
        "approver": "operator",
        "approved_at": now(),
        "expires_at": now() + timedelta(days=1),
        "claims_dir": "/placeholder/claims",
    }
    fields.update(changes)
    return bench.build_approval(plan, **fields)


def harness(*args, env=None):
    return subprocess.run(
        [sys.executable, "-I", "-S", str(HARNESS), *map(str, args)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def now():
    return datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def hpc(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # never the real claims directory
    # The job script makes its temporary directory under TMPDIR: each test its own,
    # as job IDs repeat between tests that run at the same time.
    (tmp_path / "job-tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "job-tmp"))
    fake = FakeHpc(tmp_path / "hpc", nvidia_driver=False, project_checkout=False)
    fake.accounting_from_request()
    return fake


def planned(tmp_path, value=None):
    """A plan directory written by the CLI, as the operator makes it."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "profile.json").write_text(json.dumps(profile()))
    (tmp_path / "matrix.json").write_text(json.dumps(value or matrix()))
    out = tmp_path / "plan"
    done = harness("plan", tmp_path / "matrix.json", "--out", out)
    assert done.returncode == 0, done.stderr
    return out, json.loads((out / "plan.json").read_text())


def approve(
    tmp_path, plan_dir, *, approved_at=None, expires=None, name="approval.json", claims=None
):
    approved_at = approved_at or now() - timedelta(hours=1)
    expires = expires or now() + timedelta(days=1)
    path = tmp_path / name
    done = harness(
        "approve",
        "--plan",
        plan_dir / "plan.json",
        "--approver",
        "operator",
        "--approved-at",
        bench.format_time(approved_at),
        "--expires",
        bench.format_time(expires),
        "--claims-dir",
        claims or claims_of(tmp_path),
        "--out",
        path,
    )
    assert done.returncode == 0, done.stderr
    return path, json.loads(path.read_text())


def claims_of(tmp_path):
    return tmp_path / "claims"


def submit(hpc, plan_dir, approval_path, digest):
    env = {**os.environ, **hpc.controller_settings()}
    return harness(
        "submit",
        "--plan",
        plan_dir / "plan.json",
        "--approval",
        approval_path,
        "--approval-digest",
        digest,
        "--poll-seconds",
        "0.01",
        "--max-wait-hours",
        "0.001",
        env=env,
    )


def reconcile(hpc, plan_dir, approval_path):
    env = {**os.environ, **hpc.controller_settings()}
    return harness(
        "reconcile", "--plan", plan_dir / "plan.json", "--approval", approval_path, env=env
    )


# ---------------------------------------------------------------- happy path


def test_approved_plan_runs_reconciles_and_reports_on_fake_hpc(tmp_path, hpc):
    plan_dir, plan = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    assert approval["plan"] == plan["digest"]
    assert approval["platform"] == PLATFORM
    assert approval["budget"] == {"jobs": 2, "nodes_per_job": 1, "max_gpu_hours": 1}

    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 0, done.stderr
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    assert ledger["finished"] is True and ledger["stopped"] is None
    assert ledger["approval"] == approval["digest"]
    assert [e["state"] for e in ledger["entries"]] == ["COMPLETED", "COMPLETED"]

    # One job at a time, with the plan's allocation on the command line and never
    # --exclusive; the scripts that ran are the planned ones.
    calls = hpc.calls("sbatch")
    assert [c["script"] for c in calls] == [None, None]  # the script goes on stdin
    for index, call in enumerate(calls):
        assert call["flags"] == ["--parsable", *bench.sbatch_options(plan, index)]
        assert "--no-requeue" in call["flags"]
        assert not any(flag.startswith("--exclusive") for flag in call["flags"])
        assert call["cwd"] == str(plan_dir)
        spooled = (hpc.state / f"job-{call['job_id']}.sbatch").read_text()
        assert spooled == bench.render_job(plan, index)

    done = reconcile(hpc, plan_dir, approval_path)
    assert done.returncode == 0, done.stderr
    assert all("--duplicates" in c["argv"] for c in hpc.calls("sacct"))
    accounting = json.loads((plan_dir / "accounting.json").read_text())
    assert accounting["reconciled"] is True, accounting["problems"]
    assert [j["alloc_tres"] for j in accounting["jobs"]] == ["cpu=4,mem=8G,node=1,gres/gpu=2"] * 2
    # Two jobs of one second on two GPUs each.
    assert accounting["gpu_hours_used"] == 0.0012  # 4 GPU-seconds, rounded up

    report_path = tmp_path / "report.json"
    done = harness(
        "report",
        "--plan",
        plan_dir / "plan.json",
        "--results",
        plan_dir / "results",
        "--accounting",
        plan_dir / "accounting.json",
        "--out",
        report_path,
    )
    assert done.returncode == 0, done.stderr
    report = json.loads(report_path.read_text())
    assert report["schema"] == "nest.bench.report/v3"
    assert report["verdict"] == "ok" and report["problems"] == []
    assert report["plan"] == plan["digest"]
    assert report["candidate"] == CANDIDATE
    assert report["harness_sha256"] == plan["harness_sha256"]
    assert report["approval"]["digest"] == approval["digest"]
    assert report["accounting"]["digest"] == accounting["digest"]
    job_ids = [entry["job_id"] for entry in ledger["entries"]]
    assert [p["job_id"] for p in report["provenance"]] == job_ids
    assert all(p["state"] == "COMPLETED" for p in report["provenance"])
    assert sorted(report["jobs"]) == job_ids
    for variant in ("native", "cores"):
        assert report["variants"][variant]["status"] in ("ok", "binding-not-effective")
        assert report["variants"][variant]["steps"]["complete"] == 2
    # Every job proved, inside its containers, the image and lock the plan names.
    assert report["proof"]["approved"] == {
        "container": "apptainer",
        "image": CANDIDATE_RUNNER["image"],
        "environment_lock": CANDIDATE_RUNNER["environment_lock"],
        "interpreter_sha256": CANDIDATE_RUNNER["interpreter_sha256"],
        "target": CANDIDATE_RUNNER["target"],
        "packages": PACKAGES,
    }
    assert report["proof"]["method"] == bench.PROOF_METHOD
    assert plan["runner"]["target"] == CANDIDATE_RUNNER["target"]
    assert plan["runner"]["packages"] == PACKAGES
    for index, job_id in enumerate(job_ids):
        proof = report["proof"]["jobs"][str(job_id)]
        assert proof["matches"] is True and proof["ranks"] == 2, proof
        assert proof["image_sha256"] == CANDIDATE_RUNNER["image"]["sha256"]
        assert proof["environment_lock_sha256"] == CANDIDATE_RUNNER["environment_lock"]["sha256"]
        assert accounting["jobs"][index]["proof"] == proof
        job_dir = plan_dir / "results" / str(job_id)
        assert sorted(p.name for p in (job_dir / "proof").iterdir()) == ["rank0.json", "rank1.json"]
        for record_path in job_dir.glob("*.rank*.json"):
            record = json.loads(record_path.read_text())
            assert record["runtime"]["image_path"] == CANDIDATE_RUNNER["image"]["path"]
        assert "apptainer version" in (job_dir / "versions.txt").read_text()


# ---------------------------------------------------------------- approval refusals


def test_submit_refuses_without_an_approval_and_with_another_digest(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    done = submit(hpc, plan_dir, tmp_path / "missing.json", "sha256:" + "0" * 64)
    assert done.returncode == 2 and "Cannot read" in done.stderr
    approval_path, _ = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, "sha256:" + "e" * 64)
    assert done.returncode == 2 and "is not the approved" in done.stderr
    assert hpc.calls("sbatch") == []
    assert not (plan_dir / "submissions.json").exists()


def test_submit_refuses_an_approval_of_another_plan(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    other_dir, _ = planned(tmp_path / "other", matrix(rounds=2))
    approval_path, approval = approve(tmp_path, other_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 2 and "an edited or different plan" in done.stderr
    assert hpc.calls("sbatch") == []


def test_submit_refuses_an_expired_or_future_approval(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    expired_path, expired = approve(
        tmp_path,
        plan_dir,
        approved_at=now() - timedelta(days=2),
        expires=now() - timedelta(minutes=1),
        name="expired.json",
    )
    done = submit(hpc, plan_dir, expired_path, expired["digest"])
    assert done.returncode == 2 and "not in force" in done.stderr
    future_path, future = approve(
        tmp_path,
        plan_dir,
        approved_at=now() + timedelta(hours=1),
        expires=now() + timedelta(days=1),
        name="future.json",
    )
    done = submit(hpc, plan_dir, future_path, future["digest"])
    assert done.returncode == 2 and "not in force" in done.stderr
    assert hpc.calls("sbatch") == []


def test_an_edited_approval_is_refused(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    edited = dict(approval, expires_at=bench.format_time(now() + timedelta(days=30)))
    approval_path.write_text(json.dumps(edited))
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 2 and "must not be edited" in done.stderr
    assert hpc.calls("sbatch") == []


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("platform", "other-gpu", "for Platform other-gpu"),
        ("budget", {"jobs": 2, "nodes_per_job": 1, "max_gpu_hours": 5}, "approved budget"),
        ("budget", {"jobs": 3, "nodes_per_job": 1, "max_gpu_hours": 1}, "approved budget"),
    ],
)
def test_check_approval_binds_platform_and_budget(field, value, message):
    plan = plan_of()
    approval = approval_of(
        plan,
        approver="operator",
        approved_at=now(),
        expires_at=now() + timedelta(days=1),
    )
    body = {k: v for k, v in approval.items() if k != "digest"}
    body[field] = value
    body["digest"] = bench.digest(body)
    with pytest.raises(bench.BenchError, match=message):
        bench.check_approval(plan, bench.validate_approval(body))


def test_approval_needs_a_real_candidate_and_a_sane_window():
    plan = plan_of(matrix(candidate={"nest_commit": "a" * 40}))
    with pytest.raises(bench.BenchError, match="no candidate runtime_image"):
        approval_of(
            plan, approver="operator", approved_at=now(), expires_at=now() + timedelta(days=1)
        )
    # Nothing approves an image or a lock the runner does not name.
    runner = copy.deepcopy(CANDIDATE_RUNNER)
    runner["image"] = None
    with pytest.raises(bench.BenchError, match="must name the image file and the environment lock"):
        plan_of(matrix(runner=runner))
    with pytest.raises(bench.BenchError, match="must be after"):
        approval_of(plan_of(), approver="operator", approved_at=now(), expires_at=now())
    with pytest.raises(bench.BenchError, match="approving operator"):
        approval_of(
            plan_of(), approver=" ", approved_at=now(), expires_at=now() + timedelta(days=1)
        )


def test_synthetic_plans_cannot_be_approved():
    synthetic = bench.validate_profile(
        json.loads((BENCH / "profiles" / "synthetic-contrast.json").read_text())
    )
    value = matrix()
    value["allocation"].update(gpus_per_node=0, memory=None)
    value["workloads"] = [{"name": "probe"}]
    value["variants"] = [{"name": "native", "srun": {}}]
    value["budget"] = {"max_jobs": 2, "max_gpu_hours": 0}
    plan = bench.build_plan(value, synthetic, harness_sha256="0" * 64, packages=PACKAGES)
    with pytest.raises(bench.BenchError, match="synthetic"):
        approval_of(
            plan, approver="operator", approved_at=now(), expires_at=now() + timedelta(days=1)
        )


def test_an_edited_job_script_or_harness_is_refused(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    script = plan_dir / "job-1.sbatch"
    original = script.read_text()
    script.write_text(original.replace("#!/bin/bash\n", "#!/bin/bash\n#SBATCH --exclusive\n"))
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 2 and "must not be edited" in done.stderr
    script.write_text(original)
    with open(plan_dir / "nest_bench.py", "a") as harness_copy:
        harness_copy.write("\n# edited\n")
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 2 and "not the harness" in done.stderr
    assert hpc.calls("sbatch") == []


def test_files_edited_during_the_run_stop_it_before_the_next_sbatch(tmp_path, hpc, monkeypatch):
    """Before each job, submit checks the plan directory and the approval again."""
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    for name, value in hpc.controller_settings().items():
        monkeypatch.setenv(name, value)
    calls = []

    def clock():
        calls.append(None)
        if len(calls) == 3:  # after job 0 ran, before job 1 is submitted
            (plan_dir / "job-1.sbatch").write_text("#!/bin/bash\n#SBATCH --exclusive\nexit 0\n")
        return now()

    ledger = bench.submit_plan(
        plan_dir, approval_path, approval["digest"], poll_seconds=0.01, now=clock
    )
    assert [e["state"] for e in ledger["entries"]] == ["COMPLETED"]
    assert (
        ledger["stopped"].startswith("before job 1:") and "must not be edited" in ledger["stopped"]
    )
    assert len(hpc.calls("sbatch")) == 1


def test_an_approval_expiring_between_jobs_stops_the_run(tmp_path, hpc, monkeypatch):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    for name, value in hpc.controller_settings().items():
        monkeypatch.setenv(name, value)
    times = iter([now(), now(), now() + timedelta(days=2)])
    ledger = bench.submit_plan(
        plan_dir,
        approval_path,
        approval["digest"],
        poll_seconds=0.01,
        now=lambda: next(times),
    )
    assert "the approval expired before job 1" in ledger["stopped"]
    assert len(hpc.calls("sbatch")) == 1


def test_a_queued_job_refuses_to_run_from_a_changed_plan_directory(tmp_path):
    """The job script checks the harness and plan.json SHA-256 before any step, so an
    edit after submission (while the job waits in the queue) never runs."""
    plan_dir, plan = planned(tmp_path)
    script = bench.render_job(plan, 0)
    env = {"PATH": os.environ["PATH"], "SLURM_SUBMIT_DIR": str(plan_dir), "SLURM_JOB_ID": "7"}
    with open(plan_dir / "nest_bench.py", "a") as harness_copy:
        harness_copy.write("\n# edited\n")
    done = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 1
    assert "the plan directory changed after planning" in done.stderr
    assert not (plan_dir / "results").exists()


def test_a_hand_made_plan_is_revalidated_before_approval_and_submission(tmp_path, hpc):
    plan_dir, plan = planned(tmp_path)
    forged = {k: v for k, v in plan.items() if k != "digest"}
    forged["name"] = "x\n#SBATCH --exclusive"
    forged["digest"] = bench.digest(forged)
    (plan_dir / "plan.json").write_text(json.dumps(forged))
    done = harness(
        "approve",
        "--plan",
        plan_dir / "plan.json",
        "--approver",
        "operator",
        "--expires",
        bench.format_time(now() + timedelta(days=1)),
        "--out",
        tmp_path / "approval.json",
    )
    assert done.returncode == 2 and "lowercase name" in done.stderr
    approval = approval_of(
        forged, approver="operator", approved_at=now(), expires_at=now() + timedelta(days=1)
    )
    (tmp_path / "forged-approval.json").write_text(json.dumps(approval))
    done = submit(hpc, plan_dir, tmp_path / "forged-approval.json", approval["digest"])
    assert done.returncode == 2 and "lowercase name" in done.stderr
    assert hpc.calls("sbatch") == []


def unit_run(jobs=(100, 101), submitted_at=None):
    """A plan, its approval and a finished ledger for `jobs`, without FakeHpc."""
    plan = plan_of()
    approval = approval_of(
        plan, approver="operator", approved_at=now(), expires_at=now() + timedelta(days=1)
    )
    submitted_at = submitted_at or now() + timedelta(minutes=5)
    ledger = {
        "schema": bench.SUBMISSIONS_SCHEMA,
        "plan": plan["digest"],
        "approval": approval["digest"],
        "scrubbed_environment": [],
        "slurm_conf": None,
        "entries": [
            {
                "index": i,
                "job_id": job,
                "cluster": "cluster",
                "submitted_at": bench.format_time(submitted_at),
                "argv": ["sbatch", "--parsable", *bench.sbatch_options(plan, i)],
                "state": "COMPLETED",
                "problems": [],
            }
            for i, job in enumerate(jobs)
        ],
        "stopped": None,
        "finished": True,
    }
    return plan, approval, ledger, str(int(submitted_at.timestamp()))


def unit_row(plan, job, index, submit, **changes):
    row = {
        "JobIDRaw": str(job),
        "Submit": submit,
        "State": "COMPLETED",
        "ExitCode": "0:0",
        "ElapsedRaw": "60",
        "Account": "bench-account",
        "Partition": "gpu-partition",
        "QOS": "normal",
        "AllocTRES": "cpu=4,mem=8G,node=1,gres/gpu=2",
        "NodeList": "node1",
        "Cluster": "cluster",
        "JobName": f"nest-bench-{plan['name']}-{index}",
        "User": "operator",
    }
    row.update(changes)
    return row


def test_reconcile_ignores_an_older_job_under_a_reused_id_and_needs_epoch_times():
    plan, approval, ledger, epoch = unit_run()
    old = str(int(epoch) - 30 * 86400)
    rows = [
        unit_row(plan, 100, 0, old),
        unit_row(plan, 100, 0, epoch),
        unit_row(plan, 101, 1, epoch),
    ]
    accounting = unit_reconcile(plan, approval, ledger, rows)
    assert accounting["reconciled"] is True, accounting["problems"]
    assert [j["records"] for j in accounting["jobs"]] == [1, 1]
    iso = [unit_row(plan, 100, 0, epoch), unit_row(plan, 101, 1, "2026-01-01T00:00:00")]
    accounting = unit_reconcile(plan, approval, ledger, iso)
    assert any("epoch seconds" in p for p in accounting["problems"])
    late = [unit_row(plan, 100, 0, epoch), unit_row(plan, 101, 1, str(int(epoch) + 86400))]
    accounting = unit_reconcile(plan, approval, ledger, late)
    assert any("not this submission's" in p for p in accounting["problems"])


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"ExitCode": "1:0"}, "exit code '1:0'"),
        ({"ExitCode": "0:9"}, "exit code '0:9'"),
        ({"JobName": "something-else"}, "job name 'something-else'"),
        ({"Cluster": "other"}, "cluster 'other'"),
        ({"AllocTRES": "cpu=4,node=1,gres/gpu=2,gres/gpu=2"}, "repeats gres/gpu"),
        ({"AllocTRES": "cpu=4,node=1,gres/gpu=two"}, "is not a count"),
        ({"AllocTRES": "cpu=4,node=1,,gres/gpu=2"}, "malformed AllocTRES"),
        ({"User": "someone-else"}, "different Slurm users"),
    ],
)
def test_reconcile_refuses_wrong_or_malformed_accounting(changes, message):
    plan, approval, ledger, epoch = unit_run()
    rows = [unit_row(plan, 100, 0, epoch), unit_row(plan, 101, 1, epoch, **changes)]
    accounting = unit_reconcile(plan, approval, ledger, rows)
    assert accounting["reconciled"] is False
    assert any(message in p for p in accounting["problems"]), accounting["problems"]


def test_reconcile_refuses_an_inconsistent_ledger():
    plan, approval, ledger, epoch = unit_run(jobs=(42, 42))
    rows = [unit_row(plan, 42, 0, epoch)]
    problems = unit_reconcile(plan, approval, ledger, rows)["problems"]
    assert any("share a Slurm job ID" in p for p in problems)
    plan, approval, ledger, epoch = unit_run()
    rows = [unit_row(plan, 100, 0, epoch), unit_row(plan, 101, 1, epoch)]
    ledger["finished"] = False
    problems = unit_reconcile(plan, approval, ledger, rows)["problems"]
    assert "the run did not finish" in problems
    ledger["finished"] = True
    ledger["entries"][1]["argv"] = ["sbatch", "--parsable", "--exclusive"]
    problems = unit_reconcile(plan, approval, ledger, rows)["problems"]
    assert any("not the planned one" in p for p in problems)


def test_load_submissions_checks_types(tmp_path):
    _, _, ledger, _ = unit_run()
    ledger["entries"][0]["job_id"] = "100"
    path = tmp_path / "submissions.json"
    path.write_text(json.dumps(ledger))
    with pytest.raises(bench.BenchError, match="job_id must be a positive integer"):
        bench.load_submissions(path)
    path.write_text(json.dumps(ledger).replace('"100"', "NaN"))
    with pytest.raises(bench.BenchError, match="NaN is not valid JSON"):
        bench.load_submissions(path)


def test_report_flags_results_swapped_between_planned_jobs(tmp_path, hpc):
    plan_dir, approval_path, jobs = submitted(tmp_path, hpc)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    results = plan_dir / "results"
    for job, index in zip(jobs, (1, 0), strict=True):
        (results / str(job) / "job-index").write_text(f"{index}\n")
        for record_path in (results / str(job)).glob("*.json"):
            record = json.loads(record_path.read_text())
            record["job_index"] = index
            record_path.write_text(json.dumps(record))
    done = report_of(plan_dir)
    assert done.returncode == 1
    assert any("different planned job" in p for p in json.loads(done.stdout)["problems"])


def test_a_plan_directory_is_submitted_at_most_once(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    assert submit(hpc, plan_dir, approval_path, approval["digest"]).returncode == 0
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 2 and "already submitted" in done.stderr
    assert len(hpc.calls("sbatch")) == 2
    # Replaying the approval from a pristine copy of the plan directory is refused too.
    copy_dir = tmp_path / "copy"
    planned_copy, _ = planned(copy_dir)
    done = submit(hpc, planned_copy, approval_path, approval["digest"])
    assert done.returncode == 2 and "was already submitted" in done.stderr
    assert len(hpc.calls("sbatch")) == 2
    # The ledger is created exclusively, so a concurrent run that finds it fails too.
    other_dir, _ = planned(tmp_path / "other")
    other_path, other = approve(tmp_path, other_dir, name="other.json")
    (other_dir / "submissions.json").write_text("")
    done = submit(hpc, other_dir, other_path, other["digest"])
    assert done.returncode == 2 and "already submitted" in done.stderr
    assert len(hpc.calls("sbatch")) == 2


def test_the_claims_directory_is_bound_into_the_approval(tmp_path, hpc):
    """A copied plan directory cannot reuse a GO by claiming somewhere else."""
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    assert approval["claims_dir"] == str(claims_of(tmp_path).resolve())
    assert submit(hpc, plan_dir, approval_path, approval["digest"]).returncode == 0
    assert len(hpc.calls("sbatch")) == 2
    copy_dir, _ = planned(tmp_path / "copy")
    # submit takes no claims directory of its own ...
    env = {**os.environ, **hpc.controller_settings()}
    done = harness(
        "submit",
        "--plan",
        copy_dir / "plan.json",
        "--approval",
        approval_path,
        "--approval-digest",
        approval["digest"],
        "--claims-dir",
        tmp_path / "elsewhere",
        env=env,
    )
    assert done.returncode == 2 and "--claims-dir" in done.stderr
    # ... and an approval naming another one is a different record, not the GO's.
    elsewhere_path, elsewhere = approve(
        tmp_path, copy_dir, name="elsewhere.json", claims=tmp_path / "elsewhere"
    )
    assert elsewhere["digest"] != approval["digest"]
    done = submit(hpc, copy_dir, elsewhere_path, approval["digest"])
    assert done.returncode == 2 and "not the approved" in done.stderr
    # An approval record edited to point elsewhere no longer matches its digest.
    edited = dict(approval, claims_dir=str(tmp_path / "elsewhere"))
    (tmp_path / "edited.json").write_text(json.dumps(edited))
    done = submit(hpc, copy_dir, tmp_path / "edited.json", approval["digest"])
    assert done.returncode == 2 and "does not match its digest" in done.stderr
    assert len(hpc.calls("sbatch")) == 2
    assert not (tmp_path / "elsewhere").exists()


def test_concurrent_submits_of_one_approval_claim_it_once(tmp_path, hpc):
    plan_dir, plan = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    copy_dir, _ = planned(tmp_path / "copy")
    claim = bench.claim_plan(plan, approval, plan_dir, now())
    assert json.loads(claim.read_text())["approval"] == approval["digest"]
    with pytest.raises(bench.BenchError, match="already submitted"):
        bench.claim_plan(plan, approval, copy_dir, now())
    claim.unlink()

    env = {**os.environ, **hpc.controller_settings()}
    command = [sys.executable, "-I", "-S", str(HARNESS), "submit", "--approval", str(approval_path)]
    command += ["--approval-digest", approval["digest"], "--poll-seconds", "0.01"]
    runs = [
        subprocess.Popen(
            [*command, "--plan", str(directory / "plan.json")],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for directory in (plan_dir, copy_dir)
    ]
    outcomes = sorted((run.wait(), run.communicate()[1]) for run in runs)
    assert [code for code, _ in outcomes] == [0, 2]
    assert "was already submitted" in outcomes[1][1]
    assert len(hpc.calls("sbatch")) == 2  # the winner's two jobs only


@pytest.mark.parametrize("change", ["edited", "removed"])
def test_an_approval_file_changed_mid_run_stops_before_the_next_sbatch(
    tmp_path, hpc, monkeypatch, change
):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    for name, value in hpc.controller_settings().items():
        monkeypatch.setenv(name, value)
    calls = []

    def clock():
        calls.append(None)
        if len(calls) == 3:  # after job 0 ran, before job 1 is submitted
            if change == "removed":
                approval_path.unlink()
            else:
                body = {k: v for k, v in approval.items() if k != "digest"}
                body["note"] = "widened after the GO"
                body["digest"] = bench.digest(body)
                approval_path.write_text(json.dumps(body))
        return now()

    ledger = bench.submit_plan(
        plan_dir, approval_path, approval["digest"], poll_seconds=0.01, now=clock
    )
    assert [e["state"] for e in ledger["entries"]] == ["COMPLETED"]
    assert ledger["stopped"].startswith("before job 1:")
    expected = "Cannot read" if change == "removed" else "not the approved"
    assert expected in ledger["stopped"]
    assert len(hpc.calls("sbatch")) == 1


@pytest.mark.parametrize(
    ("which", "what"), [("image", "image file"), ("environment_lock", "environment lock")]
)
def test_a_candidate_file_replaced_after_approval_is_refused(tmp_path, hpc, which, what):
    candidate, runner = make_candidate(tmp_path / "candidate")
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    path = Path(runner[which]["path"])
    original = path.read_bytes()
    path.write_bytes(original + b"# replaced\n")
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 2
    assert f"runner {what} {path} has SHA-256" in done.stderr
    path.unlink()
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 2 and "is missing" in done.stderr
    assert hpc.calls("sbatch") == []
    # approve verifies the files too: a plan whose runtime changed is not approvable.
    path.write_bytes(original + b"# replaced\n")
    done = harness(
        "approve",
        "--plan",
        plan_dir / "plan.json",
        "--approver",
        "operator",
        "--expires",
        bench.format_time(now() + timedelta(days=1)),
        "--out",
        tmp_path / "late.json",
    )
    assert done.returncode == 2 and f"runner {what}" in done.stderr


def test_a_candidate_file_replaced_between_jobs_stops_the_run(tmp_path, hpc, monkeypatch):
    candidate, runner = make_candidate(tmp_path / "candidate")
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    for name, value in hpc.controller_settings().items():
        monkeypatch.setenv(name, value)
    lock = Path(runner["environment_lock"]["path"])
    calls = []

    def clock():
        calls.append(None)
        if len(calls) == 3:
            lock.write_text("version = 2\n")
        return now()

    ledger = bench.submit_plan(
        plan_dir, approval_path, approval["digest"], poll_seconds=0.01, now=clock
    )
    assert [e["state"] for e in ledger["entries"]] == ["COMPLETED"]
    assert ledger["stopped"].startswith("before job 1: runner environment lock")
    assert len(hpc.calls("sbatch")) == 1


def test_a_queued_job_refuses_to_run_with_a_replaced_runtime(tmp_path):
    """The job checks the image file's and lock's SHA-256 on the host before any
    container, so either replaced while the job waits in the queue never runs."""
    candidate, runner = make_candidate(tmp_path / "candidate")
    plan_dir, plan = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    script = bench.render_job(plan, 0)
    assert runner["image"]["sha256"] in script
    assert runner["environment_lock"]["sha256"] in script
    runtime = Path(runner["image"]["path"])
    runtime.write_text("#!/bin/sh\necho swapped\n")
    env = {"PATH": os.environ["PATH"], "SLURM_SUBMIT_DIR": str(plan_dir), "SLURM_JOB_ID": "7"}
    done = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 1
    assert "the approved image file or environment lock changed" in done.stderr
    assert not (plan_dir / "results").exists()


def test_a_completed_job_without_a_proof_is_not_reconciled():
    plan, approval, ledger, epoch = unit_run()
    rows = [unit_row(plan, 100, 0, epoch), unit_row(plan, 101, 1, epoch)]
    accounting = bench.reconcile_accounting(plan, approval, ledger, rows)
    assert accounting["reconciled"] is False
    assert all(
        "no proof of the approved image and environment lock" in p for p in accounting["problems"]
    )
    accounting = bench.reconcile_accounting(
        plan, approval, ledger, rows, proofs={0: {"matches": False, "problems": ["rank 0: x"]}}
    )
    assert accounting["reconciled"] is False
    assert "job 0 (Slurm job 100): rank 0: x" in accounting["problems"]
    assert any("job 1 (Slurm job 101)" in p and "no proof" in p for p in accounting["problems"])


# ---------------------------------------------------------------- the in-job proof


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("in-sync", None),
        (
            "missing-environment",
            (
                "the environment is missing demo-math 1.2.3, which the plan installs on the job's "
                "platform"
            ),
        ),
        (
            "empty-environment",
            (
                "the environment is missing demo-math 1.2.3, which the plan installs on the job's "
                "platform"
            ),
        ),
        (
            "another-version",
            "the environment holds demo-math 1.2.4; the plan installs 1.2.3 on the job's platform",
        ),
        (
            "extra-package",
            (
                "the environment holds other 1.0, which the plan does not install on the job's "
                "platform"
            ),
        ),
        (
            "missing-package",
            "the environment is missing other 1.0, which the plan installs on the job's platform",
        ),
        # A package whose marker is for another platform is left out of the plan: an
        # environment without it is the plan's, and one holding it is not.
        ("package-of-another-platform", None),
        (
            "package-of-another-platform-installed",
            (
                "the environment holds only-elsewhere 2.0, which the plan does not install on the "
                "job's platform"
            ),
        ),
    ],
)
def test_a_job_whose_environment_is_not_the_plan_s_cannot_prove_it(tmp_path, hpc, change, message):
    """The job's uv words (`--frozen --no-sync`) never compare the environment with
    the lock, and uv makes an empty environment when there is none. The proof does
    compare them: only an environment holding exactly the packages the plan names
    for the job's platform, at the same versions, passes, and any other stops the
    job before a workload step. What the lock installs on that platform, markers
    included, is what planning wrote into the plan."""
    elsewhere = {"only-elsewhere": "2.0"}
    locked = (
        {**PACKAGES, "other": "1.0"}
        if change == "missing-package"
        else {**PACKAGES, **elsewhere}
        if change.startswith("package-of-another-platform")
        else None
    )
    markers = (
        {name: ELSEWHERE for name in elsewhere}
        if change.startswith("package-of-another-platform")
        else None
    )
    # The environment holds only what the plan installs; the marker case holds
    # what uv installs on the job's platform, where the marker does not hold.
    installed = PACKAGES if change.startswith("package-of-another-platform") else None
    candidate, runner = make_candidate(
        tmp_path / "candidate", locked, installed=installed, markers=markers
    )
    environment = Path(runner["environment_lock"]["path"]).parent / ".venv"
    if change == "missing-environment":
        shutil.rmtree(environment)  # uv makes an empty one when the job starts
    elif change == "empty-environment":
        shutil.rmtree(environment)
        venv_of(environment)
    elif change == "another-version":
        shutil.rmtree(environment)
        venv_of(environment)
        install(environment, {"demo-math": "1.2.4"})
    elif change == "extra-package":
        install(environment, {"other": "1.0"})
    elif change == "missing-package":
        shutil.rmtree(environment)
        venv_of(environment)
        install(environment, {"demo-math": "1.2.3"})
    elif change == "package-of-another-platform-installed":
        install(environment, elsewhere)
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    if change == "missing-environment":
        assert environment.is_dir()  # as real uv does: made, and empty
    if message is None:
        assert done.returncode == 0, done.stderr
        assert len(hpc.calls("sbatch")) == 2
        assert reconcile(hpc, plan_dir, approval_path).returncode == 0
        report = json.loads(report_of(plan_dir).stdout)
        assert report["verdict"] == "ok", report["problems"]
        assert all(job["matches"] is True for job in report["proof"]["jobs"].values())
        return
    assert done.returncode == 1, done.stderr
    assert len(hpc.calls("sbatch")) == 1
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    job = ledger["entries"][0]["job_id"]
    assert ledger["entries"][0]["state"] == "FAILED"
    assert "job 0 proof: rank(s) [0, 1] left no proof" not in ledger["stopped"]
    assert re.search(
        rf"job 0 proof: rank \d+: (the environment \S+ )?{re.escape(message)}", ledger["stopped"]
    ), ledger["stopped"]
    results = plan_dir / "results" / str(job)
    assert not (results / "steps.txt").exists() and list(results.glob("*.rank*.json")) == []
    proofs = sorted((results / "proof").glob("rank*.json"))
    assert proofs
    for path in proofs:
        record = json.loads(path.read_text())
        assert record["matches"] is False
        assert any(message in problem for problem in record["problems"]), record["problems"]
    assert reconcile(hpc, plan_dir, approval_path).returncode == 1
    assert json.loads(report_of(plan_dir).stdout)["verdict"] == "failed"


def test_ranks_that_find_no_environment_at_the_same_time_make_it_once(tmp_path, hpc):
    """The ranks of a proof step start together. With no environment each asks uv for
    one: every rank then runs in the same, empty environment, and none of them fails."""
    _, runner = make_candidate(tmp_path / "candidate")
    project = Path(runner["environment_lock"]["path"]).parent
    environment = project / ".venv"
    shutil.rmtree(environment)
    env = {**os.environ, **hpc.controller_settings()}
    runs = [
        subprocess.Popen(
            [
                str(hpc.bin / "uv"),
                "run",
                "--frozen",
                "--no-sync",
                "--project",
                str(project),
                "python",
                "-c",
                "import sys; print(sys.prefix)",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    answers = [(run.communicate(), run.returncode) for run in runs]
    assert [status for _, status in answers] == [0] * 8, answers
    assert {out.strip() for (out, _), _ in answers} == {str(environment)}, answers
    assert (environment / "pyvenv.cfg").is_file() and not list(environment.glob("*.lock"))


def runtime_of(tmp_path, container="apptainer"):
    """A candidate whose runner starts `container`, and its image file and lock."""
    candidate, runner = make_candidate(tmp_path / "candidate")
    runner["container"] = container
    return (
        candidate,
        runner,
        Path(runner["image"]["path"]),
        Path(runner["environment_lock"]["path"]),
    )


def job_results(plan_dir, job):
    """What the job left under `results/<job>`: its proofs, its steps and its records."""
    results = plan_dir / "results" / str(job)
    proofs = {p.name: json.loads(p.read_text()) for p in sorted((results / "proof").glob("*.json"))}
    return (
        results,
        proofs,
        (results / "steps.txt").read_text() if (results / "steps.txt").exists() else "",
        [p.name for p in sorted(results.glob("*.rank*.json"))],
    )


@pytest.mark.parametrize("container", ["apptainer", "singularity"])
@pytest.mark.parametrize(
    ("replaced", "what"),
    [("image", "the image file"), ("environment_lock", "the environment lock")],
)
def test_a_job_whose_runtime_is_swapped_after_the_host_check_stops_unproved(
    tmp_path, hpc, container, replaced, what
):
    """The approved paths pass the job's own check on the host, and are the words on
    the command line; then a site wrapper, or a file changed on the shared file
    system, puts another runtime in use. The proof reads what is in use inside the
    container, so it fails and no workload step starts."""
    candidate, runner, image, lock = runtime_of(tmp_path, container)
    approved = runner[replaced]["sha256"]
    if replaced == "image":
        other = tmp_path / "other.sif"
        other.write_bytes(b"an image nobody approved\n")
        hpc.container_starts(other)
        found = sha256_of(other)
    else:
        hpc.container_replaces(lock, "version = 2\n")
        found = hashlib.sha256(b"version = 2\n").hexdigest()
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1, done.stderr
    assert len(hpc.calls("sbatch")) == 1  # stopped at the first job
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    job = ledger["entries"][0]["job_id"]
    assert ledger["entries"][0]["state"] == "FAILED" and ledger["finished"] is False
    assert (
        f"{what} " in ledger["stopped"]
        and f"SHA-256 {found}, not the approved {approved}" in (ledger["stopped"])
    ), ledger["stopped"]
    # The job output says the same, before any step.
    output = (plan_dir / f"nest-bench-{job}.out").read_text()
    assert "cannot prove the approved image and environment lock; no workload ran" in output
    # The ranks that proved before srun stopped the step left a proof that says why;
    # no workload step or record exists.
    _, proofs, steps, records = job_results(plan_dir, job)
    assert proofs
    for name, record in proofs.items():
        assert name == f"rank{record['rank']}.json"
        assert record["matches"] is False and record["problems"], record
        assert record[replaced]["sha256"] == found and approved not in record[replaced]["sha256"]
    assert steps == "" and records == []
    # The approved image was the operand every time: the swap is not in the argv.
    started = [c for c in hpc.calls(container) if "image" in c]
    assert started and all(str(image) in c["argv"] for c in started)
    if replaced == "image":
        assert all(c["image"] == str(other) for c in started)
    other_program = "apptainer" if container == "singularity" else "singularity"
    assert hpc.calls(other_program) == []

    # Reconciliation and the report refuse the run for the same reason.
    assert reconcile(hpc, plan_dir, approval_path).returncode == 1
    accounting = json.loads((plan_dir / "accounting.json").read_text())
    assert accounting["reconciled"] is False
    problems = " ".join(accounting["problems"])
    assert re.search(rf"rank \d+: {what}", problems), problems
    assert accounting["jobs"][0]["proof"]["matches"] is False
    reported = report_of(plan_dir)
    assert reported.returncode == 1
    report = json.loads(reported.stdout)
    assert report["verdict"] == "failed"
    assert re.search(rf"rank \d+: {what}", " ".join(report["problems"])), report["problems"]
    proof = report["proof"]["jobs"][str(job)]
    assert proof["matches"] is False and proof["ranks"] == 0
    assert proof["image_sha256"] is None and proof["environment_lock_sha256"] is None
    assert {v["status"] for v in report["variants"].values()} <= {"unreconciled", "failed"}
    assert {v.get("summary") for v in report["variants"].values()} <= {None, "not-comparable"}


def test_a_job_started_with_singularity_proves_its_runtime(tmp_path, hpc):
    """The runner names the Platform's container program; SingularityCE reports the
    image it started under its own variable, which the proof reads."""
    candidate, runner, image, _ = runtime_of(tmp_path, "singularity")
    runner["options"] = ["--no-oci"]
    plan_dir, plan = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 0, done.stderr
    assert hpc.calls("apptainer") == [] and len(hpc.calls("singularity")) > len(plan["jobs"])
    assert all(c["image"] == str(image) for c in hpc.calls("singularity") if "image" in c)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    report = json.loads(report_of(plan_dir).stdout)
    assert report["verdict"] == "ok", report["problems"]
    assert report["proof"]["approved"]["container"] == "singularity"
    for job in report["proof"]["jobs"].values():
        assert job["matches"] is True and job["ranks"] == plan["allocation"]["world_size"]
        assert job["image_sha256"] == runner["image"]["sha256"]
    assert all(
        p["versions"] == ["slurm 25.11.1", "singularity-ce version 4.6.0-noble"]
        for p in report["provenance"]
    )


@pytest.mark.parametrize("container", ["apptainer", "singularity"])
def test_every_step_starts_its_container_with_a_clean_environment(tmp_path, hpc, container):
    """Each step of a job, the proof of each rank, the `cpu_bind` variants and the
    `nccl-allreduce` workload included, starts its container with `--cleanenv`
    and no `--env`: a variable reaches a container only under the prefix its
    program reads, which the task's shell exports."""
    candidate, runner, image, _ = runtime_of(tmp_path, container)
    if container == "singularity":
        runner["options"] = ["--no-oci"]
    # A `cpu_bind` variant and the `nccl-allreduce` workload, beside the baseline.
    value = matrix(
        candidate=candidate,
        runner=runner,
        variants=[{"name": "native", "srun": {}}, {"name": "cores", "srun": {"cpu_bind": "cores"}}],
        workloads=[{"name": "probe"}, {"name": "nccl-allreduce"}],
    )
    plan_dir, plan = planned(tmp_path, value)
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    steps = [(v["name"], w["name"]) for v in value["variants"] for w in value["workloads"]]
    assert ("cores", "nccl-allreduce") in steps  # a `cpu_bind` step
    ranks = plan["allocation"]["world_size"]
    # One container per rank and step of the job: the proof, then each workload.
    per_rank = 1 + plan["rounds"] * len(steps)
    started = [c for c in hpc.calls(container) if "image" in c]
    # The fake node has no GPU, so `nccl-allreduce` ends as `unavailable` in each
    # rank's container, which fails the job; the run stops there: the second job
    # is not submitted. Every step of the first started, its containers included.
    assert len(started) == 1 * ranks * per_rank, len(started)
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    assert [e["state"] for e in ledger["entries"]] == ["FAILED"]
    assert done.returncode == 1 and "is not available" in ledger["stopped"], done.stderr
    for variant in ("native", "cores"):
        # The first rank to fail ends the step, so not every rank leaves a record.
        left = list((plan_dir / "results" / "1000").glob(f"{variant}.nccl-allreduce.0.rank*.json"))
        assert left and all(json.loads(p.read_text())["status"] == "unavailable" for p in left)
    assert all(c["image"] == str(image) for c in started)
    for call in hpc.calls(container):
        assert "--env" not in call["argv"], call["argv"]
        if "image" in call:
            assert call["clean"] is True and call["env"] == {}, call
    flags = [flag for call in hpc.calls("srun") for flag in call["flags"]]
    assert "--cpu-bind=cores" in flags, flags
    assert reconcile(hpc, plan_dir, approval_path).returncode == 1
    # The ledger names the step that found no GPU; the second job was never submitted.
    assert "job 0 results: native.nccl-allreduce" in ledger["stopped"]
    assert len(hpc.calls("sbatch")) == 1


@pytest.mark.parametrize("container", ["apptainer", "singularity"])
@pytest.mark.parametrize(
    "change",
    [
        lambda record: {**record, "extra": 1},
        lambda record: {k: v for k, v in record.items() if k != "metrics"},
        lambda record: {**record, "status": "fine"},
        lambda record: {**record, "versions": ["torch 2.9"]},
        lambda record: {**record, "layout": {"rank": "0"}},
    ],
)
def test_a_workload_record_of_the_wrong_shape_is_a_named_problem_of_the_job(
    tmp_path, hpc, container, change
):
    """With either container program, a workload record that is not well formed
    stops the report with its path and the problem named, never a traceback; the
    proofs and the accounting, which read no workload record, still hold."""
    candidate, runner, _, _ = runtime_of(tmp_path, container)
    if container == "singularity":
        runner["options"] = ["--no-oci"]
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    assert submit(hpc, plan_dir, approval_path, approval["digest"]).returncode == 0
    job = json.loads((plan_dir / "submissions.json").read_text())["entries"][0]["job_id"]
    record_path = plan_dir / "results" / str(job) / "native.probe.0.rank0.json"
    record = json.loads(record_path.read_text())
    assert bench.record_problems(record) == []
    record_path.write_text(json.dumps(change(record)))
    problem = bench.record_problems(json.loads(record_path.read_text()))
    assert problem and "Traceback" not in " ".join(problem)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    done = report_of(plan_dir)
    assert done.returncode == 2 and "Traceback" not in done.stderr, done.stderr
    assert done.stderr.startswith("nest_bench: "), done.stderr
    assert f"{record_path} is not a well-formed workload record: " in done.stderr, done.stderr
    assert problem[0] in done.stderr


def test_a_job_whose_proof_refuses_imports_no_package_of_its_environment(tmp_path, hpc):
    """An environment the proof refuses holds a package whose import leaves a
    trace. The job proves before any step imports anything of the environment,
    so the trace is never left and no workload record is written."""
    candidate, runner, _, lock = runtime_of(tmp_path)
    environment = lock.parent / ".venv"
    trace = package_whose_import_leaves_a_trace(environment)
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1, done.stderr
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    entry = ledger["entries"][0]
    assert entry["state"] == "FAILED" and "job 0 proof:" in ledger["stopped"]
    results = plan_dir / "results" / str(entry["job_id"])
    assert list(results.glob("*.rank*.json")) == []  # no step ran
    assert not trace.exists()
    assert len(hpc.calls("sbatch")) == 1


def pth_line(marker: Path) -> str:
    """One line, as a `.pth` file or `sitecustomize.py` holds it, that writes `marker`."""
    return f"import os; open({str(marker)!r}, 'w').write('ran')\n"


@pytest.mark.parametrize("stray", ["sitecustomize.py", "zz.pth"])
def test_an_unowned_sitecustomize_or_pth_line_leaves_no_trace_when_the_proof_refuses(
    tmp_path, hpc, stray
):
    """An environment the proof refuses holds a `sitecustomize.py` or a `.pth` file
    with an `import` line that no package owns; either writes a file when it runs.
    The job starts its interpreters without `site`, so neither runs at a start. The
    proof names the file and the job stops before any step adds the site
    directories: the file is never written."""
    candidate, runner, _, lock = runtime_of(tmp_path)
    import site

    folder = Path(site.getsitepackages(prefixes=[str(lock.parent / ".venv")])[0])
    marker = tmp_path / "ran"
    (folder / stray).write_text(pth_line(marker))
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1, done.stderr
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    entry = ledger["entries"][0]
    assert entry["state"] == "FAILED" and "job 0 proof:" in ledger["stopped"]
    results = plan_dir / "results" / str(entry["job_id"])
    proofs = sorted((results / "proof").glob("rank*.json"))
    assert proofs
    for path in proofs:
        record = json.loads(path.read_text())
        assert record["matches"] is False, record["problems"]
        assert any(
            problem.startswith(f"the environment's site directory holds {folder / stray}")
            for problem in record["problems"]
        ), record["problems"]
    assert list(results.glob("*.rank*.json")) == []  # no step ran
    assert not marker.exists()


def test_a_pth_file_that_a_package_owns_runs_after_the_proof(tmp_path, hpc):
    """A `.pth` file that the `RECORD` of a package lists holds an `import` line
    that writes a file. The job starts its interpreters without `site`, so the
    line does not run at a start. The proof passes, and a step adds the site
    directories its rank proved, as a start with `site` does, which runs it."""
    candidate, runner, _, lock = runtime_of(tmp_path)
    environment = lock.parent / ".venv"
    import site

    folder = Path(site.getsitepackages(prefixes=[str(environment)])[0])
    marker = tmp_path / "ran"
    (folder / "demo.pth").write_text(pth_line(marker))
    listed = folder / "demo_math-1.2.3.dist-info" / "RECORD"
    line = pth_line(marker)
    listed.write_text(
        listed.read_text()
        + f"demo.pth,sha256:{hashlib.sha256(line.encode()).hexdigest()},{len(line.encode())}\n"
    )
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 0, done.stderr
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    _, proofs, _, records = job_results(plan_dir, ledger["entries"][0]["job_id"])
    assert proofs and all(proof["matches"] for proof in proofs.values())
    assert records, "no step ran"
    assert marker.read_text() == "ran"


def test_a_step_that_finds_another_runtime_imports_no_package_of_its_environment(tmp_path, hpc):
    """The plan names a package whose import leaves a trace, so both ranks prove
    the runtime that holds it. Before the first workload step the image file is
    swapped. The step compares what it finds with its rank's proof before it
    imports anything of the environment: no trace is left, and every record of
    the step is `unavailable` with `versions` null."""
    packages = {**PACKAGES, "torch": "0.0.0"}
    candidate, runner = make_candidate(tmp_path / "candidate", packages)
    image, lock = Path(runner["image"]["path"]), Path(runner["environment_lock"]["path"])
    environment = lock.parent / ".venv"
    trace = package_whose_import_leaves_a_trace(environment, whole=False)
    # The first two container starts are the proof step's two ranks.
    hpc.container_replaces(image, "another image\n", from_start=3)
    plan_dir, plan = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    assert plan["runner"]["packages"] == packages
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1, done.stderr
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    assert ledger["entries"][0]["state"] == "FAILED"
    results = plan_dir / "results" / str(ledger["entries"][0]["job_id"])
    proofs = sorted((results / "proof").glob("rank*.json"))
    records = sorted(results.glob("*.rank*.json"))
    assert len(proofs) == 2 and all(json.loads(p.read_text())["matches"] for p in proofs)
    assert records, "the step ran and was refused"
    for path in records:
        record = json.loads(path.read_text())
        assert record["status"] == "unavailable" and record["versions"] is None
        assert "cannot attest the runtime" in record["error"]
    assert not trace.exists()


# ---------------------------------------------------------------- budget rules


def test_plan_refuses_more_than_four_nodes_and_exclusive():
    value = matrix()
    value["allocation"]["nodes"] = 5
    with pytest.raises(bench.BenchError, match="nodes must be at most 4"):
        plan_of(value)
    value = matrix()
    value["allocation"]["exclusive"] = True
    with pytest.raises(bench.BenchError, match="exclusive is not permitted"):
        plan_of(value)
    value = matrix(budget={"max_jobs": 2, "max_gpu_hours": 64})
    value["allocation"]["nodes"] = 4
    assert plan_of(value)["allocation"]["nodes"] == 4


def test_plan_refuses_a_gpu_hour_overrun_or_an_unstated_cap():
    with pytest.raises(bench.BenchError, match="above the budget's 0.5"):
        plan_of(matrix(budget={"max_jobs": 2, "max_gpu_hours": 0.5}))
    with pytest.raises(bench.BenchError, match="max_gpu_hours must state a finite"):
        plan_of(matrix(budget={"max_jobs": 2, "max_gpu_hours": None}))
    with pytest.raises(bench.BenchError, match="missing field"):
        plan_of(matrix(budget={"max_jobs": 2}))


def test_check_budget_rechecks_the_plan_before_submission():
    plan = plan_of()
    bench.check_budget(plan)
    wide = copy.deepcopy(plan)
    wide["allocation"]["nodes"] = 8
    with pytest.raises(bench.BenchError, match="above the limit of 4"):
        bench.check_budget(wide)
    long = copy.deepcopy(plan)
    long["allocation"]["time"] = "10:00:00"
    with pytest.raises(bench.BenchError, match="above its cap"):
        bench.check_budget(long)
    uncapped = copy.deepcopy(plan)
    uncapped["budget"]["max_gpu_hours"] = None
    with pytest.raises(bench.BenchError, match="states no finite GPU-hour cap"):
        bench.check_budget(uncapped)


# ---------------------------------------------------------------- reconciliation


def submitted(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 0, done.stderr
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    return plan_dir, approval_path, [e["job_id"] for e in ledger["entries"]]


def report_of(plan_dir):
    return harness(
        "report",
        "--plan",
        plan_dir / "plan.json",
        "--results",
        plan_dir / "results",
        "--accounting",
        plan_dir / "accounting.json",
    )


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"AllocTRES": "cpu=4,mem=8G,node=1,gres/gpu=8"}, "holds 8 GPU(s), planned 2"),
        ({"AllocTRES": "cpu=4,mem=8G,node=2,gres/gpu=2"}, "node=2, planned 1"),
        ({"AllocTRES": "cpu=1,mem=8G,node=1,gres/gpu=2"}, "cpu=1, planned at least 4"),
        ({"State": "FAILED", "ExitCode": "1:0"}, "ended FAILED"),
        ({"State": "RUNNING"}, "not finished"),
        ({"State": "CANCELLED by 0"}, "ended CANCELLED"),
        ({"Account": "other-account"}, "account 'other-account'"),
        ({"Partition": "other-partition"}, "partition 'other-partition'"),
        ({"ElapsedRaw": "601"}, "above the 600 s time limit"),
        ({"ElapsedRaw": ""}, "no elapsed time"),
    ],
)
def test_reconcile_flags_accounting_mismatches(tmp_path, hpc, fields, message):
    plan_dir, approval_path, jobs = submitted(tmp_path, hpc)
    hpc.set_accounting(jobs[1], **fields)
    done = reconcile(hpc, plan_dir, approval_path)
    assert done.returncode == 1
    accounting = json.loads((plan_dir / "accounting.json").read_text())
    assert accounting["reconciled"] is False
    assert any(message in problem for problem in accounting["problems"]), accounting["problems"]
    report = report_of(plan_dir)
    assert report.returncode == 1
    result = json.loads(report.stdout)
    assert result["verdict"] == "failed"
    assert {v["status"] for v in result["variants"].values()} <= {"unreconciled", "failed"}
    assert {v.get("summary") for v in result["variants"].values()} <= {None, "not-comparable"}


def test_reconcile_flags_a_job_missing_from_accounting_or_requeued(tmp_path, hpc):
    plan_dir, approval_path, jobs = submitted(tmp_path, hpc)
    hpc.hide_accounting(jobs[0])
    hpc.requeue(jobs[1], after_seconds=30)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 1
    problems = json.loads((plan_dir / "accounting.json").read_text())["problems"]
    assert any("not in Slurm accounting" in p for p in problems)
    assert any("2 accounting records" in p for p in problems)


def test_reconcile_flags_gpu_hours_above_the_approved_cap(tmp_path, hpc):
    plan_dir, approval_path, jobs = submitted(tmp_path, hpc)
    # Each job within its time limit: 2 x 600 s x 2 GPUs is inside the 1 GPU-hour cap.
    for job in jobs:
        hpc.set_accounting(job, ElapsedRaw="600")
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    # A requeued run is accounted too, and its GPU-hours count toward the cap.
    hpc.requeue(jobs[0], after_seconds=30)
    hpc.requeue(jobs[1], after_seconds=30)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 1
    accounting = json.loads((plan_dir / "accounting.json").read_text())
    assert accounting["gpu_hours_used"] == 1.3334  # 4800 GPU-seconds, rounded up
    assert any("over budget: 1.3334 GPU-hours" in p for p in accounting["problems"])
    assert json.loads(report_of(plan_dir).stdout)["verdict"] == "failed"


def test_a_stopped_run_is_unreconciled_and_nothing_is_retried(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    hpc.hold_jobs("FAILED")
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1 and "ended FAILED" in done.stderr
    assert len(hpc.calls("sbatch")) == 1  # stopped after the first failure
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    assert ledger["finished"] is False
    assert reconcile(hpc, plan_dir, approval_path).returncode == 1
    problems = json.loads((plan_dir / "accounting.json").read_text())["problems"]
    assert any("never submitted" in p for p in problems)
    assert any("the run stopped" in p for p in problems)


def test_a_job_whose_state_stays_unknown_stops_the_run(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    hpc.hold_jobs("PENDING", "Priority")
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1 and "state still unknown" in done.stderr
    assert len(hpc.calls("sbatch")) == 1


def test_a_failed_sbatch_stops_with_an_unknown_outcome(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    (hpc.bin / "sbatch").write_text(
        "#!/bin/sh\necho 'sbatch: error: Batch job submission failed' >&2\nexit 1\n"
    )
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1 and "outcome is unknown" in done.stderr
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    assert [e["job_id"] for e in ledger["entries"]] == [None]
    assert reconcile(hpc, plan_dir, approval_path).returncode == 1
    problems = json.loads((plan_dir / "accounting.json").read_text())["problems"]
    assert any("submission outcome unknown" in p for p in problems)


def test_report_flags_results_from_jobs_outside_the_submissions(tmp_path, hpc):
    plan_dir, approval_path, _ = submitted(tmp_path, hpc)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    stray = plan_dir / "results" / "4242"
    stray.mkdir()
    (stray / "job-index").write_text("0\n")
    done = report_of(plan_dir)
    assert done.returncode == 1
    report = json.loads(done.stdout)
    assert report["verdict"] == "failed"
    assert any("not submitted under the approval" in p for p in report["problems"])


def test_report_refuses_an_edited_accounting_record(tmp_path, hpc):
    plan_dir, approval_path, _ = submitted(tmp_path, hpc)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    path = plan_dir / "accounting.json"
    accounting = json.loads(path.read_text())
    accounting["gpu_hours_used"] = 0
    path.write_text(json.dumps(accounting))
    done = report_of(plan_dir)
    assert done.returncode == 2 and "must not be edited" in done.stderr


# ---------------------------------------------------------------- per-job stop conditions


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"AllocTRES": "cpu=4,mem=8G,node=1,gres/gpu=8"}, "holds 8 GPU(s), planned 2"),
        ({"ExitCode": "0:15"}, "exit code '0:15'"),
        ({"Account": "other-account"}, "account 'other-account'"),
    ],
)
def test_a_job_failing_reconciliation_stops_before_the_next_sbatch(tmp_path, hpc, fields, message):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    hpc.set_accounting(1000, **fields)  # FakeHpc's first job ID
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1 and message in done.stderr
    assert len(hpc.calls("sbatch")) == 1


def test_a_proof_that_cannot_run_stops_the_job_before_any_workload(tmp_path, hpc):
    """The proof starts the first container of each rank: a container that cannot
    start leaves no proof, so the job fails before any workload step and the run
    stops."""
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    hpc.bin.joinpath("apptainer").write_text(
        "#!/bin/sh\necho 'fake apptainer: exec failed' >&2\nexit 1\n"
    )
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1 and "ended FAILED" in done.stderr
    assert len(hpc.calls("sbatch")) == 1
    job = json.loads((plan_dir / "submissions.json").read_text())["entries"][0]["job_id"]
    assert "job 0 proof: rank(s) [0, 1] left no proof of this plan" in done.stderr
    _, proofs, steps, records = job_results(plan_dir, job)
    assert proofs == {} and steps == "" and records == []
    assert (
        "cannot prove the approved image and environment lock; no workload ran"
        in (plan_dir / f"nest-bench-{job}.out").read_text()
    )


def test_a_broken_rank_layout_stops_the_run(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    hpc.gpu_environment(CUDA_VISIBLE_DEVICES="0")  # each rank sees one of its two GPUs
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1 and "expected all 2" in done.stderr
    assert len(hpc.calls("sbatch")) == 1


def test_scheduler_variables_never_reach_sbatch(tmp_path, hpc):
    plan_dir, _ = planned(tmp_path)
    approval_path, approval = approve(tmp_path, plan_dir)
    env = {
        **os.environ,
        **hpc.controller_settings(),
        "SBATCH_EXCLUSIVE": "1",
        "SBATCH_ARRAY_INX": "0-99",
        "SLURM_CLUSTERS": "other",
        "SLURM_CONF": "/placeholder/slurm.conf",  # which cluster: kept, and recorded
    }
    done = harness(
        "submit",
        "--plan",
        plan_dir / "plan.json",
        "--approval",
        approval_path,
        "--approval-digest",
        approval["digest"],
        "--poll-seconds",
        "0.01",
        env=env,
    )
    assert done.returncode == 0, done.stderr
    assert all(call["scheduler_env"] == ["SLURM_CONF"] for call in hpc.calls("sbatch"))
    assert all(call["scheduler_env"] == ["SLURM_CONF"] for call in hpc.calls("sacct"))
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    assert {"SBATCH_EXCLUSIVE", "SBATCH_ARRAY_INX", "SLURM_CLUSTERS"} <= set(
        ledger["scrubbed_environment"]
    )
    assert "SLURM_CONF" not in ledger["scrubbed_environment"]
    assert ledger["slurm_conf"] == "/placeholder/slurm.conf"


def test_the_reserved_bound_is_conservative_and_finite():
    # Slurm rounds a 2-second limit up to a minute: 2 GPUs x 60 s, not 2 x 2 s.
    value = matrix(jobs=1, budget={"max_jobs": 1, "max_gpu_hours": 1})
    value["allocation"]["time"] = "00:00:02"
    assert plan_of(value)["budget"]["gpu_hours_reserved"] == 0.034
    value["budget"]["max_gpu_hours"] = 0.01
    with pytest.raises(bench.BenchError, match="reserves up to 0.034"):
        plan_of(value)
    with pytest.raises(bench.BenchError, match="finite"):
        plan_of(matrix(budget={"max_jobs": 2, "max_gpu_hours": float("inf")}))


def test_a_cpu_only_plan_cannot_be_approved():
    value = matrix()
    value["allocation"]["gpus_per_node"] = 0
    value["budget"] = {"max_jobs": 2, "max_gpu_hours": 0}
    with pytest.raises(bench.BenchError, match="without GPUs cannot be approved"):
        approval_of(
            plan_of(value),
            approver="operator",
            approved_at=now(),
            expires_at=now() + timedelta(days=1),
        )


# ------------------------------------------------- what a report and a run compare again


@pytest.mark.parametrize(
    ("replaced", "other"),
    [
        ("lock", "a lock other than the proved one"),
        ("image", "an image file other than the proved one"),
    ],
)
def test_a_runtime_swapped_after_the_proof_stops_the_run_before_any_workload(
    tmp_path, hpc, replaced, other
):
    """Both ranks prove the approved image and lock; then, before the first workload step,
    a later container start opens another image or lock file. Each step's ranks compare
    what they find with their own proof before any workload runs, write `unavailable`
    records that say what they found, and the job fails: the run stops after that job."""
    candidate, runner, image, lock = runtime_of(tmp_path)
    plan_dir, _ = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    approval_path, approval = approve(tmp_path, plan_dir)
    # The first two container starts are the proof step's two ranks.
    path, data = (lock, "version = 2\n") if replaced == "lock" else (image, "another image\n")
    hpc.container_replaces(path, data, from_start=3)
    done = submit(hpc, plan_dir, approval_path, approval["digest"])
    assert done.returncode == 1, done.stderr
    assert len(hpc.calls("sbatch")) == 1
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    assert ledger["entries"][0]["state"] == "FAILED" and ledger["finished"] is False
    job = ledger["entries"][0]["job_id"]
    refused = f"cannot attest the runtime: this process would run in {other}"
    # A step's first rank to fail ends the step (`--kill-on-bad-exit=1`), so the other
    # may be stopped before it writes its record: each step names at least one rank.
    assert ledger["stopped"].count(refused) >= 2, ledger["stopped"]
    for label in ("native.probe.0", "cores.probe.0"):
        assert re.search(rf"job 0 results: {label}\.rank\d\.json: {refused}", ledger["stopped"]), (
            ledger["stopped"]
        )
    _, proofs, steps, records = job_results(plan_dir, job)
    # The proofs are of the approved runtime; no workload ran: every record is unavailable.
    assert len(proofs) == 2 and all(p["matches"] for p in proofs.values())
    assert [line.split() for line in steps.splitlines()] == [
        ["native.probe.0", "3"],
        ["cores.probe.0", "3"],
    ]
    assert 2 <= len(records) <= 4  # one or two ranks of each of the two steps
    for name in records:
        record = json.loads((plan_dir / "results" / str(job) / name).read_text())
        assert record["status"] == "unavailable" and record["metrics"] == []
        # What the process found before it refused to run.
        if replaced == "lock":
            found = record["runtime"]["environment_lock_sha256"]
            assert found == sha256_of(lock) != runner["environment_lock"]["sha256"]
        assert record["error"] == refused


def submit_with(hpc, plan_dir, approval_path, digest, **variables):
    """`submit` from a shell that also holds `variables`."""
    env = {**os.environ, **hpc.controller_settings(), **variables}
    return harness(
        "submit",
        "--plan",
        plan_dir / "plan.json",
        "--approval",
        approval_path,
        "--approval-digest",
        digest,
        "--poll-seconds",
        "0.01",
        "--max-wait-hours",
        "0.001",
        env=env,
    )


def test_the_operator_s_python_path_and_the_plan_directory_never_reach_a_job(tmp_path, hpc):
    """`PYTHONPATH` in the operator's shell and a module beside the plan's harness are
    two ways a workload could import what the lock never named. Every container of a job
    starts with a clean environment and the fixed list of variables, and its interpreter
    isolated: neither place reaches a proof or a workload."""
    candidate, runner, _image, _lock = runtime_of(tmp_path)
    module = 'import sys\nraise SystemExit("imported from outside the lock: " + __file__)\n'
    operator = tmp_path / "operator"
    operator.mkdir()
    (operator / "numpy.py").write_text(module)
    plan_dir, _plan = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    (plan_dir / "numpy.py").write_text(module)
    approval_path, approval = approve(tmp_path, plan_dir)
    done = submit_with(hpc, plan_dir, approval_path, approval["digest"], PYTHONPATH=str(operator))
    assert done.returncode == 0, done.stderr
    ledger = json.loads((plan_dir / "submissions.json").read_text())
    assert [e["state"] for e in ledger["entries"]] == ["COMPLETED", "COMPLETED"]
    starts = [c for c in hpc.calls("apptainer") if c["argv"][:1] == ["exec"]]
    assert starts and all(c["clean"] for c in starts)
    # Nothing is passed with `--env`: the fixed list reaches the container under
    # the program's own prefix, from what the task's shell holds (not logged here).
    assert all(c["env"] == {} for c in starts)
    allowed = {str(plan_dir), str(operator)}
    for entry in ledger["entries"]:
        results = plan_dir / "results" / str(entry["job_id"])
        assert (results / "job-index").read_text().strip() == str(entry["index"])
        for proof in (results / "proof").glob("rank*.json"):
            record = json.loads(proof.read_text())
            assert record["matches"] is True, record["problems"]
            sys_path = record["environment"]["sys_path"]
            assert not allowed & set(sys_path) and "" not in sys_path
            # The interpreter starts without `site`: no site directory is on the
            # path a proof records; a step adds them after its proof.
            assert not set(sys_path) & set(record["environment"]["site_directories"])
            assert record["environment"]["system_site_packages"] is False
    # The workload's interpreter, started as the job starts it on a script of the plan
    # directory with `PYTHONPATH` set, finds no such module.
    importer = plan_dir / "importer.py"
    importer.write_text('import importlib.util\nprint(importlib.util.find_spec("numpy"))\n')
    interpreter = Path(runner["environment_lock"]["path"]).parent / ".venv" / "bin" / "python"
    found = subprocess.run(
        [str(interpreter), "-I", "-S", str(importer)],
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(operator)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert found.returncode == 0 and found.stdout.strip() == "None", found.stderr


def test_a_process_outside_any_container_cannot_prove_with_the_variable_set(tmp_path):
    """`prove` run on the host, in no container, with `APPTAINER_CONTAINER` naming the
    approved image file: the variable and the file agree, and it proves nothing."""
    candidate, runner, image, _lock = runtime_of(tmp_path)
    plan_dir, plan = planned(tmp_path, matrix(candidate=candidate, runner=runner))
    results = plan_dir / "results" / "5"
    done = harness(
        "prove",
        "--plan",
        plan_dir / "plan.json",
        "--results",
        results,
        env={
            "PATH": os.environ["PATH"],
            "SLURM_PROCID": "0",
            "NEST_BENCH_JOB_INDEX": "0",
            "APPTAINER_CONTAINER": str(image),
        },
    )
    assert done.returncode == 1, done.stderr
    record = json.loads((results / "proof" / "rank0.json").read_text())
    assert record["image"]["sha256"] == plan["runner"]["image"]["sha256"]
    # On the fake cluster the host's interpreter is the one the venv links to, so its
    # hash is the approved one here (another interpreter is refused by hash in the unit
    # tests); the environment and the import path still say it is no container's process.
    assert any(
        p.startswith("the process runs in the environment") and "not the lock's" in p
        for p in record["problems"]
    ), record["problems"]
    assert bench.check_job_proof(plan, results, 0)[0]["matches"] is False


def edited_proof(plan_dir, job, rank, change):
    """`results/<job>/proof/rank<rank>.json` with `change` applied and its digest made
    again, as a file changed after the job wrote it."""
    path = plan_dir / "results" / str(job) / "proof" / f"rank{rank}.json"
    record = json.loads(path.read_text())
    change(record)
    record["digest"] = bench.digest({k: v for k, v in record.items() if k != "digest"})
    path.write_text(json.dumps(record))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.update(image="runtime.sif"), "its image is not an object"),
        (lambda r: r.update(image=["runtime.sif"]), "its image is not an object"),
        (lambda r: r.update(problems="oops", matches=False), "its problems are not a list"),
        (lambda r: r.update(job_index=99), "its job index 99 is not job 0's"),
    ],
)
def test_a_proof_of_the_wrong_shape_is_refused_by_name_by_every_reader(
    tmp_path, hpc, change, message
):
    """`submit`, `reconcile` and `report` read a job's proofs through `check_job_proof`
    and `job_proofs`: a record of the wrong shape is refused with a problem that names
    it, never a traceback."""
    plan_dir, approval_path, jobs = submitted(tmp_path, hpc)
    job = jobs[0]
    plan = json.loads((plan_dir / "plan.json").read_text())
    edited_proof(plan_dir, job, 0, change)
    # What `submit` reads once a job has ended.
    _, problems = bench.check_job_proof(plan, plan_dir / "results" / str(job), 0)
    assert problems[0].startswith(f"rank0.json: not a well-formed proof: {message}"), problems
    # `reconcile` names it in its accounting record.
    done = reconcile(hpc, plan_dir, approval_path)
    assert done.returncode == 1 and "Traceback" not in done.stderr
    accounting = json.loads((plan_dir / "accounting.json").read_text())
    assert accounting["reconciled"] is False
    named = f"rank0.json: not a well-formed proof: {message}"
    assert any(p.startswith("job 0 (Slurm job ") and named in p for p in accounting["problems"]), (
        accounting["problems"]
    )
    done = report_of(plan_dir)
    assert done.returncode == 1 and "Traceback" not in done.stderr
    report = json.loads(done.stdout)
    assert report["verdict"] == "failed"
    assert report["proof"]["jobs"][str(job)]["matches"] is False
    assert report["proof"]["jobs"][str(job)]["problems"][0].startswith(
        f"rank0.json: not a well-formed proof: {message}"
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda runtime: {**runtime, "image": None},
            "ran in an image file other than the proved one",
        ),
        (
            lambda runtime: {**runtime, "environment_lock_sha256": "0" * 64},
            "read a lock other than the proved one",
        ),
        (
            lambda runtime: {**runtime, "environment": "/elsewhere/.venv"},
            "ran in an environment other than the proved one",
        ),
    ],
)
def test_a_record_whose_attestation_is_edited_fails_its_variant(tmp_path, hpc, change, message):
    """A workload record has no digest of its own: the report is what compares what the
    record says it ran in with what the job's proofs established."""
    plan_dir, approval_path, jobs = submitted(tmp_path, hpc)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    record_path = plan_dir / "results" / str(jobs[0]) / "native.probe.0.rank0.json"
    record = json.loads(record_path.read_text())
    record["runtime"] = change(record["runtime"])
    record_path.write_text(json.dumps(record))
    report = json.loads(report_of(plan_dir).stdout)
    # The accounting is whole; the record is what was edited. Its failed step is
    # what keeps the report from being evidence.
    assert report["problems"] == ["variant native: 1 of its steps failed"]
    native = report["variants"]["native"]
    assert native["status"] == "failed" and native["steps"]["failed"] == 1, native
    assert [v for v in native["violations"] if v.endswith(f"rank 0: {message}")], native[
        "violations"
    ]
    # The other variant of the same job did not fail, but nothing is compared with
    # the failed baseline; the proofs still hold.
    cores = report["variants"]["cores"]
    assert cores["steps"]["failed"] == 0 and cores["summary"] == "not-comparable"
    assert all(job["matches"] for job in report["proof"]["jobs"].values())


def test_a_report_whose_variant_failed_is_not_ok(tmp_path, hpc):
    """A job can end well after one of its steps failed: the accounting shows
    nothing, so without the variant's failed step the report would read `ok`."""
    plan_dir, approval_path, jobs = submitted(tmp_path, hpc)
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    record_path = plan_dir / "results" / str(jobs[0]) / "native.probe.0.rank0.json"
    record = json.loads(record_path.read_text())

    # Untouched, every variant passed and the report is evidence.
    done = report_of(plan_dir)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["verdict"] == "ok"

    record_path.write_text(json.dumps({**record, "runtime": {**record["runtime"], "image": None}}))
    done = report_of(plan_dir)
    assert done.returncode == 1 and "Traceback" not in done.stderr
    report = json.loads(done.stdout)
    assert report["verdict"] == "failed"
    assert report["problems"] == ["variant native: 1 of its steps failed"]
    assert "Report failed: variant native: 1 of its steps failed" in done.stderr
    assert report["variants"]["native"]["status"] == "failed"
    # No variant of a report that is not evidence reads `ok`.
    assert "ok" not in {v["status"] for v in report["variants"].values()}

    # Without an accounting record the same failure keeps it from being `ok` too.
    done = harness("report", "--plan", plan_dir / "plan.json", "--results", plan_dir / "results")
    assert done.returncode == 1 and "Traceback" not in done.stderr
    report = json.loads(done.stdout)
    assert report["verdict"] == "unreconciled"
    assert "variant native: 1 of its steps failed" in report["problems"]


def test_a_proof_file_changed_after_reconcile_fails_the_report(tmp_path, hpc):
    """The accounting record says what each job's proofs were when `reconcile` read them.
    A proof file that differs later, in either direction, makes the report fail."""
    plan_dir, approval_path, jobs = submitted(tmp_path, hpc)
    job_dir = plan_dir / "results" / str(jobs[0])
    proof_file = job_dir / "proof" / "rank1.json"
    kept = proof_file.read_bytes()

    # Incomplete when reconciled, complete afterwards.
    proof_file.unlink()
    assert reconcile(hpc, plan_dir, approval_path).returncode == 1
    accounting = json.loads((plan_dir / "accounting.json").read_text())
    assert accounting["jobs"][0]["proof"]["ranks"] == 1
    proof_file.write_bytes(kept)
    report = json.loads(report_of(plan_dir).stdout)
    assert report["proof"]["jobs"][str(jobs[0])]["matches"] is True  # the proofs are whole again
    assert report["verdict"] == "failed"
    differs = "job(s) [1000]: their runtime proof differs from the accounting's"
    assert differs in report["problems"], report["problems"]

    # Complete when reconciled, incomplete afterwards.
    assert reconcile(hpc, plan_dir, approval_path).returncode == 0
    proof_file.unlink()
    report = json.loads(report_of(plan_dir).stdout)
    assert report["verdict"] == "failed"
    differs = "job(s) [1000]: their runtime proof differs from the accounting's"
    assert differs in report["problems"], report["problems"]
