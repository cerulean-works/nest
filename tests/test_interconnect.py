"""Interconnect preflight of distributed calls (F05).

Unit tests classify node reports read from a fake root; end-to-end tests drive the
SDK through a real Controller and `FakeHpc`, so `scripts/worker.sbatch` runs its
per-node probe step and summary unchanged.
"""

import hashlib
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
from nest.errors import RemoteExecutionError, SlurmJobError, WorkerProtocolError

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
        root,
        environ={"NCCL_IB_HCA": "CANARY_NCCL_VALUE", "PATH": "/bin"},
        verbs=_verbs("mlx5_0", "mlx5_1"),
    )
    assert report["status"] == interconnect.PASS
    assert "3 active port(s) (InfiniBand 2, RoCE/Ethernet 1)" in report["reason"]
    assert "transport use is not checked" in report["reason"]
    assert report["devices"] == ["rdma_cm", "uverbs0", "uverbs1", "uverbs2"]
    assert report["hcas"][0]["ports"] == [
        {"port": "1", "state": "ACTIVE", "link_layer": "InfiniBand", "rate": "400 Gb/sec (4X NDR)"}
    ]
    assert "hostname" not in report
    assert "interfaces" not in report
    assert report["nccl_env"] == ["NCCL_IB_HCA"]
    assert "CANARY_NCCL_VALUE" not in json.dumps(report)  # names only, never values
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


def _node(
    job_dir: Path, node: int, status: str, reason: str = "because", reason_code: str | None = None
) -> None:
    directory = job_dir / interconnect.NODE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    report = {
        "status": status,
        "reason": reason,
        "devices": [],
        "hcas": [],
        "verbs": {"loaded": False, "devices": [], "error": None},
        "node_gpus": None,
        "nccl_env": [],
    }
    if reason_code is not None:
        report["reason_code"] = reason_code
    (directory / f"node-{node}.json").write_text(json.dumps(report))


def test_the_call_takes_its_worst_nodes_status(tmp_path):
    _node(tmp_path, 0, interconnect.PASS)
    _node(tmp_path, 1, interconnect.WARN, "verbs missing")
    assert interconnect.summarize(tmp_path, "warn", 2, 0) == 0
    report = json.loads((tmp_path / interconnect.REPORT_FILE).read_text())
    assert (report["status"], report["mode"]) == ("WARN", "warn")
    assert report["reason"] == "node 1: verbs missing"
    assert [node["status"] for node in report["nodes"]] == ["PASS", "WARN"]
    # Warn mode never touches the call's result.
    assert not (tmp_path / "output.pkl").exists()


@pytest.mark.parametrize(
    "codes",
    [
        ("all_passed", "gpu_scope_unattributed"),
        ("gpu_scope_unattributed", "all_passed"),
    ],
)
def test_a_passing_call_reports_gpu_scope_unattributed_whatever_the_node_order(tmp_path, codes):
    for node, code in enumerate(codes):
        _node(
            tmp_path,
            node,
            interconnect.PASS,
            interconnect.REASON_PHRASES[code],
            reason_code=code,
        )
    assert interconnect.summarize(tmp_path, "warn", 2, 0) == 0
    report = json.loads((tmp_path / interconnect.REPORT_FILE).read_text())
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    [scope] = [node for node in report["nodes"] if node["reason_code"] == "gpu_scope_unattributed"]
    assert report["reason"] == f"node {scope['node']}: {scope['reason']}"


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


@pytest.mark.parametrize(
    "damage",
    [
        lambda report: report["verbs"].pop("loaded"),
        lambda report: report.update(hcas=[{"name": "mlx5_0"}]),
        lambda report: report.update(devices="uverbs0"),
        lambda report: report.pop("node_gpus"),
        lambda report: report.update(node_gpus="8"),
        lambda report: report.update(
            hcas=[{"name": "mlx5_0", "ports": [{"state": "ACTIVE", "link_layer": "InfiniBand"}]}]
        ),
    ],
)
def test_a_malformed_node_report_is_inconclusive_not_an_error(tmp_path, damage):
    _node(tmp_path, 0, interconnect.PASS)
    path = tmp_path / interconnect.NODE_DIR / "node-0.json"
    report = json.loads(path.read_text())
    damage(report)
    path.write_text(json.dumps(report))
    assert interconnect.summarize(tmp_path, "warn", 1, 0) == 0
    summary = json.loads((tmp_path / interconnect.REPORT_FILE).read_text())
    assert summary["status"] == interconnect.INCONCLUSIVE


def test_the_summary_records_its_provenance(tmp_path):
    _node(tmp_path, 0, interconnect.PASS)
    provenance = {
        "platform_id": "nano4",
        "slurm_job_id": "978471",
        "image_sha256": "ab" * 32,
        "started_at": "2026-01-02T03:04:05+00:00",
        "absent": "",
    }
    assert interconnect.summarize(tmp_path, "warn", 1, 0, provenance) == 0
    summary = json.loads((tmp_path / interconnect.REPORT_FILE).read_text())
    for key, value in provenance.items():
        assert summary.get(key) == (value or None)
    assert summary["finished_at"] >= summary["started_at"]


# Communication libraries


def test_libraries_report_what_the_loader_resolved(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    (lib / "libibverbs").mkdir(parents=True)
    (lib / "libibverbs" / "libmlx5-rdmav34.so").write_text("")
    (lib / "libibverbs.so.1.14.50.0").write_text("")
    maps = tmp_path / "maps"
    maps.write_text(
        "7f00-7f01 r--p 00000000 00:00 0\n"
        f"7f01-7f02 r-xp 00000000 08:01 42                         {lib}/libibverbs.so.1.14.50.0\n"
        "7f02-7f03 rw-p 00000000 00:00 0                          [heap]\n"
    )

    class Nccl:
        def ncclGetVersion(self, out):
            out._obj.value = 22105
            return 0

    def cdll(name):
        if name == "libibverbs.so.1":
            return object()
        if name == "libnccl.so.2":
            return Nccl()
        raise OSError(f"{name}: cannot open shared object file")

    monkeypatch.setattr(interconnect.ctypes, "CDLL", cdll)
    libraries = interconnect.load_libraries(maps)
    assert libraries["libibverbs.so.1"] == {
        "loaded": True,
        "path": str(lib / "libibverbs.so.1.14.50.0"),
        "error": None,
        "providers": ["libmlx5-rdmav34.so"],
    }
    assert libraries["libnccl.so.2"]["version"] == "2.21.5"
    assert libraries["libnccl.so.2"]["path"] is None
    assert libraries["libucp.so.0"]["loaded"] is False
    assert "cannot open" in libraries["libmpi.so.40"]["error"]


def test_fail_mode_publishes_a_classified_refusal(tmp_path):
    _node(tmp_path, 0, interconnect.UNSUPPORTED, "CANARY_REASON from node 0")
    path = tmp_path / interconnect.NODE_DIR / "node-0.json"
    raw = json.loads(path.read_text())
    raw.update(
        {
            "image": "/CANARY-IMAGE/secret/runtime.sif",
            "hostname": "CANARY-HOST",
            "interfaces": ["CANARY-IFACE"],
            "nvlink": {"readable": True, "topology": ["CANARY-TOPOLOGY"]},
            "nccl_env": {"NCCL_DEBUG": "CANARY-NCCL-VALUE"},
        }
    )
    path.write_text(json.dumps(raw))
    assert interconnect.summarize(tmp_path, "fail", 1, 0) == interconnect.REFUSED_EXIT
    record = json.loads((tmp_path / outcome.OUTCOME_FILE).read_text())
    assert (record["status"], record["error_type"]) == ("raised", PREFLIGHT_ERROR)
    error = cloudpickle.loads((tmp_path / "output.pkl").read_bytes())
    assert error["message"].startswith(
        "Interconnect preflight UNSUPPORTED on node 0: "
        "a required interconnect capability is unavailable."
    )
    assert "CANARY" not in error["message"]
    assert "node0" not in error["message"]
    sanitized = interconnect.parse_report((tmp_path / interconnect.REPORT_FILE).read_bytes())
    assert sanitized["reason"] == "a required interconnect capability is unavailable"
    assert "CANARY" not in json.dumps(sanitized)
    assert sanitized["nodes"][0]["nccl_env"] == ["NCCL_DEBUG"]


def test_fail_mode_refusal_for_missing_nodes_names_their_numbers(tmp_path):
    _node(tmp_path, 1, interconnect.PASS)
    assert interconnect.summarize(tmp_path, "fail", 2, 124) == interconnect.REFUSED_EXIT
    error = cloudpickle.loads((tmp_path / "output.pkl").read_bytes())
    assert error["message"].startswith(
        "Interconnect preflight INCONCLUSIVE on node 0: "
        "one or more nodes did not report within the preflight time limit."
    )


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
    [job] = [
        call for call in hpc.calls("sbatch") if call["script"].endswith("scripts/worker.sbatch")
    ]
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
    assert job["args"][7:] == ["distributed", "fail", "60", "default", hpc.bundle_id]
    report = _report(hpc, job)
    assert report["status"] == interconnect.PASS
    assert [node["node"] for node in report["nodes"]] == [0, 1]
    assert report["nodes"][0]["verbs"]["devices"] == ["mlx5_0", "mlx5_1", "mlx5_3"]
    # Provenance: which Platform, job and image the report is about, and when.
    assert report["platform_id"] == "default"
    assert report["slurm_job_id"] == str(job["job_id"])
    assert "image" not in report
    assert report["image_sha256"] == hashlib.sha256(hpc.image.read_bytes()).hexdigest()
    assert report["started_at"] <= report["finished_at"]
    node = report["nodes"][0]
    assert report["started_at"] <= node["started_at"] <= node["finished_at"]
    assert set(node["libraries"]) == set(interconnect.LIBRARIES)
    verbs = node["libraries"]["libibverbs.so.1"]
    assert verbs["loaded"] and verbs["path"].startswith(str(hpc.rdma_libs))
    output = hpc.job_output(job["job_id"])
    assert "Interconnect preflight status=PASS mode=fail nodes=2" in output
    assert "Interconnect node=1 status=" in output
    assert "host=" not in output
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
    # The summary after the probe gets as long, and must start Python in it.
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT="5")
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
        NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT="5",  # Also the limit of the summary, which must succeed.
    )
    with pytest.raises(RemoteExecutionError) as caught:
        _train_call().remote()
    assert caught.value.remote_type == PREFLIGHT_ERROR
    assert "INCONCLUSIVE" in caught.value.remote_message


def test_a_single_process_gpu_call_runs_the_preflight_before_the_function(start, hpc):
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    marker = hpc.state / "function-started"

    @nest.remote(gpu=1)
    def single():
        from pathlib import Path

        Path(marker).write_text("yes")
        return "ok"

    assert single.remote() == "ok"
    assert marker.read_text() == "yes"
    job = _worker(hpc)
    assert job["args"][7:] == ["", "fail", "60", "default", hpc.bundle_id]
    report = _report(hpc, job)
    assert report["status"] == interconnect.PASS
    assert report["mode"] == "fail"
    assert report["node_count"] == 1
    [node] = report["nodes"]
    assert node["node"] == 0
    assert node["status"] == interconnect.PASS
    assert node["gpu"]["count"] == 1
    assert node["gpu"]["models"] == ["NVIDIA H100 80GB HBM3"]
    assert node["gpu"]["driver"] == "570.86.15"
    assert node["gpu"]["cuda"] == "13.2"
    assert node["ecc"] == {
        "readable": True,
        "uncorrected": 0,
        "corrected": 0,
        "error": None,
    }
    assert node["xid"]["readable"] and node["xid"]["errors"] == 0
    assert node["nvlink"]["readable"] and node["nvlink"]["active"] == 1
    assert node["peermem"]["readable"] and node["peermem"]["loaded"]
    assert node["checks"]["gpu_visibility"] == interconnect.PASS
    assert node["checks"]["ecc"] == interconnect.PASS
    assert hpc.calls("srun") == []
    output = hpc.job_output(job["job_id"])
    assert output.index("Interconnect preflight mode=fail") < output.index(
        "Worker execution started"
    )


def test_fail_mode_refuses_a_single_process_gpu_call_before_the_function(start, hpc):
    hpc.gpu_diagnostics(ecc_uncorrected=1)
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    marker = hpc.state / "function-started"

    @nest.remote(gpu=1)
    def single():
        from pathlib import Path

        Path(marker).write_text("yes")
        return "ok"

    with pytest.raises(RemoteExecutionError) as caught:
        single.remote()
    assert caught.value.remote_type == PREFLIGHT_ERROR
    assert "Interconnect preflight WARN" in caught.value.remote_message
    assert "uncorrected ECC error" in caught.value.remote_message
    assert not marker.exists()
    job = _worker(hpc)
    report = _report(hpc, job)
    assert (report["status"], report["reason_code"]) == (interconnect.WARN, "ecc_uncorrected")
    assert report["nodes"][0]["ecc"]["uncorrected"] == 1
    assert report["nodes"][0]["checks"]["ecc"] == interconnect.WARN
    assert "no function was started" in hpc.job_output(job["job_id"])
    assert hpc.calls("srun") == []
    assert hpc.job_state(job["job_id"]) == "COMPLETED"


def test_a_single_node_gpu_call_is_checked_and_passes_in_fail_mode(start, hpc):
    hpc.gpu_diagnostics(gpu_count=2)
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")

    @nest.remote(gpu=2, nodes=1)
    def train():
        import os

        return os.environ["WORLD_SIZE"]

    assert train.remote() == "2"
    job = _worker(hpc)
    assert job["args"][7:] == ["distributed", "fail", "60", "default", hpc.bundle_id]
    report = _report(hpc, job)
    assert (report["status"], report["reason_code"]) == (interconnect.PASS, "all_passed")
    assert report["node_count"] == 1
    assert [node["node"] for node in report["nodes"]] == [0]
    assert report["nodes"][0]["gpu"]["count"] == 2
    assert report["nodes"][0]["gpu"]["models"] == ["NVIDIA H100 80GB HBM3"]
    # The probe runs directly on the batch node; srun starts only the ranks.
    assert len(hpc.calls("srun")) == 1


def test_fail_mode_refuses_a_single_node_gpu_call_before_any_rank(start, hpc):
    hpc.gpu_diagnostics(gpu_count=2, ecc_uncorrected=1)
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")

    @nest.remote(gpu=2, nodes=1)
    def train():
        import os

        return os.environ["WORLD_SIZE"]

    with pytest.raises(RemoteExecutionError) as caught:
        train.remote()
    assert caught.value.remote_type == PREFLIGHT_ERROR
    assert "Interconnect preflight WARN" in caught.value.remote_message
    assert "uncorrected ECC errors are reported" in caught.value.remote_message
    job = _worker(hpc)
    report = _report(hpc, job)
    assert (report["status"], report["reason_code"]) == (interconnect.WARN, "ecc_uncorrected")
    assert report["nodes"][0]["ecc"]["uncorrected"] > 0
    assert hpc.calls("srun") == []
    assert not (hpc.base / "jobs" / job["args"][0] / "ranks").exists()
    assert "no rank was started" in hpc.job_output(job["job_id"])
    assert hpc.job_state(job["job_id"]) == "COMPLETED"


def test_a_single_node_gpu_warning_proceeds_in_warn_mode(start, hpc):
    hpc.gpu_diagnostics(gpu_count=2, ecc_uncorrected=1)
    start()

    @nest.remote(gpu=2, nodes=1)
    def train():
        import os

        return os.environ["WORLD_SIZE"]

    assert train.remote() == "2"
    job = _worker(hpc)
    report = _report(hpc, job)
    assert (report["status"], report["reason_code"]) == (interconnect.WARN, "ecc_uncorrected")
    assert len(hpc.calls("srun")) == 1
    output = hpc.job_output(job["job_id"])
    assert "Interconnect preflight status=WARN mode=warn nodes=1" in output
    assert "Worker execution started" in output


def test_fail_mode_runs_a_one_gpu_call_when_only_inapplicable_checks_warn(start, hpc):
    hpc.gpu_diagnostics(
        peermem=False,
        xid_lines=["[100.000000] NVRM: Xid (PCI:0000:01:00): 48, node XID"],
        nvlink_links=18,
        nvlink_active=0,
    )
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    marker = hpc.state / "function-started"

    @nest.remote(gpu=1)
    def single():
        from pathlib import Path

        Path(marker).write_text("yes")
        return "ok"

    assert single.remote() == "ok"
    assert marker.read_text() == "yes"
    job = _worker(hpc)
    report = _report(hpc, job)
    assert (report["status"], report["reason_code"]) == (interconnect.PASS, "all_passed")
    [node] = report["nodes"]
    assert node["checks"]["peermem"] == interconnect.WARN
    # XID errors are always information only, even on this job's own GPU.
    assert node["checks"]["xid"] == interconnect.WARN
    assert node["checks"]["nvlink"] == interconnect.WARN
    assert node["peermem"]["loaded"] is False
    assert node["xid"]["errors"] == 1
    assert node["xid"]["codes"] == [48]
    assert node["nvlink"]["active"] == 0


def test_fail_mode_runs_a_one_gpu_call_with_an_xid_on_its_own_gpu(start, hpc):
    hpc.gpu_diagnostics(xid_lines=["[20000.000000] NVRM: Xid (PCI:0000:01:00): 79, recent XID"])
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    marker = hpc.state / "function-started"

    @nest.remote(gpu=1)
    def single():
        from pathlib import Path

        Path(marker).write_text("yes")
        return "ok"

    assert single.remote() == "ok"
    assert marker.read_text() == "yes"
    report = _report(hpc, _worker(hpc))
    assert (report["status"], report["reason_code"]) == (interconnect.PASS, "all_passed")
    [node] = report["nodes"]
    assert node["checks"]["xid"] == interconnect.WARN
    assert node["xid"]["errors"] == 1
    assert node["xid"]["codes"] == [79]


@pytest.mark.parametrize("mode", ["warn", "fail"])
@pytest.mark.parametrize("fault", ["ecc", "nvlink", "xid"])
def test_another_gpu_fault_on_a_shared_node_is_information_only(start, hpc, mode, fault):
    if fault == "ecc":
        hpc.gpu_diagnostics(gpu_count=2, ecc_uncorrected=[0, 1])
    elif fault == "nvlink":
        hpc.gpu_diagnostics(gpu_count=2, nvlink_links=4, nvlink_active=[4, 0])
    else:
        hpc.gpu_diagnostics(
            gpu_count=2,
            xid_lines=["[12345.000000] NVRM: Xid (PCI:0000:02:00): 79, other GPU"],
        )
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT=mode)
    marker = hpc.state / "function-started"

    @nest.remote(gpu=1)
    def single():
        from pathlib import Path

        Path(marker).write_text("yes")
        return "ok"

    assert single.remote() == "ok"
    assert marker.read_text() == "yes"
    job = _worker(hpc)
    report = _report(hpc, job)
    # The node lists two GPUs and the job holds GPU 0 only, so the checks cannot
    # tell the job's GPU from the other one and never turn the call into a WARN.
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    [node] = report["nodes"]
    assert node["status"] == interconnect.PASS
    assert node["gpu"]["requested"] == 1
    assert node["gpu"]["visible"] == ["0"]
    if fault == "ecc":
        assert node["checks"]["ecc"] == interconnect.WARN
        assert node["ecc"]["uncorrected"] == 1
    elif fault == "nvlink":
        assert node["checks"]["nvlink"] == interconnect.WARN
        assert node["nvlink"]["links"] == 8 and node["nvlink"]["active"] == 4
    else:
        assert node["checks"]["xid"] == interconnect.WARN
        assert node["xid"]["errors"] == 1
        assert node["xid"]["codes"] == [79]
    assert f"Interconnect preflight status=PASS mode={mode} nodes=1" in hpc.job_output(
        job["job_id"]
    )


@pytest.mark.parametrize("mode", ["warn", "fail"])
def test_ecc_on_a_node_listing_only_the_jobs_gpu_counts(start, hpc, mode):
    hpc.gpu_diagnostics(gpu_count=1, ecc_uncorrected=1)
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT=mode)
    marker = hpc.state / "function-started"

    @nest.remote(gpu=1)
    def single():
        from pathlib import Path

        Path(marker).write_text("yes")
        return "ok"

    if mode == "fail":
        with pytest.raises(RemoteExecutionError) as caught:
            single.remote()
        assert caught.value.remote_type == PREFLIGHT_ERROR
        assert "uncorrected ECC error" in caught.value.remote_message
        assert not marker.exists()
    else:
        assert single.remote() == "ok"
        assert marker.read_text() == "yes"
    job = _worker(hpc)
    report = _report(hpc, job)
    assert (report["status"], report["reason_code"]) == (interconnect.WARN, "ecc_uncorrected")
    [node] = report["nodes"]
    assert node["status"] == interconnect.WARN
    assert node["checks"]["ecc"] == interconnect.WARN
    assert node["ecc"]["uncorrected"] == 1


@pytest.mark.parametrize("mode", ["warn", "fail"])
def test_mig_makes_ecc_and_nvlink_information_only(start, hpc, mode):
    hpc.gpu_diagnostics(
        gpu_count=1,
        mig_mode=True,
        ecc_uncorrected=1,
        nvlink_links=4,
        nvlink_active=0,
    )
    hpc.gpu_environment(CUDA_VISIBLE_DEVICES="MIG-11111111-1111-2222-3333-444444444444")
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT=mode)
    marker = hpc.state / "function-started"

    @nest.remote(gpu=1)
    def single():
        from pathlib import Path

        Path(marker).write_text("yes")
        return "ok"

    assert single.remote() == "ok"
    assert marker.read_text() == "yes"
    job = _worker(hpc)
    report = _report(hpc, job)
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    [node] = report["nodes"]
    assert node["status"] == interconnect.PASS
    assert node["gpu"]["visible"] == ["MIG-11111111-1111-2222-3333-444444444444"]
    assert node["checks"]["ecc"] == interconnect.WARN
    assert node["checks"]["nvlink"] == interconnect.WARN
    assert node["ecc"]["uncorrected"] == 1
    assert node["nvlink"]["active"] == 0
    assert f"Interconnect preflight status=PASS mode={mode} nodes=1" in hpc.job_output(
        job["job_id"]
    )


def test_fail_mode_still_refuses_a_multi_node_call_without_peermem(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0", "mlx5_1", "mlx5_3"])
    hpc.gpu_diagnostics(peermem=False)
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    with pytest.raises(RemoteExecutionError) as caught:
        _train_call().remote()
    assert caught.value.remote_type == PREFLIGHT_ERROR
    assert "nvidia_peermem is not loaded" in caught.value.remote_message
    report = _report(hpc, _worker(hpc))
    assert (report["status"], report["reason_code"]) == (interconnect.WARN, "peermem_missing")


@pytest.mark.parametrize("shape", [{"gpu": 1}, {"gpu": 2, "nodes": 1}, {"gpu": 2, "nodes": 2}])
@pytest.mark.parametrize(
    "marker",
    [
        "# nest-worker-interconnect-preflight: 1\n",
        "# nest-worker-interconnect-preflight-all-gpu: 1\n",
    ],
)
def test_fail_mode_refuses_a_gpu_call_without_the_preflight_marker_before_staging(
    start, hpc, shape, marker
):
    hpc.use_legacy_checkout()
    script = hpc.base / "project" / "scripts" / "worker.sbatch"
    script.write_text(script.read_text().replace(marker, ""))
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")

    @nest.remote(**shape)
    def train():
        return "ok"

    with pytest.raises(WorkerProtocolError) as caught:
        train.remote()
    assert cast(grpc.Call, caught.value).code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "interconnect preflight" in str(caught.value)
    assert hpc.calls("sbatch") == []
    assert list((hpc.base / "jobs").iterdir()) == []


def test_a_cpu_only_call_is_not_refused_without_the_preflight_marker(start, hpc):
    hpc.use_legacy_checkout()
    script = hpc.base / "project" / "scripts" / "worker.sbatch"
    script.write_text(script.read_text().replace("# nest-worker-interconnect-preflight: 1\n", ""))
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")

    @nest.remote(nodes=2, cpu=1)
    def cpu_only():
        return "ok"

    assert cpu_only.remote() == "ok"
    report = _report(hpc, _worker(hpc))
    assert (report["status"], report["reason"]) == ("SKIPPED", "CPU-only call")


def test_a_summary_failure_in_warn_mode_still_runs_the_ranks(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0"])
    hpc.fail_interconnect_summary()
    start()
    assert _train_call().remote() == "4"
    output = hpc.job_output(_worker(hpc)["job_id"])
    assert "Interconnect preflight could not be summarized" in output
    assert "starting the ranks anyway" in output


def test_a_summary_failure_in_fail_mode_fails_the_job(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0"])
    hpc.fail_interconnect_summary()
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    with pytest.raises(SlurmJobError):
        _train_call().remote()
    job = _worker(hpc)
    assert hpc.job_state(job["job_id"]) == "FAILED"
    assert not (hpc.base / "jobs" / job["args"][0] / "ranks").exists()


def test_a_summary_timeout_in_warn_mode_is_bounded_and_still_runs_the_ranks(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0"])
    hpc.hang_interconnect_summary()
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT="2")
    assert _train_call().remote() == "4"
    job = _worker(hpc)
    output = hpc.job_output(job["job_id"])
    assert "Interconnect preflight could not be summarized" in output
    assert "starting the ranks anyway" in output
    assert not (hpc.base / "jobs" / job["args"][0] / interconnect.REPORT_FILE).exists()


def test_a_summary_timeout_in_fail_mode_refuses_the_call(start, hpc):
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0"])
    hpc.hang_interconnect_summary()
    start(
        NEST_SLURM_INTERCONNECT_PREFLIGHT="fail",
        NEST_SLURM_INTERCONNECT_PREFLIGHT_TIMEOUT="2",
    )
    with pytest.raises(SlurmJobError):
        _train_call().remote()
    job = _worker(hpc)
    assert hpc.job_state(job["job_id"]) == "FAILED"
    assert not (hpc.base / "jobs" / job["args"][0] / "ranks").exists()
    assert "Interconnect preflight could not be summarized" in hpc.job_output(job["job_id"])


def test_the_preflight_reuses_a_cached_image_digest(start, hpc):
    cache = hpc.base / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    stat = hpc.image.stat()
    stamp = f"{stat.st_size}:{int(stat.st_mtime)}:{stat.st_ino}"
    cached = "f" * 64
    (cache / "image-sha256").write_text(f"{stamp}\n{cached}\n")
    start()

    @nest.remote(gpu=1)
    def single():
        return "ok"

    assert single.remote() == "ok"
    job = _worker(hpc)
    assert _report(hpc, job)["image_sha256"] == cached
    summarize = [
        call
        for call in hpc.calls("apptainer")
        if "nest.interconnect summarize" in " ".join(call.get("argv", []))
    ]
    assert summarize
    assert "NEST_PREFLIGHT_IMAGE" not in summarize[-1]["env"]
    assert summarize[-1]["env"]["NEST_PREFLIGHT_IMAGE_SHA256"] == cached


def test_a_stale_cached_image_digest_is_recomputed(start, hpc):
    cache = hpc.base / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    cached = "e" * 64
    (cache / "image-sha256").write_text(f"0:0:0\n{cached}\n")
    hpc.image.write_bytes(hpc.image.read_bytes() + b"x")
    expected = hashlib.sha256(hpc.image.read_bytes()).hexdigest()
    start()

    @nest.remote(gpu=1)
    def single():
        return "ok"

    assert single.remote() == "ok"
    job = _worker(hpc)
    assert _report(hpc, job)["image_sha256"] == expected
    assert (cache / "image-sha256").read_text().splitlines()[1] == expected


def test_a_cpu_only_distributed_call_records_skipped(start, hpc):
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")

    @nest.remote(nodes=2, cpu=1)
    def cpu_only():
        return "ok"

    assert cpu_only.remote() == "ok"
    report = _report(hpc, _worker(hpc))
    assert (report["status"], report["reason"]) == ("SKIPPED", "CPU-only call")
    assert report["platform_id"] == "default"
    normalized = interconnect.parse_report(report)
    assert normalized["platform_id"] == "default"
    assert normalized["dropped_values"] == 0
    assert len(hpc.calls("srun")) == 1  # the ranks only


def test_a_single_process_cpu_only_call_records_skipped_without_dropped_values(start, hpc):
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")

    @nest.remote(cpu=1)
    def cpu_only():
        return "ok"

    assert cpu_only.remote() == "ok"
    report = _report(hpc, _worker(hpc))
    assert (report["status"], report["reason"]) == ("SKIPPED", "CPU-only call")
    assert "platform_id" not in report
    normalized = interconnect.parse_report(report)
    assert normalized["platform_id"] is None
    assert normalized["dropped_values"] == 0


def test_off_records_skipped_and_runs_no_probe(start, hpc):
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="off")
    assert _train_call().remote() == "4"
    job = _worker(hpc)
    assert job["args"][7:] == ["distributed", "off", "60", "default", hpc.bundle_id]
    report = _report(hpc, job)
    assert (report["status"], report["reason"]) == ("SKIPPED", "disabled by the Platform")
    assert len(hpc.calls("srun")) == 1


def test_fail_mode_refuses_a_script_without_the_preflight_before_staging(start, hpc):
    hpc.use_legacy_checkout()
    script = hpc.base / "project" / "scripts" / "worker.sbatch"
    script.write_text(script.read_text().replace("# nest-worker-interconnect-preflight: 1\n", ""))
    start(NEST_SLURM_INTERCONNECT_PREFLIGHT="fail")
    with pytest.raises(WorkerProtocolError) as caught:
        _train_call().remote()
    assert cast(grpc.Call, caught.value).code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "interconnect preflight" in str(caught.value)
    assert hpc.calls("sbatch") == []
    assert list((hpc.base / "jobs").iterdir()) == []
