"""Interconnect preflight of distributed calls (F05).

Unit tests classify node reports read from a fake root; end-to-end tests drive the
SDK through a real Controller and `FakeHpc`, so `scripts/worker.sbatch` runs its
per-node probe step and summary unchanged.
"""

import json
from pathlib import Path
from typing import cast

import cloudpickle
import grpc
import pytest
from fake_hpc import FakeHpc
from test_controller import controller_at_free_port

import nest
from nest import interconnect, outcome
from nest.config import ConfigError, JobShapePolicy, load_controller_config
from nest.errors import RemoteExecutionError, WorkerProtocolError

WORKER_SCRIPT = "project/scripts/worker.sbatch"
NANO4_HCAS = {
    "mlx5_0": ("4: ACTIVE", "InfiniBand"),
    "mlx5_1": ("4: ACTIVE", "Ethernet"),
    "mlx5_3": ("4: ACTIVE", "InfiniBand"),
}
PREFLIGHT_ERROR = "nest.interconnect.InterconnectPreflightError"


def _verbs(*devices: str):
    return lambda: {"loaded": True, "devices": list(devices), "error": None}


def _no_verbs():
    return {"loaded": False, "devices": [], "error": "libibverbs.so.1: cannot open"}


@pytest.fixture
def fabric(tmp_path):
    """A fake node root; call it with `FakeHpc.fabric` arguments."""
    hpc = FakeHpc(tmp_path / "node", nvidia_driver=False)

    def build(hcas, **options):
        hpc.fabric(hcas, **options)
        return hpc.state / "fabric"

    return build


# Classifying one node


def test_supported_fabric_passes_without_claiming_transport_use(fabric):
    root = fabric(NANO4_HCAS)
    report = interconnect.probe(
        root, environ={"NCCL_IB_HCA": "mlx5", "PATH": "/bin"}, verbs=_verbs("mlx5_0", "mlx5_1")
    )
    assert report["status"] == interconnect.PASS
    assert "3 active port(s) (InfiniBand 2, RoCE/Ethernet 1)" in report["reason"]
    assert "transport use is not checked" in report["reason"]
    assert report["devices"] == ["rdma_cm", "uverbs0", "uverbs1", "uverbs2"]
    assert report["hcas"][0]["ports"] == [
        {"port": "1", "state": "ACTIVE", "link_layer": "InfiniBand", "rate": "400 Gb/sec (4X NDR)"}
    ]
    assert {"name": "ib0", "kind": "infiniband", "state": "up"} in report["interfaces"]
    assert report["nccl_env"] == {"NCCL_IB_HCA": "mlx5"}
    json.dumps(report)


def test_hcas_without_a_loadable_verbs_library_warn_of_tcp_fallback(fabric):
    report = interconnect.probe(fabric(NANO4_HCAS), environ={}, verbs=_no_verbs)
    assert report["status"] == interconnect.WARN
    assert "libibverbs does not load" in report["reason"]
    assert "fall back to TCP" in report["reason"]


def test_verbs_without_a_provider_warns(fabric):
    report = interconnect.probe(fabric(NANO4_HCAS), environ={}, verbs=_verbs())
    assert report["status"] == interconnect.WARN
    assert "lists no device" in report["reason"]


def test_no_rdma_device_is_unsupported(tmp_path):
    report = interconnect.probe(tmp_path, environ={}, verbs=_verbs("mlx5_0"))
    assert report["status"] == interconnect.UNSUPPORTED
    assert report["devices"] == [] and report["hcas"] == []


def test_missing_uverbs_devices_warn(fabric):
    report = interconnect.probe(fabric(NANO4_HCAS, uverbs=False), environ={}, verbs=_verbs("x"))
    assert report["status"] == interconnect.WARN
    assert "no uverbs device" in report["reason"]


def test_no_active_port_warns(fabric):
    root = fabric({"mlx5_0": ("1: DOWN", "InfiniBand")})
    report = interconnect.probe(root, environ={}, verbs=_verbs("mlx5_0"))
    assert report["status"] == interconnect.WARN
    assert "no IB/RoCE port is active" in report["reason"]


def test_unreadable_port_state_is_inconclusive(fabric):
    root = fabric({"mlx5_0": ("4: ACTIVE", "InfiniBand")})
    (root / "sys/class/infiniband/mlx5_0/ports/1/state").unlink()
    report = interconnect.probe(root, environ={}, verbs=_verbs("mlx5_0"))
    assert report["status"] == interconnect.INCONCLUSIVE


# Summarizing the nodes


def _node(job_dir: Path, node: int, status: str, reason: str = "because") -> None:
    directory = job_dir / interconnect.NODE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    report = {
        "hostname": f"node{node}",
        "status": status,
        "reason": reason,
        "devices": [],
        "hcas": [],
        "verbs": {"loaded": False, "devices": [], "error": None},
        "interfaces": [],
        "node_gpus": None,
        "nccl_env": {},
    }
    (directory / f"node-{node}.json").write_text(json.dumps(report))


def test_the_call_takes_its_worst_nodes_status(tmp_path):
    _node(tmp_path, 0, interconnect.PASS)
    _node(tmp_path, 1, interconnect.WARN, "verbs missing")
    assert interconnect.summarize(tmp_path, "warn", 2, 0) == 0
    report = json.loads((tmp_path / interconnect.REPORT_FILE).read_text())
    assert (report["status"], report["mode"]) == ("WARN", "warn")
    assert report["reason"] == "node 1 (node1): verbs missing"
    assert [node["status"] for node in report["nodes"]] == ["PASS", "WARN"]
    # Warn mode never touches the call's result.
    assert not (tmp_path / "output.pkl").exists()


def test_a_node_that_did_not_report_in_time_is_inconclusive(tmp_path):
    _node(tmp_path, 0, interconnect.PASS)
    assert interconnect.summarize(tmp_path, "warn", 2, 124) == 0
    report = json.loads((tmp_path / interconnect.REPORT_FILE).read_text())
    assert report["status"] == interconnect.INCONCLUSIVE
    assert report["reason"] == "node(s) 1 of 2 did not report within the preflight time limit"


def test_an_invalid_node_report_counts_as_missing(tmp_path):
    _node(tmp_path, 0, interconnect.PASS)
    (tmp_path / interconnect.NODE_DIR / "node-0.json").write_text('{"status": "GREAT"}')
    assert interconnect.summarize(tmp_path, "warn", 1, 1) == 0
    report = json.loads((tmp_path / interconnect.REPORT_FILE).read_text())
    assert report["reason"] == "node(s) 0 of 1 did not report (probe step exit status 1)"


def test_fail_mode_publishes_a_classified_refusal(tmp_path):
    _node(tmp_path, 0, interconnect.UNSUPPORTED, "no RDMA device")
    assert interconnect.summarize(tmp_path, "fail", 1, 0) == interconnect.REFUSED_EXIT
    record = json.loads((tmp_path / outcome.OUTCOME_FILE).read_text())
    assert (record["status"], record["error_type"]) == ("raised", PREFLIGHT_ERROR)
    error = cloudpickle.loads((tmp_path / "output.pkl").read_bytes())
    assert "Interconnect preflight UNSUPPORTED: node 0 (node0): no RDMA device" in error["message"]


def test_fail_mode_starts_a_passing_call(tmp_path):
    _node(tmp_path, 0, interconnect.PASS)
    assert interconnect.summarize(tmp_path, "fail", 1, 0) == 0
    assert not (tmp_path / outcome.OUTCOME_FILE).exists()


# Configuration


def _settings(**extra):
    return {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "hpc",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/nest",
        **extra,
    }


def test_preflight_defaults_to_warn_within_a_minute():
    config = load_controller_config(_settings())
    assert config.provider is not None
    shape = config.provider.shape
    assert (shape.interconnect_preflight, shape.interconnect_preflight_timeout) == ("warn", 60)
    assert shape == JobShapePolicy()


def test_preflight_is_an_operator_setting():
    config = load_controller_config(
        _settings(
            NEST_SLURM_INTERCONNECT_PREFLIGHT="FAIL",
            NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT="120",
        )
    )
    assert config.provider is not None
    assert config.provider.shape.interconnect_preflight == "fail"
    assert config.provider.shape.interconnect_preflight_timeout == 120
    assert config.provider.shape.summary()["interconnect_preflight"] == "fail"


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"NEST_SLURM_INTERCONNECT_PREFLIGHT": "strict"}, "must be one of off, warn, fail"),
        ({"NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT": "0"}, "PREFLIGHT_TIMEOUT"),
        ({"NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT": "601"}, "at most 600 seconds"),
        ({"NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT": "1m"}, "PREFLIGHT_TIMEOUT"),
    ],
)
def test_invalid_preflight_settings_are_refused(settings, message):
    with pytest.raises(ConfigError) as caught:
        load_controller_config(_settings(**settings))
    assert message in str(caught.value)


# End to end through the Controller and worker script


@pytest.fixture
def hpc(tmp_path):
    return FakeHpc(tmp_path / "cluster")


@pytest.fixture
def start(monkeypatch, hpc):
    from contextlib import ExitStack

    with ExitStack() as stack:

        def run(**settings):
            # Distributed calls need the Platform's memory per GPU.
            merged = {"NEST_SLURM_MEMORY_PER_GPU": "1G", **hpc.controller_settings(), **settings}
            _, stub, address = stack.enter_context(controller_at_free_port(**merged))
            monkeypatch.setenv("NEST_CONTROLLER_ADDRESS", address)
            return stub

        yield run


def _worker(hpc) -> dict:
    [job] = [call for call in hpc.calls("sbatch") if call["script"] == WORKER_SCRIPT]
    return job


def _report(hpc, job) -> dict:
    return json.loads((hpc.base / "jobs" / job["args"][0] / interconnect.REPORT_FILE).read_text())


def _train_call():
    """A two-node, two-GPU call; defined per test so cloudpickle sends it by value."""

    @nest.remote(gpu=2, nodes=2)
    def train():
        import os

        return os.environ["WORLD_SIZE"]

    return train


def test_a_supported_fabric_passes_and_the_ranks_run(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0", "mlx5_1", "mlx5_3"])
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    assert _train_call().remote() == "4"
    job = _worker(hpc)
    assert job["args"][7:] == ["distributed", "fail", "60"]
    report = _report(hpc, job)
    assert report["status"] == interconnect.PASS
    assert [node["node"] for node in report["nodes"]] == [0, 1]
    assert report["nodes"][0]["verbs"]["devices"] == ["mlx5_0", "mlx5_1", "mlx5_3"]
    output = hpc.job_output(job["job_id"])
    assert "Interconnect preflight status=PASS mode=fail nodes=2" in output
    assert "Interconnect node=1 host=" in output
    # The probe ran once per node, before the ranks.
    probe, ranks = hpc.calls("srun")
    assert "--ntasks-per-node=1" in probe["flags"] and "--ntasks=2" in probe["flags"]
    assert "--kill-on-bad-exit=1" in ranks["flags"]


def test_a_missing_verbs_provider_warns_and_the_call_still_runs(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=[])
    start()
    assert _train_call().remote() == "4"
    job = _worker(hpc)
    report = _report(hpc, job)
    assert report["status"] == interconnect.WARN
    assert "fall back to TCP sockets" in report["reason"]
    assert "Interconnect preflight status=WARN mode=warn" in hpc.job_output(job["job_id"])


def test_fail_mode_refuses_a_node_without_rdma_devices_before_any_rank(start, hpc):
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    with pytest.raises(RemoteExecutionError) as caught:
        _train_call().remote()
    assert caught.value.remote_type == PREFLIGHT_ERROR
    assert "Interconnect preflight UNSUPPORTED" in caught.value.remote_message
    job = _worker(hpc)
    assert _report(hpc, job)["status"] == interconnect.UNSUPPORTED
    # Only the probe step ran; no rank started, and the job itself completed.
    [probe] = hpc.calls("srun")
    assert "--ntasks-per-node=1" in probe["flags"]
    assert not (hpc.base / "jobs" / job["args"][0] / "ranks").exists()
    assert "no rank was started" in hpc.job_output(job["job_id"])
    assert hpc.job_state(job["job_id"]) == "COMPLETED"


def test_a_probe_that_runs_out_of_time_is_inconclusive(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0"], verbs_hang=True)
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT="2")
    assert _train_call().remote() == "4"
    report = _report(hpc, _worker(hpc))
    assert report["status"] == interconnect.INCONCLUSIVE
    assert "did not report within the preflight time limit" in report["reason"]
    # The time limit ended the probe step and its tasks, as srun does when signalled.
    assert hpc.calls("srun-terminated")


def test_a_probe_timeout_refuses_the_call_in_fail_mode(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0"], verbs_hang=True)
    start(
        NEST_SLURM_INTERCONNECT_PREFLIGHT="fail",
        NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT="2",
    )
    with pytest.raises(RemoteExecutionError) as caught:
        _train_call().remote()
    assert caught.value.remote_type == PREFLIGHT_ERROR
    assert "INCONCLUSIVE" in caught.value.remote_message


def test_a_single_process_call_records_skipped(start, hpc):
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")

    @nest.remote(gpu=1)
    def single():
        return "ok"

    assert single.remote() == "ok"
    job = _worker(hpc)
    assert _report(hpc, job) == {
        "nest_interconnect": 1,
        "status": "SKIPPED",
        "reason": "single-process call",
    }
    assert hpc.calls("srun") == []


def test_a_cpu_only_distributed_call_records_skipped(start, hpc):
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")

    @nest.remote(nodes=2, cpu=1)
    def cpu_only():
        return "ok"

    assert cpu_only.remote() == "ok"
    report = _report(hpc, _worker(hpc))
    assert (report["status"], report["reason"]) == ("SKIPPED", "CPU-only call")
    assert len(hpc.calls("srun")) == 1  # the ranks only


def test_off_records_skipped_and_runs_no_probe(start, hpc):
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="off")
    assert _train_call().remote() == "4"
    job = _worker(hpc)
    assert job["args"][7:] == ["distributed", "off", "60"]
    report = _report(hpc, job)
    assert (report["status"], report["reason"]) == ("SKIPPED", "disabled by the Platform")
    assert len(hpc.calls("srun")) == 1


def test_fail_mode_refuses_a_script_without_the_preflight_before_staging(start, hpc):
    script = hpc.base / "project" / "scripts" / "worker.sbatch"
    script.write_text(script.read_text().replace("# nest-worker-interconnect-preflight: 1\n", ""))
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    with pytest.raises(WorkerProtocolError) as caught:
        _train_call().remote()
    assert cast(grpc.Call, caught.value).code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "interconnect preflight" in str(caught.value)
    assert hpc.calls("sbatch") == []
    assert list((hpc.base / "jobs").iterdir()) == []
