"""Unit tests for the GPU interconnect probe, its classification and report validation."""

import copy
import json
import os
import shutil
import sys

import pytest
from fake_hpc import FakeHpc

from nest import interconnect

NANO4_HCAS = {
    "mlx5_0": ("4: ACTIVE", "InfiniBand"),
    "mlx5_1": ("4: ACTIVE", "Ethernet"),
    "mlx5_3": ("4: ACTIVE", "InfiniBand"),
}


def _verbs(*devices: str):
    return lambda: {"loaded": True, "devices": list(devices), "error": None}


@pytest.fixture
def gpu_node(tmp_path):
    """A fake node with clean GPU diagnostics and no high-speed network yet."""
    hpc = FakeHpc(tmp_path / "node", nvidia_driver=False)
    hpc.gpu_diagnostics()
    environ = {
        "PATH": f"{hpc.bin}{os.pathsep}{os.environ['PATH']}",
        "FAKE_HPC_STATE": str(hpc.state),
        "NEST_GPU_REQUESTED": "1",
        "CUDA_VISIBLE_DEVICES": "0",
        "NEST_INTERCONNECT_NODES": "1",
    }
    return hpc, hpc.state / "fabric", environ


def _cuda_info(
    environ,
    *,
    count=1,
    cuda="12.4",
    error=None,
    error_kind=None,
    names=None,
):
    raw = environ.get("CUDA_VISIBLE_DEVICES")
    visible = [part.strip() for part in raw.split(",") if part.strip()] if raw else []
    if names is None:
        names = ["NVIDIA H100 80GB HBM3"] if count else []
    return {
        "visible": visible if raw is not None else None,
        "expected": len(visible) if raw is not None else None,
        "count": count,
        "cuda": cuda,
        "names": list(names),
        "error": error,
        "error_kind": error_kind,
    }


def _probe(
    root, environ, *, nodes=None, cuda_options=None, verbs=None, libraries=None, **overrides
):
    environment = dict(environ)
    for key, value in overrides.items():
        if value is None:
            environment.pop(key, None)
        else:
            environment[key] = value
    cuda_info = _cuda_info(environment, **(cuda_options or {}))
    return interconnect.probe(
        root,
        environ=environment,
        verbs=verbs if verbs is not None else _verbs("mlx5_0", "mlx5_1", "mlx5_3"),
        libraries=libraries if libraries is not None else dict,
        cuda=lambda _environ: cuda_info,
        nodes=nodes,
    )


# Probing and classifying a GPU node


def test_clean_single_node_gpu_probe_passes_and_reads_every_check(gpu_node):
    _hpc, root, environ = gpu_node
    report = _probe(root, environ)
    assert report["status"] == interconnect.PASS
    assert report["reason_code"] == "all_passed"
    assert report["checks"] == {
        "gpu_visibility": interconnect.PASS,
        "gpu_details": interconnect.PASS,
        "ecc": interconnect.PASS,
        "xid": interconnect.PASS,
        "nvlink": interconnect.PASS,
        "peermem": interconnect.PASS,
        # The RDMA fabric is recorded for a single-node call but does not fail it.
        "fabric": interconnect.UNSUPPORTED,
    }
    assert report["gpu"]["requested"] == 1
    assert report["gpu"]["visible"] == ["0"]
    assert report["gpu"]["expected"] == 1
    assert report["gpu"]["count"] == 1
    assert report["gpu"]["models"] == ["NVIDIA H100 80GB HBM3"]
    assert report["gpu"]["driver"] == "570.86.15"
    assert report["gpu"]["cuda"] == "12.4"
    assert report["ecc"] == {
        "readable": True,
        "uncorrected": 0,
        "corrected": 0,
        "error": None,
    }
    assert report["xid"]["readable"] is True
    assert report["xid"]["errors"] == 0
    assert report["xid"]["source"] == "dmesg"
    assert report["nvlink"]["readable"] is True
    assert report["nvlink"]["links"] == 1
    assert report["nvlink"]["active"] == 1
    assert "topology" not in report["nvlink"]
    assert "hostname" not in report
    assert "interfaces" not in report
    assert report["nccl_env"] == []
    assert report["peermem"] == {
        "readable": True,
        "loaded": True,
        "source": "sysfs",
        "error": None,
    }
    assert "NVIDIA H100 80GB HBM3 visible through the CUDA driver" in report["reason"]
    assert "transport use is not observed" in report["reason"]


def test_probe_never_records_nccl_values_hostname_interfaces_or_topology(gpu_node, monkeypatch):
    _hpc, root, environ = gpu_node
    real = interconnect._run_command

    def run(argv, environment, timeout=interconnect._COMMAND_TIMEOUT):
        if argv == ["nvidia-smi", "topo", "-m"]:
            return "CANARY_TOPO line\n", None
        return real(argv, environment, timeout)

    monkeypatch.setattr(interconnect, "_run_command", run)
    report = _probe(root, environ, NCCL_DEBUG="CANARY_VALUE", NCCL_IB_DISABLE="CANARY_VALUE")
    assert report["nccl_env"] == ["NCCL_DEBUG", "NCCL_IB_DISABLE"]
    serialized = json.dumps(report)
    for canary in ("CANARY_VALUE", "CANARY_TOPO", "hostname", "interfaces", '"image"'):
        assert canary not in serialized
    assert "topology" not in report["nvlink"]


def test_multi_node_gpu_probe_passes_with_a_working_rdma_fabric(gpu_node):
    hpc, root, environ = gpu_node
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0", "mlx5_1", "mlx5_3"])
    report = _probe(root, environ, NEST_INTERCONNECT_NODES="2")
    assert report["status"] == interconnect.PASS
    assert report["reason_code"] == "all_passed"
    assert report["checks"]["fabric"] == interconnect.PASS
    assert "3 active port(s)" in report["reason"]


def test_multi_node_gpu_probe_without_rdma_stays_unsupported(gpu_node):
    _hpc, root, environ = gpu_node
    report = _probe(root, environ, NEST_INTERCONNECT_NODES="2")
    assert report["status"] == interconnect.UNSUPPORTED
    assert report["reason_code"] == "no_rdma"
    assert report["checks"]["gpu_visibility"] == interconnect.PASS
    assert report["checks"]["fabric"] == interconnect.UNSUPPORTED
    assert "no RDMA device" in report["reason"]


def test_multi_node_gpu_warning_reports_the_gpu_fault_when_fabric_passes(gpu_node):
    hpc, root, environ = gpu_node
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0", "mlx5_1", "mlx5_3"])
    hpc.gpu_diagnostics(ecc_uncorrected=3)
    report = _probe(root, environ, NEST_INTERCONNECT_NODES="2")
    assert report["status"] == interconnect.WARN
    assert report["reason_code"] == "ecc_uncorrected"
    assert report["checks"]["fabric"] == interconnect.PASS
    assert report["checks"]["ecc"] == interconnect.WARN
    assert "3 uncorrected ECC error(s)" in report["reason"]


def test_multi_node_gpu_keeps_the_worst_fabric_status(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(ecc_uncorrected=3)
    report = _probe(root, environ, NEST_INTERCONNECT_NODES="2")
    assert report["status"] == interconnect.UNSUPPORTED
    assert report["reason_code"] == "no_rdma"
    assert report["checks"]["fabric"] == interconnect.UNSUPPORTED
    assert report["checks"]["ecc"] == interconnect.WARN


def test_no_visible_gpu_is_unsupported_not_a_failure(gpu_node):
    _hpc, root, environ = gpu_node
    report = _probe(root, environ, CUDA_VISIBLE_DEVICES="", cuda_options={"count": 0})
    assert report["status"] == interconnect.UNSUPPORTED
    assert report["reason_code"] == "gpu_not_visible"
    assert report["checks"]["gpu_visibility"] == interconnect.UNSUPPORTED


def test_cuda_driver_missing_is_unsupported(gpu_node):
    _hpc, root, environ = gpu_node
    report = _probe(
        root,
        environ,
        cuda_options={
            "count": None,
            "cuda": None,
            "error": "libcuda.so.1 is not available",
            "error_kind": "missing",
        },
    )
    assert report["status"] == interconnect.UNSUPPORTED
    assert report["reason_code"] == "gpu_driver_missing"
    assert report["checks"]["gpu_visibility"] == interconnect.UNSUPPORTED


def test_cuda_driver_initialization_error_is_a_warning(gpu_node):
    _hpc, root, environ = gpu_node
    report = _probe(
        root,
        environ,
        cuda_options={
            "count": None,
            "error": "CUDA driver initialization failed: CUDA_ERROR_INVALID_VALUE (1)",
            "error_kind": "init",
        },
    )
    assert report["status"] == interconnect.WARN
    assert report["reason_code"] == "gpu_driver_error"
    assert report["checks"]["gpu_visibility"] == interconnect.WARN


def test_cuda_driver_seeing_no_devices_is_unsupported(gpu_node):
    _hpc, root, environ = gpu_node
    report = _probe(root, environ, cuda_options={"count": 0})
    assert report["status"] == interconnect.UNSUPPORTED
    assert report["reason_code"] == "gpu_not_visible"


@pytest.mark.parametrize(
    ("visible", "requested", "options", "count"),
    [
        ("0,1", "2", {"count": 1}, 1),
        ("0", "2", {"count": 1}, 1),
    ],
)
def test_gpu_count_mismatch_warns(gpu_node, visible, requested, options, count):
    _hpc, root, environ = gpu_node
    report = _probe(
        root,
        environ,
        CUDA_VISIBLE_DEVICES=visible,
        NEST_GPU_REQUESTED=requested,
        cuda_options=options,
    )
    assert report["status"] == interconnect.WARN
    assert report["reason_code"] == "gpu_count_mismatch"
    assert report["checks"]["gpu_visibility"] == interconnect.WARN
    assert report["gpu"]["count"] == count


def test_procfs_details_are_read_when_nvidia_smi_is_absent(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(nvidia_smi=False, dmesg=False)
    report = _probe(root, environ)
    assert report["checks"]["gpu_details"] == interconnect.PASS
    assert report["gpu"]["models"] == ["NVIDIA H100 80GB HBM3"]
    assert report["gpu"]["driver"] == "570.86.15"
    assert report["gpu"]["cuda"] == "12.4"
    # Optional commands failed; their checks are recorded as unsupported, never as
    # fabricated passes, and do not turn the call into a failure.
    assert report["checks"]["ecc"] == interconnect.UNSUPPORTED
    assert report["checks"]["xid"] == interconnect.UNSUPPORTED
    assert report["checks"]["nvlink"] == interconnect.UNSUPPORTED
    assert report["ecc"]["readable"] is False and report["ecc"]["uncorrected"] is None
    assert report["xid"]["readable"] is False and report["xid"]["errors"] is None
    assert report["nvlink"]["readable"] is False and report["nvlink"]["links"] is None
    assert report["status"] == interconnect.PASS


def test_partial_gpu_details_warn(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(nvidia_smi=False)
    report = _probe(root, environ, cuda_options={"cuda": None})
    assert report["status"] == interconnect.WARN
    assert report["reason_code"] == "gpu_details_partial"
    assert report["checks"]["gpu_details"] == interconnect.WARN
    assert "could not read: cuda" in report["reason"]


def test_unreadable_gpu_details_are_unsupported(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(nvidia_smi=False)
    shutil.rmtree(root / "proc/driver/nvidia")
    report = _probe(root, environ, cuda_options={"cuda": None})
    assert report["status"] == interconnect.UNSUPPORTED
    assert report["reason_code"] == "gpu_details_unreadable"
    assert report["checks"]["gpu_details"] == interconnect.UNSUPPORTED
    assert report["gpu"]["models"] == [] and report["gpu"]["driver"] is None


def test_when_cuda_lacks_a_version_nvidia_smi_supplies_it(gpu_node):
    _hpc, root, environ = gpu_node
    report = _probe(root, environ, cuda_options={"cuda": None})
    assert report["gpu"]["cuda"] == "13.2"
    assert report["checks"]["gpu_details"] == interconnect.PASS


def test_uncorrected_ecc_errors_warn_and_corrected_errors_alone_pass(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(ecc_uncorrected=2, ecc_corrected=5)
    report = _probe(root, environ)
    assert report["status"] == interconnect.WARN
    assert report["reason_code"] == "ecc_uncorrected"
    assert report["ecc"]["uncorrected"] == 2
    assert report["checks"]["ecc"] == interconnect.WARN

    hpc.gpu_diagnostics(ecc_uncorrected=0, ecc_corrected=5)
    report = _probe(root, environ)
    assert report["status"] == interconnect.PASS
    assert report["ecc"]["corrected"] == 5
    assert report["checks"]["ecc"] == interconnect.PASS


def test_xid_errors_are_recorded_but_informational(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(xid_codes=[48, 79])
    report = _probe(root, environ)
    assert report["status"] == interconnect.PASS
    assert report["reason_code"] == "all_passed"
    assert report["xid"]["errors"] == 2
    assert report["xid"]["codes"] == [48, 79]
    assert "job_errors" not in report["xid"]
    assert report["checks"]["xid"] == interconnect.WARN


def test_xid_lines_are_always_information_whatever_their_gpu_or_time(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(
        xid_lines=[
            "[100.000000] NVRM: Xid (PCI:0000:01:00): 48, old",
            "[2000.000000] NVRM: Xid (PCI:0000:02:00): 79, another GPU and recent",
        ]
    )
    (root / "proc/stat").write_text("btime 1700000000\n")
    report = _probe(root, environ)
    assert (report["status"], report["reason_code"]) == (interconnect.PASS, "all_passed")
    assert report["checks"]["xid"] == interconnect.WARN
    assert report["xid"]["errors"] == 2
    assert report["xid"]["codes"] == [48, 79]


def test_xid_falls_back_to_kern_log_when_dmesg_is_unreadable(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(dmesg=False)
    log = root / "var/log/kern.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "noise\n"
        "[1.0] NVRM: Xid (PCI:0000:01:00): 48, PID=1\n"
        "[2.0] NVRM: Xid (PCI:0000:01:00): 48, PID=2\n"
    )
    report = _probe(root, environ)
    assert report["xid"]["readable"] is True
    assert report["xid"]["source"] == "kern.log"
    assert report["xid"]["errors"] == 2
    assert report["xid"]["codes"] == [48]
    assert report["checks"]["xid"] == interconnect.WARN
    assert (report["status"], report["reason_code"]) == (interconnect.PASS, "all_passed")


def test_inactive_nvlink_links_warn_when_the_job_holds_the_node_gpus(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(gpu_count=2, nvlink_links=4, nvlink_active=2)
    report = _probe(
        root,
        environ,
        CUDA_VISIBLE_DEVICES="0,1",
        NEST_GPU_REQUESTED="2",
        cuda_options={"count": 2},
    )
    assert report["status"] == interconnect.WARN
    assert report["reason_code"] == "nvlink_inactive"
    assert report["nvlink"]["links"] == 8 and report["nvlink"]["active"] == 4
    assert report["checks"]["nvlink"] == interconnect.WARN


def test_ecc_is_information_only_when_the_node_lists_more_gpus_than_the_job_holds(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(gpu_count=2, ecc_uncorrected=[0, 1])
    report = _probe(root, environ)
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    assert report["ecc"]["uncorrected"] == 1
    assert report["checks"]["ecc"] == interconnect.WARN
    assert report["gpu_scope"]["own"] is False


def test_ecc_decides_when_the_node_lists_only_the_jobs_gpu(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(gpu_count=1, ecc_uncorrected=1)
    report = _probe(root, environ)
    assert (report["status"], report["reason_code"]) == (interconnect.WARN, "ecc_uncorrected")
    assert report["checks"]["ecc"] == interconnect.WARN
    assert report["gpu_scope"]["own"] is True


def test_nvlink_is_information_only_when_the_node_lists_other_gpus(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(gpu_count=4, nvlink_links=4, nvlink_active=0)
    report = _probe(
        root,
        environ,
        CUDA_VISIBLE_DEVICES="0,1",
        NEST_GPU_REQUESTED="2",
        cuda_options={"count": 2},
    )
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    assert report["nvlink"]["links"] == 16 and report["nvlink"]["active"] == 0
    assert report["checks"]["nvlink"] == interconnect.WARN


def test_a_shared_node_reports_the_unattributed_scope_even_when_ecc_is_clean(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(gpu_count=2)
    report = _probe(root, environ)
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    assert report["ecc"]["uncorrected"] == 0
    assert report["checks"]["ecc"] == interconnect.PASS


def test_mig_mode_makes_ecc_and_nvlink_information_only(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(
        gpu_count=1, mig_mode=True, ecc_uncorrected=1, nvlink_links=4, nvlink_active=0
    )
    report = _probe(root, environ)
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    assert report["ecc"]["uncorrected"] == 1
    assert report["checks"]["ecc"] == interconnect.WARN
    assert report["checks"]["nvlink"] == interconnect.WARN
    assert report["gpu_scope"]["mig"] is True


@pytest.mark.parametrize("mig_query", ["fail", "empty"])
def test_unreadable_mig_query_makes_ecc_information_only(gpu_node, mig_query):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(gpu_count=1, ecc_uncorrected=1, mig_query=mig_query)
    report = _probe(root, environ)
    assert report["gpu_scope"]["own"] is False
    assert report["gpu_scope"]["mig"] is None
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    assert report["ecc"]["uncorrected"] == 1
    assert report["checks"]["ecc"] == interconnect.WARN


def test_a_mig_device_id_with_mig_mode_disabled_makes_ecc_information_only(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(gpu_count=1, ecc_uncorrected=1, mig_mode=False)
    report = _probe(
        root,
        environ,
        CUDA_VISIBLE_DEVICES="MIG-11111111-1111-2222-3333-444444444444",
    )
    assert report["gpu_scope"]["own"] is False
    assert report["gpu_scope"]["mig"] is False
    assert (report["status"], report["reason_code"]) == (
        interconnect.PASS,
        "gpu_scope_unattributed",
    )
    assert report["ecc"]["uncorrected"] == 1
    assert report["checks"]["ecc"] == interconnect.WARN


def test_inactive_nvlink_is_informational_on_a_one_gpu_call(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(nvlink_links=4, nvlink_active=0)
    report = _probe(root, environ)
    assert report["status"] == interconnect.PASS
    assert report["reason_code"] == "all_passed"
    assert report["nvlink"]["links"] == 4 and report["nvlink"]["active"] == 0
    assert report["checks"]["nvlink"] == interconnect.WARN


def test_nvlink_topology_alone_is_unsupported_not_a_pass(gpu_node, monkeypatch):
    _hpc, root, environ = gpu_node
    real = interconnect._run_command

    def run(argv, environ, timeout=interconnect._COMMAND_TIMEOUT):
        if argv == ["nvidia-smi", "nvlink", "-s"]:
            return None, "nvidia-smi exited with status 1: nvlink is not supported"
        return real(argv, environ, timeout)

    monkeypatch.setattr(interconnect, "_run_command", run)
    report = _probe(root, environ)
    nvlink = report["nvlink"]
    assert nvlink["readable"] is True
    assert nvlink["links"] is None and nvlink["active"] is None
    assert "topology" not in nvlink
    assert report["checks"]["nvlink"] == interconnect.UNSUPPORTED
    assert report["status"] == interconnect.PASS


def test_missing_peermem_is_informational_on_a_single_node_call(gpu_node):
    hpc, root, environ = gpu_node
    hpc.gpu_diagnostics(peermem=False)
    report = _probe(root, environ)
    assert report["status"] == interconnect.PASS
    assert report["reason_code"] == "all_passed"
    assert report["peermem"]["loaded"] is False
    assert report["checks"]["peermem"] == interconnect.WARN


def test_missing_peermem_warns_on_a_multi_node_call(gpu_node):
    hpc, root, environ = gpu_node
    hpc.fabric(NANO4_HCAS, verbs=["mlx5_0", "mlx5_1", "mlx5_3"])
    hpc.gpu_diagnostics(peermem=False)
    report = _probe(root, environ, NEST_INTERCONNECT_NODES="2")
    assert report["status"] == interconnect.WARN
    assert report["reason_code"] == "peermem_missing"
    assert report["peermem"]["loaded"] is False
    assert report["checks"]["peermem"] == interconnect.WARN


def test_peermem_falls_back_to_proc_modules(gpu_node):
    _hpc, root, environ = gpu_node
    shutil.rmtree(root / "sys/module")
    modules = root / "proc/modules"
    modules.parent.mkdir(parents=True, exist_ok=True)
    modules.write_text("nvidia_peermem 16384 0 - Live 0x0000000000000000\n")
    report = _probe(root, environ)
    assert report["peermem"]["readable"] is True
    assert report["peermem"]["source"] == "procfs"
    assert report["peermem"]["loaded"] is True
    assert report["checks"]["peermem"] == interconnect.PASS


def test_unreadable_peermem_state_is_unsupported(gpu_node):
    _hpc, root, environ = gpu_node
    shutil.rmtree(root / "sys/module")
    report = _probe(root, environ)
    assert report["peermem"]["readable"] is False
    assert report["peermem"]["loaded"] is None
    assert report["checks"]["peermem"] == interconnect.UNSUPPORTED
    assert report["status"] == interconnect.PASS


def test_run_command_absence_failure_and_timeout(tmp_path):
    stdout, error = interconnect._run_command(["nest-no-such-binary"], {"PATH": str(tmp_path)})
    assert stdout is None and error is not None and "is not available" in error
    stdout, error = interconnect._run_command(
        [sys.executable, "-c", "import sys; print('bad', file=sys.stderr); sys.exit(2)"],
        {"PATH": os.environ.get("PATH", "")},
    )
    assert stdout is None and error is not None and "status 2" in error and "bad" in error
    stdout, error = interconnect._run_command(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        {"PATH": os.environ.get("PATH", "")},
        timeout=0.05,
    )
    assert stdout is None and error is not None and "timed out" in error


# Report validation and normalization


def _summary_node(**updates):
    node = {
        "node": 0,
        "status": interconnect.PASS,
        "reason": "all applicable checks passed",
        "reason_code": "all_passed",
        "started_at": "2026-01-02T03:04:05+00:00",
        "finished_at": "2026-01-02T03:04:06+00:00",
        "devices": ["rdma_cm", "uverbs0"],
        "hcas": [
            {
                "name": "mlx5_0",
                "ports": [
                    {
                        "port": "1",
                        "state": "ACTIVE",
                        "link_layer": "InfiniBand",
                        "rate": "400 Gb/sec (4X NDR)",
                    }
                ],
            }
        ],
        "verbs": {"loaded": True, "devices": ["mlx5_0"], "error": None},
        "node_gpus": 8,
        "gpu": {
            "requested": 1,
            "visible": ["0"],
            "expected": 1,
            "count": 1,
            "driver": "570.86.15",
            "cuda": "13.2",
            "models": ["NVIDIA H100 80GB HBM3"],
            "names": ["NVIDIA H100 80GB HBM3"],
            "error": None,
            "error_kind": None,
        },
        "ecc": {"readable": True, "uncorrected": 0, "corrected": 0, "error": None},
        "xid": {"readable": True, "errors": 0, "codes": [], "error": None},
        "nvlink": {
            "readable": True,
            "links": 4,
            "active": 4,
            "error": None,
        },
        "peermem": {"readable": True, "loaded": True, "source": "sysfs", "error": None},
        "checks": {name: interconnect.PASS for name in interconnect.CHECK_NAMES},
        "libraries": {
            "libibverbs.so.1": {
                "loaded": True,
                "path": "/usr/lib/x86_64-linux-gnu/libibverbs.so.1.14",
                "error": None,
                "providers": ["libmlx5-rdmav34.so"],
            },
            "libnccl.so.2": {
                "loaded": True,
                "path": "/usr/lib/libnccl.so.2",
                "error": None,
                "version": "2.21.5",
            },
            "libucp.so.0": {"loaded": False, "path": None, "error": "not found"},
        },
        "nccl_env": ["NCCL_DEBUG", "NCCL_IB_HCA"],
    }
    node.update(updates)
    return node


def _summary(**updates):
    report = {
        "nest_interconnect": interconnect.REPORT_VERSION,
        "status": interconnect.PASS,
        "reason": "all applicable checks passed",
        "reason_code": "all_passed",
        "mode": "warn",
        "node_count": 1,
        "started_at": "2026-01-02T03:04:05+00:00",
        "finished_at": "2026-01-02T03:04:06+00:00",
        "platform_id": "nano4",
        "slurm_job_id": "978471",
        "image_sha256": "ab" * 32,
        "nodes": [_summary_node()],
    }
    report.update(updates)
    return report


def test_parse_report_normalizes_a_valid_summary_and_drops_unknown_content():
    raw = _summary()
    raw["reason"] = "free-form text from the node: user code and logs"
    raw["secret"] = "drop me"
    raw["mode"] = "bogus"
    raw["platform_id"] = "Bad/Platform"
    raw["slurm_job_id"] = "12abc"
    raw["image"] = "/CANARY/IMAGE.sif"
    raw["image_sha256"] = "AB" * 32
    raw["started_at"] = "2026-01-02T03:04:05Z"
    raw["finished_at"] = "2026-01-02T03:04:06.789+00:00"
    node = raw["nodes"][0]
    node["reason"] = "raw log line with /home/user/project/secret.py"
    node["extra"] = "drop me too"
    node["checks"]["unknown_check"] = "PASS"
    node["checks"]["ecc"] = "NOT_A_STATUS"
    node["checks"]["xid"] = interconnect.PASS
    node["libraries"]["libevil.so.9"] = {"loaded": True}
    node["hostname"] = "CANARY_HOST"
    node["interfaces"] = [{"name": "CANARY_IFACE", "kind": "ethernet", "state": "up"}]
    node["nvlink"]["topology"] = ["CANARY_TOPO"]
    node["nccl_env"] = {
        "NCCL_IB_HCA": "CANARY_VALUE",
        "NCCL_CTRL": "a\x00b",
        "LD_PRELOAD": "/tmp/evil.so",
        "NCCL_BAD": 3,
    }
    normalized = interconnect.parse_report(json.dumps(raw))
    assert normalized["status"] == interconnect.PASS
    assert normalized["reason"] == interconnect.REASON_PHRASES["all_passed"]
    assert normalized["reason_code"] == "all_passed"
    assert normalized["mode"] is None
    assert normalized["platform_id"] is None
    assert normalized["slurm_job_id"] is None
    assert "image" not in normalized
    assert normalized["image_sha256"] == "ab" * 32
    assert normalized["started_at"] == "2026-01-02T03:04:05+00:00"
    assert normalized["finished_at"] == "2026-01-02T03:04:06+00:00"
    assert normalized["recorded_at"] == normalized["finished_at"]
    assert normalized["node_count"] == 1
    assert normalized["nodes"][0]["reason"] == interconnect.REASON_PHRASES["all_passed"]
    assert normalized["nodes"][0]["reason_code"] == "all_passed"
    assert "secret" not in normalized
    assert "extra" not in normalized["nodes"][0]
    assert normalized["nodes"][0]["libraries"] == {
        "libibverbs.so.1": {"loaded": True, "providers": ["libmlx5-rdmav34.so"]},
        "libnccl.so.2": {"loaded": True, "version": "2.21.5"},
        "libucp.so.0": {"loaded": False},
    }
    assert normalized["nodes"][0]["nccl_env"] == ["NCCL_BAD", "NCCL_CTRL", "NCCL_IB_HCA"]
    serialized = json.dumps(normalized)
    for canary in ("CANARY_HOST", "CANARY_IFACE", "CANARY_TOPO", "CANARY_VALUE", "/CANARY/IMAGE"):
        assert canary not in serialized
    assert "hostname" not in normalized["nodes"][0]
    assert "interfaces" not in normalized["nodes"][0]
    assert normalized["nodes"][0]["checks"] == {
        "gpu_visibility": interconnect.PASS,
        "gpu_details": interconnect.PASS,
        "xid": interconnect.PASS,
        "nvlink": interconnect.PASS,
        "peermem": interconnect.PASS,
        "fabric": interconnect.PASS,
    }
    assert normalized["nodes"][0]["gpu"]["count"] == 1
    assert normalized["nodes"][0]["ecc"] == {
        "readable": True,
        "uncorrected": 0,
        "corrected": 0,
    }
    assert normalized["nodes"][0]["nvlink"] == {
        "readable": True,
        "links": 4,
        "active": 4,
    }
    assert normalized["nodes"][0]["peermem"] == {"readable": True, "loaded": True}


def test_parse_report_replaces_mismatched_reason_codes_with_a_constant_phrase():
    raw = _summary()
    raw["status"] = interconnect.WARN
    raw["reason"] = "untrusted top-level text"
    raw["reason_code"] = "all_passed"
    node = raw["nodes"][0]
    node["status"] = interconnect.WARN
    node["reason"] = "untrusted node text"
    node["reason_code"] = "all_passed"
    node["checks"] = {}
    normalized = interconnect.parse_report(raw)
    assert normalized["reason"] == interconnect.REASON_PHRASES["warning_generic"]
    assert normalized["reason_code"] == "warning_generic"
    assert normalized["nodes"][0]["reason"] == interconnect.REASON_PHRASES["warning_generic"]
    assert normalized["nodes"][0]["reason_code"] == "warning_generic"


def test_parse_report_accepts_an_incomplete_inconclusive_summary():
    raw = _summary()
    raw["node_count"] = 2
    raw["status"] = interconnect.INCONCLUSIVE
    raw["reason_code"] = "nodes_missing_timeout"
    raw["reason"] = "free text"
    normalized = interconnect.parse_report(raw)
    assert normalized["status"] == interconnect.INCONCLUSIVE
    assert normalized["node_count"] == 2
    assert len(normalized["nodes"]) == 1
    assert normalized["reason"] == interconnect.REASON_PHRASES["nodes_missing_timeout"]
    assert normalized["reason_code"] == "nodes_missing_timeout"


def test_parse_report_normalizes_an_older_worker_summary_shape():
    old = {
        "nest_interconnect": interconnect.REPORT_VERSION,
        "status": interconnect.UNSUPPORTED,
        "mode": "warn",
        "reason": "no RDMA device is visible in the container (old text)",
        "platform_id": "nano4",
        "slurm_job_id": "978471",
        "image": "/nest/images/uv-python314.sif",
        "image_sha256": "ab" * 32,
        "started_at": "2026-01-02T03:04:05+00:00",
        "finished_at": "2026-01-02T03:04:06+00:00",
        "nodes": [
            {
                "node": 0,
                "hostname": "node0",
                "status": interconnect.UNSUPPORTED,
                "reason": "old free-form node text",
                "devices": [],
                "hcas": [],
                "verbs": {"loaded": False, "devices": [], "error": "not loaded"},
                "interfaces": [],
                "node_gpus": None,
                "nccl_env": {"NCCL_DEBUG": "INFO"},
                "started_at": "2026-01-02T03:04:04+00:00",
                "finished_at": "2026-01-02T03:04:05+00:00",
            }
        ],
    }
    normalized = interconnect.parse_report(old)
    assert normalized["status"] == interconnect.UNSUPPORTED
    assert normalized["node_count"] == 1
    assert normalized["reason"] == interconnect.REASON_PHRASES["unsupported_generic"]
    assert normalized["reason_code"] == "unsupported_generic"
    node = normalized["nodes"][0]
    assert node["reason"] == interconnect.REASON_PHRASES["unsupported_generic"]
    assert node["reason_code"] == "unsupported_generic"
    assert node["gpu"]["count"] is None
    assert node["ecc"] == {"readable": False, "uncorrected": None, "corrected": None}
    assert node["xid"] == {"readable": False, "errors": None, "codes": []}
    assert node["nvlink"] == {
        "readable": False,
        "links": None,
        "active": None,
    }
    assert node["peermem"] == {"readable": False, "loaded": None}
    assert node["nccl_env"] == ["NCCL_DEBUG"]
    assert "image" not in normalized
    assert "hostname" not in node
    assert "interfaces" not in node
    assert "topology" not in node["nvlink"]


@pytest.mark.parametrize(
    ("raw_reason", "code"),
    [
        ("CPU-only call", "skipped_cpu_only"),
        ("disabled by the Platform", "skipped_off"),
        ("single-node call", "skipped_other"),
        ("free-form untrusted reason", "skipped_other"),
    ],
)
def test_parse_report_normalizes_skipped_reports(raw_reason, code):
    normalized = interconnect.parse_report(
        {
            "nest_interconnect": interconnect.REPORT_VERSION,
            "status": interconnect.SKIPPED,
            "reason": raw_reason,
            "platform_id": "nano4",
            "slurm_job_id": "12",
            "recorded_at": "2026-01-02T03:04:05Z",
            "nodes": [{"node": "malformed"}],
            "secret": "drop",
        }
    )
    assert normalized["status"] == interconnect.SKIPPED
    assert normalized["node_count"] == 0
    assert normalized["nodes"] == []
    assert normalized["reason"] == interconnect.REASON_PHRASES[code]
    assert normalized["reason_code"] == code
    assert normalized["recorded_at"] == "2026-01-02T03:04:05+00:00"
    assert normalized["platform_id"] == "nano4"
    assert normalized["slurm_job_id"] == "12"
    assert "secret" not in normalized


@pytest.mark.parametrize("provenance", [{}, {"platform_id": "", "slurm_job_id": ""}])
def test_parse_report_treats_missing_or_empty_optional_provenance_as_missing(provenance):
    normalized = interconnect.parse_report(
        {
            "nest_interconnect": interconnect.REPORT_VERSION,
            "status": interconnect.SKIPPED,
            "reason": "CPU-only call",
            "recorded_at": "2026-01-02T03:04:05Z",
            **provenance,
        }
    )
    assert normalized["status"] == interconnect.SKIPPED
    assert normalized["platform_id"] is None
    assert normalized["slurm_job_id"] is None
    assert normalized["dropped_values"] == 0


def test_parse_report_counts_a_malformed_platform_id_as_dropped():
    normalized = interconnect.parse_report(
        {
            "nest_interconnect": interconnect.REPORT_VERSION,
            "status": interconnect.SKIPPED,
            "reason": "CPU-only call",
            "platform_id": "Bad/Platform",
            "slurm_job_id": "12",
            "recorded_at": "2026-01-02T03:04:05Z",
        }
    )
    assert normalized["status"] == interconnect.SKIPPED
    assert normalized["platform_id"] is None
    assert normalized["slurm_job_id"] == "12"
    assert normalized["dropped_values"] == 1


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b'{"nest_interconnect": NaN}', b"\xff\xfe"])
def test_parse_report_rejects_malformed_json(raw):
    with pytest.raises(interconnect.InvalidInterconnectReport):
        interconnect.parse_report(raw)


def test_parse_report_rejects_an_oversized_raw_report():
    with pytest.raises(interconnect.InvalidInterconnectReport, match="exceeds"):
        interconnect.parse_report(b" " * (interconnect.MAX_REPORT_BYTES + 1))


def test_parse_report_rejects_an_oversized_normalized_report():
    raw = _summary()
    node = raw["nodes"][0]
    node["hcas"] = [
        {
            "name": f"mlx5_{index}",
            "ports": [
                {
                    "port": "1",
                    "state": "ACTIVE",
                    "link_layer": "InfiniBand",
                    "rate": "400 Gb/sec (4X NDR)",
                }
            ],
        }
        for index in range(64)
    ]
    raw["nodes"] = []
    for number in range(interconnect.MAX_NODES):
        copy_node = copy.deepcopy(node)
        copy_node["node"] = number
        raw["nodes"].append(copy_node)
    raw["node_count"] = interconnect.MAX_NODES
    with pytest.raises(interconnect.InvalidInterconnectReport, match="bytes after validation"):
        interconnect.parse_report(raw)


@pytest.mark.parametrize(
    "damage",
    [
        lambda report: report.pop("nest_interconnect"),
        lambda report: report.update(nest_interconnect=2),
        lambda report: report.update(status="GREAT"),
        lambda report: report.update(reason=None),
        lambda report: report.update(reason="x" * 1025),
        lambda report: report.update(nodes=[]),
        lambda report: report.update(nodes="not a list"),
        lambda report: report.update(nodes=report["nodes"] * (interconnect.MAX_NODES + 1)),
        lambda report: report.update(node_count=0),
        lambda report: report.update(node_count=interconnect.MAX_NODES + 1),
        lambda report: report.update(node_count=True),
        lambda report: report.update(node_count="1"),
        lambda report: report.update(node_count=2),
        lambda report: (
            report.update(node_count=2),
            report["nodes"].append(copy.deepcopy(report["nodes"][0])),
        ),
        lambda report: report.update(status="WARN", reason_code="ecc_uncorrected"),
        lambda report: report["nodes"][0].update(node="0"),
        lambda report: report["nodes"][0].update(node=-1),
        lambda report: report["nodes"][0].update(node=interconnect.MAX_NODES),
        lambda report: report["nodes"][0].update(status="SKIPPED"),
        lambda report: report["nodes"][0].update(verbs={}),
        lambda report: report["nodes"][0].update(verbs={"loaded": "yes"}),
        lambda report: report["nodes"][0].update(hcas=[{"name": "mlx5_0"}]),
        lambda report: report["nodes"][0].update(hcas="x"),
        lambda report: report["nodes"][0].update(node_gpus=-1),
        lambda report: report["nodes"][0].update(node_gpus=100001),
        lambda report: report["nodes"][0].update(node_gpus=True),
        lambda report: report["nodes"][0].update(gpu="x"),
        lambda report: report["nodes"][0].update(gpu={"models": "x"}),
        lambda report: report["nodes"][0].update(gpu={"visible": [str(i) for i in range(65)]}),
        lambda report: report["nodes"][0].update(ecc="x"),
        lambda report: report["nodes"][0].update(xid="x"),
        lambda report: report["nodes"][0].update(
            xid={"readable": True, "errors": 1, "codes": list(range(33))}
        ),
        lambda report: report["nodes"][0].update(nvlink="x"),
        lambda report: report["nodes"][0].update(peermem="x"),
        lambda report: report["nodes"][0].update(checks="x"),
        lambda report: report["nodes"][0].update(libraries="x"),
        lambda report: report["nodes"][0].update(nccl_env="x"),
    ],
)
def test_parse_report_rejects_invalid_or_inconsistent_reports(damage):
    raw = _summary()
    damage(raw)
    with pytest.raises(interconnect.InvalidInterconnectReport):
        interconnect.parse_report(raw)


def test_parse_report_bounds_and_sanitizes_nested_fields():
    raw = _summary()
    node = raw["nodes"][0]
    node["gpu"] = {
        "requested": True,
        "visible": ["0"],
        "expected": -1,
        "count": 10001,
        "driver": "570.86.15",
        "cuda": "13.2",
        "models": ["NVIDIA H100 80GB HBM3", ""],
        "names": [],
    }
    node["ecc"] = {"readable": False, "uncorrected": 7, "corrected": 8}
    node["xid"] = {"readable": True, "errors": 2, "codes": [79, 48, 48, "x", -1]}
    node["nvlink"] = {
        "readable": True,
        "links": 2,
        "active": 1,
        "topology": ["CANARY_TOPO", 3, ""],
    }
    node["peermem"] = {"readable": True, "loaded": "yes"}
    node["libraries"]["libnccl.so.2"] = {"loaded": "yes", "version": "2.21.5"}
    node["nccl_env"] = {
        "NCCL_DEBUG": "x" * 300,
        "OTHER": "drop",
        "NCCL_EXTRA": "y" * 513,
        "NCCL_NUM": 3,
    }
    normalized = interconnect.parse_report(raw)
    node = normalized["nodes"][0]
    assert node["gpu"]["requested"] is None
    assert node["gpu"]["visible"] == ["0"]
    assert node["gpu"]["expected"] is None
    assert node["gpu"]["count"] is None
    assert node["gpu"]["models"] == ["NVIDIA H100 80GB HBM3"]
    assert node["ecc"] == {"readable": False, "uncorrected": None, "corrected": None}
    assert node["xid"]["codes"] == [48, 79]
    assert "topology" not in node["nvlink"]
    assert node["peermem"] == {"readable": True, "loaded": None}
    assert "libnccl.so.2" not in node["libraries"]
    assert node["nccl_env"] == ["NCCL_DEBUG", "NCCL_EXTRA", "NCCL_NUM"]
    assert "CANARY_TOPO" not in json.dumps(normalized)


def test_parse_report_keeps_gpu_scope_unattributed_and_drops_probe_only_scope():
    raw = _summary()
    raw["reason"] = interconnect.REASON_PHRASES["gpu_scope_unattributed"]
    raw["reason_code"] = "gpu_scope_unattributed"
    raw["gpu_scope"] = {"own": False, "nvidia_smi_gpus": 2, "job_gpus": 1, "mig": False}
    raw["nodes"][0]["reason"] = raw["reason"]
    raw["nodes"][0]["reason_code"] = "gpu_scope_unattributed"
    normalized = interconnect.parse_report(raw)
    assert normalized["status"] == interconnect.PASS
    assert normalized["reason_code"] == "gpu_scope_unattributed"
    assert normalized["nodes"][0]["reason_code"] == "gpu_scope_unattributed"
    assert "gpu_scope" not in normalized
    assert "gpu_scope" not in normalized["nodes"][0]


def test_parse_report_normalizes_a_real_summarize_report(gpu_node, tmp_path):
    _hpc, root, environ = gpu_node

    def libraries():
        return {
            "libibverbs.so.1": {
                "loaded": True,
                "path": "/usr/lib/x86_64-linux-gnu/libibverbs.so.1.14.50.0",
                "error": None,
                "providers": ["libmlx5-rdmav34.so"],
            },
            "libnccl.so.2": {
                "loaded": True,
                "path": "/usr/lib/libnccl.so.2",
                "error": None,
                "version": "2.21.5",
            },
        }

    node_report = _probe(root, environ, libraries=libraries)
    job_dir = tmp_path / "call"
    nodes_dir = job_dir / interconnect.NODE_DIR
    nodes_dir.mkdir(parents=True)
    (nodes_dir / "node-0.json").write_text(json.dumps(node_report))
    provenance = {
        "platform_id": "nano4",
        "slurm_job_id": "978471",
        "image_sha256": "ab" * 32,
        "started_at": "2026-01-02T03:04:05+00:00",
    }
    assert interconnect.summarize(job_dir, "warn", 1, 0, provenance) == 0
    raw = (job_dir / interconnect.REPORT_FILE).read_bytes()
    normalized = interconnect.parse_report(raw)
    assert normalized["status"] == interconnect.PASS
    assert normalized["reason"] == interconnect.REASON_PHRASES["all_passed"]
    assert normalized["reason_code"] == "all_passed"
    assert normalized["platform_id"] == "nano4"
    assert normalized["slurm_job_id"] == "978471"
    assert "image" not in normalized
    assert normalized["image_sha256"] == "ab" * 32
    assert normalized["node_count"] == 1
    [node] = normalized["nodes"]
    assert node["gpu"]["models"] == ["NVIDIA H100 80GB HBM3"]
    assert node["checks"]["fabric"] == interconnect.UNSUPPORTED
    assert node["checks"]["gpu_visibility"] == interconnect.PASS
    assert node["libraries"]["libibverbs.so.1"] == {
        "loaded": True,
        "providers": ["libmlx5-rdmav34.so"],
    }
    assert node["libraries"]["libnccl.so.2"] == {"loaded": True, "version": "2.21.5"}
    assert "path" not in node["libraries"]["libibverbs.so.1"]
    assert "error" not in node["libraries"]["libibverbs.so.1"]


def test_parse_report_rejects_deeply_nested_json():
    raw = b'{"a":' * 10000 + b"0" + b"}" * 10000
    with pytest.raises(interconnect.InvalidInterconnectReport, match="nested too deeply"):
        interconnect.parse_report(raw)


def test_parse_report_ignores_brackets_inside_json_strings():
    raw = _summary()
    raw["extra"] = "[" * 100 + "{" * 100
    raw["nodes"][0]["reason"] = "}" * 100
    normalized = interconnect.parse_report(json.dumps(raw))
    assert normalized["status"] == interconnect.PASS


def test_parse_report_accepts_an_inconclusive_report_with_no_node_reports():
    raw = _summary()
    raw.update(
        status=interconnect.INCONCLUSIVE,
        reason_code="nodes_missing_timeout",
        node_count=2,
        nodes=[],
    )
    normalized = interconnect.parse_report(raw)
    assert normalized["status"] == interconnect.INCONCLUSIVE
    assert normalized["reason_code"] == "nodes_missing_timeout"
    assert normalized["node_count"] == 2
    assert normalized["nodes"] == []


def test_summarize_treats_a_deeply_nested_node_report_as_missing(tmp_path):
    job_dir = tmp_path / "call"
    nodes_dir = job_dir / interconnect.NODE_DIR
    nodes_dir.mkdir(parents=True)
    (nodes_dir / "node-0.json").write_bytes(b'{"a":' * 10000 + b"0" + b"}" * 10000)
    assert interconnect.summarize(job_dir, "warn", 1, 0) == 0
    normalized = interconnect.parse_report((job_dir / interconnect.REPORT_FILE).read_bytes())
    assert normalized["status"] == interconnect.INCONCLUSIVE
    assert normalized["reason_code"] == "nodes_missing"
    assert normalized["nodes"] == []


# Retained text formats, drops and real values


REAL_GPU_MODELS = [
    "NVIDIA H100 80GB HBM3",
    "NVIDIA H200",
    "NVIDIA L40S",
    "V100-SXM2",
    "NVIDIA RTX 6000 Ada Generation",
    "MIG 1g.10gb",
    "NVIDIA A100-SXM4-40GB MIG 1g.10gb",
    "1g.10gb",
]
REAL_HCA_NAMES = ["mlx5_0", "mlx5_bond_0", "bnxt_re0", "irdma0"]
UNTRUSTED_TEXT = (
    "/home/alice/private/runtime.sif",
    "NCCL_DEBUG=INFO",
    "nvidia-smi: GPU 0000:01:00.0 lost /dev/nvidia0",
)


def _text_field_cases():
    def top(key):
        def apply(raw, canary):
            raw[key] = canary

        return apply

    def node(key):
        def apply(raw, canary):
            raw["nodes"][0][key] = canary

        return apply

    def nested(group, key):
        def apply(raw, canary):
            raw["nodes"][0][group][key] = canary

        return apply

    def hca(key):
        def apply(raw, canary):
            raw["nodes"][0]["hcas"][0][key] = canary

        return apply

    def port(key):
        def apply(raw, canary):
            raw["nodes"][0]["hcas"][0]["ports"][0][key] = canary

        return apply

    def library_key(raw, canary):
        raw["nodes"][0]["libraries"][canary] = {"loaded": True}

    def library_version(raw, canary):
        raw["nodes"][0]["libraries"]["libnccl.so.2"]["version"] = canary

    def library_providers(raw, canary):
        raw["nodes"][0]["libraries"]["libibverbs.so.1"]["providers"] = [canary]

    def check_name(raw, canary):
        raw["nodes"][0]["checks"][canary] = interconnect.PASS

    def check_status(raw, canary):
        raw["nodes"][0]["checks"]["ecc"] = canary

    return [
        ("report.mode", top("mode"), True),
        ("report.recorded_at", top("recorded_at"), True),
        ("report.started_at", top("started_at"), True),
        ("report.finished_at", top("finished_at"), True),
        ("report.platform_id", top("platform_id"), True),
        ("report.slurm_job_id", top("slurm_job_id"), True),
        ("report.image_sha256", top("image_sha256"), True),
        ("report.reason", top("reason"), False),
        ("report.reason_code", top("reason_code"), False),
        ("node.started_at", node("started_at"), True),
        ("node.finished_at", node("finished_at"), True),
        ("node.devices", lambda raw, c: raw["nodes"][0].update(devices=[c]), True),
        ("node.hcas.name", hca("name"), True),
        ("node.hcas.port", port("port"), True),
        ("node.hcas.state", port("state"), True),
        ("node.hcas.link_layer", port("link_layer"), True),
        ("node.hcas.rate", port("rate"), True),
        ("node.verbs.devices", lambda raw, c: raw["nodes"][0]["verbs"].update(devices=[c]), True),
        ("node.gpu.visible", lambda raw, c: raw["nodes"][0]["gpu"].update(visible=[c]), True),
        ("node.gpu.driver", nested("gpu", "driver"), True),
        ("node.gpu.cuda", nested("gpu", "cuda"), True),
        ("node.gpu.models", lambda raw, c: raw["nodes"][0]["gpu"].update(models=[c]), True),
        ("node.gpu.names", lambda raw, c: raw["nodes"][0]["gpu"].update(names=[c]), True),
        ("node.libraries.name", library_key, True),
        ("node.libraries.version", library_version, True),
        ("node.libraries.providers", library_providers, True),
        ("node.nccl_env", lambda raw, c: raw["nodes"][0].update(nccl_env=[c]), True),
        ("node.checks.name", check_name, True),
        ("node.checks.status", check_status, True),
        ("node.reason", node("reason"), False),
        ("node.reason_code", node("reason_code"), False),
    ]


def test_parse_report_accepts_real_gpu_hca_and_provider_names_without_drops():
    raw = _summary()
    node = raw["nodes"][0]
    node["gpu"]["models"] = list(REAL_GPU_MODELS)
    node["gpu"]["names"] = list(REAL_GPU_MODELS)
    node["gpu"]["visible"] = [
        "0",
        "1",
        "0000:3b:00.0",
        "PCI:0000:3b:00.0",
        "GPU-1234abcd",
        "MIG-GPU-11111111-1111-2222-3333-444444444444/7/0",
    ]
    rates = [
        "400 Gb/sec (4X NDR)",
        "10 Gb/sec (4X)",
        "2.5 Gb/sec (1X)",
        "100 Gb/sec (4X EDR)",
    ]
    node["hcas"] = [
        {
            "name": name,
            "ports": [
                {
                    "port": "1",
                    "state": "ACTIVE",
                    "link_layer": "InfiniBand" if index % 2 == 0 else "Ethernet",
                    "rate": rates[index % len(rates)],
                }
            ],
        }
        for index, name in enumerate(REAL_HCA_NAMES)
    ]
    node["verbs"]["devices"] = list(REAL_HCA_NAMES)
    node["devices"] = ["rdma_cm", "uverbs0", "uverbs1"]
    node["libraries"]["libibverbs.so.1"]["providers"] = [
        "libmlx5-rdmav34.so",
        "libbnxt_re-rdmav34.so",
        "libirdma-rdmav34.so",
    ]
    normalized = interconnect.parse_report(raw)
    assert normalized["status"] == interconnect.PASS
    assert normalized["dropped_values"] == 0
    normalized_node = normalized["nodes"][0]
    assert normalized_node["gpu"]["models"] == REAL_GPU_MODELS
    assert normalized_node["gpu"]["names"] == REAL_GPU_MODELS
    assert normalized_node["gpu"]["visible"] == [
        "0",
        "1",
        "0000:3b:00.0",
        "PCI:0000:3b:00.0",
        "GPU-1234abcd",
        "MIG-GPU-11111111-1111-2222-3333-444444444444/7/0",
    ]
    assert [hca["name"] for hca in normalized_node["hcas"]] == REAL_HCA_NAMES
    assert [hca["ports"][0]["rate"] for hca in normalized_node["hcas"]] == [
        rates[index % len(rates)] for index in range(len(REAL_HCA_NAMES))
    ]
    assert normalized_node["verbs"]["devices"] == REAL_HCA_NAMES
    assert normalized_node["libraries"]["libibverbs.so.1"]["providers"] == [
        "libmlx5-rdmav34.so",
        "libbnxt_re-rdmav34.so",
        "libirdma-rdmav34.so",
    ]
    stored = interconnect.normalize_stored_report(raw)
    assert stored["dropped_values"] == 0
    assert stored["nodes"][0]["gpu"]["models"] == REAL_GPU_MODELS
    assert [hca["name"] for hca in stored["nodes"][0]["hcas"]] == REAL_HCA_NAMES


def test_parse_report_drops_malformed_sdr_rates_and_pre_r470_mig_ids():
    raw = _summary()
    node = raw["nodes"][0]
    node["gpu"]["visible"] = [
        "MIG-GPU-11111111-1111-2222-3333-444444444444/7/0",
        "MIG-GPU-11111111-1111-2222-3333-444444444444/7",
    ]
    node["hcas"] = [
        {
            "name": "mlx5_0",
            "ports": [
                {
                    "port": "1",
                    "state": "ACTIVE",
                    "link_layer": "InfiniBand",
                    "rate": "10 Gb/sec (4X)",
                }
            ],
        },
        {
            "name": "mlx5_1",
            "ports": [
                {
                    "port": "1",
                    "state": "ACTIVE",
                    "link_layer": "InfiniBand",
                    "rate": "10 Gb/sec (4X /bad)",
                }
            ],
        },
    ]
    normalized = interconnect.parse_report(raw)
    assert normalized["status"] == interconnect.PASS
    assert normalized["dropped_values"] == 2
    [normalized_node] = normalized["nodes"]
    assert normalized_node["gpu"]["visible"] == ["MIG-GPU-11111111-1111-2222-3333-444444444444/7/0"]
    assert normalized_node["hcas"][0]["ports"][0]["rate"] == "10 Gb/sec (4X)"
    assert normalized_node["hcas"][1]["ports"][0]["rate"] is None


def test_parse_report_drops_untrusted_values_in_every_text_field_and_counts_them():
    for name, mutate, counted in _text_field_cases():
        for canary in UNTRUSTED_TEXT:
            raw = _summary()
            mutate(raw, canary)
            normalized = interconnect.parse_report(raw)
            serialized = json.dumps(normalized)
            assert canary not in serialized, (name, canary)
            assert normalized["status"] == interconnect.PASS, (name, canary)
            assert normalized["reason_code"] == "all_passed", (name, canary)
            assert normalized["nodes"][0]["status"] == interconnect.PASS, (name, canary)
            if counted:
                assert normalized["dropped_values"] >= 1, (name, canary)
            stored = interconnect.normalize_stored_report(normalized)
            assert stored == normalized, (name, canary)
            relisted = json.dumps(stored)
            assert canary not in relisted, (name, canary)


def test_normalize_stored_report_drops_untrusted_values_idempotently_and_keeps_status():
    raw = _summary()
    raw["dropped_values"] = 3
    for _name, mutate, _counted in _text_field_cases():
        mutate(raw, UNTRUSTED_TEXT[0])
    raw["mode"] = UNTRUSTED_TEXT[1]
    raw["started_at"] = UNTRUSTED_TEXT[2]
    raw["nodes"][0]["checks"]["ecc"] = UNTRUSTED_TEXT[2]
    normalized = interconnect.normalize_stored_report(raw)
    serialized = json.dumps(normalized)
    for canary in UNTRUSTED_TEXT:
        assert canary not in serialized
    assert normalized["status"] == interconnect.PASS
    assert normalized["reason"] is None
    assert normalized["reason_code"] is None
    assert normalized["nodes"][0]["status"] == interconnect.PASS
    assert normalized["nodes"][0]["reason"] is None
    assert normalized["nodes"][0]["reason_code"] is None
    assert normalized["dropped_values"] > 3
    assert interconnect.normalize_stored_report(normalized) == normalized
    # An untrusted stored status is dropped (and counted), never exposed.
    bad_status = _summary()
    bad_status["dropped_values"] = 0
    bad_status["status"] = UNTRUSTED_TEXT[0]
    bad_status["nodes"][0]["status"] = UNTRUSTED_TEXT[0]
    sanitized = interconnect.normalize_stored_report(bad_status)
    assert UNTRUSTED_TEXT[0] not in json.dumps(sanitized)
    assert sanitized["status"] is None
    assert sanitized["nodes"][0]["status"] is None
    assert sanitized["dropped_values"] == 2


def test_dropped_values_do_not_change_a_warning_report_or_its_reason():
    raw = _summary()
    raw.update(
        status=interconnect.WARN,
        reason=interconnect.REASON_PHRASES["ecc_uncorrected"],
        reason_code="ecc_uncorrected",
    )
    node = raw["nodes"][0]
    node.update(
        status=interconnect.WARN,
        reason=raw["reason"],
        reason_code="ecc_uncorrected",
    )
    node["checks"]["ecc"] = interconnect.WARN
    node["ecc"]["uncorrected"] = 2
    node["gpu"]["models"] = [UNTRUSTED_TEXT[0], "NVIDIA H100 80GB HBM3"]
    node["hcas"][0]["name"] = UNTRUSTED_TEXT[1]
    node["libraries"]["libnccl.so.2"]["version"] = UNTRUSTED_TEXT[2]
    normalized = interconnect.parse_report(raw)
    assert normalized["status"] == interconnect.WARN
    assert normalized["reason_code"] == "ecc_uncorrected"
    assert normalized["nodes"][0]["status"] == interconnect.WARN
    assert normalized["nodes"][0]["reason_code"] == "ecc_uncorrected"
    assert normalized["nodes"][0]["gpu"]["models"] == ["NVIDIA H100 80GB HBM3"]
    assert normalized["nodes"][0]["hcas"] == []
    assert normalized["dropped_values"] == 3
    stored = interconnect.normalize_stored_report(normalized)
    assert stored == normalized
