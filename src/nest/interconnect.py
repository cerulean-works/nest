"""
Interconnect and GPU preflight: what a GPU call's nodes offer for fast and healthy
communication, checked after Slurm allocates them and before the user function or any
rank starts.

The worker script runs `python -m nest.interconnect probe` once per node (or once for a
single-process call), inside the same Apptainer image and environment as the ranks,
then `summarize` once in the batch step. Each node records:

- the RDMA character devices in `/dev/infiniband`;
- the HCAs in `/sys/class/infiniband`, with each port's state, link layer
  (InfiniBand, or Ethernet for RoCE) and rate;
- whether `libibverbs.so.1` loads and which devices it lists;
- the node's NVIDIA GPU count, as a topology hint;
- the names of the `NCCL_*` variables the ranks will see (never their values);
- which communication libraries the image provides (verbs and its providers, NCCL,
  UCX, MPI) and their versions;
- the GPUs visible to the container, their model, driver and CUDA version, ECC and
  XID error state where readable, NVLink state, and whether `nvidia_peermem` is
  loaded;
- when it started and finished.

It never records node hostnames, network interface names, NVLink topology lines,
`NCCL_*` values or the runtime image path. Reports identify nodes only by their
number.

The call is classified:

- `PASS`: the applicable checks passed. For a multi-node call that means HCAs are
  visible, the verbs library loads and lists them, and a port is active (the stack
  NCCL needs for RDMA is present; whether the application uses it is not checked).
  For a GPU call it also means the CUDA driver sees the GPUs Slurm assigned, their
  model, driver and CUDA version were read, and no applicable readable health check
  reported a fault.
- `WARN`: a capability is present but incomplete or unhealthy (for example the image
  lacks `libibverbs`, no port is active, the GPU count visible to CUDA differs from
  the allocation, an uncorrected ECC error is reported when the node's GPUs can be
  attributed to the job, a node with two or more GPUs that are the job's own has
  inactive NVLink links, or on a multi-node call `nvidia_peermem` is not loaded).
  Every result is a static capability check: what transport or code path the
  application actually uses is not observed.
- `UNSUPPORTED`: a required capability or device is not visible (`no RDMA device`
  for a multi-node call, no usable GPU for a GPU call), or its driver library is
  absent. A check the hardware or commands could not report is marked `UNSUPPORTED`
  individually and is never claimed as a pass; unreadable optional health checks
  (ECC, XID, NVLink) do not fail an otherwise passing call.
- `INCONCLUSIVE`: the check could not finish (a node did not report in time, a port
  state was unreadable, or the driver could not be queried).

Single-node and single-process GPU calls are checked (GPU visibility, model, driver,
CUDA, ECC and NVLink health, and the recorded RDMA/communication environment). ECC
and NVLink decide the result only when `nvidia-smi` lists the job's own GPUs: it
ignores `CUDA_VISIBLE_DEVICES`, so the node must list exactly as many GPUs as the
job holds there and none may be in MIG mode. Otherwise the observed ECC and NVLink
results are recorded as information only, and a call that would pass reports the
`gpu_scope_unattributed` reason code because the node's GPUs cannot be told apart
from the job's. XID errors are always information only and never change the status:
the kernel log covers the whole boot and every GPU on the node, and its timestamps
cannot be compared reliably with the job's start. Their inter-node RDMA fabric
classification, `nvidia_peermem` state (needed only across nodes), XID errors and
NVLink state on a one-GPU allocation are recorded without failing them. A CPU-only
call or `off` mode records `SKIPPED`, written by the worker script. The call's
status is its worst node's. `summarize` writes the report to `interconnect.json` in
the attempt's artifact directory, with the Platform ID, Slurm job ID, runtime image
SHA-256 and timestamps, and logs it in the job's output. The job runs in its own
container, so its code can change that file despite best-effort checks: treat the
report as a troubleshooting hint, not evidence. In `fail` mode (see
[`config.JobShapePolicy`]) a status other than `PASS` publishes an
[`interconnect.InterconnectPreflightError`] as the call's result, built from the
constant reason phrase and the node's number, and neither the function nor any rank
starts.

The Controller re-validates the bounded report before storing it per attempt
([`interconnect.parse_report`]); only constant reason phrases from
[`interconnect.REASON_PHRASES`] and their closed `reason_code` values are exposed
through APIs.

Set `NEST_INTERCONNECT_ROOT` to inspect another directory than `/` (tests only; the
worker script never passes it into the container). `NEST_INTERCONNECT_NODES` tells
`probe` whether the call is multi-node (set by the worker script).
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import outcome
from ._logging import configure_logging, get_logger

logger = get_logger("nest.interconnect")

MODES = ("off", "warn", "fail")
"""Values of `<prefix>INTERCONNECT_PREFLIGHT`."""

DEFAULT_MODE = "warn"
DEFAULT_TIMEOUT = 60
"""Seconds the per-node probe step and the summary step may each take, container start included."""

MAX_TIMEOUT = 600

PASS = "PASS"
WARN = "WARN"
UNSUPPORTED = "UNSUPPORTED"
INCONCLUSIVE = "INCONCLUSIVE"
SKIPPED = "SKIPPED"

REPORT_FILE = "interconnect.json"
"""The call's report, in the attempt's artifact directory."""

NODE_DIR = "interconnect"
"""Per-node reports, `<attempt dir>/interconnect/node-<N>.json`."""

REPORT_VERSION = 1
LIBRARIES = ("libibverbs.so.1", "libnccl.so.2", "libucp.so.0", "libmpi.so.40")
"""Communication libraries whose presence and version each node records."""

PROVENANCE = {
    "NEST_PREFLIGHT_PLATFORM": "platform_id",
    "NEST_PREFLIGHT_SLURM_JOB": "slurm_job_id",
    "NEST_PREFLIGHT_IMAGE_SHA256": "image_sha256",
    "NEST_PREFLIGHT_STARTED_AT": "started_at",
}
"""Environment the worker script passes to `summarize`, and the report key of each."""

REFUSED_EXIT = 3
"""`summarize`'s exit status when `fail` mode refuses the call."""

MAX_REPORT_BYTES = 512 * 1024
"""Largest worker report read, parsed or stored, in bytes."""

MAX_NODES = 256
"""Most per-node reports one call's report may carry."""

_SEVERITY = {PASS: 0, INCONCLUSIVE: 1, WARN: 2, UNSUPPORTED: 3}
_MAX_NODE_REPORT = 256 * 1024
_MAX_ENTRIES = 64
_MAX_VALUE = 256
_COMMAND_TIMEOUT = 5
_MAX_JSON_DEPTH = 32
_STATIC = " (static capability check; the transport the application uses is not observed)"

CHECK_NAMES = (
    "gpu_visibility",
    "gpu_details",
    "ecc",
    "xid",
    "nvlink",
    "peermem",
    "fabric",
)
"""Per-node checks and their status values (a status from [`interconnect`])."""

REASON_PHRASES: dict[str, str] = {
    "all_passed": "all applicable checks passed",
    "skipped_off": "disabled by the Platform",
    "skipped_cpu_only": "CPU-only call",
    "skipped_other": "preflight skipped",
    "gpu_not_visible": "no usable GPU is visible in the container",
    "gpu_driver_missing": "the NVIDIA driver library libcuda.so.1 is not available",
    "gpu_driver_error": "the CUDA driver reported an error",
    "gpu_count_mismatch": "the GPUs visible to CUDA do not match the Slurm allocation",
    "gpu_details_unreadable": "GPU model and driver details could not be read",
    "gpu_details_partial": "some GPU details could not be read",
    "ecc_uncorrected": "uncorrected ECC errors are reported",
    "xid_errors": "XID errors are recorded in the kernel log",
    "nvlink_inactive": "some NVLink links are inactive",
    "gpu_scope_unattributed": (
        "ECC and NVLink are information only because the GPUs on the node cannot be told apart "
        "from this job's GPUs"
    ),
    "peermem_missing": "nvidia_peermem is not loaded",
    "no_rdma": "no RDMA device is visible in the container",
    "verbs_unavailable": "the RDMA verbs library is unavailable",
    "verbs_no_device": "the RDMA verbs library lists no device",
    "no_uverbs": "no RDMA user verbs device is visible",
    "ports_unreadable": "HCA port states are unreadable",
    "no_active_port": "no RDMA port is active",
    "fabric_warn": "the RDMA stack is incomplete",
    "rdma_passed": "RDMA fabric check passed",
    "nodes_missing_timeout": "one or more nodes did not report within the preflight time limit",
    "nodes_missing": "one or more nodes did not report",
    "inconclusive_generic": "the interconnect preflight could not finish",
    "unsupported_generic": "a required interconnect capability is unavailable",
    "warning_generic": "the interconnect preflight reported a warning",
}
"""Constant, API-safe reason phrases, keyed by a closed code set."""

REASON_CODE_BY_PHRASE: dict[str, str] = {phrase: code for code, phrase in REASON_PHRASES.items()}
"""Reverse lookup used only for reports stored before reason codes were exposed."""

REASON_STATUS: dict[str, str] = {
    "all_passed": PASS,
    "skipped_off": SKIPPED,
    "skipped_cpu_only": SKIPPED,
    "skipped_other": SKIPPED,
    "gpu_not_visible": UNSUPPORTED,
    "gpu_driver_missing": UNSUPPORTED,
    "gpu_driver_error": WARN,
    "gpu_count_mismatch": WARN,
    "gpu_details_unreadable": UNSUPPORTED,
    "gpu_details_partial": WARN,
    "ecc_uncorrected": WARN,
    "xid_errors": WARN,
    "nvlink_inactive": WARN,
    "gpu_scope_unattributed": PASS,
    "peermem_missing": WARN,
    "no_rdma": UNSUPPORTED,
    "verbs_unavailable": WARN,
    "verbs_no_device": WARN,
    "no_uverbs": WARN,
    "ports_unreadable": INCONCLUSIVE,
    "no_active_port": WARN,
    "fabric_warn": WARN,
    "rdma_passed": PASS,
    "nodes_missing_timeout": INCONCLUSIVE,
    "nodes_missing": INCONCLUSIVE,
    "inconclusive_generic": INCONCLUSIVE,
    "unsupported_generic": UNSUPPORTED,
    "warning_generic": WARN,
}
"""The single status each constant reason code describes."""


# Retained report text formats -------------------------------------------------
#
# One format table is used both when `parse_report` validates an untrusted worker
# report and when a stored report is read back (`normalize_stored_report`). A text
# value that does not fit its field's format is dropped; the rest of the report
# stays, and `_Drops` counts it for the report's `dropped_values` counter.

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_VERSION_RE = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,6}){0,3}")
_RATE_RE = re.compile(
    r"[0-9]{1,4}(?:\.[0-9]{1,2})? Gb/sec \([0-9]{1,2}X(?: [A-Za-z0-9_.+-]{1,24})?\)"
)
_GPU_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ()._+-]{0,127}")
_PORT_RE = re.compile(r"[0-9]{1,3}")
_PCI_RE = re.compile(r"(?:PCI:)?(?:[0-9A-Fa-f]{4,8}:)?[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}\.[0-9]")
_MIG_GPU_RE = re.compile(
    r"MIG-GPU-[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
    r"[0-9A-Fa-f]{12}/[0-9]{1,3}/[0-9]{1,3}"
)
_PLATFORM_RE = re.compile(r"[a-z0-9_-]{1,64}")
_SLURM_RE = re.compile(r"[0-9]{1,20}")
_SHA_RE = re.compile(r"[0-9A-Fa-f]{64}")
_NCCL_RE = re.compile(r"NCCL_[A-Za-z0-9_]{1,59}")

PORT_STATES = ("NOP", "DOWN", "INIT", "ARMED", "ACTIVE", "ACTIVE_DEFER")
LINK_LAYERS = ("InfiniBand", "Ethernet", "Unspecified")


def _has_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _choice_format(values: tuple[str, ...] | frozenset[str]) -> Callable[[Any], str | None]:
    allowed = frozenset(values)

    def validate(value: Any) -> str | None:
        if not isinstance(value, str) or _has_control(value) or value not in allowed:
            return None
        return value

    return validate


def _pattern_format(pattern: re.Pattern[str]) -> Callable[[Any], str | None]:
    def validate(value: Any) -> str | None:
        if not isinstance(value, str) or _has_control(value):
            return None
        return value if pattern.fullmatch(value) is not None else None

    return validate


def _time_format(value: Any) -> str | None:
    if not isinstance(value, str) or _has_control(value) or value != value.strip():
        return None
    return _iso_time(value)


def _slurm_format(value: Any) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        value = str(value)
    return _pattern_format(_SLURM_RE)(value)


def _sha_format(value: Any) -> str | None:
    if not isinstance(value, str) or _has_control(value):
        return None
    text = value.strip().lower()
    return text if _SHA_RE.fullmatch(text) is not None else None


def _gpu_visible_format(value: Any) -> str | None:
    if not isinstance(value, str) or _has_control(value):
        return None
    if (
        _NAME_RE.fullmatch(value) is not None
        or _PCI_RE.fullmatch(value) is not None
        or _MIG_GPU_RE.fullmatch(value) is not None
    ):
        return value
    return None


TEXT_FORMATS: dict[str, Callable[[Any], str | None]] = {
    "report.status": _choice_format((PASS, WARN, UNSUPPORTED, INCONCLUSIVE, SKIPPED)),
    "report.reason": _choice_format(tuple(REASON_PHRASES.values())),
    "report.reason_code": _choice_format(tuple(REASON_PHRASES)),
    "report.mode": _choice_format(MODES),
    "report.recorded_at": _time_format,
    "report.started_at": _time_format,
    "report.finished_at": _time_format,
    "report.platform_id": _pattern_format(_PLATFORM_RE),
    "report.slurm_job_id": _slurm_format,
    "report.image_sha256": _sha_format,
    "node.status": _choice_format((PASS, WARN, UNSUPPORTED, INCONCLUSIVE)),
    "node.reason": _choice_format(tuple(REASON_PHRASES.values())),
    "node.reason_code": _choice_format(tuple(REASON_PHRASES)),
    "node.started_at": _time_format,
    "node.finished_at": _time_format,
    "node.devices": _pattern_format(_NAME_RE),
    "node.hcas.name": _pattern_format(_NAME_RE),
    "node.hcas.port": _pattern_format(_PORT_RE),
    "node.hcas.state": _choice_format(PORT_STATES),
    "node.hcas.link_layer": _choice_format(LINK_LAYERS),
    "node.hcas.rate": _pattern_format(_RATE_RE),
    "node.verbs.devices": _pattern_format(_NAME_RE),
    "node.gpu.visible": _gpu_visible_format,
    "node.gpu.driver": _pattern_format(_VERSION_RE),
    "node.gpu.cuda": _pattern_format(_VERSION_RE),
    "node.gpu.models": _pattern_format(_GPU_MODEL_RE),
    "node.gpu.names": _pattern_format(_GPU_MODEL_RE),
    "node.libraries.name": _choice_format(LIBRARIES),
    "node.libraries.version": _pattern_format(_VERSION_RE),
    "node.libraries.providers": _pattern_format(_NAME_RE),
    "node.nccl_env": _pattern_format(_NCCL_RE),
    "node.checks.name": _choice_format(CHECK_NAMES),
    "node.checks.status": _choice_format((PASS, WARN, UNSUPPORTED, INCONCLUSIVE)),
}
"""The only formats retained report text fields may have; all other values are dropped."""

_EMPTY_AS_MISSING = frozenset({"report.platform_id", "report.slurm_job_id"})
"""Optional provenance fields whose empty string means absent, not a dropped value."""


class _Drops:
    """Counts text values dropped by the format table (fits the report's integer field)."""

    __slots__ = ("count",)

    def __init__(self, initial: int = 0) -> None:
        self.count = min(max(initial, 0), 2**31 - 1)

    def add(self) -> None:
        self.count = min(self.count + 1, 2**31 - 1)


def _clean_text(value: Any, field: str, drops: _Drops) -> str | None:
    """A retained text value in `field`'s format, or None when dropped and counted."""
    if value is None or (field in _EMPTY_AS_MISSING and value == ""):
        return None
    clean = TEXT_FORMATS[field](value)
    if clean is None:
        drops.add()
    return clean


def _string_list(value: Any, field: str, limit: int, drops: _Drops, *, strict: bool) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit:
        if strict:
            raise InvalidInterconnectReport("report field is not a bounded string list")
        drops.add()
        return []
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            if strict:
                raise InvalidInterconnectReport("report field is not a string list")
            drops.add()
            continue
        clean = TEXT_FORMATS[field](item)
        if clean is None:
            drops.add()
        else:
            out.append(clean)
    return out


def _initial_dropped(value: Any) -> int:
    if type(value) is int and value >= 0:
        return min(value, 2**31 - 1)
    return 0


def normalize_reason_code(code: Any, phrase: Any, status: Any = None) -> str | None:
    """
    Resolves a stored report's closed reason code, falling back to the constant
    phrase for reports stored before codes were recorded. A code or phrase whose
    known status differs from `status` is not used.
    """
    if (
        isinstance(code, str)
        and code in REASON_PHRASES
        and (not isinstance(status, str) or REASON_STATUS.get(code) == status)
    ):
        return code
    if isinstance(phrase, str):
        candidate = REASON_CODE_BY_PHRASE.get(phrase)
        if candidate is not None and (
            not isinstance(status, str) or REASON_STATUS.get(candidate) == status
        ):
            return candidate
    return None


def normalize_stored_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """
    Returns a copy of a stored preflight report safe to expose to Viewers.

    Applies the same retained-text format table as `parse_report`: values that do
    not fit their field are dropped and counted in `dropped_values`. Fills missing
    reason codes from constant phrases (the Platform results route uses the same
    resolution) and rebuilds only known fields, so node hostnames, network
    interface names, NVLink topology lines, `NCCL_*` values, runtime image paths
    and any other unknown stored field are never exposed.
    """
    drops = _Drops(_initial_dropped(report.get("dropped_values")))
    raw_status = report.get("status")
    status = _clean_text(raw_status, "report.status", drops)
    code = normalize_reason_code(report.get("reason_code"), report.get("reason"), raw_status)
    nodes_raw = report.get("nodes")
    nodes: list[dict[str, Any]] = []
    if isinstance(nodes_raw, list):
        for item in nodes_raw:
            if isinstance(item, Mapping):
                nodes.append(_sanitize_stored_node(item, drops))
    return {
        "status": status,
        "reason": REASON_PHRASES[code] if code is not None else None,
        "reason_code": code,
        "mode": _clean_text(report.get("mode"), "report.mode", drops),
        "node_count": _bounded_int(report.get("node_count"), 0, MAX_NODES),
        "recorded_at": _clean_text(report.get("recorded_at"), "report.recorded_at", drops),
        "started_at": _clean_text(report.get("started_at"), "report.started_at", drops),
        "finished_at": _clean_text(report.get("finished_at"), "report.finished_at", drops),
        "platform_id": _clean_text(report.get("platform_id"), "report.platform_id", drops),
        "slurm_job_id": _clean_text(report.get("slurm_job_id"), "report.slurm_job_id", drops),
        "image_sha256": _clean_text(report.get("image_sha256"), "report.image_sha256", drops),
        "nodes": nodes,
        "dropped_values": drops.count,
    }


def _sanitize_stored_node(item: Mapping[str, Any], drops: _Drops) -> dict[str, Any]:
    raw_status = item.get("status")
    status = _clean_text(raw_status, "node.status", drops)
    code = normalize_reason_code(item.get("reason_code"), item.get("reason"), raw_status)
    raw_number = item.get("node")
    if type(raw_number) is int and 0 <= raw_number < MAX_NODES:
        number: int | None = raw_number
    elif raw_number is None:
        number = 0
    else:
        number = None
    return {
        "node": number,
        "status": status,
        "reason": REASON_PHRASES[code] if code is not None else None,
        "reason_code": code,
        "started_at": _clean_text(item.get("started_at"), "node.started_at", drops),
        "finished_at": _clean_text(item.get("finished_at"), "node.finished_at", drops),
        "devices": _string_list(item.get("devices"), "node.devices", 64, drops, strict=False),
        "hcas": _normalize_hcas(item.get("hcas"), drops, strict=False),
        "verbs": _normalize_verbs(item.get("verbs"), drops, strict=False),
        "node_gpus": _bounded_int(item.get("node_gpus"), 0, 100000),
        "gpu": _normalize_gpu(item.get("gpu"), drops, strict=False),
        "ecc": _normalize_ecc(item.get("ecc"), strict=False),
        "xid": _normalize_xid(item.get("xid"), strict=False),
        "nvlink": _normalize_nvlink(item.get("nvlink"), strict=False),
        "peermem": _normalize_peermem(item.get("peermem"), strict=False),
        "checks": _normalize_checks(item.get("checks"), drops, strict=False),
        "libraries": _normalize_libraries(item.get("libraries"), drops, strict=False),
        "nccl_env": _normalize_nccl_env(item.get("nccl_env"), drops, strict=False),
    }


_SUMMARY_PHRASE = "interconnect preflight"

Verbs = dict[str, Any]


class InterconnectPreflightError(RuntimeError):
    """The Platform requires a passing interconnect preflight, and this call's failed."""


class InvalidInterconnectReport(ValueError):
    """A worker's interconnect report is malformed, inconsistent or too large."""


class InterconnectUnreadableError(RuntimeError):
    """A worker's interconnect report path exists but is not a readable regular file."""


def load_verbs() -> Verbs:
    """
    Loads `libibverbs.so.1` and lists its devices, as NCCL's IB transport would.

    Returns:
        `dict`: `loaded`, `devices` (names), and `error` (`None` on success).
    """
    try:
        lib = ctypes.CDLL("libibverbs.so.1")
    except OSError as exc:
        return {"loaded": False, "devices": [], "error": _clip(str(exc))}
    lib.ibv_get_device_list.restype = ctypes.POINTER(ctypes.c_void_p)
    lib.ibv_get_device_list.argtypes = [ctypes.POINTER(ctypes.c_int)]
    lib.ibv_get_device_name.restype = ctypes.c_char_p
    lib.ibv_get_device_name.argtypes = [ctypes.c_void_p]
    lib.ibv_free_device_list.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    count = ctypes.c_int(0)
    devices = lib.ibv_get_device_list(ctypes.byref(count))
    if not devices:
        return {"loaded": True, "devices": [], "error": "ibv_get_device_list failed"}
    try:
        names = []
        for index in range(min(count.value, _MAX_ENTRIES)):
            name = lib.ibv_get_device_name(devices[index])
            names.append(_clip(name.decode(errors="replace")) if name else "?")
    finally:
        lib.ibv_free_device_list(devices)
    return {"loaded": True, "devices": names, "error": None}


def load_libraries(maps: Path = Path("/proc/self/maps")) -> dict[str, Any]:
    """
    Which communication libraries the runtime image provides, and their versions.

    Loads each of [`interconnect.LIBRARIES`] as a program would, and reports the file
    the loader resolved (its name carries the version, for example
    `libibverbs.so.1.14.50.0`). For NCCL it also asks `ncclGetVersion`, which needs no
    GPU. Run after [`interconnect.load_verbs`], so the verbs providers beside the
    loaded `libibverbs` are listed too.

    Returns:
        `dict`: Per library `loaded`, `path`, and `error`; `libnccl.so.2` adds
        `version`, `libibverbs.so.1` adds `providers`.
    """
    libraries: dict[str, Any] = {}
    for name in LIBRARIES:
        try:
            lib = ctypes.CDLL(name)
        except OSError as exc:
            libraries[name] = {"loaded": False, "path": None, "error": _clip(str(exc))}
            continue
        entry: dict[str, Any] = {"loaded": True, "path": _mapped(maps, name), "error": None}
        if name == "libnccl.so.2":
            entry["version"] = _nccl_version(lib)
        elif name == "libucp.so.0":
            entry["version"] = _ucp_version(lib)
        elif name == "libmpi.so.40":
            entry["version"] = _mpi_version(lib)
        elif name == "libibverbs.so.1":
            entry["providers"] = (
                _listdir(Path(entry["path"]).parent / "libibverbs") if entry["path"] else []
            )
        libraries[name] = entry
    return libraries


def _mapped(maps: Path, name: str) -> str | None:
    """The file the loader mapped for `name`, from `/proc/self/maps`."""
    stem = name.split(".so", 1)[0] + ".so"
    try:
        lines = maps.read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        # address perms offset dev inode [path]
        fields = line.split(None, 5)
        path = fields[5].strip() if len(fields) == 6 else ""
        if path.startswith("/") and Path(path).name.startswith(stem):
            return _clip(os.path.realpath(path))
    return None


def _nccl_version(lib: ctypes.CDLL) -> str | None:
    version = ctypes.c_int(0)
    try:
        if lib.ncclGetVersion(ctypes.byref(version)) != 0:
            return None
    except AttributeError:
        return None
    code = version.value
    # NCCL_VERSION_CODE: major*10000 + minor*100 + patch since 2.9, major*1000 before.
    if code >= 10000:
        return f"{code // 10000}.{code % 10000 // 100}.{code % 100}"
    return f"{code // 1000}.{code % 1000 // 100}.{code % 100}"


def _ucp_version(lib: ctypes.CDLL) -> str | None:
    """UCX's `ucp_get_version`, when the library provides it."""
    major, minor, release = ctypes.c_uint(0), ctypes.c_uint(0), ctypes.c_uint(0)
    try:
        lib.ucp_get_version(ctypes.byref(major), ctypes.byref(minor), ctypes.byref(release))
    except AttributeError, OSError, TypeError:
        return None
    if not (major.value or minor.value or release.value):
        return None
    return f"{major.value}.{minor.value}.{release.value}"


def _mpi_version(lib: ctypes.CDLL) -> str | None:
    """MPI's `MPI_Get_version`, when the library provides it; needs no MPI_Init."""
    version, subversion = ctypes.c_int(0), ctypes.c_int(0)
    try:
        code = lib.MPI_Get_version(ctypes.byref(version), ctypes.byref(subversion))
    except AttributeError, OSError, TypeError:
        return None
    if code != 0 or not (version.value or subversion.value):
        return None
    return f"{version.value}.{subversion.value}"


def _cuda_error_text(lib: Any, code: int) -> str:
    """A CUDA driver error name and hint, without echoing arbitrary strings."""
    name = ctypes.c_char_p()
    try:
        if lib.cuGetErrorName(code, ctypes.byref(name)) == 0 and name.value:
            label = f"{name.value.decode(errors='replace')} ({code})"
        else:
            label = f"CUDA error {code}"
    except AttributeError, OSError, TypeError:
        label = f"CUDA error {code}"
    hints = {
        3: "the driver could not be initialized",
        46: "the GPUs are busy or in an exclusive compute mode used by another process",
        100: "no CUDA device is visible to the job",
        101: "CUDA_VISIBLE_DEVICES names a device the driver does not know",
        304: "the operating system refused the call; check device permissions and cgroups",
        803: "the user-mode driver and the kernel module versions differ; the node needs a reboot "
        "or driver reinstall",
        804: "the forward-compatibility driver does not support this GPU",
        999: "the driver reported an unknown error; check `nvidia-smi` and the kernel log",
    }
    hint = hints.get(code)
    return _clip(f"{label}: {hint}" if hint else label)


def load_cuda(
    environ: Mapping[str, str] = os.environ,
    load: Callable[[str], Any] = ctypes.CDLL,
) -> dict[str, Any]:
    """
    Queries the NVIDIA driver API as the ranks' container sees it (read-only).

    Uses only `libcuda.so.1` (`cuInit`, `cuDriverGetVersion`, `cuDeviceGetCount`, and
    device names when available). Never opens a GPU device.

    Returns:
        `dict`: `visible` (CUDA_VISIBLE_DEVICES entries, `None` when unset),
        `expected` (their count), `count` (devices the driver reports), `cuda` (the
        highest CUDA version the driver supports), `names` and `error` (with
        `error_kind`: `missing`, `init`, `count`, `error`, or `None`).
    """
    visible_raw = environ.get("CUDA_VISIBLE_DEVICES")
    visible = (
        [part.strip() for part in visible_raw.split(",") if part.strip()] if visible_raw else []
    )
    info: dict[str, Any] = {
        "visible": visible if visible_raw is not None else None,
        "expected": len(visible) if visible_raw is not None else None,
        "count": None,
        "cuda": None,
        "names": [],
        "error": None,
        "error_kind": None,
    }
    try:
        lib = load("libcuda.so.1")
    except OSError as exc:
        info["error"] = _clip(f"libcuda.so.1 is not available in the worker container: {exc}")
        info["error_kind"] = "missing"
        return info
    try:
        code = int(lib.cuInit(0))
        if code:
            info["error"] = _clip(
                f"CUDA driver initialization failed: {_cuda_error_text(lib, code)}"
            )
            info["error_kind"] = "init"
            return info
        version = ctypes.c_int(0)
        try:
            if lib.cuDriverGetVersion(ctypes.byref(version)) == 0 and version.value > 0:
                info["cuda"] = f"{version.value // 1000}.{(version.value % 1000) // 10}"
        except AttributeError, OSError, TypeError:
            pass
        count = ctypes.c_int(0)
        code = int(lib.cuDeviceGetCount(ctypes.byref(count)))
        if code:
            info["error"] = _clip(
                f"CUDA driver could not list devices: {_cuda_error_text(lib, code)}"
            )
            info["error_kind"] = "count"
            return info
        info["count"] = int(count.value)
        names: list[str] = []
        for index in range(min(count.value, 16)):
            try:
                device = ctypes.c_int(0)
                if int(lib.cuDeviceGet(ctypes.byref(device), index)) != 0:
                    continue
                buffer = ctypes.create_string_buffer(256)
                if int(lib.cuDeviceGetName(buffer, len(buffer), device)) == 0:
                    name = _clip(buffer.value.decode(errors="replace").strip())
                    if name:
                        names.append(name)
            except AttributeError, OSError, TypeError:
                break
        info["names"] = names
    except (AttributeError, OSError, TypeError) as exc:
        info["error"] = _clip(f"CUDA driver call failed: {exc}")
        info["error_kind"] = "error"
    return info


def _run_command(
    argv: list[str], environ: Mapping[str, str], timeout: float = _COMMAND_TIMEOUT
) -> tuple[str | None, str | None]:
    """Runs a bounded read-only diagnostic command; returns `(stdout, error)`."""
    env = {str(key): str(value) for key, value in environ.items()}
    if "PATH" not in env:
        env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except FileNotFoundError:
        return None, f"{argv[0]} is not available"
    except subprocess.TimeoutExpired:
        return None, f"{argv[0]} timed out after {timeout:g}s"
    except OSError as exc:
        return None, _clip(f"{argv[0]} could not run: {exc}")
    if completed.returncode != 0:
        stderr = completed.stderr.decode(errors="replace").strip()
        last = _clip(stderr.splitlines()[-1]) if stderr else ""
        suffix = f": {last}" if last else ""
        return None, f"{argv[0]} exited with status {completed.returncode}{suffix}"
    return completed.stdout.decode(errors="replace"), None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def probe(
    root: Path = Path("/"),
    environ: Mapping[str, str] = os.environ,
    verbs: Callable[[], Verbs] = load_verbs,
    libraries: Callable[[], dict[str, Any]] = load_libraries,
    *,
    cuda: Callable[[Mapping[str, str]], dict[str, Any]] | None = None,
    nodes: int | None = None,
) -> dict[str, Any]:
    """
    Inspects this node as the ranks' container sees it. Reads only; opens no device.

    GPU checks run when `NEST_GPU_REQUESTED` is a positive integer or
    `CUDA_VISIBLE_DEVICES` is non-empty (or `nodes`/`NEST_INTERCONNECT_NODES` asks
    for them). Optional tools (`nvidia-smi`, `dmesg`) are bounded and may be absent;
    their absence is recorded truthfully, never fabricated.

    Returns:
        `dict`: The node's report, with its `status`, `reason`, `reason_code`,
        `checks` and the times it started and finished (UTC, ISO 8601).
    """
    started_at = _now()
    requested = _requested_gpus(environ)
    visible_raw = environ.get("CUDA_VISIBLE_DEVICES")
    gpu_requested = (
        (requested is not None and requested > 0)
        or bool(visible_raw and visible_raw.strip())
        or bool(nodes and nodes > 0)
    )
    nodes_requested = _nodes_requested(environ, nodes, gpu_requested)
    cuda_info = (cuda or load_cuda)(environ) if gpu_requested else _empty_cuda_info(environ)
    driver_info = _proc_gpu_info(root)
    smi = (
        _smi_gpu_info(environ)
        if gpu_requested
        else {"models": [], "driver": None, "count": None, "error": None}
    )
    models = _unique_clipped([*smi["models"], *driver_info["models"]], 32, 128)
    driver = smi["driver"] or driver_info["driver"]
    cuda_version = cuda_info.get("cuda")
    if gpu_requested and not cuda_version and smi["error"] is None:
        cuda_version = _smi_cuda_version(environ)
    gpu = {
        "requested": requested,
        "visible": cuda_info.get("visible"),
        "expected": cuda_info.get("expected"),
        "count": cuda_info.get("count"),
        "driver": driver,
        "cuda": cuda_version,
        "models": models,
        "names": cuda_info.get("names") or [],
        "error": cuda_info.get("error"),
        "error_kind": cuda_info.get("error_kind"),
    }
    if gpu_requested and models:
        # nvidia-smi may have failed; keep sysfs models regardless (degraded truthfully).
        gpu["models"] = models
    report: dict[str, Any] = {
        "started_at": started_at,
        "devices": _listdir(root / "dev/infiniband"),
        "hcas": _hcas(root / "sys/class/infiniband"),
        "verbs": verbs(),
        "node_gpus": _count(root / "proc/driver/nvidia/gpus"),
        # Names only: the values can contain site paths, hostnames and credentials.
        "nccl_env": sorted({_clip(name) for name in environ if name.startswith("NCCL_")})[
            :_MAX_ENTRIES
        ],
        "gpu": gpu,
        "gpu_scope": (
            _gpu_scope(gpu, smi.get("count"), _smi_mig_mode(environ))
            if gpu_requested
            else {"own": True}
        ),
        "ecc": _ecc_state(environ, gpu_requested),
        "xid": _xid_state(root, environ, gpu_requested),
        "nvlink": _nvlink_state(environ, gpu_requested),
        "peermem": _peermem_state(root),
        "nodes_requested": nodes_requested,
    }
    report["libraries"] = libraries()
    report["status"], report["reason"], report["reason_code"], checks = classify_full(
        report, gpu_required=gpu_requested, nodes=nodes_requested
    )
    report["checks"] = checks
    report["finished_at"] = _now()
    return report


def _empty_cuda_info(environ: Mapping[str, str]) -> dict[str, Any]:
    visible_raw = environ.get("CUDA_VISIBLE_DEVICES")
    visible = (
        [part.strip() for part in visible_raw.split(",") if part.strip()] if visible_raw else []
    )
    return {
        "visible": visible if visible_raw is not None else None,
        "expected": len(visible) if visible_raw is not None else None,
        "count": None,
        "cuda": None,
        "names": [],
        "error": None,
        "error_kind": None,
    }


def _requested_gpus(environ: Mapping[str, str]) -> int | None:
    raw = environ.get("NEST_GPU_REQUESTED")
    if raw is None or raw == "":
        return None
    if raw.isdecimal():
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _nodes_requested(
    environ: Mapping[str, str], nodes: int | None, gpu_requested: bool
) -> int | None:
    if nodes is not None:
        return nodes if nodes > 0 else 1
    raw = environ.get("NEST_INTERCONNECT_NODES")
    if raw and raw.isdecimal() and int(raw) > 0:
        return int(raw)
    return 1 if gpu_requested else None


def _proc_gpu_info(root: Path) -> dict[str, Any]:
    """GPU models from `/proc/driver/nvidia/gpus/*/information` and driver version."""
    models: list[str] = []
    gpu_dir = root / "proc/driver/nvidia/gpus"
    for name in _listdir(gpu_dir)[:16]:
        text = _read_text(gpu_dir / name / "information", 4096)
        if text is None:
            continue
        for line in text.splitlines():
            if line.strip().lower().startswith("model:"):
                model = line.split(":", 1)[1].strip()
                if model:
                    models.append(_clip(model))
                break
    driver = None
    version_text = _read_text(root / "proc/driver/nvidia/version", 4096)
    if version_text:
        match = re.search(r"Kernel Module\s+([0-9][0-9A-Za-z._-]*)", version_text)
        if match:
            driver = _clip(match.group(1))
        else:
            match = re.search(r"NVRM version:.*?\s([0-9]+\.[0-9]+(?:\.[0-9]+)?)", version_text)
            if match:
                driver = _clip(match.group(1))
    return {"models": models, "driver": driver}


def _smi_gpu_info(environ: Mapping[str, str]) -> dict[str, Any]:
    out, error = _run_command(
        [
            "nvidia-smi",
            "--query-gpu=index,name,uuid,driver_version,memory.total",
            "--format=csv,noheader,nounits",
        ],
        environ,
    )
    if out is None:
        return {"models": [], "driver": None, "count": None, "error": error}
    models: list[str] = []
    driver: str | None = None
    count = 0
    for line in out.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) >= 4:
            count += 1
            if parts[1]:
                models.append(_clip(parts[1]))
            if not driver and parts[3]:
                driver = _clip(parts[3])
    if not models and not driver:
        return {
            "models": [],
            "driver": None,
            "count": 0,
            "error": "nvidia-smi returned no GPU rows",
        }
    return {"models": models, "driver": driver, "count": count, "error": None}


def _smi_mig_mode(environ: Mapping[str, str]) -> bool | None:
    """Whether any node GPU `nvidia-smi` lists is in MIG mode; `None` when unreadable."""
    out, _error = _run_command(
        [
            "nvidia-smi",
            "--query-gpu=index,mig.mode.current",
            "--format=csv,noheader",
        ],
        environ,
    )
    if out is None:
        return None
    seen = False
    mig = False
    for line in out.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        seen = True
        if parts[-1].lower() == "enabled":
            mig = True
    return mig if seen else None


def _gpu_scope(gpu: Mapping[str, Any], listed: int | None, mig_mode: bool | None) -> dict[str, Any]:
    """
    Whether the GPUs `nvidia-smi` lists can be attributed to this job.

    `nvidia-smi` ignores `CUDA_VISIBLE_DEVICES`, so it lists every GPU on the node.
    ECC and NVLink checks are about the job's own GPUs only when that number equals
    the number the job holds here and none is in MIG mode; otherwise their results
    are information only. A visible `MIG-` device id also marks the job as using a
    MIG instance when the driver's MIG mode could not be read.
    """
    expected = gpu.get("expected")
    requested = gpu.get("requested")
    job_gpus = (
        expected
        if type(expected) is int and expected > 0
        else requested
        if type(requested) is int and requested > 0
        else None
    )
    visible = gpu.get("visible")
    visible_mig = isinstance(visible, list) and any(
        isinstance(part, str) and part.strip().upper().startswith("MIG-") for part in visible
    )
    own = (
        listed is not None
        and job_gpus is not None
        and listed == job_gpus
        and mig_mode is False
        and not visible_mig
    )
    return {
        "own": own,
        "nvidia_smi_gpus": listed,
        "job_gpus": job_gpus,
        "mig": mig_mode,
    }


def _smi_cuda_version(environ: Mapping[str, str]) -> str | None:
    out, _error = _run_command(["nvidia-smi"], environ)
    if out is None:
        return None
    match = re.search(r"CUDA Version:\s*([0-9]+\.[0-9]+(?:\.[0-9]+)?)", out[:16384])
    return match.group(1) if match else None


def _int_value(text: str) -> int | None:
    text = text.strip().strip("[]")
    if text.isdigit():
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _ecc_state(environ: Mapping[str, str], gpu_requested: bool) -> dict[str, Any]:
    if not gpu_requested:
        return {
            "readable": False,
            "uncorrected": None,
            "corrected": None,
            "error": "not checked (no GPU requested)",
        }
    out, error = _run_command(
        [
            "nvidia-smi",
            (
                "--query-gpu=index,ecc.errors.uncorrected.volatile.total,"
                "ecc.errors.corrected.volatile.total"
            ),
            "--format=csv,noheader,nounits",
        ],
        environ,
    )
    if out is None:
        return {"readable": False, "uncorrected": None, "corrected": None, "error": error}
    uncorrected = corrected = 0
    found = False
    for line in out.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        u, c = _int_value(parts[-2]), _int_value(parts[-1])
        if u is None and c is None:
            continue
        found = True
        uncorrected += u or 0
        corrected += c or 0
    if not found:
        return {
            "readable": False,
            "uncorrected": None,
            "corrected": None,
            "error": "ECC state is not reported by nvidia-smi",
        }
    return {"readable": True, "uncorrected": uncorrected, "corrected": corrected, "error": None}


def _xid_state(root: Path, environ: Mapping[str, str], gpu_requested: bool) -> dict[str, Any]:
    if not gpu_requested:
        return {
            "readable": False,
            "errors": None,
            "codes": [],
            "error": "not checked (no GPU requested)",
        }
    out, error = _run_command(["dmesg"], environ)
    source = "dmesg"
    if out is None:
        text = _read_text(root / "var/log/kern.log", 1024 * 1024)
        if text is not None:
            out, error, source = text, None, "kern.log"
    if out is None:
        return {"readable": False, "errors": None, "codes": [], "error": error}
    errors = 0
    codes: set[int] = set()
    for line in out.splitlines():
        if not re.search(r"NVRM:\s*Xid\b", line):
            continue
        errors += 1
        match = re.search(r"NVRM:\s*Xid[^)]*\):\s*([0-9]+)", line)
        if match is None:
            match = re.search(r"NVRM:\s*Xid[^:]*:\s*([0-9]+)", line)
        if match:
            try:
                codes.add(int(match.group(1)))
            except ValueError:
                pass
    return {
        "readable": True,
        "errors": errors,
        "codes": sorted(codes)[:32],
        "error": None,
        "source": source,
    }


def _nvlink_state(environ: Mapping[str, str], gpu_requested: bool) -> dict[str, Any]:
    if not gpu_requested:
        return {
            "readable": False,
            "links": None,
            "active": None,
            "error": "not checked (no GPU requested)",
        }
    links_out, links_error = _run_command(["nvidia-smi", "nvlink", "-s"], environ)
    # The topology is read only to tell whether the tool works; its lines are never stored.
    topo_out, topo_error = _run_command(["nvidia-smi", "topo", "-m"], environ)
    links = active = None
    if links_out is not None:
        link_lines = [
            line for line in links_out.splitlines() if re.match(r"^\s*Link\s+[0-9]+\s*:", line)
        ]
        links = len(link_lines)
        active = sum(
            1
            for line in link_lines
            if "GB/s" in line
            and "inactive" not in line.lower()
            and "not supported" not in line.lower()
        )
    error = None
    if links_out is None:
        error = links_error
    elif topo_out is None and error is None:
        error = topo_error
    readable = links is not None or topo_out is not None
    return {
        "readable": readable,
        "links": links,
        "active": active,
        "error": error if not readable else (links_error if links is None else None),
    }


def _peermem_state(root: Path) -> dict[str, Any]:
    module_dir = root / "sys/module"
    try:
        entries = os.listdir(module_dir)
    except OSError:
        entries = None
    if entries is not None:
        return {
            "readable": True,
            "loaded": "nvidia_peermem" in entries,
            "source": "sysfs",
            "error": None,
        }
    modules = _read_text(root / "proc/modules", 512 * 1024)
    if modules is None:
        return {
            "readable": False,
            "loaded": None,
            "source": None,
            "error": "module state is not readable",
        }
    names = {line.split()[0] for line in modules.splitlines() if line.split()}
    return {
        "readable": True,
        "loaded": "nvidia_peermem" in names,
        "source": "procfs",
        "error": None,
    }


def _unique_clipped(values: list[str], limit: int, width: int) -> list[str]:
    out: list[str] = []
    for value in values:
        clipped = _clip(str(value), width)
        if clipped and clipped not in out:
            out.append(clipped)
        if len(out) >= limit:
            break
    return out


def _fabric_code(report: Mapping[str, Any], status: str) -> str:
    devices, hcas, verbs = report["devices"], report["hcas"], report["verbs"]
    if status == PASS:
        return "rdma_passed"
    if status == UNSUPPORTED:
        return "no_rdma"
    if status == INCONCLUSIVE:
        return "ports_unreadable"
    if not verbs["loaded"]:
        return "verbs_unavailable"
    if not verbs["devices"]:
        return "verbs_no_device"
    if not any(name.startswith("uverbs") for name in devices):
        return "no_uverbs"
    if not any("ACTIVE" in port["state"] for hca in hcas for port in hca["ports"]):
        return "no_active_port"
    return "fabric_warn"


def classify(report: Mapping[str, Any], *, gpu_required: bool | None = None) -> tuple[str, str]:
    """A node report's status and a one-line reason (see [`interconnect.classify_full`])."""
    status, reason, _code, _checks = classify_full(report, gpu_required=gpu_required)
    return status, reason


def classify_full(
    report: Mapping[str, Any],
    *,
    gpu_required: bool | None = None,
    nodes: int | None = None,
) -> tuple[str, str, str, dict[str, str]]:
    """
    Classifies a node report.

    Returns:
        `tuple`: `(status, dynamic reason, constant reason code, checks)`.
        Multi-node fabric status and its reason stay exactly those of
        [`interconnect._classify_fabric`]. Unreadable optional GPU health checks
        (ECC, XID, NVLink) are recorded as `UNSUPPORTED` per check and are never
        claimed as success, but do not fail an otherwise passing call. Checks
        that do not apply to the call's shape stay recorded but do not decide its
        status: `nvidia_peermem` matters only across nodes, NVLink only when the
        node holds two or more GPUs. ECC and NVLink decide only when nvidia-smi
        lists the job's own GPUs (the node has as many as the job holds there and
        none is in MIG mode); otherwise they are informational and the node passes
        with the `gpu_scope_unattributed` reason code when nothing else decides it.
        XID errors are informational only and never change the status.
    """
    fabric_status, fabric_reason = _classify_fabric(report)
    gpu = report.get("gpu")
    if gpu_required is None:
        if isinstance(gpu, Mapping):
            gpu_required = bool(gpu.get("requested") or gpu.get("visible"))
        else:
            gpu_required = False
    if not gpu_required or not isinstance(gpu, Mapping):
        checks = {"fabric": fabric_status}
        if fabric_status == PASS:
            code = "all_passed"
        else:
            code = _fabric_code(report, fabric_status)
        return fabric_status, fabric_reason, code, checks

    nodes_requested = nodes
    if nodes_requested is None:
        raw_nodes = report.get("nodes_requested")
        nodes_requested = raw_nodes if type(raw_nodes) is int and raw_nodes > 0 else None
    multi_node = nodes_requested > 1 if nodes_requested is not None else False

    checks: dict[str, str] = {}
    gpu_reasons: dict[str, tuple[str, str]] = {}

    # GPU visibility and CUDA driver.
    visible = gpu.get("visible")
    expected = gpu.get("expected")
    count = gpu.get("count")
    requested = gpu.get("requested")
    error = str(gpu.get("error") or "")
    error_kind = gpu.get("error_kind")
    if not isinstance(visible, list) or not visible:
        checks["gpu_visibility"] = UNSUPPORTED
        gpu_reasons["gpu_visibility"] = (
            "gpu_not_visible",
            "no GPU is visible in the container (CUDA_VISIBLE_DEVICES is unset or empty)",
        )
    elif error_kind == "missing":
        checks["gpu_visibility"] = UNSUPPORTED
        gpu_reasons["gpu_visibility"] = (
            "gpu_driver_missing",
            f"the NVIDIA driver library could not be loaded: {error or 'libcuda.so.1 is not available'}",
        )
    elif count is None:
        if error_kind in ("init", "count", "error") or error:
            checks["gpu_visibility"] = WARN
            gpu_reasons["gpu_visibility"] = (
                "gpu_driver_error",
                f"CUDA driver check failed: {error or 'the driver could not be queried'}",
            )
        else:
            checks["gpu_visibility"] = INCONCLUSIVE
            gpu_reasons["gpu_visibility"] = (
                "inconclusive_generic",
                "CUDA driver device count could not be read",
            )
    elif count == 0:
        checks["gpu_visibility"] = UNSUPPORTED
        gpu_reasons["gpu_visibility"] = (
            "gpu_not_visible",
            "CUDA driver reports no GPU visible although CUDA_VISIBLE_DEVICES is set",
        )
    elif (expected is not None and count != expected) or (
        isinstance(requested, int) and expected is not None and expected < requested
    ):
        checks["gpu_visibility"] = WARN
        gpu_reasons["gpu_visibility"] = (
            "gpu_count_mismatch",
            (
                f"CUDA driver sees {count} GPU(s), but the job was assigned {expected} "
                f"(requested {requested})"
            ),
        )
    else:
        checks["gpu_visibility"] = PASS

    # GPU model, driver and CUDA version.
    models = gpu.get("models")
    driver = gpu.get("driver")
    cuda = gpu.get("cuda")
    have = {
        "model": isinstance(models, list) and bool(models),
        "driver": isinstance(driver, str) and bool(driver),
        "cuda": isinstance(cuda, str) and bool(cuda),
    }
    missing = [name for name, present in have.items() if not present]
    if not missing:
        checks["gpu_details"] = PASS
    elif len(missing) == len(have):
        checks["gpu_details"] = UNSUPPORTED
        gpu_reasons["gpu_details"] = (
            "gpu_details_unreadable",
            (
                "GPU model, driver version and CUDA version could not be read "
                "(nvidia-smi absent and no NVIDIA procfs entries)"
            ),
        )
    else:
        checks["gpu_details"] = WARN
        gpu_reasons["gpu_details"] = (
            "gpu_details_partial",
            f"GPU details incomplete; could not read: {', '.join(missing)}",
        )

    # Optional health checks: readable faults warn; unreadable checks are recorded
    # as UNSUPPORTED and never claimed as passing.
    ecc_raw = report.get("ecc")
    ecc: Mapping[str, Any] = ecc_raw if isinstance(ecc_raw, Mapping) else {}
    if ecc.get("readable") and isinstance(ecc.get("uncorrected"), int):
        if ecc["uncorrected"] > 0:
            checks["ecc"] = WARN
            gpu_reasons["ecc"] = (
                "ecc_uncorrected",
                f"{ecc['uncorrected']} uncorrected ECC error(s) reported",
            )
        else:
            checks["ecc"] = PASS
    else:
        checks["ecc"] = UNSUPPORTED

    xid_raw = report.get("xid")
    xid: Mapping[str, Any] = xid_raw if isinstance(xid_raw, Mapping) else {}
    codes = xid.get("codes") or []
    listed = f" ({', '.join(str(code) for code in codes[:8])})" if codes else ""
    if xid.get("readable") and type(xid.get("errors")) is int:
        if xid["errors"] > 0:
            # The kernel log covers the whole boot and every GPU on the node, and
            # its timestamps cannot be compared reliably with this job's start, so
            # XID entries are always information and never decide the status.
            checks["xid"] = WARN
            gpu_reasons["xid"] = (
                "xid_errors",
                f"{xid['errors']} XID error(s) recorded in the kernel log{listed}",
            )
        else:
            checks["xid"] = PASS
    else:
        checks["xid"] = UNSUPPORTED

    nvlink_raw = report.get("nvlink")
    nvlink: Mapping[str, Any] = nvlink_raw if isinstance(nvlink_raw, Mapping) else {}
    links, active = nvlink.get("links"), nvlink.get("active")
    if nvlink.get("readable") and type(links) is int and type(active) is int:
        if active < links:
            checks["nvlink"] = WARN
            gpu_reasons["nvlink"] = (
                "nvlink_inactive",
                f"{active} of {links} NVLink link(s) active",
            )
        else:
            checks["nvlink"] = PASS
    else:
        # Topology alone does not report link health; an unsupported check is recorded
        # as UNSUPPORTED, never as a pass.
        checks["nvlink"] = UNSUPPORTED

    peermem_raw = report.get("peermem")
    peermem: Mapping[str, Any] = peermem_raw if isinstance(peermem_raw, Mapping) else {}
    if peermem.get("readable") and isinstance(peermem.get("loaded"), bool):
        if peermem["loaded"]:
            checks["peermem"] = PASS
        else:
            checks["peermem"] = WARN
            gpu_reasons["peermem"] = (
                "peermem_missing",
                "nvidia_peermem is not loaded in the kernel",
            )
    else:
        checks["peermem"] = UNSUPPORTED

    checks["fabric"] = fabric_status

    # ECC and NVLink decide the result only when nvidia-smi lists the job's own
    # GPUs: the node has as many GPUs as this job holds there and none is in MIG
    # mode. Otherwise they are recorded for information only and never change the
    # status. XID errors are information only always, since a kernel log line
    # cannot be attributed to a job reliably.
    scope_raw = report.get("gpu_scope")
    scope_own = True
    if isinstance(scope_raw, Mapping) and "own" in scope_raw:
        scope_own = scope_raw.get("own") is True
    assigned = [
        value
        for value in (requested, expected, count, len(visible) if isinstance(visible, list) else 0)
        if type(value) is int and value > 0
    ]
    gpus_on_node = max(assigned, default=0)
    applicable_health: list[str] = []
    if scope_own:
        applicable_health.append("ecc")
        if gpus_on_node >= 2:
            applicable_health.append("nvlink")
    if multi_node:
        applicable_health.append("peermem")

    # Overall status: required visibility/details checks, applicable readable health
    # faults, and for multi-node calls the existing fabric classification.
    # Unreadable optional checks and informational checks do not downgrade it.
    candidates: list[tuple[str, str, str]] = []
    for name in ("gpu_visibility", "gpu_details"):
        status = checks[name]
        if status != PASS:
            code, reason = gpu_reasons.get(name, ("warning_generic", f"{name} {status}"))
            candidates.append((status, reason, code))
    for name in applicable_health:
        if checks[name] == WARN:
            code, reason = gpu_reasons.get(name, ("warning_generic", f"{name} warning"))
            candidates.append((WARN, reason, code))
    if multi_node:
        candidates.append((fabric_status, fabric_reason, _fabric_code(report, fabric_status)))

    if not candidates or all(status == PASS for status, _r, _c in candidates):
        if not scope_own:
            code = "gpu_scope_unattributed"
            return PASS, REASON_PHRASES[code], code, checks
        if multi_node:
            return PASS, fabric_reason, "all_passed", checks
        count_text = gpu.get("count")
        model = models[0] if isinstance(models, list) and models else "GPU"
        reason = (
            f"{model} visible through the CUDA driver ({count_text or len(visible)} device(s), "
            f"driver {driver or 'unknown'}, CUDA {cuda or 'unknown'}); "
            "static capability check, transport use is not observed"
        )
        return PASS, reason, "all_passed", checks

    worst_severity = max(_SEVERITY[status] for status, _reason, _code in candidates)
    if multi_node and fabric_status != PASS and _SEVERITY[fabric_status] == worst_severity:
        # Keep the existing multi-node fabric status and reason when it is the worst
        # result (ties included), as before GPU checks existed.
        return fabric_status, fabric_reason, _fabric_code(report, fabric_status), checks
    for status, reason, code in candidates:
        if _SEVERITY[status] == worst_severity:
            return status, reason, code, checks
    return PASS, fabric_reason, "all_passed", checks


def _classify_fabric(report: Mapping[str, Any]) -> tuple[str, str]:
    """The existing multi-node RDMA fabric classification, unchanged."""
    devices, hcas, verbs = report["devices"], report["hcas"], report["verbs"]
    if not devices and not hcas:
        return UNSUPPORTED, (
            "no RDMA device is visible in the container (/dev/infiniband is absent or "
            "empty); NCCL could only use TCP sockets" + _STATIC
        )
    names = ", ".join(hca["name"] for hca in hcas[:12]) or "none in sysfs"
    if not verbs["loaded"]:
        return WARN, (
            f"{len(hcas)} HCA(s) visible ({names}) but libibverbs does not load in the "
            "runtime image; NCCL would likely fall back to TCP sockets" + _STATIC
        )
    if not verbs["devices"]:
        return WARN, (
            f"libibverbs loads but lists no device although {len(hcas)} HCA(s) are visible "
            f"({names}); the provider library (for example libmlx5) may be missing. NCCL "
            "would likely fall back to TCP sockets" + _STATIC
        )
    if not any(name.startswith("uverbs") for name in devices):
        return WARN, (
            "libibverbs lists devices but /dev/infiniband has no uverbs device; NCCL "
            "cannot open the HCAs and would likely fall back to TCP sockets" + _STATIC
        )
    ports = [port for hca in hcas for port in hca["ports"]]
    if not ports or any(port["state"] is None for port in ports):
        return INCONCLUSIVE, "verbs lists devices, but the HCA port states are unreadable"
    active = [port for port in ports if "ACTIVE" in port["state"]]
    if not active:
        return WARN, (
            f"verbs lists {len(verbs['devices'])} device(s) but no IB/RoCE port is active; "
            "NCCL would likely fall back to TCP sockets" + _STATIC
        )
    ib = sum(port["link_layer"] == "InfiniBand" for port in active)
    return PASS, (
        f"verbs lists {len(verbs['devices'])} device(s); {len(active)} active port(s) "
        f"(InfiniBand {ib}, RoCE/Ethernet {len(active) - ib}). The stack is present; "
        "transport use is not checked"
    )


def summarize(
    job_dir: Path,
    mode: str,
    nodes: int,
    probe_status: int,
    provenance: Mapping[str, str] | None = None,
) -> int:
    """
    Combines the per-node reports into `interconnect.json`, logs it, and in `fail`
    mode refuses a call whose status is not `PASS` by publishing an
    [`interconnect.InterconnectPreflightError`] as its result and outcome.

    Args:
        job_dir (`Path`): The attempt's artifact directory.
        mode (`str`): `warn` or `fail`.
        nodes (`int`): Nodes of the call.
        probe_status (`int`): Exit status of the probe step; `124` or `137` when it
            ran out of time.
        provenance (`Mapping[str, str]`, *optional*): What the report is about, keyed
            as the values of [`interconnect.PROVENANCE`]: the Platform ID, Slurm job
            ID, runtime image SHA-256, and when the preflight started.

    Returns:
        `int`: `0` to start the function or ranks, or [`interconnect.REFUSED_EXIT`].
    """
    if mode not in ("warn", "fail") or nodes < 1:
        raise ValueError("summarize needs mode warn or fail and at least one node")
    reports: list[dict[str, Any]] = []
    missing: list[int] = []
    for node in range(nodes):
        report = _read_node(job_dir / NODE_DIR / f"node-{node}.json")
        if report is None:
            missing.append(node)
        else:
            reports.append({"node": node, **report})

    if missing:
        listed = ", ".join(map(str, missing[:16]))
        why = (
            "within the preflight time limit"
            if probe_status in (124, 137)
            else f"(probe step exit status {probe_status})"
        )
        status, reason = INCONCLUSIVE, f"node(s) {listed} of {nodes} did not report {why}"
        reason_code = "nodes_missing_timeout" if probe_status in (124, 137) else "nodes_missing"
    else:
        worst = max(reports, key=lambda report: _SEVERITY[report["status"]])
        if worst["status"] == PASS:
            # Passing nodes tie; a node whose GPUs cannot be attributed decides over
            # one whose own GPUs passed, whatever its node number.
            worst = next(
                (
                    report
                    for report in reports
                    if _report_reason_code(report) == "gpu_scope_unattributed"
                ),
                worst,
            )
        status = worst["status"]
        reason = f"node {worst['node']}: {worst['reason']}"
        reason_code = _report_reason_code(worst)

    summary = {
        "nest_interconnect": REPORT_VERSION,
        "status": status,
        "reason": reason,
        "reason_code": reason_code,
        "mode": mode,
        "node_count": nodes,
        **{key: _clip(value) for key, value in (provenance or {}).items() if value},
        "finished_at": _now(),
        "nodes": reports,
    }
    with outcome.publish(job_dir / REPORT_FILE) as f:
        f.write(json.dumps(summary, indent=1).encode())

    for report in reports:
        logger.info(
            "Interconnect node=%s status=%s devices=%s hcas=%s verbs=%s "
            "node_gpus=%s nccl_env=%s gpu_models=%s gpu_count=%s "
            "gpu_driver=%s gpu_cuda=%s ecc=%s xid=%s nvlink=%s peermem=%s",
            report["node"],
            report["status"],
            ",".join(report["devices"]) or "none",
            ",".join(_hca_label(hca) for hca in report["hcas"]) or "none",
            _verbs_label(report["verbs"]),
            report["node_gpus"],
            ",".join(report.get("nccl_env") or ()) or "none",
            ",".join(report.get("gpu", {}).get("models", []) or []) or "unknown",
            report.get("gpu", {}).get("count"),
            report.get("gpu", {}).get("driver") or "unknown",
            report.get("gpu", {}).get("cuda") or "unknown",
            _ecc_label(report),
            _xid_label(report),
            _nvlink_label(report),
            _peermem_label(report),
        )
    log = logger.info if status == PASS else logger.warning
    log("Interconnect preflight status=%s mode=%s nodes=%s: %s", status, mode, nodes, reason)

    if mode == "fail" and status != PASS:
        from .worker import _write_error

        phrase = REASON_PHRASES.get(reason_code, REASON_PHRASES["warning_generic"])
        if missing:
            if len(missing) == 1:
                where = f"node {missing[0]}"
            else:
                listed_nodes = ", ".join(str(node) for node in missing[:16])
                suffix = ", ..." if len(missing) > 16 else ""
                where = f"nodes {listed_nodes}{suffix}"
        else:
            where = f"node {worst['node']}"
        error = InterconnectPreflightError(
            f"Interconnect preflight {status} on {where}: {phrase}. The Platform requires a "
            f"passing preflight, so neither the function nor any rank was started; the full "
            f"report is {REPORT_FILE} in the execution's artifact directory"
        )
        _write_error(job_dir / "output.pkl", error)
        logger.error("Interconnect preflight refused the call; no function or rank was started")
        return REFUSED_EXIT
    return 0


def _ecc_label(report: Mapping[str, Any]) -> str:
    ecc = report.get("ecc")
    if not isinstance(ecc, Mapping) or not ecc.get("readable"):
        return "unreadable"
    return f"{ecc.get('uncorrected')}/{ecc.get('corrected')}"


def _xid_label(report: Mapping[str, Any]) -> str:
    xid = report.get("xid")
    if not isinstance(xid, Mapping) or not xid.get("readable"):
        return "unreadable"
    return str(xid.get("errors"))


def _nvlink_label(report: Mapping[str, Any]) -> str:
    nvlink = report.get("nvlink")
    if not isinstance(nvlink, Mapping) or not nvlink.get("readable"):
        return "unreadable"
    return f"{nvlink.get('active')}/{nvlink.get('links')}"


def _peermem_label(report: Mapping[str, Any]) -> str:
    peermem = report.get("peermem")
    if not isinstance(peermem, Mapping) or not peermem.get("readable"):
        return "unreadable"
    return "loaded" if peermem.get("loaded") else "missing"


def _report_reason_code(report: Mapping[str, Any]) -> str:
    """The validated constant reason code of one node report, or a derived one."""
    status = report.get("status")
    code = report.get("reason_code")
    if isinstance(code, str) and REASON_STATUS.get(code) == status:
        return code
    checks = report.get("checks")
    if isinstance(checks, Mapping):
        for name, fallback in (
            ("gpu_visibility", "gpu_driver_error"),
            ("gpu_details", "gpu_details_partial"),
            ("ecc", "ecc_uncorrected"),
            ("xid", "xid_errors"),
            ("nvlink", "nvlink_inactive"),
            ("peermem", "peermem_missing"),
            ("fabric", "fabric_warn"),
        ):
            if checks.get(name) == status:
                if status == PASS:
                    return "all_passed"
                if status == UNSUPPORTED and name == "fabric":
                    return "no_rdma"
                if status == UNSUPPORTED and name == "gpu_visibility":
                    return "gpu_not_visible"
                if status == UNSUPPORTED and name == "gpu_details":
                    return "gpu_details_unreadable"
                if status == INCONCLUSIVE and name == "fabric":
                    return "ports_unreadable"
                return fallback
    if status == PASS:
        return "all_passed"
    if status == SKIPPED:
        return "skipped_other"
    if status == UNSUPPORTED:
        return "unsupported_generic"
    if status == INCONCLUSIVE:
        return "inconclusive_generic"
    return "warning_generic"


def _loads_bounded(data: bytes) -> Any:
    """Parses JSON without recursion on deeply nested untrusted input."""
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError("JSON document is too large")
    text = data.decode("utf-8")
    if not _json_depth_ok(text):
        raise ValueError("JSON document is nested too deeply")
    return json.loads(text, parse_constant=_reject_constant)


def _json_depth_ok(text: str) -> bool:
    depth = 0
    in_string = False
    escape = False
    for ch in text:
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > _MAX_JSON_DEPTH:
                return False
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                return False
    return True


def _read_node(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as f:
            data = f.read(_MAX_NODE_REPORT + 1)
        if len(data) > _MAX_NODE_REPORT:
            return None
        report = _loads_bounded(data)
    except OSError, ValueError, RecursionError:
        return None
    return report if _well_formed(report) else None


def _well_formed(report: Any) -> bool:
    """Whether a node report has every field `summarize` reads, with its type."""
    if not isinstance(report, dict):
        return False

    def strings(value: Any, limit: int = _MAX_ENTRIES) -> bool:
        return (
            isinstance(value, list)
            and len(value) <= limit
            and all(isinstance(item, str) and len(item) <= _MAX_VALUE for item in value)
        )

    def port(value: Any) -> bool:
        return (
            isinstance(value, dict)
            and isinstance(value.get("port"), str)
            and all(key in value for key in ("state", "link_layer"))
            and all(isinstance(value[key], str | None) for key in ("state", "link_layer"))
        )

    def hca(value: Any) -> bool:
        return (
            isinstance(value, dict)
            and isinstance(value.get("name"), str)
            and isinstance(value.get("ports"), list)
            and len(value["ports"]) <= 16
            and all(port(item) for item in value["ports"])
        )

    nccl_env = report.get("nccl_env")
    nccl_ok = (
        isinstance(nccl_env, list)
        and len(nccl_env) <= _MAX_ENTRIES
        and all(isinstance(name, str) and len(name) <= _MAX_VALUE for name in nccl_env)
    ) or (
        isinstance(nccl_env, dict)
        and len(nccl_env) <= _MAX_ENTRIES
        and all(
            isinstance(key, str)
            and len(key) <= _MAX_VALUE
            and isinstance(value, str)
            and len(value) <= _MAX_VALUE
            for key, value in nccl_env.items()
        )
    )
    verbs = report.get("verbs")
    if not (
        report.get("status") in _SEVERITY
        and isinstance(report.get("reason"), str)
        and len(report["reason"]) <= 1024
        and strings(report.get("devices"))
        and isinstance(report.get("hcas"), list)
        and len(report["hcas"]) <= _MAX_ENTRIES
        and all(hca(item) for item in report["hcas"])
        and isinstance(verbs, dict)
        and isinstance(verbs.get("loaded"), bool)
        and strings(verbs.get("devices"))
        and "node_gpus" in report
        and (report["node_gpus"] is None or type(report["node_gpus"]) is int)
        and nccl_ok
    ):
        return False
    # New GPU/check fields are optional, so older node reports still summarize.
    checks = report.get("checks")
    if checks is not None:
        if not isinstance(checks, dict) or len(checks) > len(CHECK_NAMES):
            return False
        if not all(
            isinstance(name, str) and name in CHECK_NAMES and status in _SEVERITY
            for name, status in checks.items()
        ):
            return False
    reason_code = report.get("reason_code")
    if reason_code is not None and (
        not isinstance(reason_code, str) or reason_code not in REASON_PHRASES
    ):
        return False
    nodes_requested = report.get("nodes_requested")
    if nodes_requested is not None and (
        type(nodes_requested) is not int or not 1 <= nodes_requested <= MAX_NODES
    ):
        return False
    for key in ("gpu", "ecc", "xid", "nvlink", "peermem"):
        if key in report and not isinstance(report[key], dict):
            return False
    return True


# Validating and normalizing a worker report for storage and APIs ----------------


def _reject_constant(value: str) -> Any:
    raise InvalidInterconnectReport(f"invalid JSON constant {value}")


def parse_report(raw: bytes | bytearray | str | Mapping[str, Any]) -> dict[str, Any]:
    """
    Re-validates an untrusted worker `interconnect.json` and returns a bounded,
    sanitized report for storage and APIs. Retained text fields must fit the format
    table in `TEXT_FORMATS`; values that do not fit are dropped, the rest of the
    report stays, and `dropped_values` counts them without changing a status.

    Raises:
        [`interconnect.InvalidInterconnectReport`]: If the report exceeds
            [`interconnect.MAX_REPORT_BYTES`], is not valid JSON, has an unknown
            status or misses required fields, or is structurally inconsistent.
    """
    if isinstance(raw, Mapping):
        data: Any = dict(raw)
    else:
        if isinstance(raw, str):
            raw_bytes = raw.encode("utf-8")
        else:
            raw_bytes = bytes(raw)
        if len(raw_bytes) > MAX_REPORT_BYTES:
            raise InvalidInterconnectReport(f"interconnect report exceeds {MAX_REPORT_BYTES} bytes")
        try:
            data = _loads_bounded(raw_bytes)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise InvalidInterconnectReport(
                f"interconnect report is not valid JSON: {exc}"
            ) from None
    if not isinstance(data, dict):
        raise InvalidInterconnectReport("interconnect report must be a JSON object")
    if data.get("nest_interconnect") != REPORT_VERSION:
        raise InvalidInterconnectReport("unsupported interconnect report version")
    status = data.get("status")
    if TEXT_FORMATS["report.status"](status) is None:
        raise InvalidInterconnectReport("unknown interconnect status")
    reason = data.get("reason")
    if not isinstance(reason, str) or len(reason) > 1024:
        raise InvalidInterconnectReport("interconnect report reason is missing or too long")
    drops = _Drops()
    if status == SKIPPED:
        normalized = _normalize_skipped(data, drops)
        _check_normalized_size(normalized)
        return normalized
    nodes_raw = data.get("nodes")
    if not isinstance(nodes_raw, list) or len(nodes_raw) > MAX_NODES:
        raise InvalidInterconnectReport("interconnect report has no valid nodes list")
    expected = data.get("node_count", len(nodes_raw))
    if type(expected) is not int or not (1 <= expected <= MAX_NODES):
        raise InvalidInterconnectReport("interconnect report has an invalid node_count")
    if expected < len(nodes_raw):
        raise InvalidInterconnectReport("interconnect report lists more nodes than node_count")
    nodes = [_normalize_node(item, drops) for item in nodes_raw]
    if len({node["node"] for node in nodes}) != len(nodes):
        raise InvalidInterconnectReport("interconnect report has duplicate node numbers")
    nodes.sort(key=lambda node: node["node"])
    if len(nodes) < expected:
        if status != INCONCLUSIVE:
            raise InvalidInterconnectReport("incomplete node reports must be INCONCLUSIVE")
    else:
        worst = max((node["status"] for node in nodes), key=lambda s: _SEVERITY[s])
        if status != worst:
            raise InvalidInterconnectReport("call status does not match its worst node report")
    code = data.get("reason_code")
    if not isinstance(code, str) or REASON_STATUS.get(code) != status:
        if len(nodes) < expected:
            code = "nodes_missing"
        else:
            code = _fallback_code(status, nodes)
    mode = _clean_text(data.get("mode"), "report.mode", drops)
    started_at = _clean_text(data.get("started_at"), "report.started_at", drops)
    finished_at = _clean_text(data.get("finished_at"), "report.finished_at", drops)
    reported_at = _clean_text(data.get("recorded_at"), "report.recorded_at", drops)
    normalized = {
        "status": status,
        "reason": REASON_PHRASES[code],
        "reason_code": code,
        "mode": mode,
        "node_count": expected,
        "recorded_at": finished_at or reported_at or _now(),
        "started_at": started_at,
        "finished_at": finished_at,
        "platform_id": _clean_text(data.get("platform_id"), "report.platform_id", drops),
        "slurm_job_id": _clean_text(data.get("slurm_job_id"), "report.slurm_job_id", drops),
        "image_sha256": _clean_text(data.get("image_sha256"), "report.image_sha256", drops),
        "nodes": nodes,
        "dropped_values": drops.count,
    }
    _check_normalized_size(normalized)
    return normalized


def _normalize_skipped(data: Mapping[str, Any], drops: _Drops) -> dict[str, Any]:
    raw_reason = str(data.get("reason") or "")
    code_in = data.get("reason_code")
    if isinstance(code_in, str) and REASON_STATUS.get(code_in) == SKIPPED:
        code = code_in
    elif raw_reason == "disabled by the Platform":
        code = "skipped_off"
    elif raw_reason == "CPU-only call":
        code = "skipped_cpu_only"
    else:
        code = "skipped_other"
    return {
        "status": SKIPPED,
        "reason": REASON_PHRASES[code],
        "reason_code": code,
        "mode": None,
        "node_count": 0,
        "recorded_at": _clean_text(data.get("recorded_at"), "report.recorded_at", drops) or _now(),
        "started_at": None,
        "finished_at": None,
        "platform_id": _clean_text(data.get("platform_id"), "report.platform_id", drops),
        "slurm_job_id": _clean_text(data.get("slurm_job_id"), "report.slurm_job_id", drops),
        "image_sha256": None,
        "nodes": [],
        "dropped_values": drops.count,
    }


def _check_normalized_size(report: Mapping[str, Any]) -> None:
    if (
        len(json.dumps(report, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        > MAX_REPORT_BYTES
    ):
        raise InvalidInterconnectReport(
            f"interconnect report exceeds {MAX_REPORT_BYTES} bytes after validation"
        )


def _normalize_node(node: Any, drops: _Drops) -> dict[str, Any]:
    if not isinstance(node, dict):
        raise InvalidInterconnectReport("node report must be an object")
    number = node.get("node")
    status = node.get("status")
    if type(number) is not int or not 0 <= number < MAX_NODES:
        raise InvalidInterconnectReport("node report has an invalid node number")
    if TEXT_FORMATS["node.status"](status) is None:
        raise InvalidInterconnectReport("node report has an invalid status")
    devices = _string_list(node.get("devices"), "node.devices", 64, drops, strict=True)
    verbs = _normalize_verbs(node.get("verbs"), drops, strict=True)
    hcas = _normalize_hcas(node.get("hcas"), drops, strict=True)
    node_gpus = node.get("node_gpus")
    if node_gpus is not None and (type(node_gpus) is not int or not 0 <= node_gpus <= 100000):
        raise InvalidInterconnectReport("node report has an invalid node_gpus count")
    checks = _normalize_checks(node.get("checks"), drops, strict=True)
    gpu = _normalize_gpu(node.get("gpu"), drops, strict=True)
    ecc = _normalize_ecc(node.get("ecc"), strict=True)
    xid = _normalize_xid(node.get("xid"), strict=True)
    nvlink = _normalize_nvlink(node.get("nvlink"), strict=True)
    peermem = _normalize_peermem(node.get("peermem"), strict=True)
    code_in = node.get("reason_code")
    if isinstance(code_in, str) and REASON_STATUS.get(code_in) == status:
        code = code_in
    else:
        code = _fallback_code(status, [{"status": status, "checks": checks}])
    libraries = _normalize_libraries(node.get("libraries"), drops, strict=True)
    nccl_env = _normalize_nccl_env(node.get("nccl_env"), drops, strict=True)
    return {
        "node": number,
        "status": status,
        "reason": REASON_PHRASES[code],
        "reason_code": code,
        "started_at": _clean_text(node.get("started_at"), "node.started_at", drops),
        "finished_at": _clean_text(node.get("finished_at"), "node.finished_at", drops),
        "devices": devices,
        "hcas": hcas,
        "verbs": verbs,
        "node_gpus": node_gpus,
        "gpu": gpu,
        "ecc": ecc,
        "xid": xid,
        "nvlink": nvlink,
        "peermem": peermem,
        "checks": checks,
        "libraries": libraries,
        "nccl_env": nccl_env,
    }


def _normalize_verbs(value: Any, drops: _Drops, *, strict: bool) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not isinstance(value.get("loaded"), bool):
        if strict:
            raise InvalidInterconnectReport("node report has invalid verbs state")
        drops.add()
        return {"loaded": False, "devices": []}
    return {
        "loaded": value["loaded"],
        "devices": _string_list(
            value.get("devices"), "node.verbs.devices", 64, drops, strict=strict
        ),
    }


def _normalize_hcas(value: Any, drops: _Drops, *, strict: bool) -> list[dict[str, Any]]:
    if value is None:
        if strict:
            raise InvalidInterconnectReport("node report has invalid hcas")
        return []
    if not isinstance(value, list) or len(value) > 64:
        if strict:
            raise InvalidInterconnectReport("node report has invalid hcas")
        drops.add()
        return []
    hcas: list[dict[str, Any]] = []
    for hca in value:
        clean = _normalize_hca(hca, drops, strict=strict)
        if clean is not None:
            hcas.append(clean)
    return hcas


def _normalize_hca(hca: Any, drops: _Drops, *, strict: bool) -> dict[str, Any] | None:
    if not isinstance(hca, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has an invalid HCA")
        drops.add()
        return None
    ports_in = hca.get("ports")
    ports: list[dict[str, Any]] = []
    if not isinstance(ports_in, list) or len(ports_in) > 32:
        if strict:
            raise InvalidInterconnectReport("node report has an invalid HCA")
        if ports_in is not None:
            drops.add()
    else:
        for port in ports_in:
            clean = _normalize_port(port, drops, strict=strict)
            if clean is not None:
                ports.append(clean)
    name = _clean_text(hca.get("name"), "node.hcas.name", drops)
    if name is None:
        return None
    return {"name": name, "ports": ports}


def _normalize_port(port: Any, drops: _Drops, *, strict: bool) -> dict[str, Any] | None:
    if not isinstance(port, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has an invalid HCA port")
        drops.add()
        return None
    port_name = _clean_text(port.get("port"), "node.hcas.port", drops)
    state = _clean_text(port.get("state"), "node.hcas.state", drops)
    link_layer = _clean_text(port.get("link_layer"), "node.hcas.link_layer", drops)
    rate = _clean_text(port.get("rate"), "node.hcas.rate", drops)
    if port_name is None:
        return None
    return {"port": port_name, "state": state, "link_layer": link_layer, "rate": rate}


def _normalize_checks(value: Any, drops: _Drops, *, strict: bool) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has invalid checks")
        drops.add()
        return {}
    checks: dict[str, str] = {}
    for name, status in value.items():
        clean_name = _clean_text(name, "node.checks.name", drops)
        clean_status = _clean_text(status, "node.checks.status", drops)
        if clean_name is not None and clean_status is not None:
            checks[clean_name] = clean_status
    return checks


def _normalize_gpu(value: Any, drops: _Drops, *, strict: bool) -> dict[str, Any]:
    default: dict[str, Any] = {
        "requested": None,
        "visible": None,
        "expected": None,
        "count": None,
        "driver": None,
        "cuda": None,
        "models": [],
        "names": [],
    }
    if value is None:
        return default
    if not isinstance(value, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has invalid GPU state")
        drops.add()
        return default
    visible_in = value.get("visible")
    if visible_in is None:
        visible: list[str] | None = None
    elif isinstance(visible_in, list) and len(visible_in) <= 64:
        visible = _string_list(visible_in, "node.gpu.visible", 64, drops, strict=strict)
    else:
        if strict:
            raise InvalidInterconnectReport("node report has invalid visible GPU list")
        drops.add()
        visible = None
    models = _string_list(value.get("models"), "node.gpu.models", 32, drops, strict=strict)
    names = _string_list(value.get("names"), "node.gpu.names", 32, drops, strict=strict)
    return {
        "requested": _bounded_int(value.get("requested"), 0, 10000),
        "visible": visible,
        "expected": _bounded_int(value.get("expected"), 0, 10000),
        "count": _bounded_int(value.get("count"), 0, 10000),
        "driver": _clean_text(value.get("driver"), "node.gpu.driver", drops),
        "cuda": _clean_text(value.get("cuda"), "node.gpu.cuda", drops),
        "models": models,
        "names": names,
    }


def _normalize_ecc(value: Any, *, strict: bool) -> dict[str, Any]:
    if value is None:
        return {"readable": False, "uncorrected": None, "corrected": None}
    if not isinstance(value, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has invalid ECC state")
        return {"readable": False, "uncorrected": None, "corrected": None}
    readable = value.get("readable") is True
    return {
        "readable": readable,
        "uncorrected": _bounded_int(value.get("uncorrected"), 0, 2**31 - 1) if readable else None,
        "corrected": _bounded_int(value.get("corrected"), 0, 2**31 - 1) if readable else None,
    }


def _normalize_xid(value: Any, *, strict: bool) -> dict[str, Any]:
    if value is None:
        return {"readable": False, "errors": None, "codes": []}
    if not isinstance(value, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has invalid XID state")
        return {"readable": False, "errors": None, "codes": []}
    readable = value.get("readable") is True
    codes_in = value.get("codes")
    if codes_in is None:
        codes_in = []
    if not isinstance(codes_in, list) or len(codes_in) > 32:
        if strict:
            raise InvalidInterconnectReport("node report has invalid XID codes")
        codes_in = []
    codes: list[int] = []
    for code in codes_in:
        parsed = _bounded_int(code, 0, 2**31 - 1)
        if parsed is not None and parsed not in codes:
            codes.append(parsed)
    return {
        "readable": readable,
        "errors": _bounded_int(value.get("errors"), 0, 2**31 - 1) if readable else None,
        "codes": sorted(codes) if readable else [],
    }


def _normalize_nvlink(value: Any, *, strict: bool) -> dict[str, Any]:
    if value is None:
        return {"readable": False, "links": None, "active": None}
    if not isinstance(value, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has invalid NVLink state")
        return {"readable": False, "links": None, "active": None}
    readable = value.get("readable") is True
    return {
        "readable": readable,
        "links": _bounded_int(value.get("links"), 0, 10000) if readable else None,
        "active": _bounded_int(value.get("active"), 0, 10000) if readable else None,
    }


def _normalize_peermem(value: Any, *, strict: bool) -> dict[str, Any]:
    if value is None:
        return {"readable": False, "loaded": None}
    if not isinstance(value, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has invalid peermem state")
        return {"readable": False, "loaded": None}
    readable = value.get("readable") is True
    loaded = value.get("loaded")
    return {
        "readable": readable,
        "loaded": loaded if readable and isinstance(loaded, bool) else None,
    }


def _normalize_libraries(value: Any, drops: _Drops, *, strict: bool) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        if strict:
            raise InvalidInterconnectReport("node report has invalid libraries")
        drops.add()
        return {}
    out: dict[str, Any] = {}
    for name in value:
        if TEXT_FORMATS["node.libraries.name"](name) is None:
            drops.add()
    for name in LIBRARIES:
        entry = value.get(name)
        if not isinstance(entry, Mapping) or not isinstance(entry.get("loaded"), bool):
            continue
        item: dict[str, Any] = {"loaded": entry["loaded"]}
        version_raw = entry.get("version")
        if version_raw is not None:
            version = _clean_text(version_raw, "node.libraries.version", drops)
            if version is not None:
                item["version"] = version
        if name == "libibverbs.so.1":
            providers_in = entry.get("providers")
            if providers_in is None:
                item["providers"] = []
            elif not isinstance(providers_in, list) or len(providers_in) > 32:
                if strict:
                    raise InvalidInterconnectReport("report field is not a bounded string list")
                drops.add()
                item["providers"] = []
            else:
                item["providers"] = _string_list(
                    providers_in, "node.libraries.providers", 32, drops, strict=strict
                )
        out[name] = item
    return out


def _valid_nccl_name(name: Any) -> bool:
    """An environment variable name only: `NCCL_*`, never a `NAME=value` string."""
    return TEXT_FORMATS["node.nccl_env"](name) is not None


def _normalize_nccl_env(value: Any, drops: _Drops, *, strict: bool) -> list[str]:
    """The names of set `NCCL_*` variables, never their values."""
    if value is None:
        return []
    if isinstance(value, Mapping):
        names = list(value.keys())
    elif isinstance(value, list):
        if len(value) > 64:
            if strict:
                raise InvalidInterconnectReport("node report has invalid nccl_env")
            drops.add()
            names = value[:64]
        else:
            names = value
    else:
        if strict:
            raise InvalidInterconnectReport("node report has invalid nccl_env")
        drops.add()
        return []
    out: set[str] = set()
    for name in names:
        clean = _clean_text(name, "node.nccl_env", drops)
        if clean is None:
            continue
        if len(out) >= 64:
            drops.add()
            continue
        out.add(clean)
    return sorted(out)


def _fallback_code(status: str, nodes: list[dict[str, Any]]) -> str:
    if status == PASS:
        return "all_passed"
    if status == SKIPPED:
        return "skipped_other"
    for node in nodes:
        raw_checks = node.get("checks")
        checks: Mapping[str, Any] = raw_checks if isinstance(raw_checks, Mapping) else {}
        for name, candidate in (
            ("gpu_visibility", "gpu_not_visible" if status == UNSUPPORTED else "gpu_driver_error"),
            (
                "gpu_details",
                "gpu_details_unreadable" if status == UNSUPPORTED else "gpu_details_partial",
            ),
            ("ecc", "ecc_uncorrected"),
            ("xid", "xid_errors"),
            ("nvlink", "nvlink_inactive"),
            ("peermem", "peermem_missing"),
            ("fabric", "no_rdma" if status == UNSUPPORTED else "fabric_warn"),
        ):
            if checks.get(name) == status:
                if status == INCONCLUSIVE and name == "fabric":
                    return "ports_unreadable"
                return candidate
    if status == UNSUPPORTED:
        return "unsupported_generic"
    if status == INCONCLUSIVE:
        return "inconclusive_generic"
    return "warning_generic"


def _bounded_int(value: Any, low: int, high: int) -> int | None:
    if type(value) is int and low <= value <= high:
        return value
    return None


def _iso_time(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 64 or _has_control(value):
        return None
    if value != value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.isoformat(timespec="seconds")


def _read_text(path: Path, limit: int) -> str | None:
    try:
        with path.open("rb") as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            data = data[:limit]
        return data.decode("utf-8", errors="replace")
    except OSError:
        return None


def _hca_label(hca: Mapping[str, Any]) -> str:
    ports = "/".join(
        f"{port['port']}:{port['state'] or '?'}:{port['link_layer'] or '?'}"
        for port in hca["ports"]
    )
    return f"{hca['name']}[{ports}]"


def _verbs_label(verbs: Mapping[str, Any]) -> str:
    if not verbs["loaded"]:
        return "not-loaded"
    return f"loaded:{len(verbs['devices'])}"


def _clip(value: str, limit: int = _MAX_VALUE) -> str:
    return value[:limit]


def _read(path: Path) -> str | None:
    try:
        return _clip(path.read_text(errors="replace").strip())
    except OSError:
        return None


def _listdir(path: Path) -> list[str]:
    try:
        return sorted(_clip(name) for name in os.listdir(path))[:_MAX_ENTRIES]
    except OSError:
        return []


def _count(path: Path) -> int | None:
    try:
        return len(os.listdir(path))
    except OSError:
        return None


def _hcas(path: Path) -> list[dict[str, Any]]:
    hcas = []
    for name in _listdir(path):
        ports = []
        for port in _listdir(path / name / "ports"):
            base = path / name / "ports" / port
            state = _read(base / "state")
            ports.append(
                {
                    "port": port,
                    # `4: ACTIVE`
                    "state": state.split(":", 1)[-1].strip() if state else None,
                    "link_layer": _read(base / "link_layer"),
                    "rate": _read(base / "rate"),
                }
            )
        hcas.append({"name": name, "ports": ports})
    return hcas


def main(argv: list[str]) -> int:
    """
    `probe <report path>` writes this node's report; `summarize <job dir> <mode>
    <nodes> <probe status>` combines them (see [`interconnect.summarize`]).
    """
    if len(argv) == 2 and argv[0] == "probe":
        root = Path(os.environ.get("NEST_INTERCONNECT_ROOT") or "/")
        report = probe(root)
        with outcome.publish(Path(argv[1])) as f:
            f.write(json.dumps(report).encode())
        return 0
    if len(argv) == 5 and argv[0] == "summarize":
        provenance = {key: os.environ.get(name, "") for name, key in PROVENANCE.items()}
        return summarize(Path(argv[1]), argv[2], int(argv[3]), int(argv[4]), provenance)
    raise SystemExit(
        "Usage: python -m nest.interconnect probe <report> | "
        "summarize <job_dir> <warn|fail> <nodes> <probe_status>"
    )


if __name__ == "__main__":
    # Run the imported module, so a refusal is recorded as
    # `nest.interconnect.InterconnectPreflightError`, not `__main__.…`.
    import importlib

    configure_logging()
    sys.exit(importlib.import_module("nest.interconnect").main(sys.argv[1:]))
