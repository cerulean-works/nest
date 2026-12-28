"""Tests for the standalone Slurm launch-setting benchmark (benchmarks/slurm-profiles)."""

import copy
import hashlib
import importlib.util
import itertools
import json
import os
import platform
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
    "target": {"platform": "x86_64-manylinux_2_39", "python": "3.14"},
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
    lock.with_name("pyproject.toml").write_text('[project]\nname = "bench"\nversion = "0"\n')
    runner = {
        "container": "apptainer",
        "image": {"path": str(image), "sha256": sha256_of(image)},
        "environment_lock": {"path": str(lock), "sha256": sha256_of(lock)},
        # The interpreter the tests prove in is this process's own.
        "interpreter_sha256": sha256_of(Path(sys.executable).resolve()),
        "target": dict(TARGET),
    }
    runner.update(changes)
    return runner


def proof_of(plan, rank=0, index=0):
    """A proof record in which `rank` established the plan's image, lock and an
    environment holding exactly the packages the plan names."""
    image, lock = plan["runner"]["image"], plan["runner"]["environment_lock"]
    environment = str(Path(lock["path"]).parent / bench.ENVIRONMENT_NAME)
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
            "installed": dict(plan["runner"]["packages"]),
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
    "library": ["/usr/lib/python3", "/usr/lib/python3/lib-dynload"],
    "site_directories": ["/placeholder/environment/.venv/lib/python3/site-packages"],
    "unowned": [],
    "sys_path": [
        "/usr/lib/python3",
        "/usr/lib/python3/lib-dynload",
        "/placeholder/environment/.venv/lib/python3/site-packages",
    ],
    "system_site_packages": False,
    "python_version": "3.14.0",
    "machine": "x86_64",
    "system": "Linux",
}
"""What a proof records of what its process could import: the interpreter's own
library and the environment's site directory only, holding no file that no
package lists; and of the interpreter: Python 3.14 on x86-64 Linux, as the
runner's target names."""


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


PACKAGES = {"demo-math": "1.2.3"}
"""What the plans of the tests name as the packages of their target."""


def plan_for(value=None, profile=NANO4, packages=PACKAGES):
    return bench.build_plan(value or matrix(), profile, harness_sha256="0" * 64, packages=packages)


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
        bench.build_plan(
            load("matrix.nano4-h200.json"), NANO4, harness_sha256="0" * 64, packages={}
        )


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
    assert argv[-10:] == [
        "/path with 'quotes'/dir/x y.sif",
        "uv",
        "run",
        "--frozen",
        "--no-sync",
        "--project",
        str(tmp_path),
        "python3",
        "-I",
        "-S",
    ]
    assert argv[-12:-10] == ["--no-oci", "--nv"]
    assert not {"--env", "PYTHONPATH", "LD_PRELOAD", "PATH", "UV_PROJECT_ENVIRONMENT"} & set(argv)
    script = bench.render_job(plan, 0)
    # The proof and every workload start the interpreter the same way.
    assert script.count("exec --cleanenv --home ") == 1 + len(plan["jobs"][0])
    assert script.count(" python3 -I -S ") == 1 + len(plan["jobs"][0])
    start = shlex.quote(runner["image"]["path"]) + " uv run --frozen --no-sync --project "
    assert start in script  # the image is one operand, then uv
    assert '--home "$CONTAINER_HOME" --bind "$JOB_TMP" --bind "$HERE"' in script
    # Once for the proof and once per step; no other project is ever named.
    assert script.count(f"--project {tmp_path} python3 -I -S ") == 1 + len(plan["jobs"][0])
    assert " -I python" not in script  # never uv's own option
    assert script.count("--project ") == 1 + len(plan["jobs"][0])
    assert "apptainer --version" not in script
    assert "/opt/singularity/bin/singularity --version" in script
    assert "prove --plan" in script
    assert "if ! srun --kill-on-bad-exit=1 " in script  # one srun task per rank proves
    # Only the variables of the fixed list go back into the clean environment, each
    # taken from what the task's own shell holds when it starts the container.
    passthrough = bench._pass_through(plan)
    assert script.count(passthrough) == 1 + len(plan["jobs"][0])
    named = re.search(r"for name in (TMPDIR .*?); do if", passthrough)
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


def test_a_plan_directory_a_container_would_bind_partly_is_refused(tmp_path, monkeypatch):
    """`--bind` splits its argument at `:` and `,`: a plan directory with either
    would reach the job's containers as another directory than the plan's."""
    value = matrix()
    value["profile"] = str(BENCH / "profiles" / "nano4-h200.json")
    (tmp_path / "matrix.json").write_text(json.dumps(value))
    monkeypatch.setattr(bench, "_approved_lock", lambda lock, approved: None)
    uv_answers(monkeypatch, ["demo-math==1.2.3\n", "demo-math==1.2.3\n"])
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


def test_write_plan_and_tamper_detection(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(bench, "_approved_lock", lambda lock, approved: None)
    uv_answers(monkeypatch, ["demo-math==1.2.3\n", "demo-math==1.2.3\n"], calls)
    source = tmp_path / "matrix.json"
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "nano4-h200.json").write_text(
        (BENCH / "profiles" / "nano4-h200.json").read_text()
    )
    source.write_text(json.dumps(matrix()))
    out = tmp_path / "plan"
    plan = bench.write_plan(source, out)
    assert plan["runner"]["packages"] == PACKAGES and len(calls) == 2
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
    """A two-rank plan whose image file and lock exist under `tmp_path` and whose
    lock installs no package."""
    runner = runner_on(tmp_path / "runtime")
    value = matrix(runner=runner, variants=[{"name": "native", "srun": {}}])
    value["allocation"].update(gpus_per_node=2, cpus_per_task=2)
    environment = Path(runner["environment_lock"]["path"]).parent / ".venv"
    return plan_for(value, packages={}), environment


def prove_as(monkeypatch, prefix):
    """
    Makes this process report what the interpreter of the environment at `prefix`
    reports when the job starts it, isolated and without `site` (`-I -S`): the
    environment is the directory of its `sys.executable`; only the interpreter's
    library is on `sys.path` (a step adds the environment's site directories
    after its proof); and the environment's `pyvenv.cfg` refuses the system's
    site-packages.
    """
    prefix = Path(prefix)
    (prefix / "bin").mkdir(parents=True, exist_ok=True)
    interpreter = prefix / "bin" / "python"
    if not interpreter.exists():
        interpreter.symlink_to(Path(sys.executable).resolve())
    monkeypatch.setattr(sys, "executable", str(interpreter))
    library = f"{sys.base_prefix}/lib/python{sys.version_info.major}.{sys.version_info.minor}"
    monkeypatch.setattr(sys, "path", [library, f"{library}/lib-dynload"])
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
    env = proving_env(plan)
    _, status = bench.run_step(
        plan, results, "native", "probe", 0, env=env, layout=bench.probe_layout(env)
    )
    assert status == 0
    record = json.loads((results / "native.probe.0.rank0.json").read_text())
    assert bench.check_attestations(bench.job_proofs(plan, results)[0], [record]) == []
    assert record["versions"] == {"python": platform.python_version()}


def test_a_writer_stopped_before_the_rename_leaves_no_record(tmp_path, monkeypatch):
    """A rank's record is published by one rename, as its proof is. The writer
    of this test is a process of its own that exits at the point before the
    rename: it sends no signal and reads no parent."""
    plan, environment = proving_plan(tmp_path)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan))
    results = tmp_path / "results" / "7"
    writer = tmp_path / "writer.py"
    writer.write_text(WRITER)
    env = {**os.environ, **proving_env(plan)}
    done = subprocess.run(
        [sys.executable, str(writer), str(HARNESS), str(plan_file), str(results)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1 and done.stderr == "", done.stderr
    final = results / "native.probe.0.rank0.json"
    assert not final.exists()
    # No record is left for the step to read, only the proof the writer wrote.
    assert list(results.glob("*.json")) == [] and (results / "proof" / "rank0.json").is_file()
    assert [path.name for path in results.glob("*.tmp")] == [final.name + ".tmp"]

    # A writer that reaches the rename publishes the record and leaves no temporary.
    prove_as(monkeypatch, str(environment))
    record, status = bench.run_step(
        plan, results, "native", "probe", 0, env=proving_env(plan), layout=bench.probe_layout(env)
    )
    assert status == 0
    assert json.loads(final.read_text()) == record
    assert list(results.glob("*.tmp")) == []


WRITER = r"""
import importlib.util
import json
import os
import sys
from pathlib import Path

harness, plan_file, results = sys.argv[1:4]
spec = importlib.util.spec_from_file_location("nest_bench", harness)
bench = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bench
spec.loader.exec_module(bench)
plan = json.loads(Path(plan_file).read_text())
results = Path(results)

# What the interpreter of the environment reports when the job starts it: isolated
# and without `site`, the environment is the directory of its `sys.executable`.
prefix = Path(plan["runner"]["environment_lock"]["path"]).parent / bench.ENVIRONMENT_NAME
(prefix / "bin").mkdir(parents=True, exist_ok=True)
if not (prefix / "bin" / "python").exists():
    (prefix / "bin" / "python").symlink_to(Path(sys._base_executable).resolve())
sys.executable = str(prefix / "bin" / "python")
library = f"{sys.base_prefix}/lib/python{sys.version_info.major}.{sys.version_info.minor}"
sys.path = [library, f"{library}/lib-dynload"]
(prefix / "pyvenv.cfg").write_text(
    "home = /placeholder/bin\ninclude-system-site-packages = false\n"
)

env = {
    "APPTAINER_CONTAINER": plan["runner"]["image"]["path"],
    "SLURM_PROCID": "0",
    "NEST_BENCH_JOB_INDEX": "0",
    "SLURMD_NODENAME": "hgpn01",
}
layout = bench.probe_layout(env)
results.mkdir(parents=True, exist_ok=True)
(results / "job-index").write_text("0\n")
bench.prove_runtime(plan, results, env=env)


def stopped_before_the_rename(source, final):
    sys.exit(1)


os.replace = stopped_before_the_rename
bench.run_step(plan, results, "native", "probe", 0, env=env, layout=layout)
"""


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
        packages = runner.pop("packages")
        return plan_for(matrix(runner=runner), packages=packages)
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
        (
            lambda r: r["environment"].update(kept={}),
            "its environment is not an object with the keys",
        ),
        (lambda r: r["environment"].pop("installed"), "its environment is not an object"),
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


def test_a_step_whose_environment_changed_after_its_proof_does_not_run(tmp_path, monkeypatch):
    """After its rank's proof, a step reads its interpreter, import path and packages
    again before any workload: a difference from the proof leaves an `unavailable`
    record and no workload."""
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    for rank in range(plan["allocation"]["world_size"]):
        prove(plan, results, env=proving_env(plan, rank))
    step = (plan, results, "native", "probe", 0)

    def runs(what):
        record, status = bench.run_step(*step, env=proving_env(plan), layout={"rank": 0})
        assert record["status"] == "unavailable" and record["metrics"] == [], record
        assert record["error"].startswith(f"cannot attest the runtime: {what}"), record["error"]
        assert status == 3

    import site

    site_packages = Path(site.getsitepackages(prefixes=[str(environment)])[0])

    def hold(packages):
        shutil.rmtree(site_packages, ignore_errors=True)
        install(environment, packages)

    # An extra package, another name in the place of a planned one and another
    # version of one: each differs from what the rank proved.
    hold({"demo-math": "1.2.3", "extra": "1"})
    runs("an environment holding other packages than the proved one")
    hold({"extra": "1"})
    runs("an environment holding other packages than the proved one")
    hold({"demo-math": "1.2.4"})
    runs("an environment holding other packages than the proved one")

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.MonkeyPatch.context() as standing:
        standing.setattr(sys, "path", [*sys.path, str(elsewhere)])
        runs("a process that could import as its rank did not prove: the process would import from")

    # Another interpreter behind the environment's own `bin/python`, as the one
    # proved is: the environment is the proved one, the interpreter is not.
    other = tmp_path / "another-python"
    other.write_bytes(b"another interpreter\n")
    another = Path(sys.executable).with_name("another-python")
    another.symlink_to(other)
    with pytest.MonkeyPatch.context() as standing:
        standing.setattr(sys, "executable", str(another))
        runs("an interpreter other than the proved one")

    hold({"demo-math": "1.2.3"})
    record, status = bench.run_step(*step, env=proving_env(plan), layout={"rank": 0})
    assert status == 0 and record["status"] == "ok", record


def site_dir(environment):
    """The first site directory the interpreter names for the environment."""
    import site

    return Path(site.getsitepackages(prefixes=[str(environment)])[0])


def other_than(value, choices):
    """The first of `choices` that is not `value`."""
    return next(choice for choice in choices if choice != value)


@pytest.mark.parametrize("what", ["module", "sitecustomize", "pth-import", "pth-directory"])
def test_a_file_in_the_site_directory_that_no_package_owns_fails_the_proof(
    tmp_path, monkeypatch, what
):
    """Four things that would run at a start with `site` while nothing checks them: a loose module,
    `sitecustomize.py`, a `.pth` file with an `import` line, and a `.pth` file
    naming a directory below the base prefix. Each fails the proof by name, and
    the checker that reads the record again refuses it."""
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    prove_as(monkeypatch, str(environment))
    # Below the base prefix, as the interpreter sees it; nothing is written under
    # the interpreter's own installation.
    below_base = tmp_path / "base" / "share" / "x"
    below_base.mkdir(parents=True)
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "base"))
    monkeypatch.setattr(sys, "path", [*sys.path, str(below_base)])  # what the line adds
    stray = {
        "module": ("numpy.py", "VALUE = 1\n"),
        "sitecustomize": ("sitecustomize.py", "import os\n"),
        "pth-import": ("zz.pth", 'import sys; sys.modules["numpy"] = "injected-by-pth"\n'),
        "pth-directory": ("zz.pth", f"{below_base}\n"),
    }[what]
    (site_dir(environment) / stray[0]).write_text(stray[1])
    results = tmp_path / "results" / "7"
    record, status = prove(plan, results, env=proving_env(plan))
    assert status == 1 and record["matches"] is False, record["problems"]
    assert (
        f"the environment's site directory holds {site_dir(environment) / stray[0]}, "
        "which no installed distribution's RECORD lists" in record["problems"]
    )
    if what == "pth-directory":
        # Nothing below the base prefix counts as the interpreter's library.
        assert (
            f"the process would import from {below_base}, which is neither the interpreter's "
            "library nor the environment's own site directories" in record["problems"]
        )
    proofs, problems = bench.job_proofs(plan, results)
    assert proofs == [] and any("site directory holds" in p for p in problems), problems


def test_what_an_installed_package_lists_passes_and_what_it_does_not_fails(tmp_path, monkeypatch):
    """A package's files, the directory they are in, its `dist-info` and the
    byte-code Python compares with a listed source pass, as does a hash-based
    file of the checked kind and a file named for another interpreter or a tool.
    A file or an empty directory no `RECORD` lists, a `dist-info` without one,
    and byte-code without a listed source or of the unchecked hash kind each
    fail."""
    import py_compile

    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    prove_as(monkeypatch, str(environment))
    folder = site_dir(environment)
    package = folder / "demo_math"
    package.mkdir()
    source = package / "__init__.py"
    source.write_text("VALUE = 1\n")
    dist = folder / "demo_math-1.2.3.dist-info"
    record_file = dist / "RECORD"
    # As an installer lists an installed file, with its hash: a row without a
    # hash and a size names a file that was not installed.
    digest_ = "sha256=" + hashlib.sha256(source.read_bytes()).hexdigest() + ","
    listed = record_file.read_text() + f"demo_math/__init__.py,{digest_}{source.stat().st_size}\n"
    record_file.write_text(listed)
    py_compile.compile(str(source), doraise=True)
    code = package / "__pycache__" / "__init__.cpython-314.pyc"
    assert code.is_file()
    results = tmp_path / "results" / "7"

    def proves(expected):
        record, status = prove(plan, results, env=proving_env(plan))
        found = [p for p in record["problems"] if "site directory holds" in p]
        assert found == expected, record["problems"]
        assert (status == 0) is (not record["problems"])
        proofs, _ = bench.job_proofs(plan, results)
        assert bool(proofs) is (not record["problems"])

    holds = "the environment's site directory holds "
    proves([])
    record_file.write_text(listed.replace(f"demo_math/__init__.py,{digest_}", ""))
    # Its directory then holds a file nobody lists.
    proves([f"{holds}{package}, under which no installed distribution's RECORD lists a file"])
    record_file.write_text(listed)
    whole = code.read_bytes()

    def with_hash_flags(flags):
        # The file's header with other flags: four magic bytes, then the flags.
        return whole[:4] + flags.to_bytes(4, "little") + whole[8:]

    # A hash-based file of the checked kind passes; one Python does not check fails.
    code.write_bytes(with_hash_flags(0b11))
    proves([])
    code.write_bytes(with_hash_flags(0b01))
    proves([f"{holds}{code}, which is a hash-based byte-code file that Python does not check"])
    code.write_bytes(whole)
    # A file named for another interpreter or for a tool is never loaded by an
    # import: its content is not read. Each holds the header of the unchecked
    # kind, so that only a reader which leaves a foreign name unread lets it pass.
    tag = sys.implementation.cache_tag
    for name in (f"__init__.{tag}-pytest-9.2.0.pyc", f"__init__.{tag[:-1]}{int(tag[-1]) + 1}.pyc"):
        other = code.with_name(name)
        other.write_bytes(with_hash_flags(0b01))
        proves([])
        other.unlink()
    kept = whole
    shutil.copy2(source, tmp_path / "kept")
    source.unlink()
    proves([f"{holds}{code}, whose byte code is kept although its source __init__.py is missing"])
    record_file.write_text(listed.replace(f"demo_math/__init__.py,{digest_}", ""))
    proves([f"{holds}{package}, under which no installed distribution's RECORD lists a file"])
    record_file.write_text(listed)
    shutil.copy2(tmp_path / "kept", source)
    code.write_bytes(kept)
    (folder / "left_behind").mkdir()
    proves(
        [
            f"{holds}{folder / 'left_behind'}, under which no installed distribution's RECORD lists a file"
        ]
    )
    shutil.rmtree(folder / "left_behind")
    # A directory named like a `dist-info` that is no distribution's (no
    # `METADATA`) is a directory no `RECORD` lists a file below.
    (folder / "broken-0.dist-info").mkdir()
    proves(
        [
            (
                f"{holds}{folder / 'broken-0.dist-info'}, under which no installed "
                "distribution's RECORD lists a file"
            ),
        ]
    )
    shutil.rmtree(folder / "broken-0.dist-info")
    proves([])


def test_only_the_interpreter_s_own_library_is_the_library(tmp_path, monkeypatch):
    """A directory below the base prefix that is not the interpreter's `stdlib`
    or `platstdlib` is not the interpreter's; and the checker that reads a
    record again refuses a library path below a directory the job binds."""
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    prove_as(monkeypatch, str(environment))
    base = Path(sys.base_prefix).resolve()
    library = [Path(path) for path in bench.library_directories()]
    assert library and all(bench._within(path, base) for path in library)
    assert not any("site-packages" in str(path) for path in library)
    assert str(Path(environment).resolve()) not in {str(path) for path in library}
    # Below the base prefix, as the interpreter sees it; nothing is written under
    # the interpreter's own installation.
    elsewhere = tmp_path / "base" / "share" / "python"
    elsewhere.mkdir(parents=True)
    with pytest.MonkeyPatch.context() as standing:
        standing.setattr(sys, "base_prefix", str(tmp_path / "base"))
        standing.setattr(sys, "path", [*sys.path, str(elsewhere)])
        _, problems = bench.import_account(environment, [])
    assert (
        f"the process would import from {elsewhere}, which is neither the interpreter's "
        "library nor the environment's own site directories" in problems
    )
    shutil.rmtree(tmp_path / "base")
    results = tmp_path / "results" / "7"
    record, status = prove(plan, results, env=proving_env(plan))
    assert status == 0, record["problems"]
    path = results / "proof" / "rank0.json"
    edited = json.loads(path.read_text())
    edited["environment"]["library"].append(
        plan["runner"]["environment_lock"]["path"][: -len("/uv.lock")]
    )
    edited["digest"] = bench.digest({k: v for k, v in edited.items() if k != "digest"})
    path.write_text(json.dumps(edited))
    proofs, problems = bench.job_proofs(plan, results)
    assert proofs == [] and any("is a site directory or below" in p for p in problems), problems


def target_of(**changes):
    """A target as the tests' runner names it, with `changes` in it."""
    return {**TARGET, **changes}


def test_the_proof_records_the_interpreter_and_holds_it_to_the_target(tmp_path, monkeypatch):
    """The record names the Python version, the machine and the system of the
    interpreter; one that is not what the plan's target names fails the proof,
    inside the job and again when the record is read."""
    other_version = f"{sys.version_info[0]}.{sys.version_info[1] + 1}"
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    record, status = prove(plan, results, env=proving_env(plan))
    assert status == 0, record["problems"]
    found = record["environment"]
    assert (found["python_version"], found["machine"], found["system"]) == (
        platform.python_version(),
        platform.machine().lower(),
        platform.system(),
    )
    other_machine = "aarch64" if platform.machine().lower() == "x86_64" else "x86_64"
    for change in (
        {"python": other_version},
        # The only targets planning takes name Linux and this machine or the other one.
        {"platform": f"{other_machine}-manylinux_2_39"},
        {"platform": f"{other_machine}-unknown-linux-gnu"},
        {"python": f"{sys.version_info.major}.{sys.version_info.minor}.0"},
    ):
        plan = plan_for(
            matrix(runner=runner_on(tmp_path / "other", target=target_of(**change))),
            packages={"demo-math": "1.2.3"},
        )
        record, status = prove(plan, results, env=proving_env(plan))
        assert status == 1 and record["matches"] is False, change
        expected = (
            f"the interpreter is Python {platform.python_version()} on "
            f"{platform.machine().lower()} ({platform.system()}), but the plan's target is "
        )
        assert [p for p in record["problems"] if p.startswith(expected)] == [
            expected + f"{change.get('platform', TARGET['platform'])} with Python "
            f"{change.get('python', TARGET['python'])}"
        ], record["problems"]
        proofs, problems = bench.job_proofs(plan, results)
        assert proofs == [] and any(p.startswith("rank 0: " + expected) for p in problems)


@pytest.mark.parametrize(
    "platform_name",
    ["linux", "ppc64le-unknown-linux-gnu", "armv7-unknown-linux-gnueabihf", "x86_64-unknown"],
)
def test_a_proof_against_a_target_the_harness_cannot_name_fails(
    tmp_path, monkeypatch, platform_name
):
    """Planning refuses a target other than a Linux one on x86_64 or aarch64 that
    names its machine first. A plan that holds one anyway (put here into the plan
    by hand) is proved against, and the proof fails: a machine or a system the
    target does not name is never left unchecked."""
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    del plan["digest"]
    plan["runner"]["target"]["platform"] = platform_name
    plan["digest"] = bench.digest(plan)
    prove_as(monkeypatch, str(environment))
    record, status = prove(plan, tmp_path / "results" / "7", env=proving_env(plan))
    assert status == 1 and record["matches"] is False, record["problems"]
    assert record["problems"] == [
        (
            f"the interpreter is Python {platform.python_version()} on "
            f"{platform.machine().lower()} ({platform.system()}), but the plan's target is "
            f"{platform_name} with Python {TARGET['python']}"
        )
    ], record["problems"]

    # The record's shape is exact: each of the three is a text.
    plan, _, _ = environment_of(tmp_path / "shape", {"demo-math": "1.2.3"})
    record = proof_of(plan)
    for key in ("python_version", "machine", "system"):
        edited = json.loads(json.dumps(record))
        edited["environment"][key] = 3
        edited["digest"] = bench.digest({k: v for k, v in edited.items() if k != "digest"})
        problems = bench._shape_problems(edited, plan, 0)
        assert problems == [f"its environment.{key} is not a text"], problems


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_a_manylinux2014_target_names_linux(tmp_path, monkeypatch, machine):
    """Planning takes `<machine>-manylinux2014`, so the proof reads Linux in it:
    against an interpreter of that machine on Linux it names no problem, and
    against one of the other machine it names the one problem of the machine."""
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    platform_name = f"{machine}-manylinux2014"
    del plan["digest"]
    plan["runner"]["target"]["platform"] = platform_name
    plan["digest"] = bench.digest(plan)
    prove_as(monkeypatch, str(environment))
    record, status = prove(plan, tmp_path / "results" / "7", env=proving_env(plan))
    if machine == platform.machine().lower():
        assert status == 0, record["problems"]
        assert record["problems"] == []
    else:
        assert status == 1 and record["matches"] is False, record["problems"]
        expected = (
            f"the interpreter is Python {platform.python_version()} on "
            f"{platform.machine().lower()} ({platform.system()}), but the plan's "
            f"target is {platform_name} with Python {TARGET['python']}"
        )
        assert record["problems"] == [expected], record["problems"]


def test_planning_refuses_a_lock_that_is_not_the_matrix_s(tmp_path, monkeypatch):
    """The packages are read from the lock the matrix names: one whose SHA-256
    is not the matrix's is refused before uv runs, and one that changes while
    uv runs is refused after, with no plan written."""
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "nano4-h200.json").write_text(json.dumps(NANO4))
    runner = runner_on(tmp_path / "runtime")
    out = tmp_path / "plan"

    def write(**changes):
        value = matrix(runner={**runner, **changes})
        (tmp_path / "matrix.json").write_text(json.dumps(value))
        return bench.write_plan(tmp_path / "matrix.json", out)

    lock = Path(runner["environment_lock"]["path"])
    uv_answers(monkeypatch, ["demo-math==1.2.3\n", "demo-math==1.2.3\n"])
    write()
    assert (out / "plan.json").is_file()
    shutil.rmtree(out)
    with pytest.raises(bench.BenchError) as refused:
        write(environment_lock={**runner["environment_lock"], "sha256": "a" * 64})
    assert re.fullmatch(
        f"cannot plan the packages: the environment lock {re.escape(str(lock))} has SHA-256 "
        f"{runner['environment_lock']['sha256']}, not the matrix's {'a' * 64}",
        str(refused.value),
    ), refused.value
    assert not out.exists()

    def uv_that_rewrites(argv, directory, stdin=None):
        if argv[0] == "pip":
            lock.write_text("changed while planning\n")
        return "demo-math==1.2.3\n"

    monkeypatch.setattr(bench, "_uv", uv_that_rewrites)
    with pytest.raises(
        bench.BenchError,
        match=re.escape(f"the environment lock {lock} has SHA-256 ")
        + "[0-9a-f]{64}, not the matrix's "
        + runner["environment_lock"]["sha256"],
    ):
        write()
    assert not out.exists()


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r,  # a well-formed record
        lambda r: None,
        lambda r: ["not", "an", "object"],
        lambda r: "a text",
        lambda r: {**r, "extra": 1},
        lambda r: {k: v for k, v in r.items() if k != "versions"},
        lambda r: {**r, "layout": []},
        lambda r: {**r, "layout": "rank 0"},
        lambda r: {**r, "runtime": []},
        lambda r: {**r, "status": "fine"},
        lambda r: {**r, "round": "0"},
        lambda r: {**r, "metrics": {}},
        lambda r: {**r, "metrics": [{"name": "matmul"}]},
        lambda r: {**r, "metrics": [{**r["metrics"][0], "samples": ["1"]}]},
        lambda r: {**r, "metrics": [{**r["metrics"][0], "samples": 5}]},
        lambda r: {**r, "metrics": [{**r["metrics"][0], "samples": None}]},
        lambda r: {**r, "layout": {k: v for k, v in r["layout"].items() if k != "hostname"}},
        lambda r: {**r, "layout": {**r["layout"], "cpus": "0-1"}},
        lambda r: {**r, "layout": {**r["layout"], "cpus": ["x"]}},
        lambda r: {**r, "layout": {**r["layout"], "cpus": [0, "1"]}},
        lambda r: {**r, "layout": {**r["layout"], "cpus": [True]}},
        lambda r: {**r, "layout": {**r["layout"], "local_rank": "0"}},
        lambda r: {**r, "layout": {**r["layout"], "visible_gpus": "0,1"}},
        lambda r: {**r, "error": 3},
        lambda r: {**r, "runtime": {**r["runtime"], "image": {"inode": 1}}},
    ],
)
def test_a_workload_record_of_the_wrong_shape_is_a_named_problem(tmp_path, change):
    """A workload record has exact keys and types, as a proof record has. A
    record of another shape is a named problem of the job's results and of the
    report, never a traceback."""
    plan = two_job_plan()
    written = tmp_path / "written"
    write_records(plan, written, "native", 100.0, rounds=(0,))
    # The record as a job leaves it: in the job's own results directory.
    results = tmp_path / "results"
    job = results / "7"
    job.mkdir(parents=True)
    (job / "job-index").write_text("0\n")
    path = job / "native.gpu-matmul.0.rank0.json"
    original = json.loads((written / "7.native.gpu-matmul.0.rank0.json").read_text())
    edited = change(copy.deepcopy(original))
    path.write_text(json.dumps(edited))
    if edited == original:
        assert bench.record_problems(edited) == []
        assert "is not a well-formed record" not in " ".join(bench.check_job_results(plan, job, 0))
        return
    assert bench.record_problems(edited), edited
    assert any(
        f"{path.name} is not a well-formed record: " in p
        for p in bench.check_job_results(plan, job, 0)
    ), bench.check_job_results(plan, job, 0)
    with pytest.raises(bench.BenchError) as refused:
        bench.build_report(plan, results)
    assert re.fullmatch(
        re.escape(f"{path} is not a well-formed workload record: ") + ".+", str(refused.value)
    ), refused.value
    # A file that holds no object at all is named the same way.
    path.write_text("[1, 2]")
    assert any("is not a well-formed record" in p for p in bench.check_job_results(plan, job, 0))
    with pytest.raises(
        bench.BenchError, match=re.escape(f"{path} is not a well-formed workload record")
    ):
        bench.build_report(plan, results)
    # A record that names no planned job index is well formed: the report
    # names it as a reconciliation problem, in a record of this shape.
    kept = json.dumps(original)
    edited = json.loads(kept)
    for index in (None, "0", 5):
        edited["job_index"] = index
        path.write_text(json.dumps(edited))
        assert bench.record_problems(edited) == []
        problem = next(p for p in bench.check_job_results(plan, job, 0) if path.name in p)
        assert problem.endswith("is not this plan's job 0"), problem
    path.write_text(kept)
    # A file of another schema is not a workload record: the report leaves it out.
    path.write_text(json.dumps({"schema": "other", "rank": 1}))
    assert bench.record_problems(json.loads(path.read_text()))


def test_the_task_shell_passes_only_the_fixed_variables_unchanged(tmp_path):
    """Run by bash with the fake runtime, as a job's task runs it: each variable
    of the fixed list that is set reaches the container with its value
    unchanged, commas included; one that is not set does not; and no
    `APPTAINERENV_*` or `SINGULARITYENV_*` variable left in the environment
    reaches it. The program decides the prefix, as each program reads its own."""
    from fake_hpc import FakeHpc

    tools = FakeHpc(tmp_path / "hpc", nvidia_driver=False, project_checkout=False)
    image, lock = tmp_path / "runtime.sif", tmp_path / "lock" / "uv.lock"
    image.write_bytes(b"fake image\n")
    lock.parent.mkdir()
    lock.write_text(MINIMAL_LOCK)
    home = tmp_path / "home"
    home.mkdir()
    code = "import json, os, sys; print(json.dumps([dict(os.environ), sys.prefix]))"
    for container, prefix in bench.ENVIRONMENT_PREFIXES.items():
        runner = {
            **json.loads(json.dumps(RUNNER)),
            "container": container,
            "image": {"path": str(image), "sha256": sha256_of(image)},
            "environment_lock": {"path": str(lock), "sha256": sha256_of(lock)},
        }
        runner["target"] = dict(TARGET)
        plan = plan_for(matrix(runner=runner))
        argv = bench.container_argv(
            plan, home=str(home), home_directory=str(home), directory=str(tmp_path)
        )
        assert "--env" not in argv
        places = bench._pass_through(plan)
        # Both prefixes are removed first; one is used for the variables.
        assert "APPTAINERENV_*|SINGULARITYENV_*) unset" in places
        assert f'export "{prefix}$name=' in places
        other = [p for p in bench.ENVIRONMENT_PREFIXES.values() if p != prefix]
        assert f'export "{other[0]}$name=' not in places
        env = {
            **os.environ,
            **tools.controller_settings(),
            "NCCL_DEBUG_SUBSYS": "INIT,NET",
            "SLURM_CPU_BIND": "quiet,mask_cpu:0x3",
            "SLURM_JOB_NODELIST": "gpu[01,03]",
            "SLURM_PROCID": "3",
            "APPTAINERENV_PYTHONPATH": "/left-over",
            "SINGULARITYENV_CUDA_VISIBLE_DEVICES": "9",
            "APPTAINERENV_SLURM_PROCID": "7",
        }
        env.pop("CUDA_VISIBLE_DEVICES", None)
        done = subprocess.run(
            ["bash", "-c", places, "nest-bench", *argv, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        inside, prefix_ = json.loads(done.stdout)
        assert prefix_ == str(lock.parent / ".venv")
        assert inside["NCCL_DEBUG_SUBSYS"] == "INIT,NET"
        assert inside["SLURM_CPU_BIND"] == "quiet,mask_cpu:0x3"
        assert inside["SLURM_JOB_NODELIST"] == "gpu[01,03]"
        assert inside["SLURM_PROCID"] == "3"
        assert "CUDA_VISIBLE_DEVICES" not in inside
        assert "PYTHONPATH" not in inside
        leftovers = [
            name for name in inside if name.startswith(("APPTAINERENV_", "SINGULARITYENV_"))
        ]
        assert leftovers == [], leftovers
        assert inside[container.upper() + "_CONTAINER"] == str(image.resolve())


def test_a_step_whose_proof_fails_imports_nothing_of_its_environment(tmp_path, monkeypatch):
    """`run_step` reads the versions of its environment only after its rank's
    proof holds: reading them imports `torch` and `numpy`. A rank with no proof
    writes `unavailable` with `versions` null, and a package of the environment
    whose import leaves a trace leaves none."""
    plan, _, environment = environment_of(tmp_path, {"demo-math": "1.2.3"})
    trace = package_whose_import_leaves_a_trace(environment)
    assert "torch" not in plan["runner"]["packages"]  # the plan does not name it
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    env = proving_env(plan)
    record, status = bench.run_step(
        plan,
        results,
        "native",
        "gpu-matmul",
        0,
        env=env,
        layout=bench.probe_layout(env),
    )
    assert status == 3 and record["status"] == "unavailable"
    assert "cannot attest the runtime" in record["error"] and record["metrics"] == []
    assert record["versions"] is None and not trace.exists()
    # The record as the step wrote it is well formed with `versions` null.
    written = json.loads((results / "native.gpu-matmul.0.rank0.json").read_text())
    assert written["versions"] is None and bench.record_problems(written) == []


def test_a_workload_record_s_versions_are_an_object_or_null(tmp_path):
    """A step whose proof holds records its environment's versions; one whose
    proof refuses has none. Both shapes are well formed; any other is refused."""
    record = attested_record(0, dict(RUNTIME))
    assert bench.record_problems(record) == []  # `versions` is an object
    record["versions"] = None
    assert bench.record_problems(record) == []
    record["versions"] = ["torch 2.9"]
    assert bench.record_problems(record) == ["its versions is not an object or null"]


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
    import importlib.metadata
    import site

    # An interpreter may name more than one place; the proof reads them all.
    site_packages = site.getsitepackages(prefixes=[str(environment)])[0]
    for name, version in packages.items():
        info = Path(site_packages) / f"{name.replace('-', '_')}-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        # As an installer writes it: the distribution's own files, each listed.
        (info / "RECORD").write_text(f"{info.name}/METADATA,,\n{info.name}/RECORD,,\n")
    # FastPath caches directory lookups by st_mtime; on 1-second-granularity filesystems,
    # rmtree + install within the same second keeps the same st_mtime and serves stale entries.
    importlib.metadata.FastPath(site_packages).lookup.cache_clear()


def package_whose_import_leaves_a_trace(environment: Path, name="torch") -> Path:
    """Installs into the environment a package `name` that, when imported, writes
    a file next to itself; returns that file. Its module is in the `RECORD`, as an
    installer writes it, so the distribution is whole."""
    import site

    folder = Path(site.getsitepackages(prefixes=[str(environment)])[0])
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


def environment_of(tmp_path, packages, *, locked=None, rank_plan=None):
    """A plan whose lock names `locked` (by default `packages`) as the packages of
    its target, and whose project environment holds `packages`; returns the plan,
    the lock file and the environment."""
    runner = runner_on(tmp_path / "runtime")
    lock = Path(runner["environment_lock"]["path"])
    names = dict(packages) if locked is None else locked
    lock.write_text(lock_text(*[(name, version, REGISTRY) for name, version in names.items()]))
    runner["environment_lock"]["sha256"] = sha256_of(lock)
    value = matrix(runner=runner, variants=[{"name": "native", "srun": {}}])
    value["allocation"].update(gpus_per_node=2, cpus_per_task=2)
    environment = lock.parent / ".venv"
    environment.mkdir()
    install(environment, packages)
    return plan_for(value, packages=names), lock, environment


TARGET = {"platform": "x86_64-manylinux_2_39", "python": "3.14"}
"""A target as a runner names it: Linux on x86_64, Python 3.14."""
EXPORT = (
    "demo-math==1.2.3\n"
    "colorama==0.4.6 ; sys_platform == 'win32'\n"
    "cffi==1.0.0 ; platform_python_implementation != 'PyPy'\n"
)
"""What `uv export --frozen` writes for a lock: one line per package, each with
the marker that says where it is installed."""


def uv_answers(monkeypatch, outputs, calls=None, **environment):
    """Makes `planned_packages` read `outputs` (export, then compile) from uv in
    place of running it, in `environment` when a `calls` list is given."""
    answers = iter(outputs)
    if calls is None:
        monkeypatch.setattr(bench, "_uv", lambda arguments, directory, stdin=None: next(answers))
        return
    monkeypatch.setattr(
        bench,
        "_uv",
        lambda arguments, directory, stdin=None: calls.append((arguments, stdin)) or next(answers),
    )


def test_planning_asks_uv_to_evaluate_the_markers_for_the_target(monkeypatch):
    """The first command names the frozen lock; the second reads that export for
    the target's platform and Python version, so uv evaluates each marker and
    leaves out what the target does not install. That the right markers were
    evaluated is uv's doing: planning reads only that every pin it gets is one
    the export names."""
    calls = []
    uv_answers(monkeypatch, [EXPORT, "cffi==1.0.0\ndemo-math==1.2.3\n"], calls)
    assert bench.planned_packages(Path("/placeholder/environment"), TARGET) == {
        "cffi": "1.0.0",
        "demo-math": "1.2.3",
    }
    assert calls == [
        (list(bench._EXPORT), None),
        (
            [
                *bench._COMPILE,
                "--python-platform",
                "x86_64-manylinux_2_39",
                "--python-version",
                "3.14",
            ],
            EXPORT,
        ),
    ]


@pytest.mark.parametrize(
    ("compiled", "message"),
    [
        ("demo-math==1.2.4\n", "pins demo-math 1.2.4 for the target, which the frozen"),
        ("demo-math==1.2.3\ndemo-math==1.2.3\n", "pins demo-math twice"),
        ("demo-math==1.2.3 ; sys_platform == 'win32'\n", "that is not a pin"),
        ("demo_math==1.2.3 ; python_version >= '3'\n", "that is not a pin"),
        ("demo-math @ file:///tmp/demo-math\n", "that is not a pin"),
        ("-e file:///tmp/demo-math\n", "that is not a pin"),
        ("# demo-math==1.2.3\n", "that is not a pin"),
    ],
)
def test_anything_but_a_pin_of_the_export_is_a_named_error(monkeypatch, compiled, message):
    uv_answers(monkeypatch, [EXPORT, compiled])
    with pytest.raises(bench.BenchError, match=message) as refusal:
        bench.planned_packages(Path("/placeholder/environment"), TARGET)
    assert "cannot plan the packages" in str(refusal.value)


def test_a_command_that_fails_or_a_project_that_is_missing_is_a_named_error(tmp_path, monkeypatch):
    """A failure of either command is one named error, with what uv said; so is a
    lock directory without the project uv reads the lock of."""
    monkeypatch.setattr(bench.shutil, "which", lambda name: "/usr/bin/uv")
    (tmp_path / "pyproject.toml").write_text("")
    answers = iter([subprocess.CompletedProcess(["uv"], 0, EXPORT, ""), None])

    def run(argv, **options):
        answer = next(answers)
        if answer is None:
            raise subprocess.TimeoutExpired(argv, 600)
        return answer

    monkeypatch.setattr(bench.subprocess, "run", run)
    with pytest.raises(bench.BenchError, match="could not run: Command .* timed out"):
        bench.planned_packages(tmp_path, TARGET)
    monkeypatch.setattr(
        bench.subprocess,
        "run",
        lambda argv, **options: subprocess.CompletedProcess(argv, 2, "", "error: no lock here"),
    )
    with pytest.raises(
        bench.BenchError,
        match="cannot plan the packages: uv export .* failed with exit status 2: error: no lock here",
    ):
        bench.planned_packages(tmp_path, TARGET)
    (tmp_path / "pyproject.toml").unlink()
    with pytest.raises(bench.BenchError, match="has no pyproject.toml"):
        bench.planned_packages(tmp_path, TARGET)
    (tmp_path / "pyproject.toml").write_text("")
    monkeypatch.setattr(
        bench.subprocess,
        "run",
        lambda argv, **options: (
            subprocess.CompletedProcess(argv, 0, EXPORT, "")
            if options.get("input") is None
            else subprocess.CompletedProcess(argv, 0, "cffi==1.0.0\ndemo-math==1.2.3\n", "")
        ),
    )
    assert bench.planned_packages(tmp_path, TARGET) == {"cffi": "1.0.0", "demo-math": "1.2.3"}


def test_no_uv_variable_of_the_operator_s_shell_reaches_uv(tmp_path, monkeypatch):
    """`UV_NO_DEV`, `UV_PYTHON` or a moved cache in the shell would change the
    list; planning runs uv without any `UV_*` variable and in the lock's directory."""

    seen = {}

    def run(argv, **options):
        seen.update(options["env"], cwd=options["cwd"], argv=argv)
        return subprocess.CompletedProcess(argv, 1, "", "the index cannot be reached")

    monkeypatch.setattr(bench.subprocess, "run", run)
    monkeypatch.setenv("UV_NO_DEV", "1")
    monkeypatch.setattr(bench.shutil, "which", lambda name: "/usr/bin/uv")
    (tmp_path / "pyproject.toml").write_text("")
    with pytest.raises(bench.BenchError, match="failed with exit status 1: the index cannot"):
        bench._uv(list(bench._EXPORT), tmp_path)
    assert "UV_NO_DEV" not in seen and not any(name.startswith("UV_") for name in seen)
    assert seen["cwd"] == tmp_path and seen["argv"][0] == "uv"


def test_a_runner_names_the_target_it_reads_the_packages_for():
    for target, message in [
        ({"platform": "auto", "python": "3.14"}, "target.platform must name"),
        ({"platform": "native", "python": "3.14"}, "target.platform must name"),
        (
            {"platform": "x86_64-manylinux_2_39", "python": "3.14", "extra": 1},
            "object with the keys",
        ),
        ({"platform": "x86_64 Manylinux", "python": "3.14"}, "target.platform must name"),
        ({"platform": "x86_64-manylinux_2_39", "python": "3"}, "target.python must name"),
        ({"platform": "x86_64-manylinux_2_39", "python": "three"}, "target.python must name"),
        ({"platform": "x86_64-manylinux_2_39", "python": "3.14.3.4"}, "target.python must name"),
        ({"platform": "x86_64-manylinux_2_39"}, "object with the keys platform and python"),
    ]:
        with pytest.raises(bench.BenchError, match=message):
            bench._runner({**RUNNER, "target": target})
    with pytest.raises(bench.BenchError, match="target"):
        bench._runner({key: value for key, value in RUNNER.items() if key != "target"})
    target = bench._runner(RUNNER)["target"]
    assert target == {"platform": "x86_64-manylinux_2_39", "python": "3.14"}
    assert bench._runner(
        {**RUNNER, "target": {"platform": "aarch64-unknown-linux-gnu", "python": "3.14.3"}}
    )["target"] == {"platform": "aarch64-unknown-linux-gnu", "python": "3.14.3"}


LINUX_TARGETS = [
    f"{machine}-{system}"
    for machine in ("x86_64", "aarch64")
    for system in (
        "unknown-linux-gnu",
        "unknown-linux-musl",
        "manylinux2014",
        *[f"manylinux_2_{minor}" for minor in range(17, 41)],
    )
]
"""Every target uv 0.13.0 names for Linux on `x86_64` or `aarch64` with the machine
first: the targets planning takes."""
OTHER_TARGETS = [
    # uv's short names: each names a machine and a system, but not in its words.
    "windows",
    "linux",
    "macos",
    # Other machines and systems.
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
    "i686-pc-windows-msvc",
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
    "riscv64-unknown-linux",
    "s390x-manylinux_2_40",
    "powerpc64le-unknown-linux-gnu",
    "loongarch64-manylinux_2_40",
    "aarch64-linux-android",
    "wasm32-pyodide2025",
    "arm64-apple-ios-simulator",
    # Names uv takes as aliases, with the machine last or in another spelling.
    "manylinux_2_17_x86_64",
    "x8664-unknown-linux-gnu",
]


@pytest.mark.parametrize("name", LINUX_TARGETS)
def test_planning_takes_a_linux_target_that_names_its_machine_first(name):
    assert bench._runner({**RUNNER, "target": {"platform": name, "python": "3.14"}})["target"] == {
        "platform": name,
        "python": "3.14",
    }


@pytest.mark.parametrize("name", OTHER_TARGETS)
def test_planning_refuses_every_other_target_uv_names(name):
    with pytest.raises(bench.BenchError, match="must name a Linux target on x86_64 or aarch64"):
        bench._runner({**RUNNER, "target": {"platform": name, "python": "3.14"}})


def test_the_plan_holds_the_packages_and_their_shape_is_checked(tmp_path):
    """The plan's runner holds the package list the approval covers with the rest of
    the runner, and the plan can be made again from it without uv."""
    plan = plan_for()
    assert plan["runner"]["packages"] == PACKAGES
    matrix_of_plan = {
        **matrix(),
        "runner": {k: v for k, v in plan["runner"].items() if k != "packages"},
    }
    again = bench.build_plan(matrix_of_plan, NANO4, harness_sha256="0" * 64, packages=PACKAGES)
    assert again["digest"] == plan["digest"]
    for wrong in ({"Demo_Math": "1.2.3"}, {"demo-math": 3}, [("demo-math", "1.2.3")], "demo-math"):
        with pytest.raises(bench.BenchError, match="the plan's packages must"):
            bench.build_plan(matrix(), NANO4, harness_sha256="0" * 64, packages=wrong)
    assert plan_for(packages={})["runner"]["packages"] == {}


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
    planned = {"demo-math": "1.2.3", "numpy": "2.1.0"}
    assert bench.environment_problems(dict(planned), planned) == []
    assert bench.environment_problems({"demo-math": "1.2.3", "extra": "1"}, planned) == [
        "the environment is missing numpy 2.1.0, which the plan installs on the job's platform",
        "the environment holds extra 1, which the plan does not install on the job's platform",
    ]
    assert bench.environment_problems({"demo-math": "1.2.4", "numpy": "2.1.0"}, planned) == [
        "the environment holds demo-math 1.2.4; the plan installs 1.2.3 on the job's platform"
    ]
    assert bench.environment_problems({}, planned) == [
        "the environment is missing demo-math 1.2.3, which the plan installs on the job's platform",
        "the environment is missing numpy 2.1.0, which the plan installs on the job's platform",
    ]


@pytest.mark.parametrize(
    ("packages", "message"),
    [
        ({"demo-math": "1.2.3", "other-pkg": "0.1"}, None),
        ({"demo-math": "1.2.3"}, "the environment is missing other-pkg 0.1"),
        ({}, "the environment is missing demo-math 1.2.3"),
        (
            {"demo-math": "1.2.3", "other-pkg": "0.2"},
            "other-pkg 0.2; the plan installs 0.1 on the job's platform",
        ),
        ({"demo-math": "1.2.3", "other-pkg": "0.1", "extra": "9"}, "holds extra 9"),
    ],
)
def test_a_rank_proves_that_the_environment_holds_what_the_plan_names(
    tmp_path, monkeypatch, packages, message
):
    """uv's words do not check the environment against the plan: one that is empty,
    partly installed, at another version or holding more runs all the same."""
    wanted = {"demo-math": "1.2.3", "other-pkg": "0.1"}
    plan, _, environment = environment_of(tmp_path, packages, locked=wanted)
    assert plan["runner"]["packages"] == wanted
    prove_as(monkeypatch, str(environment))
    results = tmp_path / "results" / "7"
    record, status = prove(plan, results, env=proving_env(plan))
    if message is None:
        assert status == 0 and record["problems"] == [], record["problems"]
        found = record["environment"]
        assert {key: found[key] for key in ("prefix", "expected", "installed")} == {
            "prefix": str(environment.resolve()),
            "expected": str(environment.resolve()),
            "installed": wanted,
        }
        # What the process could import: the interpreter's own file and library,
        # and the environment's site directory only.
        assert found["sha256"] == plan["runner"]["interpreter_sha256"]
        assert found["executable"] == str(Path(sys.executable).resolve())
        assert found["base_prefix"] == str(Path(sys.base_prefix).resolve())
        assert found["system_site_packages"] is False
        # No site directory is on the path at a start without `site`.
        assert not set(found["sys_path"]) & set(found["site_directories"])
    else:
        assert status == 1 and record["matches"] is False
        assert [problem for problem in record["problems"] if message in problem], record["problems"]
        assert bench.check_job_proof(plan, results)[0]["matches"] is False


def marker_lock(here: str) -> str:
    """A lock whose project depends on one package on the platform `here` names
    (`sys.platform`) and on another only elsewhere."""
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


def test_a_package_with_a_marker_for_another_platform_is_left_out(tmp_path, monkeypatch):
    """A lock names a package for every platform, Python version and extra the project
    allows; a marker says where each is installed. Planning reads the lock for the
    job's platform, so only `on-here` is in the plan. An environment that holds
    `only-elsewhere` holds more than the plan installs, and one without `on-here`
    holds less."""
    runner = runner_on(tmp_path / "runtime")
    lock = Path(runner["environment_lock"]["path"])
    lock.write_text(marker_lock("linux"))
    (lock.parent / "pyproject.toml").write_text('[project]\nname = "bench"\nversion = "0"\n')
    runner["environment_lock"]["sha256"] = sha256_of(lock)
    calls = []
    uv_answers(
        monkeypatch,
        [
            "on-here==1.0 ; sys_platform == 'linux'\nonly-elsewhere==2.0 ; sys_platform != 'linux'\n",
            "on-here==1.0\n",
        ],
        calls,
    )
    packages = bench.planned_packages(lock.parent, TARGET)
    assert packages == {"on-here": "1.0"} and calls[1][0][-4:] == [
        "--python-platform",
        "x86_64-manylinux_2_39",
        "--python-version",
        "3.14",
    ]
    # The same lock read for another target installs the other package.
    calls.clear()
    uv_answers(
        monkeypatch,
        [
            "on-here==1.0 ; sys_platform == 'linux'\nonly-elsewhere==2.0 ; sys_platform != 'linux'\n",
            "only-elsewhere==2.0\n",
        ],
        calls,
    )
    elsewhere = bench.planned_packages(
        lock.parent, {"platform": "x86_64-pc-windows-msvc", "python": "3.14"}
    )
    assert elsewhere == {"only-elsewhere": "2.0"}

    value = matrix(runner=runner, variants=[{"name": "native", "srun": {}}])
    value["allocation"].update(gpus_per_node=2, cpus_per_task=2)
    environment = lock.parent / ".venv"
    environment.mkdir()
    prove_as(monkeypatch, str(environment))
    plan = plan_for(value, packages=packages)
    results = tmp_path / "results" / "7"
    site_packages = Path(bench.site.getsitepackages(prefixes=[str(environment)])[0])
    for held, message in (
        ({"on-here": "1.0"}, None),
        ({"on-here": "1.0", "only-elsewhere": "2.0"}, "the environment holds only-elsewhere 2.0"),
        ({}, "the environment is missing on-here 1.0"),
    ):
        shutil.rmtree(site_packages, ignore_errors=True)
        install(environment, held)
        for rank in range(plan["allocation"]["world_size"]):
            record, status = prove(plan, results, env=proving_env(plan, rank))
            assert status == (0 if message is None else 1), record["problems"]
            assert (record["problems"] == []) is (message is None), record["problems"]
            if message:
                assert any(message in problem for problem in record["problems"]), record["problems"]
        assert bench.check_job_proof(plan, results)[0]["matches"] is (message is None)


def test_this_repository_s_lock_is_planned_as_uv_reads_it():
    """The plan of this repository's lock for this machine names what uv exports from
    it for the default groups and no extra, with the markers evaluated as the
    `packaging` module evaluates them here. uv is the machine's own; with an
    empty uv cache the second command reads the package index."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed")
    from packaging.markers import Marker

    exported = subprocess.run(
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
    assert exported.returncode == 0, exported.stderr
    expected = {}
    for line in filter(None, (line.strip() for line in exported.stdout.splitlines())):
        requirement, _, marker = line.partition(";")
        if marker and not Marker(marker).evaluate():
            continue
        name, version = requirement.strip().split("==")
        expected[bench._normalize_name(name)] = version
    if sys.platform != "linux":
        pytest.skip("the target platform of this test is a Linux one")
    host = {
        "platform": "x86_64-manylinux_2_39",
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
    }
    assert bench.planned_packages(ROOT, host) == expected
    assert expected  # the lock names packages


def test_the_proof_checker_compares_the_environment_with_the_plan_again(tmp_path, monkeypatch):
    """A record's `matches` and `problems` are not what the checker goes by: one
    that says all is well, with the approved digests and environment path, but
    records an environment that does not hold the plan's packages establishes
    nothing."""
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


def attested_record(rank, runtime):
    """A well-formed workload record of rank `rank` with the attestation `runtime`."""
    return {
        "schema": bench.RECORD_SCHEMA,
        "plan": "sha256:" + "0" * 64,
        "variant": "native",
        "workload": "probe",
        "round": 0,
        "job_index": 0,
        "layout": {
            "hostname": "hgpn01",
            "rank": rank,
            "local_rank": rank,
            "node_rank": 0,
            "job_id": 7,
            "cpus": [rank * 2, rank * 2 + 1],
            "visible_gpus": ["0", "1"],
        },
        "runtime": runtime,
        "versions": {},
        "status": "ok",
        "metrics": [],
        "error": None,
    }


def test_attestations_name_the_proved_image_lock_and_environment(tmp_path, monkeypatch):
    plan, environment = proving_plan(tmp_path)
    proofs = [proof_of(plan), proof_of(plan, 1)]
    attested = {
        "image_path": "/x",
        "image": dict(IDENTITY),
        "environment_lock_sha256": plan["runner"]["environment_lock"]["sha256"],
        "environment": str(environment.resolve()),
    }
    assert bench.check_attestations(proofs, [attested_record(0, attested)]) == []
    for change in ("image", "lock", "environment", "none"):
        found = dict(attested)
        rank = {"image": 0, "lock": 1, "environment": 0, "none": 1}[change]
        record = attested_record(rank, found)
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
    assert variants["faster"]["nccl_transport"]["socket_fallback"] is True
    assert report["rdma_devices_visible"] == ["mlx5_0"]
    assert report["digest"].startswith("sha256:")


def test_a_failed_variant_fails_the_report_and_its_other_variants_are_unreconciled(tmp_path):
    # A rank lost a GPU in one variant and a step failed in another: the jobs ended
    # well, so the accounting shows nothing. The variants' failed steps fail the
    # report, and no variant of it reads `ok` or is compared with the baseline.
    plan = two_rank_plan()
    write_records(plan, tmp_path, "native", 100.0)
    write_records(plan, tmp_path, "faster", 110.0)
    write_records(plan, tmp_path, "noisy", 104.0, status="failed")
    write_records(plan, tmp_path, "broken", 100.0, gpus=["0"])
    report = bench.build_report(plan, tmp_path, accounted(plan))
    assert report["verdict"] == "failed"
    assert report["problems"] == [
        "variant broken: 2 of its steps failed",
        "variant noisy: 2 of its steps failed",
    ]
    variants = report["variants"]
    assert variants["broken"]["status"] == "failed"
    assert any("expected all 2" in v for v in variants["broken"]["violations"])
    assert variants["noisy"]["status"] == "failed"
    assert variants["faster"]["status"] == "unreconciled"
    assert variants["faster"]["summary"] == "not-comparable"


def test_one_failed_variant_that_is_not_the_baseline_fails_the_report(tmp_path):
    # The baseline and the first variant in the plan ran well; one variant in the
    # middle of the plan failed. The report is not `ok`, the problem names that
    # variant alone, and no variant reads `ok`.
    plan = two_rank_plan()
    write_records(plan, tmp_path, "native", 100.0)
    write_records(plan, tmp_path, "faster", 110.0)
    write_records(plan, tmp_path, "slower", 98.0, status="failed")
    report = bench.build_report(plan, tmp_path, accounted(plan))
    assert report["verdict"] == "failed"
    assert report["problems"] == ["variant slower: 2 of its steps failed"]
    variants = report["variants"]
    assert [name for name, entry in variants.items() if entry["status"] == "failed"] == ["slower"]
    assert not any(entry["status"] == "ok" for entry in variants.values())
    assert variants["slower"]["summary"] == "not-comparable"


def test_a_step_whose_ranks_say_failed_and_unavailable_counts_as_failed(tmp_path):
    # `write_records` gives both ranks of a step one answer, so the record of
    # rank 1 in the first round is written again with the other answer: rank 0
    # says the step failed and rank 1 says the workload was unavailable. A step
    # with a failed rank is a failed step, with an accounting record and without.
    plan = two_rank_plan()
    write_records(plan, tmp_path, "native", 100.0)
    write_records(plan, tmp_path, "slower", 100.0, status="failed")
    rank1 = tmp_path / "7.slower.gpu-matmul.0.rank1.json"
    record = json.loads(rank1.read_text())
    record["status"] = "unavailable"
    rank1.write_text(json.dumps(record))
    for accounting, verdict in ((accounted(plan), "failed"), (None, "unreconciled")):
        report = bench.build_report(plan, tmp_path, accounting)
        assert report["verdict"] == verdict
        assert "variant slower: 2 of its steps failed" in report["problems"]
        slower = report["variants"]["slower"]
        assert slower["status"] == "failed"
        assert slower["steps"] == {"complete": 0, "failed": 2, "unavailable": 0, "missing": 0}
        assert slower["summary"] == "not-comparable"
        assert not any(entry["status"] == "ok" for entry in report["variants"].values())


def test_report_flags_ineffective_binding_and_missing_steps(tmp_path):
    plan = two_rank_plan()
    write_records(plan, tmp_path, "native", 100.0)
    write_records(plan, tmp_path, "faster", 100.0, cpus=[[0, 1], [0, 1]])
    write_records(plan, tmp_path, "slower", 100.0, rounds=(0,))
    write_records(plan, tmp_path, "broken", 100.0, status="unavailable")
    variants = bench.build_report(plan, tmp_path, accounted(plan))["variants"]
    assert variants["faster"]["status"] == "binding-not-effective"
    assert variants["slower"]["status"] == "incomplete"
    assert variants["slower"]["steps"]["missing"] == 1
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
    harness = [sys.executable, "-I", "-S", str(HARNESS)]
    from fake_hpc import FakeHpc

    tools = FakeHpc(tmp_path / "tools", nvidia_driver=False, project_checkout=False)
    subprocess.run(
        [*harness, "plan", str(tmp_path / "matrix.json"), "--out", str(out)],
        check=True,
        capture_output=True,
        env={**os.environ, **tools.controller_settings()},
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
    harness = [str(environment / "bin" / "python"), "-I", "-S", str(HARNESS)]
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
