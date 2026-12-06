"""
Interconnect preflight: what a distributed call's nodes offer for fast communication,
checked after Slurm allocates them and before any rank starts.

The worker script runs `python -m nest.interconnect probe` once per node, inside the
same Apptainer image and environment as the ranks, then `summarize` once in the batch
step. Each node records:

- the RDMA character devices in `/dev/infiniband`;
- the HCAs in `/sys/class/infiniband`, with each port's state, link layer
  (InfiniBand, or Ethernet for RoCE) and rate;
- whether `libibverbs.so.1` loads and which devices it lists;
- the network interfaces in `/sys/class/net` (an `ip -br link` equivalent);
- the node's NVIDIA GPU count, as a topology hint;
- the `NCCL_*` settings the ranks will see.

and is classified:

- `PASS`: HCAs are visible, the verbs library loads and lists them, and a port is
  active. The stack NCCL needs for RDMA is present; whether the application uses it
  is not checked.
- `WARN`: HCAs are visible but the stack is incomplete (for example the image lacks
  `libibverbs`, or no port is active): NCCL will fall back to TCP sockets.
- `UNSUPPORTED`: no RDMA device is visible in the container.
- `INCONCLUSIVE`: the check could not finish (a node did not report in time, or a
  port state was unreadable).

The call's status is its worst node's. `summarize` writes the report to
`interconnect.json` in the attempt's artifact directory and logs it in the job's
output. In `fail` mode (see [`config.JobShapePolicy`]) a status other than `PASS`
publishes an [`interconnect.InterconnectPreflightError`] as the call's result and no
rank starts. A single-process call, a CPU-only distributed call, or `off` records
`SKIPPED`, written by the worker script.

Set `NEST_INTERCONNECT_ROOT` to inspect another directory than `/` (tests only; the
worker script never passes it into the container).
"""

from __future__ import annotations

import ctypes
import json
import os
import socket
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import outcome
from ._logging import configure_logging, get_logger

logger = get_logger("nest.interconnect")

MODES = ("off", "warn", "fail")
"""Values of `<prefix>INTERCONNECT_PREFLIGHT`."""

DEFAULT_MODE = "warn"
DEFAULT_TIMEOUT = 60
"""Seconds the per-node probes may take together, container start included."""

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
REFUSED_EXIT = 3
"""`summarize`'s exit status when `fail` mode refuses the call."""

_SEVERITY = {PASS: 0, INCONCLUSIVE: 1, WARN: 2, UNSUPPORTED: 3}
_MAX_NODE_REPORT = 256 * 1024
_MAX_ENTRIES = 64
_MAX_VALUE = 256
# /sys/class/net/<if>/type (ARPHRD_*)
_LINK_TYPES = {1: "ether", 32: "infiniband", 772: "loopback"}

Verbs = dict[str, Any]


class InterconnectPreflightError(RuntimeError):
    """The Platform requires a passing interconnect preflight, and this call's failed."""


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


def probe(
    root: Path = Path("/"),
    environ: Mapping[str, str] = os.environ,
    verbs: Callable[[], Verbs] = load_verbs,
) -> dict[str, Any]:
    """
    Inspects this node as the ranks' container sees it. Reads only; opens no device.

    Returns:
        `dict`: The node's report, with its `status` and `reason`.
    """
    report: dict[str, Any] = {
        "hostname": _clip(socket.gethostname()),
        "devices": _listdir(root / "dev/infiniband"),
        "hcas": _hcas(root / "sys/class/infiniband"),
        "verbs": verbs(),
        "interfaces": _interfaces(root / "sys/class/net"),
        "node_gpus": _count(root / "proc/driver/nvidia/gpus"),
        "nccl_env": dict(
            sorted(
                (_clip(name), _clip(value))
                for name, value in environ.items()
                if name.startswith("NCCL_")
            )[:_MAX_ENTRIES]
        ),
    }
    report["status"], report["reason"] = classify(report)
    return report


def classify(report: Mapping[str, Any]) -> tuple[str, str]:
    """A node report's status and a one-line reason."""
    devices, hcas, verbs = report["devices"], report["hcas"], report["verbs"]
    if not devices and not hcas:
        return UNSUPPORTED, (
            "no RDMA device is visible in the container (/dev/infiniband is absent or "
            "empty); NCCL can only use TCP sockets"
        )
    names = ", ".join(hca["name"] for hca in hcas[:12]) or "none in sysfs"
    if not verbs["loaded"]:
        return WARN, (
            f"{len(hcas)} HCA(s) visible ({names}) but libibverbs does not load in the "
            "runtime image; NCCL will fall back to TCP sockets"
        )
    if not verbs["devices"]:
        return WARN, (
            f"libibverbs loads but lists no device although {len(hcas)} HCA(s) are visible "
            f"({names}); the provider library (for example libmlx5) may be missing. NCCL "
            "will fall back to TCP sockets"
        )
    if not any(name.startswith("uverbs") for name in devices):
        return WARN, (
            "libibverbs lists devices but /dev/infiniband has no uverbs device; NCCL "
            "cannot open the HCAs and will fall back to TCP sockets"
        )
    ports = [port for hca in hcas for port in hca["ports"]]
    if not ports or any(port["state"] is None for port in ports):
        return INCONCLUSIVE, "verbs lists devices, but the HCA port states are unreadable"
    active = [port for port in ports if "ACTIVE" in port["state"]]
    if not active:
        return WARN, (
            f"verbs lists {len(verbs['devices'])} device(s) but no IB/RoCE port is active; "
            "NCCL will fall back to TCP sockets"
        )
    ib = sum(port["link_layer"] == "InfiniBand" for port in active)
    return PASS, (
        f"verbs lists {len(verbs['devices'])} device(s); {len(active)} active port(s) "
        f"(InfiniBand {ib}, RoCE/Ethernet {len(active) - ib}). The stack is present; "
        "transport use is not checked"
    )


def summarize(job_dir: Path, mode: str, nodes: int, probe_status: int) -> int:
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

    Returns:
        `int`: `0` to start the ranks, or [`interconnect.REFUSED_EXIT`].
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
    else:
        worst = max(reports, key=lambda report: _SEVERITY[report["status"]])
        status = worst["status"]
        reason = f"node {worst['node']} ({worst['hostname']}): {worst['reason']}"

    summary = {
        "nest_interconnect": REPORT_VERSION,
        "status": status,
        "mode": mode,
        "reason": reason,
        "nodes": reports,
    }
    with outcome.publish(job_dir / REPORT_FILE) as f:
        f.write(json.dumps(summary, indent=1).encode())

    for report in reports:
        logger.info(
            "Interconnect node=%s host=%s status=%s devices=%s hcas=%s verbs=%s "
            "interfaces=%s node_gpus=%s nccl_env=%s",
            report["node"],
            report["hostname"],
            report["status"],
            ",".join(report["devices"]) or "none",
            ",".join(_hca_label(hca) for hca in report["hcas"]) or "none",
            _verbs_label(report["verbs"]),
            ",".join(f"{i['name']}:{i['kind']}:{i['state']}" for i in report["interfaces"])
            or "none",
            report["node_gpus"],
            ",".join(report["nccl_env"]) or "none",
        )
    log = logger.info if status == PASS else logger.warning
    log("Interconnect preflight status=%s mode=%s nodes=%s: %s", status, mode, nodes, reason)

    if mode == "fail" and status != PASS:
        from .worker import _write_error

        error = InterconnectPreflightError(
            f"Interconnect preflight {status}: {reason}. The Platform requires a passing "
            f"preflight, so no rank was started; the full report is {REPORT_FILE} in the "
            "execution's artifact directory"
        )
        _write_error(job_dir / "output.pkl", error)
        logger.error("Interconnect preflight refused the call; no rank was started")
        return REFUSED_EXIT
    return 0


def _read_node(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as f:
            data = f.read(_MAX_NODE_REPORT + 1)
        report = json.loads(data) if len(data) <= _MAX_NODE_REPORT else None
    except OSError, ValueError:
        return None
    if not isinstance(report, dict) or report.get("status") not in _SEVERITY:
        return None
    return report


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


def _clip(value: str) -> str:
    return value[:_MAX_VALUE]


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


def _interfaces(path: Path) -> list[dict[str, Any]]:
    interfaces = []
    for name in _listdir(path):
        kind = _read(path / name / "type")
        link = _LINK_TYPES.get(int(kind), kind) if kind and kind.isdigit() else kind
        if link == "loopback":
            continue
        interfaces.append({"name": name, "kind": link, "state": _read(path / name / "operstate")})
    return interfaces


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
        return summarize(Path(argv[1]), argv[2], int(argv[3]), int(argv[4]))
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
