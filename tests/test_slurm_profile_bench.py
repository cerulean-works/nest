"""Tests for the standalone Slurm launch-setting benchmark (benchmarks/slurm-profiles)."""

import copy
import hashlib
import importlib.util
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "benchmarks" / "slurm-profiles"
HARNESS = BENCH / "nest_bench.py"

# Inside the Controller image only tests/ is present, and it runs them with unittest.
if not HARNESS.is_file():
    raise unittest.SkipTest("requires the repository's benchmarks/")

spec = importlib.util.spec_from_file_location("nest_bench", HARNESS)
assert spec is not None and spec.loader is not None
bench = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bench  # dataclasses look their module up
spec.loader.exec_module(bench)


def load(name):
    return json.loads((BENCH / name).read_text())


NANO4 = bench.validate_profile(load("profiles/nano4-h200.json"))
SYNTHETIC = bench.validate_profile(load("profiles/synthetic-contrast.json"))


CANDIDATE = {"nest_commit": "a" * 40, "runtime_image": "sha256:" + "c" * 64}
RUNNER = {
    "container": "apptainer",
    "image": {"path": "/placeholder/runtime.sif", "sha256": "e" * 64},
    "environment_lock": {"path": "/placeholder/environment/uv.lock", "sha256": "d" * 64},
    "interpreter_sha256": "f" * 64,
}
IDENTITY = {"inode": 7, "size": 11, "mtime_ns": 1}
"""What names the image file a record's process ran in, as a proof also does."""
RUNTIME = {
    "image_path": "/placeholder/runtime.sif",
    "image": IDENTITY,
    "environment_lock_sha256": "d" * 64,
    "environment": "/placeholder/environment/.venv",
}
"""The attestation of a record whose process ran the approved image and lock."""


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


MINIMAL_LOCK = (
    'version = 1\n\n[[package]]\nname = "bench"\nversion = "0"\nsource = { virtual = "." }\n'
)
"""A `uv.lock` of a project that depends on nothing."""


def runner_on(directory, **changes):
    """A structured runner whose image file and lock exist in `directory`."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    image, lock = directory / "runtime.sif", directory / "uv.lock"
    image.write_bytes(b"fake image\n")
    lock.write_text(MINIMAL_LOCK)
    runner = {
        "container": "apptainer",
        "image": {"path": str(image), "sha256": sha256_of(image)},
        "environment_lock": {"path": str(lock), "sha256": sha256_of(lock)},
        # The interpreter the tests prove in is this process's own.
        "interpreter_sha256": sha256_of(Path(sys.executable).resolve()),
    }
    runner.update(changes)
    return runner


def proof_of(plan, rank=0, index=0):
    """A proof record in which `rank` established the plan's image, lock and an
    environment holding exactly what the lock installs here."""
    image, lock = plan["runner"]["image"], plan["runner"]["environment_lock"]
    environment = str(Path(lock["path"]).parent / bench.ENVIRONMENT_NAME)
    lock_file = Path(lock["path"])
    kept = (
        bench.kept_packages(lock_file.read_bytes(), bench.marker_environment())[0]
        if lock_file.exists()
        else {}
    )
    record = {
        "schema": bench.PROOF_SCHEMA,
        "plan": plan["digest"],
        "job_index": index,
        "rank": rank,
        "hostname": "hgpn01",
        "method": bench.PROOF_METHOD,
        "image": {"path": image["path"], "sha256": image["sha256"], "identity": IDENTITY},
        "environment_lock": {"path": lock["path"], "sha256": lock["sha256"]},
        "environment": {
            "prefix": environment,
            "expected": environment,
            "kept": kept,
            "installed": dict(kept),
            **dict(PROVED_IMPORTS, sha256=plan["runner"]["interpreter_sha256"]),
        },
        "problems": [],
        "matches": True,
    }
    record["digest"] = bench.digest(record)
    return record


PROVED_IMPORTS = {
    "executable": "/usr/bin/python3",
    "base_prefix": "/usr",
    "sha256": RUNNER["interpreter_sha256"],
    "site_directories": ["/placeholder/environment/.venv/lib/python3/site-packages"],
    "sys_path": [
        "/usr/lib/python3",
        "/usr/lib/python3/lib-dynload",
        "/placeholder/environment/.venv/lib/python3/site-packages",
    ],
    "system_site_packages": False,
}
"""What a proof records of what its process could import: the interpreter's own
library and the environment's site directory only."""


def write_proofs(plan, results, job=7, ranks=2, index=0, marked=True):
    """The proofs `job`'s ranks left under `results/<job>/proof`, each for job
    `index`; with `marked`, the `job-index` file the job wrote beside them."""
    results.joinpath(str(job)).mkdir(parents=True, exist_ok=True)
    if marked:
        results.joinpath(str(job), "job-index").write_text(f"{index}\n")
    for rank in range(ranks):
        path = results / str(job) / "proof" / f"rank{rank}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(proof_of(plan, rank, index)))


APPROVED_AT = datetime(2026, 1, 10, 9, 0, tzinfo=UTC)
EXPIRES_AT = datetime(2026, 1, 12, 9, 0, tzinfo=UTC)


def matrix(**changes):
    value = load("matrix.nano4-h200.json")
    value["allocation"]["account"] = "test-account"
    value["candidate"] = dict(CANDIDATE)
    value["runner"] = copy.deepcopy(RUNNER)
    for key, item in changes.items():
        value[key] = item
    return value


def plan_for(value=None, profile=NANO4):
    return bench.build_plan(value or matrix(), profile, harness_sha256="0" * 64)


# ---------------------------------------------------------------- profiles


def test_nano4_baseline_keeps_current_launch():
    assert bench.profile_defaults(NANO4) == {}
    assert NANO4["status"] == "proposed"
    origins = {f["origin"] for f in NANO4["capabilities"].values()}
    assert "measured" not in origins  # no hardware measurement exists yet


def test_synthetic_profile_has_no_measurements():
    assert SYNTHETIC["synthetic"] is True
    reviewed = copy.deepcopy(SYNTHETIC)
    reviewed["status"] = "reviewed"
    with pytest.raises(bench.BenchError, match="synthetic"):
        bench.validate_profile(reviewed)
    measured = copy.deepcopy(SYNTHETIC)
    measured["capabilities"]["smt"] = {
        "value": True,
        "origin": "measured",
        "evidence": "sha256:" + "b" * 64,
    }
    with pytest.raises(bench.BenchError, match="synthetic profile cannot contain measured"):
        bench.validate_profile(measured)


def test_reviewed_profile_needs_measured_step_defaults():
    profile = copy.deepcopy(NANO4)
    profile["status"] = "reviewed"
    profile["srun"]["cpu_bind"] = {"value": "cores", "origin": "assumed"}
    with pytest.raises(bench.BenchError, match="only from measured evidence"):
        bench.validate_profile(profile)
    profile["srun"]["cpu_bind"] = {"value": "cores", "origin": "measured"}
    with pytest.raises(bench.BenchError, match="cites no evidence"):
        bench.validate_profile(profile)
    profile["srun"]["cpu_bind"] = {
        "value": "cores",
        "origin": "measured",
        "evidence": "sha256:" + "a" * 64,
    }
    assert bench.profile_defaults(bench.validate_profile(profile)) == {"cpu_bind": "cores"}


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("native", {"value": "cores", "origin": "native"}, "origin native but a value"),
        ("bad-origin", {"value": None, "origin": "guess"}, "origin must be one of"),
    ],
)
def test_profile_field_origins(field, value, message):
    profile = copy.deepcopy(NANO4)
    profile["srun"]["cpu_bind"] = value
    with pytest.raises(bench.BenchError, match=message):
        bench.validate_profile(profile)


def test_profile_refuses_defaults_the_platform_cannot_support():
    profile = copy.deepcopy(SYNTHETIC)
    profile["srun"]["cpu_bind"] = {"value": "cores", "origin": "synthetic"}
    with pytest.raises(bench.BenchError, match="task_affinity"):
        bench.validate_profile(profile)


# ---------------------------------------------------------------- step options


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"gpu_bind": "closest"}, "rank contract"),
        ({"gpu_bind": "single:1"}, "rank contract"),
        ({"exclusive": True}, "unsupported option"),
        ({"cpu_bind": "map_cpu:0,1"}, "cpu_bind must be one of"),
        ({"cpu_bind": "cores;rm -rf /"}, "cpu_bind must be one of"),
        ({"mem_bind": "map_mem:0"}, "mem_bind must be one of"),
        ({"distribution": "cyclic"}, "node-level 'block'"),
        ({"distribution": "block:block:block:block"}, "node-level 'block'"),
        ({"hint": "nomultithread", "cpu_bind": "cores"}, "conflicts"),
        ({"hint": "multithread", "threads_per_core": 2}, "conflicts"),
        ({"threads_per_core": 4}, "at most 2"),
        ({"cpus_per_task": 13}, "cannot change the allocation"),
    ],
)
def test_step_options_refused(options, message):
    with pytest.raises(bench.BenchError, match=message):
        bench.validate_step_options("srun", options, gpus_per_node=8, cpus_per_task=12)


def test_two_contrasting_profiles_resolve_support_deterministically():
    cases = {
        "cores": ({"cpu_bind": "cores"}, "supported", "unsupported"),
        "cores-local": ({"cpu_bind": "cores", "mem_bind": "local"}, "unverified", "unsupported"),
        "multithread": ({"hint": "multithread"}, "unverified", "unsupported"),
        "nomultithread": ({"hint": "nomultithread"}, "supported", "unsupported"),
        "native": ({}, "supported", "supported"),
    }
    for options, nano4, synthetic in cases.values():
        assert bench.support(NANO4, options)[0] == nano4
        assert bench.support(SYNTHETIC, options)[0] == synthetic


# ---------------------------------------------------------------- planning


def test_plan_is_deterministic_and_budgeted():
    first, second = plan_for(), plan_for()
    assert first["digest"] == second["digest"]
    assert first["budget"]["gpu_hours_reserved"] == 2 * 8 * 0.75
    assert first["allocation"]["world_size"] == 8
    steps = first["jobs"][0]
    assert len(steps) == 3 * 6 * 4  # rounds x variants x workloads
    assert first["order"] == dict(
        first["order"], design="williams", sequences=6, used=6, balanced=True
    )
    # Each job runs the same steps, in a different order.
    assert sorted(map(json.dumps, steps)) == sorted(map(json.dumps, first["jobs"][1]))
    assert steps != first["jobs"][1]
    assert "Not authorized" in first["authorization"]


def test_plan_refuses_over_budget_and_unset_account():
    with pytest.raises(bench.BenchError, match="GPU-hours"):
        plan_for(matrix(budget={"max_jobs": 2, "max_gpu_hours": 1}))
    with pytest.raises(bench.BenchError, match="job"):
        plan_for(matrix(budget={"max_jobs": 1, "max_gpu_hours": 100}))
    with pytest.raises(bench.BenchError, match="operator-approved"):
        bench.build_plan(load("matrix.nano4-h200.json"), NANO4, harness_sha256="0" * 64)


def test_plan_refuses_shapes_beyond_the_platform():
    value = matrix()
    value["allocation"]["cpus_per_task"] = 14  # 8 x 14 > 104
    with pytest.raises(bench.BenchError, match="104 CPUs per node"):
        plan_for(value)
    value = matrix()
    value["allocation"]["gpus_per_node"] = 9
    with pytest.raises(bench.BenchError, match="exceeds the Platform's 8"):
        plan_for(value)


def test_baseline_must_be_current_launch():
    value = matrix(baseline="cores")
    with pytest.raises(bench.BenchError, match="baseline variant must set no step options"):
        plan_for(value)


def test_unsupported_variants_are_reported_not_planned():
    value = matrix(
        variants=[
            {"name": "native", "srun": {}},
            {"name": "cores", "srun": {"cpu_bind": "cores"}},
            {"name": "nomt", "srun": {"hint": "nomultithread"}},
        ],
        workloads=[{"name": "probe"}, {"name": "cpu-triad"}],
    )
    value["allocation"].update(gpus_per_node=0, memory=None)
    plan = plan_for(value, SYNTHETIC)
    support = {v["name"]: v["support"] for v in plan["variants"]}
    assert support == {"native": "supported", "cores": "unsupported", "nomt": "unsupported"}
    assert {s["variant"] for s in plan["jobs"][0]} == {"native"}


def test_hint_needs_task_affinity():
    profile = copy.deepcopy(SYNTHETIC)
    profile["srun"]["hint"] = {"value": "nomultithread", "origin": "synthetic"}
    with pytest.raises(bench.BenchError, match="task_affinity"):
        bench.validate_profile(profile)


def variant_orders(plan):
    """The variant order of every (job, round), in plan order."""
    orders = []
    for steps in plan["jobs"]:
        for r in range(plan["rounds"]):
            order = []
            for step in steps:
                if step["round"] == r and step["variant"] not in order:
                    order.append(step["variant"])
            orders.append(order)
    return orders


@pytest.mark.parametrize("count", [2, 3, 5, 6])
def test_variant_order_is_balanced(count):
    """Every variant runs in every position, and after every other, equally often."""
    sequences = bench.williams_sequences(count)
    assert len(sequences) == (count if count % 2 == 0 else 2 * count)
    variants = [{"name": "native", "srun": {}}] + [
        {"name": f"v{i}", "srun": {"cpu_bind": "cores"}} for i in range(1, count)
    ]
    value = matrix(
        variants=variants,
        workloads=[{"name": "probe"}, {"name": "cpu-triad"}],
        jobs=2,
        rounds=len(sequences) // 2,
    )
    value["budget"] = {"max_jobs": 2, "max_gpu_hours": 100}
    plan = plan_for(value)
    assert plan["order"]["balanced"] is True
    orders = variant_orders(plan)
    names = [v["name"] for v in variants]
    per_position = len(orders) // count
    for position in range(count):
        column = [order[position] for order in orders]
        assert all(column.count(name) == per_position for name in names)
    pairs = {}
    for order in orders:
        for before, after in itertools.pairwise(order):
            pairs[before, after] = pairs.get((before, after), 0) + 1
    assert len(pairs) == count * (count - 1)
    assert len(set(pairs.values())) == 1
    # Each variant's workloads stay together within a round.
    first_round = [s for s in plan["jobs"][0] if s["round"] == 0]
    assert [s["workload"] for s in first_round[:2]] == ["probe", "cpu-triad"]


def test_unbalanced_order_is_reported():
    plan = plan_for(matrix(jobs=1, rounds=1, budget={"max_jobs": 2, "max_gpu_hours": 100}))
    assert plan["order"] == dict(plan["order"], sequences=6, used=1, balanced=False)


def test_baseline_srun_matches_worker_script():
    plan = plan_for()
    baseline = bench.srun_argv(plan, plan["variants"][0])
    worker = (ROOT / "scripts" / "worker.sbatch").read_text()
    # The rank launch, not another srun (such as the per-node interconnect preflight).
    calls = re.findall(r"^\s*srun (.*?)\bbash -c (.*?)$", worker, re.DOTALL | re.MULTILINE)
    launches = [flags for flags, command in calls if "run_rank" in command]
    assert len(launches) == 1
    worker_flags = sorted(re.findall(r"(--[a-z-]+)", launches[0]))
    assert sorted(word.split("=")[0] for word in baseline[1:]) == worker_flags


def test_rendered_script_uses_only_validated_words(tmp_path):
    plan = plan_for()
    script = bench.render_job(plan, 0)
    assert "#SBATCH --account=test-account" in script
    assert "#SBATCH --gpus-per-node=8" in script
    assert "#SBATCH --mem=1600G" in script
    assert "--cpu-bind=cores --mem-bind=local" in script
    assert "--threads-per-core=1" in script and "--cpus-per-task=6" in script
    assert "NCCL_DEBUG=INFO" in script
    assert not re.search(r"(^|[;&|]\s*)(sbatch|scancel)\b", script, re.MULTILINE)  # never submits
    assert subprocess.run(["bash", "-n"], input=script, text=True, check=False).returncode == 0


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"container": None}, "matrix.runner.container must be the Platform"),
        ({"container": "docker"}, "matrix.runner.container must be the Platform"),
        ({"container": "apptainer/x"}, "matrix.runner.container must be the Platform"),
        ({"container": "bin/apptainer"}, "matrix.runner.container must be the Platform"),
        ({"container": "/opt/apptainer/../apptainer"}, "matrix.runner.container must be the"),
        ({"container": "/opt/not-apptainer"}, "matrix.runner.container must be the"),
        ({"container": ["apptainer"]}, "matrix.runner.container must be the Platform"),
        ({"image": None}, "must name the image file and the environment lock"),
        ({"image": {"path": "runtime.sif", "sha256": "e" * 64}}, "image.path must be an absolute"),
        ({"image": {"path": "/r.sif", "sha256": "abc"}}, "image.sha256 must be 64"),
        (
            {"image": {"path": "/data/images:v1/runtime.sif", "sha256": "e" * 64}},
            "image.path must not contain ':'",
        ),
        (
            {"environment_lock": {"path": "/data/a,b/uv.lock", "sha256": "d" * 64}},
            "environment_lock.path must not contain ','",
        ),
        (
            {"environment_lock": {"path": "/e/requirements.txt", "sha256": "d" * 64}},
            "must name a uv.lock file",
        ),
        ({"options": ["--bind", "/elsewhere:/unused"]}, "unsupported option"),
        ({"options": ["--env", "APPTAINER_CONTAINER=/x"]}, "unsupported option"),
        ({"options": ["--cleanenv"]}, "unsupported option"),
        ({"options": ["--nv", "--nv"]}, "repeats an option"),
        ({"options": "--nv"}, "must be a list"),
        ({"options": ["--no-oci"]}, "--no-oci is a SingularityCE option"),
        ({"interpreter_sha256": "abc"}, "interpreter_sha256 must be 64 lowercase hex"),
        ({"interpreter_sha256": "A" * 64}, "interpreter_sha256 must be 64 lowercase hex"),
        ({"interpreter_sha256": None}, "interpreter_sha256 must be 64 lowercase hex"),
        ({"command": ["uv", "run", "--project", "/other", "python"]}, "one interpreter"),
        ({"command": ["sh", "-c", "python"]}, "one interpreter"),
        ({"command": []}, "one interpreter"),
        ({"command": "python"}, "one interpreter"),
        ({"mounts": ["/path/to/plan"]}, "unknown field"),
    ],
)
def test_runner_is_structured_and_refuses_a_free_command_line(changes, message):
    """The reviewer's evasion from #445: approved words that are not what runs."""
    value = copy.deepcopy(RUNNER)
    value.update(changes)
    with pytest.raises(bench.BenchError, match=message):
        plan_for(matrix(runner=value))
    with pytest.raises(bench.BenchError, match="matrix.runner must be an object"):
        plan_for(matrix(runner=["apptainer", "exec", "/placeholder/runtime.sif", "python3"]))


@pytest.mark.parametrize(
    ("container", "valid"),
    [
        ("apptainer", True),
        ("singularity", True),
        ("/usr/local/bin/apptainer", True),
        ("/opt/singularity/bin/singularity", True),
        ("/opt/singularity/bin/apptainer", True),
        ("", False),
        ("Apptainer", False),
        ("/usr/bin/docker", False),
        ("/usr/./bin/apptainer", False),
        ("/usr/bin/../bin/apptainer", False),
        ("./apptainer", False),
        ("/" + "a" * 300 + "/apptainer", False),
        ("/" + "/".join(["a"] * 65) + "/apptainer", False),
        ("/" + "a" * 2000 + "/apptainer", False),
    ],
)
def test_container_program_rule_is_the_platforms(container, valid):
    """The same rule a Platform's CONTAINER_EXECUTABLE follows (#485)."""
    from nest.config import container_executable

    assert bench.valid_container(container) is valid
    assert container_executable(container) is valid
    assert bench.valid_container(None) is False


def test_the_harness_renders_the_container_command(tmp_path):
    """Only the plan's image and the lock's project can start; nothing else is a word."""
    runner = runner_on(tmp_path, container="/opt/singularity/bin/singularity")
    runner["options"] = ["--no-oci", "--nv"]
    runner["command"] = ["python3"]
    runner["image"]["path"] = "/path with 'quotes'/dir/x y.sif"
    plan = plan_for(matrix(runner=runner))
    argv = bench.container_argv(
        plan, home="/tmp/job/home", home_directory="/tmp/job", directory="/path/to/plan"
    )
    # The harness binds the home, the plan directory, and the image's and lock's
    # directories: a process inside can read each file it proves.
    binds = [argv[i + 1] for i, word in enumerate(argv) if word == "--bind"]
    assert binds[:2] == ["/tmp/job", "/path/to/plan"]
    assert sorted(binds[2:]) == sorted([str(tmp_path), "/path with 'quotes'/dir"])
    assert argv[:5] == [
        "/opt/singularity/bin/singularity",
        "exec",
        # Only the variables the harness names reach the container, and the
        # interpreter starts isolated, as the proof's and every workload's do.
        "--cleanenv",
        "--home",
        "/tmp/job/home",
    ]
    assert argv[-9:] == [
        "/path with 'quotes'/dir/x y.sif",
        "uv",
        "run",
        "--frozen",
        "--no-sync",
        "--project",
        str(tmp_path),
        "python3",
        "-I",
    ]
    assert argv[-11:-9] == ["--no-oci", "--nv"]
    assert not {"--env", "PYTHONPATH", "LD_PRELOAD", "PATH", "UV_PROJECT_ENVIRONMENT"} & set(argv)
    script = bench.render_job(plan, 0)
    # The proof and every workload start the interpreter the same way.
    assert script.count("exec --cleanenv --home ") == 1 + len(plan["jobs"][0])
    assert script.count(" python3 -I ") == 1 + len(plan["jobs"][0])
    start = shlex.quote(runner["image"]["path"]) + " uv run --frozen --no-sync --project "
    assert start in script  # the image is one operand, then uv
    assert '--home "$CONTAINER_HOME" --bind "$JOB_TMP" --bind "$HERE"' in script
    # Once for the proof and once per step; no other project is ever named.
    assert script.count(f"--project {tmp_path} python3 -I ") == 1 + len(plan["jobs"][0])
    assert " -I python" not in script  # never uv's own option
    assert script.count("--project ") == 1 + len(plan["jobs"][0])
    assert "apptainer --version" not in script
    assert "/opt/singularity/bin/singularity --version" in script
    assert "prove --plan" in script
    assert "if ! srun --kill-on-bad-exit=1 " in script  # one srun task per rank proves
    # Only the variables of the fixed list go back into the clean environment, each
    # taken from what the task's own shell holds when it starts the container.
    assert script.count(bench._PASS_THROUGH) == 1 + len(plan["jobs"][0])
    named = re.search(r"for name in (.*?); do set", bench._PASS_THROUGH)
    assert named is not None
    passed = named.group(1).split()
    assert passed == list(bench.CONTAINER_PASSTHROUGH)
    assert not {
        "PYTHONPATH",
        "PYTHONHOME",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PATH",
        "UV_PROJECT_ENVIRONMENT",
        "APPTAINER_BIND",
        "SINGULARITY_BIND",
    } & set(passed)
    assert subprocess.run(["bash", "-n"], input=script, text=True, check=False).returncode == 0


def test_a_plan_directory_a_container_would_bind_partly_is_refused(tmp_path):
    """`--bind` splits its argument at `:` and `,`: a plan directory with either
    would reach the job's containers as another directory than the plan's."""
    value = matrix()
    value["profile"] = str(BENCH / "profiles" / "nano4-h200.json")
    (tmp_path / "matrix.json").write_text(json.dumps(value))
    for name in ("plan:one", "plan,two"):
        with pytest.raises(bench.BenchError, match="the plan directory .* must not contain"):
            bench.write_plan(tmp_path / "matrix.json", tmp_path / name)
        assert not (tmp_path / name).exists()
    plan = bench.write_plan(tmp_path / "matrix.json", tmp_path / "plan")
    bench.verify_plan_directory(tmp_path / "plan", plan)
    with pytest.raises(bench.BenchError, match="the plan directory must not contain ':'"):
        bench.verify_plan_directory(tmp_path / "else:where", plan)


def test_synthetic_plan_scripts_refuse_to_run():
    value = matrix(variants=[{"name": "native", "srun": {}}], workloads=[{"name": "probe"}])
    value["allocation"].update(gpus_per_node=0, memory=None)
    script = bench.render_job(plan_for(value, SYNTHETIC), 0)
    assert "Synthetic profile: not for submission" in script
    head, _, rest = script.partition("exit 1")
    assert "srun --kill" not in head and "srun --kill" in rest


def test_write_plan_and_tamper_detection(tmp_path):
    source = tmp_path / "matrix.json"
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "nano4-h200.json").write_text(
        (BENCH / "profiles" / "nano4-h200.json").read_text()
    )
    source.write_text(json.dumps(matrix()))
    out = tmp_path / "plan"
    plan = bench.write_plan(source, out)
    assert (out / "nest_bench.py").read_bytes() == HARNESS.read_bytes()
    assert sorted(p.name for p in out.glob("job-*.sbatch")) == ["job-0.sbatch", "job-1.sbatch"]
    assert bench.load_plan(out / "plan.json")["digest"] == plan["digest"]
    with pytest.raises(bench.BenchError, match="not empty"):
        bench.write_plan(source, out)
    edited = json.loads((out / "plan.json").read_text())
    edited["allocation"]["account"] = "other"
    (out / "plan.json").write_text(json.dumps(edited))
    with pytest.raises(bench.BenchError, match="digest"):
        bench.load_plan(out / "plan.json")


def test_cli_plan_refuses_unset_account():
    result = subprocess.run(
        [
            sys.executable,
            str(HARNESS),
            "plan",
            str(BENCH / "matrix.nano4-h200.json"),
            "--out",
            "/nonexistent/never-written",
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 2
    assert "operator-approved" in result.stderr


# ---------------------------------------------------------------- probe


def fake_node(tmp_path, *, numa=("0-51", "52-103"), smt="0,52", rdma=("mlx5_0", "mlx5_3")):
    sysfs, proc = tmp_path / "sys", tmp_path / "proc"
    for index, cpus in enumerate(numa):
        node = sysfs / "devices" / "system" / "node" / f"node{index}"
        node.mkdir(parents=True)
        (node / "cpulist").write_text(cpus + "\n")
    topology = sysfs / "devices" / "system" / "cpu" / "cpu0" / "topology"
    topology.mkdir(parents=True)
    (topology / "thread_siblings_list").write_text(smt + "\n")
    for device in rdma:
        (sysfs / "class" / "infiniband" / device).mkdir(parents=True)
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "status").write_text("Name:\tpython\nMems_allowed_list:\t0-1\n")
    (proc / "self" / "numa_maps").write_text(
        "55d0 default file=/usr/bin/python3\n7f00 bind:0 anon=4\n"
    )
    return sysfs, proc


def test_probe_layout_reads_slurm_numa_memory_and_gpus(tmp_path):
    sysfs, proc = fake_node(tmp_path)
    env = {
        "SLURM_PROCID": "3",
        "SLURM_LOCALID": "3",
        "SLURM_NODEID": "0",
        "SLURM_NTASKS": "8",
        "SLURM_NTASKS_PER_NODE": "8",
        "SLURM_JOB_ID": "42",
        "SLURMD_NODENAME": "hgpn01",
        "CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5,6,7",
        "SLURM_CPU_BIND": "quiet,mask_cpu:0x3",
    }
    layout = bench.probe_layout(env, sysfs=sysfs, proc=proc, affinity=[0, 1, 50, 52])
    assert layout["rank"] == 3 and layout["local_rank"] == 3 and layout["world_size"] == 8
    assert layout["cpu_numa_nodes"] == [0, 1]
    assert layout["numa_nodes_on_host"] == 2
    assert layout["threads_per_core"] == 2
    assert layout["memory"] == {"mems_allowed": [0, 1], "policies": ["bind:0", "default"]}
    assert layout["visible_gpus"] == [str(i) for i in range(8)]
    assert layout["rdma_devices_visible"] == ["mlx5_0", "mlx5_3"]
    assert layout["cpu_bind_reported"] == "quiet,mask_cpu:0x3"


def test_cpu_list_parsing():
    assert bench.parse_cpu_list("0-3,8,10-11\n") == [0, 1, 2, 3, 8, 10, 11]
    assert bench.parse_cpu_list("") == []


def test_unavailable_workload_is_recorded_not_crashed(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "_optional", lambda module: None)
    plan = plan_for(matrix(runner=runner_on(tmp_path / "runtime")))
    layout = {"rank": 0, "local_rank": 0, "hostname": "n1"}
    env = {"APPTAINER_CONTAINER": plan["runner"]["image"]["path"]}
    record, status = bench.run_step(
        plan, tmp_path, "native", "gpu-matmul", 0, env=env, layout=layout
    )
    assert status == 3 and record["status"] == "unavailable"
    assert record["runtime"]["image_path"] == env["APPTAINER_CONTAINER"]
    assert (tmp_path / "native.gpu-matmul.0.rank0.json").is_file()
    # A process no container runtime reports an image for leaves no measurement.
    record, status = bench.run_step(
        plan, tmp_path, "native", "gpu-matmul", 0, env={}, layout=layout
    )
    assert status == 3 and "cannot attest the runtime: no container runtime" in record["error"]
    assert record["metrics"] == []
    with pytest.raises(bench.BenchError, match="not part of this plan"):
        bench.run_step(plan, tmp_path, "unknown", "probe", 0, env=env, layout=layout)


def test_cpu_triad_runs_with_numpy(tmp_path):
    pytest.importorskip("numpy")
    value = matrix(
        runner=runner_on(tmp_path / "runtime"),
        workloads=[{"name": "cpu-triad", "elements": 1000}],
        warmup=1,
        trials=3,
    )
    plan = plan_for(value)
    record, status = bench.run_step(
        plan,
        tmp_path,
        "native",
        "cpu-triad",
        0,
        env={"APPTAINER_CONTAINER": plan["runner"]["image"]["path"]},
        layout={"rank": 0, "local_rank": 0},
    )
    assert status == 0
    assert len(record["metrics"][0]["samples"]) == 3


# ---------------------------------------------------------------- runtime proof


def proving_plan(tmp_path):
    """A two-rank plan whose image file and lock exist under `tmp_path`."""
    runner = runner_on(tmp_path / "runtime")
    value = matrix(runner=runner, variants=[{"name": "native", "srun": {}}])
    value["allocation"].update(gpus_per_node=2, cpus_per_task=2)
    return plan_for(value), Path(runner["environment_lock"]["path"]).parent / ".venv"


def prove_as(monkeypatch, prefix):
    """
    Makes this process report what the isolated interpreter of the environment at
    `prefix` reports: that environment, only the interpreter's library and the
    environment's own site directory on `sys.path`, and an environment whose
    `pyvenv.cfg` refuses the system's site-packages.
    """
    import site

    prefix = Path(prefix)
    prefix.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    library = f"{sys.base_prefix}/lib/python{sys.version_info.major}.{sys.version_info.minor}"
    places = site.getsitepackages(prefixes=[str(prefix)])
    monkeypatch.setattr(sys, "path", [library, f"{library}/lib-dynload", *places[:1]])
    (prefix / "pyvenv.cfg").write_text(
        "home = /placeholder/bin\ninclude-system-site-packages = false\n"
    )


def prove(plan, results, **arguments):
    """`prove_runtime` as the job script reaches it: the job's own index is
    written beside the proofs before any rank proves."""
    index = arguments["env"].get("NEST_BENCH_JOB_INDEX")
    if index is not None:
        results.mkdir(parents=True, exist_ok=True)
        (results / "job-index").write_text(f"{index}\n")
    return bench.prove_runtime(plan, results, **arguments)


def proving_env(plan, rank=0, image=None, **variables):
    env = {
        "APPTAINER_CONTAINER": image or plan["runner"]["image"]["path"],
        "SLURM_PROCID": str(rank),
        "NEST_BENCH_JOB_INDEX": "0",
        "SLURMD_NODENAME": "hgpn01",
    }
    env.update(variables)
    return env


def test_a_rank_proves_the_image_and_lock_it_runs(tmp_path, monkeypatch):
    plan, environment = proving_plan(tmp_path)
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    for rank in range(2):
        record, status = prove(plan, results, env=proving_env(plan, rank))
        assert status == 0 and record["matches"] is True and record["problems"] == []
        assert record["schema"] == bench.PROOF_SCHEMA and record["rank"] == rank
        assert record["method"] == bench.PROOF_METHOD
        assert record["image"] == {
            "path": plan["runner"]["image"]["path"],
            "sha256": plan["runner"]["image"]["sha256"],
            "identity": bench._file_identity(plan["runner"]["image"]["path"]),
        }
        assert record["environment_lock"]["sha256"] == plan["runner"]["environment_lock"]["sha256"]
        assert record["digest"] == bench.digest({k: v for k, v in record.items() if k != "digest"})
    summary, problems = bench.check_job_proof(plan, results)
    assert problems == [] and summary == {
        "ranks": 2,
        "image_sha256": plan["runner"]["image"]["sha256"],
        "environment_lock_sha256": plan["runner"]["environment_lock"]["sha256"],
        "environment": str(environment.resolve()),
        "matches": True,
        "problems": [],
    }
    _, status = bench.run_step(
        plan, results, "native", "probe", 0, env=proving_env(plan), layout={"rank": 0}
    )
    assert status == 0
    record = json.loads((results / "native.probe.0.rank0.json").read_text())
    assert bench.check_attestations(bench.job_proofs(plan, results)[0], [record]) == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("other-image", "the runtime started has SHA-256"),
        ("replaced-image", "the runtime started has SHA-256"),
        ("replaced-lock", "the environment lock .* has SHA-256"),
        ("no-runtime", "no container runtime reported the image"),
        ("two-runtimes", "reports two images"),
        ("missing-image", "cannot read the image file"),
        ("missing-lock", "cannot read the environment lock"),
        ("other-environment", "not the lock's project environment"),
    ],
)
def test_a_rank_that_runs_something_else_cannot_prove_it(tmp_path, monkeypatch, change, message):
    plan, environment = proving_plan(tmp_path)
    image = Path(plan["runner"]["image"]["path"])
    lock = Path(plan["runner"]["environment_lock"]["path"])
    if change == "other-image":
        other = tmp_path / "other.sif"
        other.write_bytes(b"another image")
        prove_as(monkeypatch, str(environment))
        env = proving_env(plan, image=str(other))
    elif change == "replaced-image":
        image.write_bytes(b"replaced after the job's own check")
        prove_as(monkeypatch, str(environment))
        env = proving_env(plan)
    elif change == "replaced-lock":
        lock.write_text("version = 2\n")
        prove_as(monkeypatch, str(environment))
        env = proving_env(plan)
    elif change == "no-runtime":
        prove_as(monkeypatch, str(environment))
        env = {key: value for key, value in proving_env(plan).items() if "_CONTAINER" not in key}
    elif change == "two-runtimes":
        prove_as(monkeypatch, str(environment))
        env = proving_env(plan, SINGULARITY_CONTAINER="/elsewhere/other.sif")
    elif change == "missing-image":
        prove_as(monkeypatch, str(environment))
        env = proving_env(plan, image=str(tmp_path / "missing.sif"))
    elif change == "missing-lock":
        lock.unlink()
        prove_as(monkeypatch, str(environment))
        env = proving_env(plan)
    else:
        prove_as(monkeypatch, str(tmp_path / "elsewhere"))
        env = proving_env(plan)
    record, status = prove(plan, tmp_path / "results" / "7", env=env)
    assert status == 1 and record["matches"] is False
    assert re.search(message, "; ".join(record["problems"])), record["problems"]
    summary, problems = bench.check_job_proof(plan, tmp_path / "results" / "7")
    assert summary["matches"] is False and summary["image_sha256"] is None
    assert any(re.search(message, problem) for problem in problems), problems
    # The record is still complete and digest-covered, so the report can say why.
    assert record["digest"] == bench.digest({k: v for k, v in record.items() if k != "digest"})


def standing_interpreter(tmp_path, plan, monkeypatch, *, below=None, digest=None):
    """
    Makes this process run what looks like another interpreter: `sys.executable`
    is a file of `tmp_path` (below `below`, a directory the job binds from the
    host, when given), whose SHA-256 the plan approves when `digest` is set.
    """
    elsewhere = tmp_path / "elsewhere" / "python"
    if below is not None:
        elsewhere = Path(below) / "python"
    elsewhere.parent.mkdir(parents=True, exist_ok=True)
    elsewhere.write_bytes(b"another interpreter\n")
    monkeypatch.setattr(sys, "executable", str(elsewhere))
    if digest == "approved":
        runner = copy.deepcopy(plan["runner"])
        runner["interpreter_sha256"] = sha256_of(elsewhere)
        return plan_for(matrix(runner=runner))
    return plan


@pytest.mark.parametrize("where", ["operator", "plan"])
def test_a_process_that_may_import_from_elsewhere_cannot_prove(tmp_path, monkeypatch, where):
    """The interpreter's library and the environment's own site directories are
    the only places a proving process may import from: a directory the operator's
    `PYTHONPATH` names or the plan directory (the script's own, without `-I`)
    is refused, and the proof records the `sys.path` that said so."""
    plan, environment = proving_plan(tmp_path)
    prove_as(monkeypatch, str(environment))
    elsewhere = tmp_path / ("operator" if where == "operator" else "plan")
    elsewhere.mkdir()
    (elsewhere / "numpy.py").write_text("")
    monkeypatch.setattr(sys, "path", [*sys.path, str(elsewhere)])
    results = tmp_path / "results" / "7"
    record, status = prove(plan, results, env=proving_env(plan))
    assert status == 1 and record["matches"] is False
    assert record["problems"] == [
        (
            f"the process would import from {elsewhere}, which is neither the interpreter's "
            "library nor the environment's own site directories"
        )
    ]
    assert str(elsewhere) in record["environment"]["sys_path"]
    summary, problems = bench.check_job_proof(plan, results)
    assert summary["matches"] is False
    assert problems[:1] == [f"rank 0: {record['problems'][0]}"]


def test_an_environment_that_sees_the_system_s_site_packages_cannot_prove(tmp_path, monkeypatch):
    plan, environment = proving_plan(tmp_path)
    prove_as(monkeypatch, str(environment))
    (Path(environment) / "pyvenv.cfg").write_text("include-system-site-packages = true\n")
    results = tmp_path / "results" / "7"
    record, status = prove(plan, results, env=proving_env(plan))
    assert status == 1 and record["environment"]["system_site_packages"] is True
    assert record["problems"] == [
        "the environment does not refuse the system's site-packages (pyvenv.cfg)"
    ]
    assert bench.check_job_proof(plan, results)[0]["matches"] is False


def test_a_proof_whose_pyvenv_cfg_is_missing_or_says_nothing_cannot_prove(tmp_path, monkeypatch):
    plan, environment = proving_plan(tmp_path)
    prove_as(monkeypatch, str(environment))
    (Path(environment) / "pyvenv.cfg").unlink()
    record, status = prove(plan, tmp_path / "results" / "7", env=proving_env(plan))
    assert status == 1 and record["environment"]["system_site_packages"] is None
    assert record["problems"] == [
        "the environment does not refuse the system's site-packages (pyvenv.cfg)"
    ]


@pytest.mark.parametrize("started", ["nothing", "another-image"])
def test_only_the_approved_image_s_interpreter_proves_it(tmp_path, monkeypatch, started):
    """The container variable alone proves nothing: a process that runs the
    operator's own interpreter, with no container or in another image, while the
    variable names the approved image file, is refused by its interpreter's hash."""
    plan, environment = proving_plan(tmp_path)
    plan = standing_interpreter(tmp_path, plan, monkeypatch)
    prove_as(monkeypatch, str(environment))
    image = plan["runner"]["image"]["path"]
    if started == "another-image":
        # In a directory of its own: one whose files are not the interpreter's.
        (tmp_path / "images").mkdir()
        other = tmp_path / "images" / "other.sif"
        other.write_bytes(b"another image\n")
        image = str(other)
    env = {**proving_env(plan), "APPTAINER_CONTAINER": image}
    record, status = prove(plan, tmp_path / "results" / "7", env=env)
    assert status == 1 and record["matches"] is False
    elsewhere = tmp_path / "elsewhere" / "python"
    about_image = [p for p in record["problems"] if "the runtime started has SHA-256" in p]
    assert len(about_image) == (1 if started == "another-image" else 0), record["problems"]
    assert [p for p in record["problems"] if p not in about_image] == [
        (
            f"the interpreter {elsewhere} has SHA-256 {sha256_of(elsewhere)}, "
            f"not the approved {plan['runner']['interpreter_sha256']}"
        )
    ]
    # Neither the container variable nor a matching image digest is enough.
    assert bench.check_job_proof(plan, tmp_path / "results" / "7")[0]["matches"] is False


def test_an_interpreter_on_a_directory_bound_from_the_host_cannot_prove_it(tmp_path, monkeypatch):
    """Even with the hash the plan approves: a Python on the lock's directory, the
    image's, the plan's or the job's temporary one is the host's, not the image's."""
    plan, environment = proving_plan(tmp_path)
    below = Path(plan["runner"]["environment_lock"]["path"]).parent
    plan = standing_interpreter(tmp_path, plan, monkeypatch, below=below, digest="approved")
    assert plan["runner"]["interpreter_sha256"] == sha256_of(below / "python")
    prove_as(monkeypatch, str(environment))
    record, status = prove(plan, tmp_path / "results" / "7", env=proving_env(plan))
    assert status == 1
    assert record["problems"] == [
        (
            f"the interpreter {below / 'python'} (executable) is below {below}, "
            "a directory the job binds from the host"
        )
    ]
    assert bench.check_job_proof(plan, tmp_path / "results" / "7")[0]["matches"] is False


def edited(path, change):
    """`path`'s proof record with `change` applied to it and its digest made again."""
    forged = json.loads(path.read_text())
    change(forged)
    forged["digest"] = bench.digest({k: v for k, v in forged.items() if k != "digest"})
    path.write_text(json.dumps(forged))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.update(image="runtime.sif"), "its image is not an object"),
        (lambda r: r.update(image=["runtime.sif"]), "its image is not an object"),
        (lambda r: r.update(environment_lock=[]), "its environment_lock is not an object"),
        (lambda r: r.update(environment="x"), "its environment is not an object"),
        (lambda r: r.update(problems="oops", matches=False), "its problems are not a list"),
        (lambda r: r.update(matches="false"), "its matches does not follow from its problems"),
        (lambda r: r.update(job_index=99), "its job index 99 is not job 0's"),
        (lambda r: r.update(job_index="0"), "its job index '0' is not a whole number"),
        (lambda r: r.update(job_index=None), "its job index None is not a whole number"),
        (lambda r: r.update(rank="0"), "its rank '0' is not a whole number"),
        (lambda r: r.pop("hostname"), "its keys are not those of a runtime proof"),
        (lambda r: r.update(extra=1), "its keys are not those of a runtime proof"),
        (lambda r: r.update(method={}), "its method is not the proof's"),
        (lambda r: r["image"].update(identity="x"), "its image.identity is not an object"),
        (lambda r: r["image"].update(identity={"inode": 1, "size": 2}), "image.identity"),
        (lambda r: r["image"].update(sha256=5), "its image.sha256 is not a text or null"),
        (lambda r: r["environment"].update(sha256="zz"), "its environment.sha256"),
        (lambda r: r["environment"].update(kept=None), "its environment.kept is not a map"),
        (lambda r: r["environment"].update(sys_path="x"), "its environment.sys_path"),
        (lambda r: r["environment"].update(system_site_packages="false"), "is not true or false"),
        (lambda r: r["environment"].update(site_directories=[1]), "its environment.site_"),
        (lambda r: r["environment"].pop("executable"), "its environment is not an object"),
    ],
)
def test_a_proof_of_the_wrong_shape_is_refused_by_name(tmp_path, change, message):
    """Each level of a proof record has exact keys and types; one that differs is
    refused with a problem that names it, never a traceback."""
    plan, _ = proving_plan(tmp_path)
    results = tmp_path / "results"
    job = results / "7"
    write_proofs(plan, results)
    path = job / "proof" / "rank0.json"
    edited(path, change)
    proofs, problems = bench.job_proofs(plan, job)
    named = [p for p in problems if p.startswith("rank0.json: not a well-formed proof: ")]
    assert len(named) == 1 and message in named[0], problems
    # rank 1's record is well-formed; it stays a proof of its rank and no more.
    assert [proof["rank"] for proof in proofs] == [1]


def test_a_proof_of_the_wrong_job_is_refused_by_name(tmp_path):
    plan, _ = proving_plan(tmp_path)
    results = tmp_path / "results"
    job = results / "7"
    # The job's own index is what the job wrote beside its proofs: here job 1's.
    write_proofs(plan, results, job=7, index=1, ranks=2)
    path = job / "proof" / "rank0.json"
    edited(path, lambda record: record.update(job_index=0))  # a proof of job 0's
    proofs, problems = bench.job_proofs(plan, job)
    assert problems[0] == "rank0.json: not a well-formed proof: its job index 0 is not job 1's"
    assert [proof["rank"] for proof in proofs] == [1]  # rank 1's is job 1's own
    # With no index of its own written, the job's proofs cannot be read as its.
    (job / "job-index").unlink()
    _, problems = bench.job_proofs(plan, job)
    assert problems[0] == (
        "rank0.json: not a well-formed proof: the job's own index is unknown, so its job "
        "index cannot be checked"
    )
    # A reader that knows the job's index needs no file: job 1's proof is job 1's.
    proofs, problems = bench.job_proofs(plan, job, 1)
    edited(path, lambda record: record.update(job_index=1))
    proofs, problems = bench.job_proofs(plan, job, 1)
    assert problems == [] and [proof["rank"] for proof in proofs] == [0, 1]
    edited(path, lambda record: record.update(job_index=99))
    _, problems = bench.job_proofs(plan, job, 1)
    assert problems[0] == "rank0.json: not a well-formed proof: its job index 99 is not job 1's"


def test_a_step_whose_process_is_not_in_its_rank_s_proved_runtime_does_not_run(
    tmp_path, monkeypatch
):
    """Before any workload, each rank compares what its process runs in with its own
    proof; a difference leaves an `unavailable` record and no workload."""
    plan, environment = proving_plan(tmp_path)
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    prove(plan, results, env=proving_env(plan, 0))
    for changed, message in [
        ({"image": None}, "an image file other than the proved one"),
        ({"environment_lock_sha256": "0" * 64}, "a lock other than the proved one"),
        ({"environment": "/elsewhere/.venv"}, "an environment other than the proved one"),
    ]:
        original = bench.runtime_attestation

        def other_runtime(plan, env, changed=changed, original=original):
            found, unproved = original(plan, env)
            return {**found, **changed}, unproved

        monkeypatch.setattr(bench, "runtime_attestation", other_runtime)
        record, status = bench.run_step(
            plan, results, "native", "probe", 0, env=proving_env(plan), layout={"rank": 0}
        )
        assert status != 0 and record["status"] == "unavailable"
        assert record["metrics"] == [] and record["error"] == (
            f"cannot attest the runtime: this process would run in {message}"
        )
        monkeypatch.setattr(bench, "runtime_attestation", original)
    # A rank without a proof of its own has nothing to compare with.
    record, status = bench.run_step(
        plan, results, "native", "probe", 0, env=proving_env(plan, 5), layout={"rank": 5}
    )
    assert status != 0 and record["error"] == (
        "cannot attest the runtime: rank 5 has no proof of the approved runtime"
    )
    # In the runtime it proved, the workload runs.
    record, status = bench.run_step(
        plan, results, "native", "probe", 0, env=proving_env(plan), layout={"rank": 0}
    )
    assert status == 0 and record["status"] == "ok" and record["error"] is None


LOCK_HEAD = (
    'version = 1\n\nrequires-python = ">=3.9"\n\n[[package]]\nname = "bench"\nversion = "0"\n'
    'source = { virtual = "." }\n'
)
"""The start of a `uv.lock` whose project is virtual: installed by nothing."""

REGISTRY = 'registry = "https://pypi.org/simple"'


def lock_text(*packages):
    """
    A `uv.lock` whose project depends on `packages`, each `(name, version, source)`.
    As in a real lock, a package is installed only because the project's
    dependencies reach it.
    """
    requirements = "".join(f'    {{ name = "{name}" }},\n' for name, _, _ in packages)
    return (
        LOCK_HEAD
        + (f"dependencies = [\n{requirements}]\n" if requirements else "")
        + "".join(
            f'\n[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {{ {source} }}\n'
            for name, version, source in packages
        )
    )


def install(environment: Path, packages: dict) -> None:
    """Puts into the environment at `environment` one distribution per name: version."""
    import site

    # An interpreter may name more than one place; the proof reads them all.
    site_packages = site.getsitepackages(prefixes=[str(environment)])[0]
    for name, version in packages.items():
        info = Path(site_packages) / f"{name.replace('-', '_')}-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")


def environment_of(tmp_path, packages, *, locked=None, rank_plan=None):
    """A plan whose lock installs `locked` (by default `packages`) and whose project
    environment holds `packages`; returns the plan, the lock file and the environment."""
    runner = runner_on(tmp_path / "runtime")
    lock = Path(runner["environment_lock"]["path"])
    names = packages if locked is None else locked
    lock.write_text(lock_text(*[(name, version, REGISTRY) for name, version in names.items()]))
    runner["environment_lock"]["sha256"] = sha256_of(lock)
    value = matrix(runner=runner, variants=[{"name": "native", "srun": {}}])
    value["allocation"].update(gpus_per_node=2, cpus_per_task=2)
    environment = lock.parent / ".venv"
    environment.mkdir()
    install(environment, packages)
    return plan_for(value), lock, environment


BOX = {
    "python_version": "3.14",
    "python_full_version": "3.14.0",
    "os_name": "posix",
    "sys_platform": "linux",
    "platform_release": "6.8.0",
    "platform_system": "Linux",
    "platform_machine": "x86_64",
    "platform_python_implementation": "CPython",
    "implementation_name": "cpython",
    "implementation_version": "3.14.0",
}
"""A marker environment of one interpreter: Linux, CPython 3.14.0."""


def test_the_marker_environment_is_the_interpreter_s():
    found = bench.marker_environment()
    assert sorted(found) == sorted(bench._MARKER_KEYS[:-1])  # no extra is asked for
    assert found["python_version"] == f"{sys.version_info.major}.{sys.version_info.minor}"
    import platform

    assert found["python_full_version"] == platform.python_version()
    assert (found["sys_platform"], found["os_name"], found["implementation_name"]) == (
        sys.platform,
        os.name,
        sys.implementation.name,
    )


@pytest.mark.parametrize(
    ("marker", "holds"),
    [
        # every key, with both string operators
        *[(f"{key} == '{value}'", True) for key, value in BOX.items()],
        *[(f"{key} != '{value}'", False) for key, value in BOX.items()],
        ("sys_platform == 'linux' and os_name == 'posix'", True),
        ("sys_platform == 'win32' or os_name == 'posix'", True),
        ("sys_platform == 'win32' and os_name == 'posix'", False),
        ("(sys_platform == 'win32' or (os_name == 'posix')) and sys_platform == 'linux'", True),
        # versions as PEP 440 orders them, on the keys compared as versions
        ("python_version > '3.13'", True),
        ("python_version > '3.14'", False),
        ("python_version >= '3.14'", True),
        ("python_version < '3.14.1'", True),
        ("python_version <= '3.14'", True),
        ("python_full_version == '3.14'", True),  # zero-padded
        ("python_full_version == '3.14.*'", True),
        ("python_full_version == '3.14.0'", True),
        ("python_full_version != '3.14'", False),
        ("python_full_version ~= '3.14.0'", True),
        ("python_full_version ~= '3.13.0'", False),
        ("python_full_version < '3.14.0rc1'", False),
        ("python_full_version > '3.14.0rc1'", True),
        ("python_full_version < '3.14.0.post1'", True),
        ("python_full_version < '3.14.0.dev1'", False),
        ("implementation_version == '3.14'", True),
        ("python_version === '3.14'", True),
        # strings where no version is
        ("platform_release == '6.8.0'", True),
    ],
)
def test_a_marker_is_evaluated_as_packaging_evaluates_it(marker, holds):
    from packaging.markers import Marker

    assert Marker(marker).evaluate(BOX) is holds
    assert bench.evaluate_marker(marker, BOX) is holds


@pytest.mark.parametrize(
    "marker",
    [
        "extra == 's3'",  # no extra is asked for
        "sys_platform == 'linux' and extra == 's3'",
        "roof == 'linux'",  # not a key
        "sys_platform != sys_platform and platform_system < 'Windows'",  # strings are not ordered
        "python_full_version ~= 'linux'",  # `~=` of no version
        "sys_platform === 32",  # not a string
        "python_version == '3.14' or",
        "python_full_version == '3.14.0+build1'",  # a local part on the marker's side
        "(sys_platform == 'linux'",
        "sys_platform =~ 'linux'",
        # The grammar: a key, an operator and a string; nothing else.
        "'linux' == sys_platform",  # the string on the left
        "'inux' in sys_platform",
        "'3.12.*' != python_full_version",
        "sys_platform not foo 'linux'",  # `not` before another word than `in`
        "python_version ~= '3'",  # `~=` of one release segment
        "python_full_version == '3.13.0rc1.*'",  # a wildcard after a pre-release
        "python_full_version > '3.14.*'",  # a wildcard after another operator
        "sys_platform not linux",
        "",
    ],
)
def test_a_marker_the_proof_cannot_decide_names_itself(marker):
    with pytest.raises(
        bench.BenchError, match="the lock has a requirement the proof cannot decide"
    ):
        bench.evaluate_marker(marker, BOX)


@pytest.mark.parametrize(
    ("left", "op", "right", "holds"),
    [
        # The prefix of `== X.*` is the whole release part of `X`
        ("3.14.8", "==", "3.10.*", False),
        ("3.1.0", "==", "3.10.*", False),
        ("3.10.2", "==", "3.10.*", True),
        ("3.10.0rc1", "==", "3.10.*", True),
        ("3.10", "==", "3.*", True),
        ("4.0", "==", "3.*", False),
        # Only `.*` is a prefix match: `== 3.10.0` is one version
        ("3.10.2", "==", "3.10.0", False),
        ("3.10.0rc1", "==", "3.10.0", False),
        ("3.10.0.post1", "==", "3.10.0", False),
        ("3.10.0.dev1", "==", "3.10.0", False),
        ("3.10", "==", "3.10.0", True),
        # `<` and `>` compare the releases: a pre- or post-release of the named
        # version is neither below nor above it
        ("3.10.0rc1", "<", "3.10", False),
        ("3.10.0.dev3", "<", "3.10", False),
        ("3.10.0.post1", ">", "3.10", False),
        ("3.10.0.post1", ">", "3.10.0", False),
        ("3.10.0rc1", "<=", "3.10", True),
        ("3.10.0.post1", ">=", "3.10", True),
        ("3.10.0.post1", "<=", "3.10", False),
        ("3.10.0rc1", ">=", "3.10", False),
        ("3.9.9.post1", "<", "3.10", True),
        ("3.10.1rc1", ">", "3.10", True),
        ("3.11.0a1", ">", "3.10", True),
        ("3.10.1", ">", "3.10.0.post1", True),
    ],
)
def test_a_version_compares_as_packaging_compares_it(left, op, right, holds):
    """The release part of `== X.*`, one version for `== X`, and `<` and `>` over the
    releases alone: as the `packaging` module reads them. Checked for the comparison
    on its own and through a marker, where `left` is the interpreter's version."""
    assert bench._version_matches(left, op, right) is holds
    assert (
        bench.evaluate_marker(
            f"python_full_version {op} '{right}'", {**BOX, "python_full_version": left}
        )
        is holds
    )


def test_a_marker_is_evaluated_as_packaging_evaluates_it_on_many_versions():
    """Every ordering of the versions a lock and an interpreter can have, against the
    `packaging` module: the reference the proof mirrors, a dependency of the project.
    The interpreter's version may have a local part; the marker's may not (that is a
    problem the proof names)."""
    from packaging.markers import Marker

    versions = [
        "3.14.8",
        "3.10",
        "3.10.0",
        "3.10.2",
        "3.10.0rc1",
        "3.10.0.dev3",
        "3.10.0.post1",
        "3.10.0.post1.dev2",
        "3.10.1rc1",
        "3.9.9.post1",
        "3.11.0a1",
        "3!1.0",
        "1.0+local",
        "1.0a1.post1",
        "0.0",
        "3.10.0.0",
        "3.1",
        "4.0",
        "3.10.0rc1.post2",
    ]
    sides = [version for version in versions if "+" not in version]
    for left, right in itertools.product(versions, [*sides, "3.10.*", "3.*"]):
        for op in ("==", "!=", "<", "<=", ">", ">=", "~="):
            if right.endswith(".*") and op not in ("==", "!="):
                continue
            marker = f"python_full_version {op} '{right}'"
            environment = {**BOX, "python_full_version": left}
            assert bench.evaluate_marker(marker, environment) is Marker(marker).evaluate(
                environment
            ), (left, op, right)


def test_kept_packages_are_reached_from_the_project_through_true_markers():
    """A plain `uv sync` installs what the project's dependencies reach on this
    platform, with the `dev` group; it installs no other group, no extra and no
    package that nothing depends on."""
    text = """
version = 1

[[package]]
name = "bench"
version = "0"
source = { virtual = "." }
dependencies = [
    { name = "plain" },
    { name = "kept-here", marker = "sys_platform == 'linux'" },
    { name = "only-elsewhere", marker = "sys_platform == 'win32'" },
    { name = "with-extra", extra = ["tools"] },
]

[package.dev-dependencies]
dev = [
    { name = "dev-tool" },
]
test = [
    { name = "test-tool" },
]

[package.metadata]
requires-dist = [
    { name = "only-elsewhere", marker = "sys_platform == 'win32'" },
    { name = "optional", marker = "extra == 's3'" },
]

[[package]]
name = "plain"
version = "2.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [
    { name = "nested" },
]

[[package]]
name = "nested"
version = "0.1"
source = { path = "../nested" }

[[package]]
name = "kept-here"
version = "1.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "only-elsewhere"
version = "3.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "with-extra"
version = "4.0"
source = { registry = "https://pypi.org/simple" }

[package.optional-dependencies]
tools = [
    { name = "tool", marker = "sys_platform == 'linux'" },
    { name = "elsewhere-tool", marker = "sys_platform == 'win32'" },
]

[[package]]
name = "tool"
version = "5.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "elsewhere-tool"
version = "6.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "dev-tool"
version = "7.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "test-tool"
version = "8.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "optional"
version = "9.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "orphan"
version = "10.0"
source = { registry = "https://pypi.org/simple" }
"""
    kept, problems = bench.kept_packages(text.encode(), BOX)
    assert problems == []
    assert kept == {
        "plain": "2.0",
        "nested": "0.1",
        "kept-here": "1.0",
        "with-extra": "4.0",
        "tool": "5.0",
        "dev-tool": "7.0",
    }
    # On the other platform the other packages are installed.
    elsewhere = {**BOX, "sys_platform": "win32", "os_name": "nt", "platform_system": "Windows"}
    assert bench.kept_packages(text.encode(), elsewhere) == (
        {
            "plain": "2.0",
            "nested": "0.1",
            "only-elsewhere": "3.0",
            "with-extra": "4.0",
            "elsewhere-tool": "6.0",
            "dev-tool": "7.0",
        },
        [],
    )
    # An environment with a package of a group that is not installed, or with an
    # extra's package, holds more than the lock installs here.
    assert bench.environment_problems({**kept, "test-tool": "8.0"}, kept) == [
        "the environment holds test-tool 8.0, which the lock does not install here"
    ]
    # The project itself is installed when it is built from the project's directory.
    built = text.replace('source = { virtual = "." }', 'source = { editable = "." }', 1)
    assert bench.kept_packages(built.encode(), BOX)[0]["bench"] == "0"
    assert bench.kept_packages(LOCK_HEAD.encode(), BOX) == ({}, [])
    for data, message in [
        (b"version = 1\n[[package]", "not a readable uv.lock"),
        (b"\xff\xfe", "not a readable uv.lock"),
        (b'version = 1\n[[package]]\nname = "a"\n', "without a name or version"),
        (b"version = 1\n", "names no project package"),
    ]:
        kept, problems = bench.kept_packages(data, BOX)
        assert kept == {} and re.search(message, problems[0]), problems


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("extra", "names an extra"),
        ("resolution-markers", "more than one package in the lock"),
        ("fork", "more than one package in the lock"),
        ("field", "has the fields \\['specifier'\\]"),
        ("dangling", "names a dependency nobody without a package"),
        ("marker", "the lock has a requirement the proof cannot decide: .roof == 'linux'"),
    ],
)
def test_a_requirement_the_proof_cannot_decide_is_a_named_problem(change, message):
    """Nothing is guessed: the kept packages are empty and the problem says what
    the lock holds that the proof cannot place."""
    plain = '\n[[package]]\nname = "plain"\nversion = "1.0"\nsource = { registry = "a" }\n'
    dependency = '    { name = "plain" },\n'
    text = LOCK_HEAD + "dependencies = [\n" + dependency + "]\n"
    if change == "extra":
        text = text.replace(dependency, '    { name = "plain", marker = "extra == \'s3\'" },\n')
    elif change == "resolution-markers":
        text += plain + "resolution-markers = [\"python_version < '3.9'\"]\n"
    elif change == "fork":
        text += plain + plain.replace('"1.0"', '"2.0"')
    elif change == "dangling":
        text = text.replace('name = "plain" }', 'name = "nobody" }')
    elif change == "field":
        text = text.replace('{ name = "plain" }', '{ name = "plain", specifier = ">=1" }')
    elif change == "marker":
        text = text.replace(
            '{ name = "plain" }', '{ name = "plain", marker = "roof == \'linux\'" }'
        )
    kept, problems = bench.kept_packages(text.encode(), BOX)
    assert kept == {} and len(problems) == 1 and re.search(message, problems[0]), problems


def test_installed_packages_read_the_environment_not_sys_path(tmp_path):
    install(tmp_path / "env", {"demo-math": "1.2.3", "other_pkg": "0.1"})
    assert bench.installed_packages(tmp_path / "env") == (
        {"demo-math": "1.2.3", "other-pkg": "0.1"},
        [],
    )
    # Nothing installed, or no environment at all, is an empty answer, not an error.
    assert bench.installed_packages(tmp_path / "empty") == ({}, [])
    assert bench.installed_packages(tmp_path / "none") == ({}, [])
    install(tmp_path / "two", {"demo-math": "1.2.3"})
    install(tmp_path / "two", {"demo_math": "1.2.4"})
    installed, problems = bench.installed_packages(tmp_path / "two")
    assert problems == ["the environment holds two distributions named demo-math"]
    assert installed["demo-math"] in ("1.2.3", "1.2.4")


def test_installed_packages_are_read_from_every_place_the_interpreter_names(tmp_path, monkeypatch):
    """One interpreter (CI's, on 3.14) names four site directories for a prefix; what is
    installed in any of them is in the environment. (`importlib.metadata` lists a
    directory once per process, so each case has its own directories.)"""
    import site

    def named(*places):
        places = [tmp_path / place for place in places]
        paths = [str(path) for path in places]
        monkeypatch.setattr(site, "getsitepackages", lambda *, prefixes, paths=paths: list(paths))
        return places

    def metadata(path, name="demo-math", version="1.2.3"):
        path.mkdir(parents=True)
        (path / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")

    second = named("elsewhere/lib/site-packages", "env/lib/site-packages")
    metadata(second[1] / "demo_math-1.2.3.dist-info")
    assert bench.installed_packages("env") == ({"demo-math": "1.2.3"}, [])

    first = named("env/lib64/site-packages", "env/lib/dist-packages")
    metadata(first[0] / "demo_math-1.2.3.dist-info")
    assert bench.installed_packages("env") == ({"demo-math": "1.2.3"}, [])

    # A distribution without its metadata is named, not passed over.
    broken = named("third/lib/site-packages")[0]
    (broken / "demo_math-1.2.3.dist-info").mkdir(parents=True)
    assert bench.installed_packages("env") == (
        {},
        ["the environment holds a distribution without a name or version"],
    )


def test_environment_problems_name_each_difference():
    kept = {"demo-math": "1.2.3", "numpy": "2.1.0"}
    assert bench.environment_problems(dict(kept), kept) == []
    assert bench.environment_problems({"demo-math": "1.2.3", "extra": "1"}, kept) == [
        "the environment is missing numpy 2.1.0, which the lock installs here",
        "the environment holds extra 1, which the lock does not install here",
    ]
    assert bench.environment_problems({"demo-math": "1.2.4", "numpy": "2.1.0"}, kept) == [
        "the environment holds demo-math 1.2.4; the lock installs 1.2.3 here"
    ]
    assert bench.environment_problems({}, kept) == [
        "the environment is missing demo-math 1.2.3, which the lock installs here",
        "the environment is missing numpy 2.1.0, which the lock installs here",
    ]


@pytest.mark.parametrize(
    ("packages", "message"),
    [
        ({"demo-math": "1.2.3", "other-pkg": "0.1"}, None),
        ({"demo-math": "1.2.3"}, "the environment is missing other-pkg 0.1"),
        ({}, "the environment is missing demo-math 1.2.3"),
        ({"demo-math": "1.2.3", "other-pkg": "0.2"}, "other-pkg 0.2; the lock installs 0.1 here"),
        ({"demo-math": "1.2.3", "other-pkg": "0.1", "extra": "9"}, "holds extra 9"),
    ],
)
def test_a_rank_proves_that_the_environment_holds_what_the_lock_installs(
    tmp_path, monkeypatch, packages, message
):
    """uv's words do not check the environment against the lock: one that is empty,
    partly installed, at another version or holding more runs all the same."""
    wanted = {"demo-math": "1.2.3", "other-pkg": "0.1"}
    plan, _, environment = environment_of(tmp_path, packages, locked=wanted)
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    record, status = prove(plan, results, env=proving_env(plan))
    if message is None:
        assert status == 0 and record["problems"] == [], record["problems"]
        found = record["environment"]
        assert {key: found[key] for key in ("prefix", "expected", "kept", "installed")} == {
            "prefix": str(environment.resolve()),
            "expected": str(environment.resolve()),
            "kept": wanted,
            "installed": wanted,
        }
        # What the process could import: the interpreter's own file and library,
        # and the environment's site directory only.
        assert found["sha256"] == plan["runner"]["interpreter_sha256"]
        assert found["executable"] == str(Path(sys.executable).resolve())
        assert found["base_prefix"] == str(Path(sys.base_prefix).resolve())
        assert found["system_site_packages"] is False
        assert found["sys_path"][-1] in found["site_directories"]
    else:
        assert status == 1 and record["matches"] is False
        assert [problem for problem in record["problems"] if message in problem], record["problems"]
        assert bench.check_job_proof(plan, results)[0]["matches"] is False


def marker_lock(here: str) -> str:
    """A lock whose project depends on one package on this platform (`here` is its
    `sys.platform`) and on another only elsewhere."""
    return f"""version = 1

[[package]]
name = "bench"
version = "0"
source = {{ virtual = "." }}
dependencies = [
    {{ name = "on-here", marker = "sys_platform == '{here}'" }},
    {{ name = "only-elsewhere", marker = "sys_platform != '{here}'" }},
]

[[package]]
name = "on-here"
version = "1.0"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "only-elsewhere"
version = "2.0"
source = {{ registry = "https://pypi.org/simple" }}
"""


@pytest.mark.parametrize(
    ("packages", "message"),
    [
        ({"on-here": "1.0"}, None),
        ({}, "the environment is missing on-here 1.0"),
        ({"on-here": "1.0", "only-elsewhere": "2.0"}, "only-elsewhere 2.0"),
        ({"on-here": "0.9"}, "on-here 0.9; the lock installs 1.0 here"),
    ],
)
def test_a_rank_proves_against_what_the_lock_installs_on_its_platform(
    tmp_path, monkeypatch, packages, message
):
    """A lock names a package for every platform, Python version and extra the project
    allows; a marker says where each is installed. On this platform only `on-here`
    is installed by anything, so an environment without `only-elsewhere` is the
    right one, and an environment that holds it holds more than the lock installs."""
    runner = runner_on(tmp_path / "runtime")
    lock = Path(runner["environment_lock"]["path"])
    lock.write_text(marker_lock(sys.platform))
    runner["environment_lock"]["sha256"] = sha256_of(lock)
    value = matrix(runner=runner, variants=[{"name": "native", "srun": {}}])
    value["allocation"].update(gpus_per_node=2, cpus_per_task=2)
    environment = lock.parent / ".venv"
    environment.mkdir()
    install(environment, packages)
    prove_as(monkeypatch, str(environment))
    plan = plan_for(value)
    results = tmp_path / "results" / "7"
    for rank in range(plan["allocation"]["world_size"]):
        record, status = prove(plan, results, env=proving_env(plan, rank))
        if message is None:
            assert status == 0 and record["problems"] == [], record["problems"]
        else:
            assert status == 1 and [p for p in record["problems"] if message in p], record[
                "problems"
            ]
    assert bench.check_job_proof(plan, results)[0]["matches"] is (message is None)


def test_a_proof_record_is_published_whole_or_not_at_all(tmp_path, monkeypatch):
    """A rank stopped while it writes its record (another rank's failure ends the step)
    must not leave a half-written proof behind."""
    plan, environment = proving_plan(tmp_path)
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    write_text = Path.write_text

    def stopped(self, text, *args, **kwargs):
        write_text(self, text[:20], *args, **kwargs)  # as far as the rank got
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "write_text", stopped)
    with pytest.raises(KeyboardInterrupt):
        bench.prove_runtime(plan, results, env=proving_env(plan))
    assert list((results / "proof").iterdir()) == [results / "proof" / "rank0.json.tmp"]
    assert bench.job_proofs(plan, results) == (
        [],
        ["rank(s) [0, 1] left no proof of this plan: 0 of 2 ranks proved the runtime"],
    )


def test_this_repository_s_lock_is_resolved_as_uv_resolves_it():
    """What the proof keeps from the lock of this repository equals what uv exports
    from it for this machine without the network: the default group, no extra, and
    the markers that hold here."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed")
    from packaging.markers import Marker

    done = subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--offline",
            "--no-hashes",
            "--no-emit-project",
            "--no-header",
            "--no-annotate",
            "--format",
            "requirements.txt",
            "--quiet",
        ],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    exported = {}
    for line in filter(None, (line.strip() for line in done.stdout.splitlines())):
        requirement, _, marker = line.partition(";")
        if marker and not Marker(marker).evaluate():
            continue
        name, version = requirement.strip().split("==")
        exported[bench._normalize_name(name)] = version
    data = (ROOT / "uv.lock").read_bytes()
    kept, problems = bench.kept_packages(data, bench.marker_environment())
    assert problems == []
    for package in bench._read_lock(data):
        if bench._project(package):  # the project itself is not exported
            del kept[bench._normalize_name(package["name"])]
    assert kept == exported


def test_a_proof_reads_the_lock_with_the_python_it_runs_in(tmp_path, monkeypatch):
    """Without `tomllib` the lock cannot be read, so the environment is not proven."""
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    prove_as(monkeypatch, str(environment))
    monkeypatch.setitem(sys.modules, "tomllib", None)
    record, status = prove(plan, tmp_path / "results" / "7", env=proving_env(plan))
    assert status == 1 and record["environment"]["kept"] == {}
    assert any("no tomllib" in problem for problem in record["problems"]), record["problems"]


def test_the_proof_checker_compares_the_environment_with_the_lock_again(tmp_path, monkeypatch):
    """A record's `matches` and `problems` are not what the checker goes by: one
    that says all is well, with the approved digests and environment path, but
    records an environment that is not the lock's establishes nothing."""
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    record, status = prove(plan, results, env=proving_env(plan, 0))
    assert status == 0
    path = results / "proof" / "rank0.json"
    for change, message in [
        ({"installed": {}}, "rank 0: the environment is missing demo-math 1.2.3"),
        ({"installed": {"demo-math": "1.2.4"}}, "rank 0: the environment holds demo-math 1.2.4"),
        (
            {"installed": {"demo-math": "1.2.3", "extra": "1"}},
            "rank 0: the environment holds extra",
        ),
        (
            {"kept": None},
            "rank0.json: not a well-formed proof: its environment.kept is not a map",
        ),
        (
            {"installed": {"Demo_Math": "1.2.3"}},
            "rank0.json: not a well-formed proof: its environment.installed is not a map",
        ),
        (
            {"installed": "demo-math 1.2.3"},
            "rank0.json: not a well-formed proof: its environment.installed is not a map",
        ),
    ]:
        forged = copy.deepcopy(record)
        del forged["digest"]  # each case starts from the record the rank wrote
        forged["environment"].update(change)
        forged["digest"] = bench.digest(forged)
        path.write_text(json.dumps(forged))
        summary, problems = bench.check_job_proof(plan, results)
        assert summary["matches"] is False and summary["ranks"] == 0, change
        assert any(problem.startswith(message) for problem in problems), (change, problems)
    # A record that reports a problem of its own is not accepted either.
    forged = {key: value for key, value in record.items() if key != "digest"}
    forged.update(problems=["a problem the rank reported"], matches=False)
    forged["digest"] = bench.digest(forged)
    path.write_text(json.dumps(forged))
    summary, problems = bench.check_job_proof(plan, results)
    assert problems[:1] == ["rank 0: a problem the rank reported"] and summary["ranks"] == 0


def test_the_proof_checker_expects_the_environment_the_plan_names(tmp_path, monkeypatch):
    """A proof re-digested with another environment as both what ran and what was
    expected is no proof: the expected environment comes from the plan."""
    plan, environment = proving_plan(tmp_path)
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    record, _ = prove(plan, results, env=proving_env(plan, 0))
    prove(plan, results, env=proving_env(plan, 1))
    assert bench.check_job_proof(plan, results)[0]["matches"] is True
    path = results / "proof" / "rank0.json"
    for change in (
        {"prefix": "/elsewhere/.venv", "expected": "/elsewhere/.venv"},
        {"prefix": "/elsewhere/.venv", "expected": str(environment.resolve())},
    ):
        forged = {key: value for key, value in record.items() if key != "digest"}
        forged["environment"].update(change)
        forged["digest"] = bench.digest(forged)
        path.write_text(json.dumps(forged))
        summary, problems = bench.check_job_proof(plan, results)
        assert summary["matches"] is False and summary["ranks"] == 1  # rank 1 still proved
        assert problems[:1] == ["rank 0: the proof does not establish the approved runtime"]


def test_prove_runs_only_inside_a_planned_step(tmp_path, monkeypatch):
    plan, environment = proving_plan(tmp_path)
    prove_as(monkeypatch, str(environment))
    with pytest.raises(bench.BenchError, match="inside one srun task"):
        bench.prove_runtime(plan, tmp_path, env={"APPTAINER_CONTAINER": "x"})
    assert not (tmp_path / "proof").exists()


def test_job_proofs_refuse_edited_foreign_and_missing_proofs(tmp_path, monkeypatch):
    plan, environment = proving_plan(tmp_path)
    results = tmp_path / "results" / "7"
    prove_as(monkeypatch, str(environment))
    prove(plan, results, env=proving_env(plan, 0))
    path = results / "proof" / "rank0.json"
    original = path.read_text()
    # An edited proof no longer matches its digest, and one of another plan is no
    # proof of this one even when its digest is right.
    path.write_text(original.replace('"matches": true', '"matches": false'))
    _, problems = bench.job_proofs(plan, results)
    assert any("does not match its digest" in p for p in problems), problems
    foreign = json.loads(original)
    foreign["plan"] = "sha256:" + "0" * 64
    foreign["digest"] = bench.digest({k: v for k, v in foreign.items() if k != "digest"})
    path.write_text(json.dumps(foreign))
    _, problems = bench.job_proofs(plan, results)
    assert any("proves another plan" in p for p in problems), problems
    path.write_text(original)
    # rank 1 left nothing: rank 0's proof does not stand for the whole job.
    assert any("rank(s) [1]" in p for p in bench.job_proofs(plan, results)[1])
    # A record that claims a match it did not observe is refused: the match is
    # computed again from what it observed.
    claimed = json.loads(original)
    claimed["image"]["sha256"] = "f" * 64
    claimed["matches"] = True
    claimed["problems"] = []
    claimed["digest"] = bench.digest({k: v for k, v in claimed.items() if k != "digest"})
    path.write_text(json.dumps(claimed))
    proofs, problems = bench.job_proofs(plan, results)
    assert proofs == [] and any("does not establish" in p for p in problems), problems
    # A rank of another allocation is refused as well.
    # A rank of another allocation is refused as well.
    path.write_text(original)
    prove(plan, results, env=proving_env(plan, 5))
    assert any("rank 5" in p for p in bench.job_proofs(plan, results)[1])


def test_attestations_name_the_proved_image_lock_and_environment(tmp_path, monkeypatch):
    plan, environment = proving_plan(tmp_path)
    proofs = [proof_of(plan), proof_of(plan, 1)]
    attested = {
        "image_path": "/x",
        "image": dict(IDENTITY),
        "environment_lock_sha256": plan["runner"]["environment_lock"]["sha256"],
        "environment": str(environment.resolve()),
    }
    assert bench.check_attestations(proofs, [{"layout": {"rank": 0}, "runtime": attested}]) == []
    for change in ("image", "lock", "environment", "none"):
        found = dict(attested)
        rank = {"image": 0, "lock": 1, "environment": 0, "none": 1}[change]
        record = {"layout": {"rank": rank}, "runtime": found}
        if change == "image":
            found["image"] = {**IDENTITY, "inode": IDENTITY["inode"] + 1}
        elif change == "lock":
            found["environment_lock_sha256"] = "f" * 64
        elif change == "environment":
            found["environment"] = "/elsewhere/.venv"
        else:
            record["runtime"] = None
        problems = bench.check_attestations(proofs, [record])
        assert len(problems) == 1 and f"rank {rank}" in problems[0], (change, problems)


def test_uv_runs_the_locks_project_environment(tmp_path):
    """The proof's assumption, checked against the real uv: the harness's words start
    the lock's project environment, and only `UV_PROJECT_ENVIRONMENT` moves it."""
    uv = shutil.which("uv")
    assert uv, "uv is required to run this repository's tests"
    project = tmp_path / "env"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "bench"\nversion = "0"\nrequired-python = ">=3.9"\n'
    )
    for target in (project / ".venv", tmp_path / "other" / ".venv"):
        done = subprocess.run(
            [uv, "venv", "--python", sys.executable, str(target)],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "UV_OFFLINE": "1"},
        )
        assert done.returncode == 0, done.stderr
    command = [uv, "run", "--frozen", "--no-sync", "--project", str(project), "python"]
    question = ["-c", "import sys; print(sys.prefix)"]

    def prefix(environment=None):
        done = subprocess.run(
            [*command, *question],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "UV_OFFLINE": "1", "UV_PROJECT_ENVIRONMENT": environment or ""},
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    environment = str((project / ".venv").resolve())
    assert prefix() == environment
    assert prefix(str(tmp_path / "other" / ".venv")) == str(
        (tmp_path / "other" / ".venv").resolve()
    )
    assert environment != str((tmp_path / "other" / ".venv").resolve())


# ---------------------------------------------------------------- NCCL transport


def test_nccl_transport_distinguishes_ib_socket_and_p2p():
    ib = (
        "NCCL INFO NET/IB : Using [0]mlx5_0:1/IB [1]mlx5_3:1/IB\n"
        "NCCL INFO Using network IB\n"
        "NCCL INFO Channel 00/0 : 0[0] -> 8[0] [send] via NET/IB/0/GDRDMA\n"
        "NCCL INFO Channel 00/0 : 0[0] -> 1[1] via P2P/CUMEM/read\n"
    )
    found = bench.nccl_transports(ib)
    assert found["channels"] == ["NET/IB", "P2P"]
    assert found["networks"] == ["IB"] and found["gpudirect_rdma"] is True
    assert found["socket_fallback"] is False
    socket = (
        "NCCL INFO Using network Socket\n"
        "NCCL INFO Channel 00/0 : 0[0] -> 8[0] [send] via NET/Socket/0\n"
    )
    assert bench.nccl_transports(socket)["socket_fallback"] is True
    intra = bench.nccl_transports("NCCL INFO Channel 01/0 : 1[1] -> 2[2] via SHM/direct/direct")
    assert intra["inter_node"] == [] and intra["socket_fallback"] is False


# ---------------------------------------------------------------- report


def approval_for(plan, **changes):
    fields = {
        "approver": "operator",
        "approved_at": APPROVED_AT,
        "expires_at": EXPIRES_AT,
        "claims_dir": "/placeholder/claims",
    }
    fields.update(changes)
    return bench.build_approval(plan, **fields)


def sacct_row(plan, job, index=0, **changes):
    """A `sacct -X` record that matches the plan's allocation exactly."""
    allocation = plan["allocation"]
    nodes = allocation["nodes"]
    cpus = nodes * allocation["tasks_per_node"] * allocation["cpus_per_task"]
    row = {
        "JobIDRaw": str(job),
        "Submit": str(int((APPROVED_AT + timedelta(hours=1)).timestamp())),
        "State": "COMPLETED",
        "ExitCode": "0:0",
        "ElapsedRaw": "60",
        "Account": allocation["account"],
        "Partition": allocation["partition"],
        "QOS": allocation["qos"] or "normal",
        "AllocTRES": f"cpu={cpus},mem=400G,node={nodes},"
        f"gres/gpu={nodes * allocation['gpus_per_node']}",
        "NodeList": "node1",
        "Cluster": "cluster",
        "JobName": f"nest-bench-{plan['name']}-{index}",
        "User": "operator",
    }
    row.update(changes)
    return row


def ledger_for(plan, approval, jobs, *, stopped=None):
    return {
        "schema": bench.SUBMISSIONS_SCHEMA,
        "plan": plan["digest"],
        "approval": approval["digest"],
        "scrubbed_environment": [],
        "slurm_conf": None,
        "entries": [
            {
                "index": index,
                "job_id": job,
                "cluster": "cluster",
                "submitted_at": bench.format_time(APPROVED_AT + timedelta(hours=1)),
                "argv": ["sbatch", "--parsable", *bench.sbatch_options(plan, index)],
                "state": "COMPLETED",
                "problems": [],
            }
            for index, job in enumerate(jobs)
        ],
        "stopped": stopped,
        "finished": stopped is None,
    }


def accounted(plan, jobs=(7,), rows=None, **ledger):
    """A reconciled accounting record for planned job indexes run as `jobs`."""
    approval = approval_for(plan)
    rows = [sacct_row(plan, job, i) for i, job in enumerate(jobs)] if rows is None else rows
    proofs = {
        index: bench.proof_summary([proof_of(plan), proof_of(plan, 1)], [])
        for index, _ in enumerate(jobs)
    }
    return bench.reconcile_accounting(
        plan, approval, ledger_for(plan, approval, jobs, **ledger), rows, proofs=proofs
    )


def two_rank_plan():
    value = matrix(
        variants=[
            {"name": "native", "srun": {}},
            {"name": "faster", "srun": {"cpu_bind": "cores"}},
            {"name": "slower", "srun": {"cpu_bind": "sockets"}},
            {"name": "noisy", "srun": {"cpu_bind": "threads"}},
            {"name": "broken", "srun": {"distribution": "block:cyclic"}},
        ],
        workloads=[{"name": "gpu-matmul", "size": 128}],
        jobs=1,
        rounds=2,
        warmup=0,
        trials=4,
    )
    value["allocation"].update(gpus_per_node=2, memory="400G", time="00:30:00")
    value["budget"] = {"max_jobs": 1, "max_gpu_hours": 1}
    return plan_for(value)


def write_records(
    plan,
    results,
    variant,
    value,
    *,
    spread=0.0,
    gpus=None,
    cpus=None,
    status="ok",
    rounds=(0, 1),
    job=7,
    job_index=0,
    workload="gpu-matmul",
):
    # A job whose records name an index the plan does not planned wrote no marker.
    planned = type(job_index) is int and 0 <= job_index < len(plan["jobs"])
    write_proofs(plan, results, job, index=job_index, marked=planned)
    for round_index in rounds:
        for rank in range(2):
            samples = [value * (1 + spread * ((i % 2) * 2 - 1)) for i in range(4)]
            layout = {
                "hostname": "hgpn01",
                "rank": rank,
                "local_rank": rank,
                "node_rank": 0,
                "job_id": job,
                "cpus": (cpus or [[0, 1], [2, 3]])[rank],
                "visible_gpus": gpus if gpus is not None else ["0", "1"],
                "gpu_selected": rank,
                "rdma_devices_visible": ["mlx5_0"],
            }
            record = {
                "schema": bench.RECORD_SCHEMA,
                "plan": plan["digest"],
                "variant": variant,
                "workload": workload,
                "round": round_index,
                "job_index": job_index,
                "layout": layout,
                "runtime": dict(RUNTIME),
                "versions": {"python": "3.14.0"},
                "status": status,
                "error": None,
                "metrics": []
                if status != "ok"
                else [
                    {
                        "name": "matmul",
                        "unit": "TFLOP/s",
                        "higher_is_better": True,
                        "aggregate": "min-rank",
                        "samples": samples,
                    }
                ],
            }
            name = f"{job}.{variant}.{workload}.{round_index}.rank{rank}.json"
            (results / name).write_text(json.dumps(record))


def test_report_classifies_variants_against_baseline(tmp_path):
    plan = two_rank_plan()
    write_records(plan, tmp_path, "native", 100.0, spread=0.005)
    write_records(plan, tmp_path, "faster", 110.0, spread=0.005)
    write_records(plan, tmp_path, "slower", 90.0, spread=0.005)
    write_records(plan, tmp_path, "noisy", 104.0, spread=0.2)
    write_records(plan, tmp_path, "broken", 100.0, gpus=["0"])  # a rank lost a GPU
    nccl = tmp_path / "nccl"
    nccl.mkdir()
    (nccl / "faster.nccl-allreduce.0.hgpn01.1.log").write_text(
        "NCCL INFO Channel 00/0 : 0[0] -> 2[0] via NET/Socket/0\n"
    )
    report = bench.build_report(plan, tmp_path, accounted(plan))
    assert report["verdict"] == "ok", report["problems"]
    variants = report["variants"]
    metric = "gpu-matmul/matmul"
    assert variants["native"]["status"] == "ok"
    assert variants["native"]["metrics"][metric]["n"] == 8
    assert variants["faster"]["metrics"][metric]["vs_baseline"]["outcome"] == "improvement"
    assert variants["faster"]["summary"] == "improvement"
    assert variants["slower"]["summary"] == "regression"
    assert variants["noisy"]["summary"] == "inconclusive"
    assert variants["broken"]["status"] == "failed"
    assert any("expected all 2" in v for v in variants["broken"]["violations"])
    assert variants["faster"]["nccl_transport"]["socket_fallback"] is True
    assert report["rdma_devices_visible"] == ["mlx5_0"]
    assert report["digest"].startswith("sha256:")


def test_report_flags_ineffective_binding_and_missing_steps(tmp_path):
    plan = two_rank_plan()
    write_records(plan, tmp_path, "native", 100.0)
    write_records(plan, tmp_path, "faster", 100.0, cpus=[[0, 1], [0, 1]])
    write_records(plan, tmp_path, "slower", 100.0, rounds=(0,))
    write_records(plan, tmp_path, "noisy", 100.0, status="failed")
    write_records(plan, tmp_path, "broken", 100.0, status="unavailable")
    variants = bench.build_report(plan, tmp_path, accounted(plan))["variants"]
    assert variants["faster"]["status"] == "binding-not-effective"
    assert variants["slower"]["status"] == "incomplete"
    assert variants["slower"]["steps"]["missing"] == 1
    assert variants["noisy"]["status"] == "failed"
    assert variants["broken"]["status"] == "unavailable"


def two_job_plan(workloads=("gpu-matmul",)):
    value = matrix(
        variants=[
            {"name": "native", "srun": {}},
            {"name": "faster", "srun": {"cpu_bind": "cores"}},
        ],
        workloads=[
            {"name": w, "size": 128} if w == "gpu-matmul" else {"name": w} for w in workloads
        ],
        jobs=2,
        rounds=1,
        warmup=0,
        trials=4,
    )
    value["allocation"].update(gpus_per_node=2, memory="400G", time="00:30:00")
    value["budget"] = {"max_jobs": 2, "max_gpu_hours": 2}
    return plan_for(value)


def test_report_counts_a_planned_job_without_records_as_missing(tmp_path):
    plan = two_job_plan()
    for variant, value in (("native", 100.0), ("faster", 110.0)):
        write_records(plan, tmp_path, variant, value, rounds=(0,), job=7, job_index=0)
    report = bench.build_report(plan, tmp_path)
    assert report["reconciliation"]["missing_job_indexes"] == [1]
    assert report["reconciliation"]["complete"] is False
    for name in ("native", "faster"):
        assert report["variants"][name]["status"] == "unreconciled"
        assert report["variants"][name]["steps"]["missing"] == 1
    assert report["variants"]["faster"]["summary"] == "not-comparable"


def test_report_flags_a_job_index_run_twice_or_unindexed(tmp_path):
    plan = two_job_plan()
    for job, index in ((7, 0), (8, 1), (9, 1)):  # job-1.sbatch submitted twice
        for variant in ("native", "faster"):
            write_records(plan, tmp_path, variant, 100.0, rounds=(0,), job=job, job_index=index)
    reconciliation = bench.build_report(plan, tmp_path)["reconciliation"]
    assert reconciliation["duplicate_job_indexes"] == [1]
    assert reconciliation["observed"]["1"] == [8, 9]
    assert reconciliation["complete"] is False

    other = tmp_path / "unindexed"
    other.mkdir()
    for job, index in ((7, 0), (8, None)):
        for variant in ("native", "faster"):
            write_records(plan, other, variant, 100.0, rounds=(0,), job=job, job_index=index)
    reconciliation = bench.build_report(plan, other)["reconciliation"]
    assert reconciliation["unindexed_job_ids"] == [8]
    assert reconciliation["missing_job_indexes"] == [1]


@pytest.mark.parametrize("bad_index", [5, -1, "1", True])
def test_report_flags_a_record_index_outside_the_plan(tmp_path, bad_index):
    """A job whose records name no planned index is not pooled as complete evidence."""
    plan = two_job_plan()
    for job, index in ((7, 0), (8, 1), (9, bad_index)):
        for variant in ("native", "faster"):
            write_records(plan, tmp_path, variant, 100.0, rounds=(0,), job=job, job_index=index)
    report = bench.build_report(plan, tmp_path)
    reconciliation = report["reconciliation"]
    assert reconciliation["unindexed_job_ids"] == [9]
    assert reconciliation["observed"] == {"0": [7], "1": [8]}
    assert reconciliation["complete"] is False
    assert report["variants"]["faster"]["status"] == "unreconciled"
    assert report["variants"]["faster"]["summary"] == "not-comparable"


def test_report_flags_a_job_whose_marker_and_records_disagree(tmp_path):
    plan = two_job_plan()
    for job, index in ((7, 0), (8, 1)):
        for variant in ("native", "faster"):
            write_records(plan, tmp_path, variant, 100.0, rounds=(0,), job=job, job_index=index)
    (tmp_path / "8").mkdir(exist_ok=True)
    (tmp_path / "8" / "job-index").write_text("0\n")
    reconciliation = bench.build_report(plan, tmp_path)["reconciliation"]
    assert reconciliation["conflicting_job_ids"] == [8]
    assert reconciliation["complete"] is False


def test_report_reads_the_job_index_of_a_job_without_records(tmp_path):
    plan = two_job_plan()
    for job, index in ((7, 0), (8, 1)):
        for variant in ("native", "faster"):
            write_records(plan, tmp_path, variant, 100.0, rounds=(0,), job=job, job_index=index)
    (tmp_path / "10").mkdir()
    (tmp_path / "10" / "job-index").write_text("1\n")  # started, wrote nothing else
    report = bench.build_report(plan, tmp_path)
    assert report["reconciliation"]["duplicate_job_indexes"] == [1]
    assert report["variants"]["native"]["steps"]["missing"] == 1


def test_a_partly_unavailable_variant_is_not_ok(tmp_path):
    plan = two_job_plan(workloads=("probe", "gpu-matmul"))
    for job, index in ((7, 0), (8, 1)):
        for variant, value in (("native", 100.0), ("faster", 120.0)):
            write_records(
                plan,
                tmp_path,
                variant,
                value,
                rounds=(0,),
                job=job,
                job_index=index,
                workload="probe",
            )
            write_records(
                plan,
                tmp_path,
                variant,
                value,
                rounds=(0,),
                job=job,
                job_index=index,
                workload="gpu-matmul",
                status="unavailable" if variant == "faster" else "ok",
            )
    variants = bench.build_report(plan, tmp_path, accounted(plan, jobs=(7, 8)))["variants"]
    assert variants["native"]["status"] == "ok"
    assert variants["faster"]["status"] == "unavailable"
    assert variants["faster"]["unavailable_workloads"] == ["gpu-matmul"]
    assert variants["faster"]["summary"] == "not-comparable"


def test_report_refuses_records_of_another_plan(tmp_path):
    plan = two_rank_plan()
    write_records(plan, tmp_path, "native", 100.0)
    other = dict(plan, digest="sha256:" + "f" * 64)
    with pytest.raises(bench.BenchError, match="another plan"):
        bench.build_report(other, tmp_path)


def test_compare_needs_samples_and_beats_noise():
    stats = bench.summarize([1.0, 1.0, 1.0])
    assert stats["cv"] == 0.0
    small = bench.summarize([1.0, 1.0])
    assert (
        bench.compare(small, stats, higher_is_better=True, threshold=0.03)["outcome"]
        == "insufficient-samples"
    )
    lower = bench.summarize([0.5, 0.5, 0.5])
    assert (
        bench.compare(lower, stats, higher_is_better=False, threshold=0.03)["outcome"]
        == "improvement"
    )
    assert bench.summarize([]) == {"n": 0}


def test_slurm_time_parsing():
    assert bench.slurm_seconds("00:30:00") == 1800
    assert bench.slurm_seconds("1-00:00:00") == 86400
    for bad in ("30", "00:60:00", "00:00:00"):
        with pytest.raises(bench.BenchError):
            bench.slurm_seconds(bad)


def test_cli_end_to_end_with_fake_allocation(tmp_path):
    """plan → run (as two Slurm tasks on two fake nodes) → report, through the CLI."""
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "nano4-h200.json").write_text(
        (BENCH / "profiles" / "nano4-h200.json").read_text()
    )
    value = matrix(
        variants=[{"name": "native", "srun": {}}, {"name": "cores", "srun": {"cpu_bind": "cores"}}],
        workloads=[{"name": "probe"}],
        jobs=1,
        rounds=1,
    )
    value["allocation"].update(nodes=2, gpus_per_node=0, memory=None)
    value["budget"] = {"max_jobs": 1, "max_gpu_hours": 0}
    value["runner"] = runner_on(tmp_path / "runtime")
    (tmp_path / "matrix.json").write_text(json.dumps(value))
    out = tmp_path / "plan"
    harness = [sys.executable, "-I", str(HARNESS)]
    subprocess.run(
        [*harness, "plan", str(tmp_path / "matrix.json"), "--out", str(out)],
        check=True,
        capture_output=True,
    )
    results = out / "results" / "99"
    # The lock's project environment, whose interpreter starts every step as uv's
    # `run` does in a job.
    environment = tmp_path / "runtime" / ".venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(environment)],
        check=True,
        capture_output=True,
    )
    harness = [str(environment / "bin" / "python"), "-I", str(HARNESS)]
    # What the job script does before any step: the job's own index, then each
    # rank's proof. The proof runs in this process, which stands in for the
    # environment the lock's project holds.
    plan = json.loads((out / "plan.json").read_text())
    with pytest.MonkeyPatch.context() as standing:
        prove_as(standing, environment)
        for rank in range(2):
            env = {
                "PATH": "/usr/bin:/bin",
                "SLURM_PROCID": str(rank),
                "SLURMD_NODENAME": f"node{rank}",
                "NEST_BENCH_JOB_INDEX": "0",
                "APPTAINER_CONTAINER": value["runner"]["image"]["path"],
            }
            record, status = prove(plan, results, env=env)
            assert status == 0, record["problems"]
    for variant in ("native", "cores"):
        for rank in range(2):
            env = {
                "PATH": "/usr/bin:/bin",
                "SLURM_PROCID": str(rank),
                "SLURM_LOCALID": "0",
                "SLURM_NODEID": str(rank),
                "SLURM_NTASKS": "2",
                "SLURM_NTASKS_PER_NODE": "1",
                "SLURM_JOB_ID": "99",
                "SLURMD_NODENAME": f"node{rank}",
                "NEST_BENCH_JOB_INDEX": "0",
                "APPTAINER_CONTAINER": value["runner"]["image"]["path"],
            }
            subprocess.run(
                [
                    *harness,
                    "run",
                    "--plan",
                    str(out / "plan.json"),
                    "--results",
                    str(results),
                    "--variant",
                    variant,
                    "--workload",
                    "probe",
                    "--round",
                    "0",
                ],
                check=True,
                env=env,
                capture_output=True,
            )
    report_path = tmp_path / "report.json"
    done = subprocess.run(
        [
            *harness,
            "report",
            "--plan",
            str(out / "plan.json"),
            "--results",
            str(out / "results"),
            "--out",
            str(report_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    # Without a sacct reconciliation the report is written but is not evidence.
    assert done.returncode == 1
    assert "no sacct reconciliation" in done.stderr
    report = json.loads(report_path.read_text())
    assert report["verdict"] == "unreconciled"
    assert report["jobs"] == [99]
    # Both ranks proved the runtime every record attests; what keeps the report from
    # being evidence is the missing sacct reconciliation, not a proof.
    assert "left no proof of this plan" not in " ".join(report["problems"])
    assert report["proof"]["approved"]["image"] == value["runner"]["image"]
    assert (
        report["proof"]["approved"]["interpreter_sha256"] == (value["runner"]["interpreter_sha256"])
    )
    assert report["proof"]["jobs"]["99"]["matches"] is True
    assert report["reconciliation"]["complete"] is True
    assert report["reconciliation"]["observed"] == {"0": [99]}
    assert report["hosts"] == ["node0", "node1"]
    for variant in ("native", "cores"):
        assert report["variants"][variant]["status"] == "unreconciled"
        assert report["variants"][variant]["steps"]["complete"] == 1


def test_profiles_default_only_options_of_the_166_namespace():
    profile = copy.deepcopy(NANO4)
    profile["srun"]["threads_per_core"] = {"value": None, "origin": "native"}
    with pytest.raises(bench.BenchError, match="unknown field"):
        bench.validate_profile(profile)
    assert set(bench.PROFILE_STEP_OPTIONS) < set(bench.STEP_OPTIONS)


def layout_records(*layouts):
    return [{"layout": dict(layout)} for layout in layouts]


def two_node_plan():
    value = matrix(
        variants=[{"name": "native", "srun": {}}], workloads=[{"name": "probe"}], jobs=1, rounds=1
    )
    value["allocation"].update(nodes=2, gpus_per_node=2, memory="400G", time="00:30:00")
    value["budget"] = {"max_jobs": 1, "max_gpu_hours": 2}
    return plan_for(value)


def rank(host, node, local, global_rank, gpus=("0", "1")):
    return {
        "hostname": host,
        "node_rank": node,
        "local_rank": local,
        "rank": global_rank,
        "visible_gpus": list(gpus),
        "cpus": [global_rank],
    }


def test_layout_checks_rank_to_node_mapping():
    plan = two_node_plan()
    variant = plan["variants"][0]
    block = layout_records(
        rank("a", 0, 0, 0), rank("a", 0, 1, 1), rank("b", 1, 0, 2), rank("b", 1, 1, 3)
    )
    assert bench.check_layout(plan, variant, block) == ([], [])
    # Node-level cyclic: rank 1 on the second node breaks contiguity.
    cyclic = layout_records(
        rank("a", 0, 0, 0), rank("b", 1, 0, 1), rank("a", 0, 1, 2), rank("b", 1, 1, 3)
    )
    violations, _ = bench.check_layout(plan, variant, cyclic)
    assert any("not node_rank x tasks_per_node" in v for v in violations)
    shared = layout_records(
        rank("a", 0, 0, 0), rank("a", 0, 1, 1), rank("b", 0, 0, 2), rank("b", 0, 1, 3)
    )
    violations, _ = bench.check_layout(plan, variant, shared)
    assert any("share node rank 0" in v for v in violations)
    one_host = layout_records(
        rank("a", 0, 0, 0), rank("a", 0, 1, 1), rank("a", 1, 0, 2), rank("a", 1, 1, 3)
    )
    violations, _ = bench.check_layout(plan, variant, one_host)
    assert any("1 host(s), expected 2" in v for v in violations)


def test_layout_checks_gpu_lists_per_host():
    plan = two_node_plan()
    variant = plan["variants"][0]
    differ = layout_records(
        rank("a", 0, 0, 0),
        rank("a", 0, 1, 1, gpus=("1", "0")),
        rank("b", 1, 0, 2),
        rank("b", 1, 1, 3),
    )
    violations, _ = bench.check_layout(plan, variant, differ)
    assert any("different GPU lists" in v for v in violations)
    repeated = layout_records(
        rank("a", 0, 0, 0, gpus=("0", "0")),
        rank("a", 0, 1, 1, gpus=("0", "0")),
        rank("b", 1, 0, 2),
        rank("b", 1, 1, 3),
    )
    violations, _ = bench.check_layout(plan, variant, repeated)
    assert any("repeats a device" in v for v in violations)


def test_report_labels_single_node_transport_and_records_allocations(tmp_path):
    plan = two_rank_plan()
    for variant in ("native", "faster", "slower", "noisy", "broken"):
        write_records(plan, tmp_path, variant, 100.0)
    (tmp_path / "nccl").mkdir()
    (tmp_path / "nccl" / "native.nccl-allreduce.0.h.1.log").write_text(
        "NCCL INFO Channel 00/0 : 0[0] -> 1[1] via P2P/CUMEM/read\n"
    )
    (tmp_path / "7").mkdir(exist_ok=True)
    (tmp_path / "7" / "job.txt").write_text(
        "JobId=7 JobState=RUNNING NodeList=hgpn01 AllocTRES=cpu=24,mem=400G,gres/gpu=2\n"
    )
    report = bench.build_report(plan, tmp_path)
    assert "single-node" in report["variants"]["native"]["nccl_transport"]["scope"]
    assert report["allocations"] == {
        "7": {
            "state_at_start": "RUNNING",
            "alloc_tres": "cpu=24,mem=400G,gres/gpu=2",
            "nodes": "hgpn01",
        }
    }
    assert "sacct" in report["caveat"]
