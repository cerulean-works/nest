"""Tests for the standalone Slurm launch-setting benchmark (benchmarks/slurm-profiles)."""

import copy
import importlib.util
import json
import re
import subprocess
import sys
import unittest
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


def matrix(**changes):
    value = load("matrix.nano4-h200.json")
    value["allocation"]["account"] = "test-account"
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
    profile["srun"].pop("hint")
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
        "multithread": ({"hint": "multithread"}, "unverified", "supported"),
        "native": ({}, "supported", "supported"),
    }
    for options, nano4, synthetic in cases.values():
        assert bench.support(NANO4, options)[0] == nano4
        assert bench.support(SYNTHETIC, options)[0] == synthetic


# ---------------------------------------------------------------- planning


def test_plan_is_deterministic_and_budgeted():
    first, second = plan_for(), plan_for()
    assert first["digest"] == second["digest"]
    assert first["budget"]["gpu_hours_reserved"] == 2 * 8 * 0.5
    assert first["allocation"]["world_size"] == 8
    steps = first["jobs"][0]
    assert len(steps) == 3 * 7 * 4  # rounds x variants x workloads
    # Each job runs the same steps, in a different rotated order.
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
    assert support == {"native": "supported", "cores": "unsupported", "nomt": "supported"}
    assert {s["variant"] for s in plan["jobs"][0]} == {"native", "nomt"}


def test_baseline_srun_matches_worker_script():
    plan = plan_for()
    baseline = bench.srun_argv(plan, plan["variants"][0])
    worker = (ROOT / "scripts" / "worker.sbatch").read_text()
    call = re.search(r"^\s*srun (.*?)\bbash -c", worker, re.DOTALL | re.MULTILINE)
    assert call is not None
    worker_flags = sorted(re.findall(r"(--[a-z-]+)", call.group(1)))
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


def test_runner_words_are_quoted():
    plan = plan_for(matrix(runner=["apptainer", "exec", "--nv", "/images/x y.sif", "python3"]))
    assert "'/images/x y.sif'" in bench.render_job(plan, 0)
    with pytest.raises(bench.BenchError, match="runner"):
        plan_for(matrix(runner=["python3\nrm -rf /"]))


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
    plan = plan_for()
    layout = {"rank": 0, "local_rank": 0, "hostname": "n1"}
    record, status = bench.run_step(
        plan, tmp_path, "native", "gpu-matmul", 0, env={}, layout=layout
    )
    assert status == 3 and record["status"] == "unavailable"
    assert (tmp_path / "native.gpu-matmul.0.rank0.json").is_file()
    with pytest.raises(bench.BenchError, match="not part of this plan"):
        bench.run_step(plan, tmp_path, "unknown", "probe", 0, env={}, layout=layout)


def test_cpu_triad_runs_with_numpy(tmp_path):
    pytest.importorskip("numpy")
    value = matrix(workloads=[{"name": "cpu-triad", "elements": 1000}], warmup=1, trials=3)
    record, status = bench.run_step(
        plan_for(value),
        tmp_path,
        "native",
        "cpu-triad",
        0,
        env={},
        layout={"rank": 0, "local_rank": 0},
    )
    assert status == 0
    assert len(record["metrics"][0]["samples"]) == 3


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
    value["allocation"].update(gpus_per_node=2, memory="400G")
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
):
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
                "workload": "gpu-matmul",
                "round": round_index,
                "layout": layout,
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
            name = f"{variant}.gpu-matmul.{round_index}.rank{rank}.json"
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
    report = bench.build_report(plan, tmp_path)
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
    variants = bench.build_report(plan, tmp_path)["variants"]
    assert variants["faster"]["status"] == "binding-not-effective"
    assert variants["slower"]["status"] == "incomplete"
    assert variants["slower"]["steps"]["missing"] == 1
    assert variants["noisy"]["status"] == "failed"
    assert variants["broken"]["status"] == "unavailable"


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
    (tmp_path / "matrix.json").write_text(json.dumps(value))
    out = tmp_path / "plan"
    harness = [sys.executable, "-I", str(HARNESS)]
    subprocess.run(
        [*harness, "plan", str(tmp_path / "matrix.json"), "--out", str(out)],
        check=True,
        capture_output=True,
    )
    results = out / "results" / "99"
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
    subprocess.run(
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
        check=True,
        capture_output=True,
    )
    report = json.loads(report_path.read_text())
    assert report["jobs"] == [99]
    assert report["hosts"] == ["node0", "node1"]
    for variant in ("native", "cores"):
        assert report["variants"][variant]["status"] == "ok"
        assert report["variants"][variant]["steps"]["complete"] == 1


def test_profiles_default_only_options_of_the_166_namespace():
    profile = copy.deepcopy(NANO4)
    profile["srun"]["threads_per_core"] = {"value": None, "origin": "native"}
    with pytest.raises(bench.BenchError, match="unknown field"):
        bench.validate_profile(profile)
    assert set(bench.PROFILE_STEP_OPTIONS) < set(bench.STEP_OPTIONS)
