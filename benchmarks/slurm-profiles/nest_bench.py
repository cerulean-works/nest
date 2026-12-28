#!/usr/bin/env python3
"""
Reproducible Slurm launch-setting benchmark for Nest performance profiles (#167).

Standalone and standard-library only, so it runs on a login node, inside the HPC
runtime image or in a test, without installing Nest. `plan` writes batch scripts,
`approve` writes the operator's approval record for one plan digest, `submit` runs
`sbatch` for an approved plan only (one job at a time, never retrying), `prove`
runs inside one `srun` task of each job before any workload and proves that the
container the job runs is the approved image and environment, `run` executes
inside one `srun` task, `reconcile` checks every submitted job against `sacct`,
and `report` aggregates what the tasks wrote. It never cancels jobs.

The runner is structured, never a command line: the Platform's container program,
the image file and environment lock by path and SHA-256, and how to start the
interpreter in the lock's environment. The harness renders the container command,
so the image and the lock's project are the ones it starts.

    nest_bench.py validate-profile PROFILE.json
    nest_bench.py plan MATRIX.json --out DIR
    nest_bench.py approve --plan DIR/plan.json --approver NAME --expires T --out APPROVAL
    nest_bench.py submit --plan DIR/plan.json --approval APPROVAL --approval-digest D
    nest_bench.py prove --plan DIR/plan.json --results DIR   (inside srun, per job)
    nest_bench.py run --plan DIR/plan.json --results DIR --variant V --workload W --round R
    nest_bench.py reconcile --plan DIR/plan.json --approval APPROVAL
    nest_bench.py report --plan DIR/plan.json --results DIR --accounting DIR/accounting.json

Every variant of a plan runs in the same allocation, interleaved in a rotated order,
so allocation, nodes and workload stay constant while only the `srun` step options
change. The baseline variant reproduces `scripts/worker.sbatch`'s distributed launch
(`srun --kill-on-bad-exit=1 --ntasks-per-node=N --cpus-per-task=C`), and every
variant keeps Nest's managed rank contract: one rank per GPU, each rank seeing all
of its node's GPUs and selecting `LOCAL_RANK`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib
import importlib.metadata
import json
import math
import os
import platform
import re
import shlex
import shutil
import site
import socket
import statistics
import subprocess
import sys
import sysconfig
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MATRIX_SCHEMA = "nest.bench.matrix/v2"
PLAN_SCHEMA = "nest.bench.plan/v3"
RECORD_SCHEMA = "nest.bench.record/v2"
PROOF_SCHEMA = "nest.bench.proof/v1"
REPORT_SCHEMA = "nest.bench.report/v3"
PROFILE_SCHEMA = "nest.bench.profile/v1"
APPROVAL_SCHEMA = "nest.bench.approval/v1"
SUBMISSIONS_SCHEMA = "nest.bench.submissions/v1"
ACCOUNTING_SCHEMA = "nest.bench.accounting/v2"

CONTAINER_PROGRAMS = ("apptainer", "singularity")
"""The container programs a runner may name, as a Platform's `CONTAINER_EXECUTABLE`
may (`nest.config.container_executable`, #485). This harness is standalone, so it
states that rule itself; `tests/test_slurm_profile_bench.py` checks both agree."""
CONTAINER_OPTIONS = ("--nv", "--no-oci")
CONTAINER_PASSTHROUGH = (
    "TMPDIR",
    "SLURM_JOB_ID",
    "SLURM_STEP_ID",
    "SLURM_PROCID",
    "SLURM_LOCALID",
    "SLURM_NODEID",
    "SLURM_NTASKS",
    "SLURM_NTASKS_PER_NODE",
    "SLURM_CPUS_PER_TASK",
    "SLURM_JOB_NUM_NODES",
    "SLURM_STEP_NUM_NODES",
    "SLURM_JOB_NODELIST",
    "SLURMD_NODENAME",
    "SLURM_CPU_BIND",
    "SLURM_MEM_BIND",
    "SLURM_TIME_FORMAT",
    "SLURM_CONF",
    "MASTER_ADDR",
    "MASTER_PORT",
    "CUDA_VISIBLE_DEVICES",
    "NCCL_DEBUG",
    "NCCL_DEBUG_SUBSYS",
    "NCCL_DEBUG_FILE",
    "NEST_BENCH_JOB_INDEX",
)
"""
The only variables a container receives from the job's environment, next to the
clean environment `--cleanenv` gives it: a task's shell exports each one that is
set as `<PREFIX>ENV_NAME`, the form both container programs read under
`--cleanenv` and pass on with its value unchanged (`_pass_through`); one that is
unset is not passed. `TMPDIR`: where the job's temporary directory is, on the
host and in the container. The `SLURM_*` variables: which task the process is,
as the harness reads its rank and node from them, and a distributed workload
its layout. `MASTER_*`: the rendezvous of a distributed workload.
`CUDA_VISIBLE_DEVICES`: the GPUs a rank sees. `NCCL_DEBUG*`: the log of the
`nccl-allreduce` workload, written to the results. `NEST_BENCH_JOB_INDEX`: the
job a process belongs to. No `PYTHON*`, `UV_*`, `LD_*` or `PATH` is passed.
"""
ENVIRONMENT_PREFIXES = {"apptainer": "APPTAINERENV_", "singularity": "SINGULARITYENV_"}
"""
The prefix with which each container program reads a variable from its
environment into the container. Apptainer reads `APPTAINERENV_*` (and the older
`SINGULARITYENV_*`); SingularityCE reads only `SINGULARITYENV_*`, as Nest's own
configuration docs say (`nest.config.container_executable`, #485)."""
"""Options a runner may give the container program. `--no-oci` is SingularityCE's, so
the flags mean what they mean for Apptainer, as in Nest's worker script. Nothing
else: in particular no `--bind`, `--env` or `--cleanenv`, which could bring another
file into the container or hide what the runtime reports."""
_UV_RUN = ("uv", "run", "--frozen", "--no-sync", "--project")
"""How the harness starts the interpreter in the lock's project: `<lock directory>`
is appended, so the environment is the project the approved lock describes. With
`--frozen` and `--no-sync` uv changes neither the lock nor the environment. uv does
not check that the environment exists: without one it creates an empty
environment, so the proof compares what the environment holds with the packages the plan names."""
ENVIRONMENT_NAME = ".venv"
"""The project environment uv runs unless `UV_PROJECT_ENVIRONMENT` names another."""
IMAGE_VARIABLES = ("APPTAINER_CONTAINER", "SINGULARITY_CONTAINER")
"""Where Apptainer and SingularityCE tell a process which image file they started it
from."""
_TARGET_PLATFORM = re.compile(
    r"(?:x86_64|aarch64)-(?:unknown-linux-(?:gnu|musl)|manylinux(?:2014|_[0-9]+_[0-9]+))"
)
"""A value `uv pip compile --python-platform` names for Linux on `x86_64` or
`aarch64`, with the machine first, as `x86_64-manylinux_2_39`: the two machines
the proof can name on `platform.machine()`. Nothing else is taken: a name without
a machine (`linux`) cannot be proved, and `auto` and `native` would let the
machine that plans choose."""
_TARGET_PYTHON = re.compile(r"[1-9][0-9]*\.[1-9]?[0-9](?:\.[0-9]+)?")
"""A Python version as `uv pip compile --python-version` names it: `3.14` or `3.14.3`."""
_EXPORT = (
    "export",
    "--frozen",
    "--no-emit-project",
    "--no-hashes",
    "--no-header",
    "--no-annotate",
)
"""The first of the two uv commands that name what the lock installs: the frozen
lock as one requirement per line, each with the marker that says where it is
installed. The default groups are exported and no extra, as `uv sync` installs
them."""
_COMPILE = ("pip", "compile", "--no-deps", "--no-header", "--no-annotate", "-")
"""The second: the export, with every version pinned, resolved for nothing new
(`--no-deps`) and read for the target's platform and Python version, so that uv
evaluates each marker and leaves out what the target does not install. The export
is its standard input (`-`), so nothing is written beside the lock."""
_PIN = re.compile(
    r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)==(?P<version>\S+)"
    r"(?:\s+;\s*(?P<marker>\S.*))?$"
)
"""A requirement uv writes for one package: `name==version`, with a marker until
the second command has evaluated it."""

PROOF_METHOD = {
    "image": "SHA-256 of the image file the container runtime reports it started "
    "(APPTAINER_CONTAINER or SINGULARITY_CONTAINER), read inside the container",
    "environment_lock": "SHA-256 of the approved lock file, read inside the container",
    "environment": "the directory of the process's sys.executable, which must be "
    "the lock's project environment, holding exactly the packages the plan names for the job's "
    "platform (importlib.metadata inside the container against the plan, whose "
    "list uv made from the approved lock when planning), and no file in its site "
    "directories that the RECORD of an installed package does not list",
    "interpreter": "the real file behind sys.executable, hashed inside the "
    "container; it must not be below a directory the job binds from the host",
    "imports": "sys.path of the process and the environment's pyvenv.cfg, read "
    "inside the container: only the interpreter's own library and the "
    "environment's site directories",
    "target": "platform.python_version(), platform.machine() and platform.system() "
    "inside the container, which must be the Python version, machine and system "
    "the plan's target names",
}
"""How the proof obtains each value."""

MAX_NODES_PER_JOB = 4
"""Stage B budget rule: no benchmark job may span more than four nodes."""
TERMINAL_STATES = (
    "COMPLETED",
    "FAILED",
    "TIMEOUT",
    "CANCELLED",
    "OUT_OF_MEMORY",
    "NODE_FAIL",
    "PREEMPTED",
    "BOOT_FAIL",
    "DEADLINE",
    "REVOKED",
)
ACCOUNTING_FIELDS = (
    "JobIDRaw",
    "Submit",
    "State",
    "ExitCode",
    "ElapsedRaw",
    "Account",
    "Partition",
    "QOS",
    "AllocTRES",
    "NodeList",
    "Cluster",
    "JobName",
    "User",
)
"""The `sacct -X --duplicates` fields every submitted job is reconciled against."""
SBATCH_TIMEOUT = 120
"""Seconds `submit` waits for `sbatch` to answer."""
SCHEDULER_ENVIRONMENT = ("SBATCH_", "SLURM_", "SALLOC_", "SRUN_", "SACCT_")
"""Prefixes of variables that change what `sbatch` requests or what `sacct` reads
(`SBATCH_EXCLUSIVE`, `SBATCH_ARRAY_INX`, `SLURM_CLUSTERS`, ...). `submit` and
`reconcile` run Slurm commands without them."""
KEPT_ENVIRONMENT = ("SLURM_CONF",)
"""Kept: `SLURM_CONF` selects the login node's own Slurm configuration; without it
the commands could fall back to a default configuration for another cluster. The
ledger records its value."""
SUBMIT_CLOCK_SKEW = 300
"""Seconds an accounting `Submit` may precede the ledger's submission time (clock
skew); an older record under the same job ID is a reused ID, not this job."""

WORKLOADS = ("probe", "cpu-triad", "gpu-matmul", "nccl-allreduce")
"""`probe` records layout only; the others also measure."""

BIND_CPU = ("none", "cores", "threads", "sockets", "ldoms")
"""`--cpu-bind` values without CPU lists. Lists and masks are site-specific and refused."""
BIND_MEM = ("none", "local")
"""`--mem-bind` values without node lists."""
HINTS = ("multithread", "nomultithread", "compute_bound", "memory_bound")
_DISTRIBUTION = re.compile(r"^block(?::(?:block|cyclic|fcyclic)){0,2}$")
"""Node-level `block` only: global ranks stay contiguous per node, as torchrun expects."""

STEP_OPTIONS = (
    "cpu_bind",
    "mem_bind",
    "gpu_bind",
    "distribution",
    "hint",
    "threads_per_core",
    "cpus_per_task",
)
"""Options a benchmark variant may set."""

PROFILE_STEP_OPTIONS = ("cpu_bind", "mem_bind", "gpu_bind", "distribution", "hint")
"""Options a profile may default: the `srun` namespace of #166's option model. A
benchmark can also vary `threads_per_core` and `cpus_per_task`, but a finding about
them informs the portable `cpu` default (the Platform's `DISTRIBUTED_CPUS`) or a
later extension of #166, not a profile field."""

ORIGINS = (
    "measured",
    "operator-reported",
    "design-doc",
    "synthetic",
    "assumed",
    "unknown",
    "native",
)
"""Where a profile value comes from. Only `measured` values may justify a tuned default."""

CAPABILITIES = (
    "task_affinity",
    "smt",
    "numa_nodes_per_node",
    "gpus_per_node",
    "cpus_per_node",
    "rdma_devices",
)

_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_VARIANT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
"""Variant names: no dots, since result file names join variant, workload and round with dots."""
_SLURM_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SLURM_TIME = re.compile(r"^(?:(\d+)-)?(\d{1,2}):(\d{2}):(\d{2})$")
_SLURM_SIZE = re.compile(r"^([1-9]\d*)([KMGT]?)$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CONTAINER_PATH = re.compile(r"(?:/[A-Za-z0-9_.+-]{1,255}){1,64}")
_INTERPRETER = re.compile(r"^python(3(\.\d+)?)?$")
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

DEFAULT_THRESHOLD = 0.03
"""Smallest median change reported as an improvement or regression (3 %)."""
MIN_SAMPLES = 3


class BenchError(ValueError):
    """An invalid matrix, profile, plan or result set."""


def _fail(message: str) -> BenchError:
    return BenchError(message)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(), parse_constant=_reject_constant)
    except (OSError, ValueError) as error:
        raise _fail(f"Cannot read {path}: {error}") from error


def _expect_keys(where: str, value: Any, required: tuple, optional: tuple = ()) -> dict:
    if not isinstance(value, dict):
        raise _fail(f"{where} must be an object")
    unknown = sorted(set(value) - set(required) - set(optional))
    if unknown:
        raise _fail(f"{where} has unknown field(s): {', '.join(unknown)}")
    missing = [key for key in required if key not in value]
    if missing:
        raise _fail(f"{where} is missing field(s): {', '.join(missing)}")
    return value


def _positive_int(where: str, value: Any, *, maximum: int | None = None, zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < (0 if zero else 1):
        raise _fail(f"{where} must be a {'non-negative' if zero else 'positive'} integer")
    if maximum is not None and value > maximum:
        raise _fail(f"{where} must be at most {maximum}")
    return value


def _cap(where: str, value: Any) -> float:
    """A stated, finite, non-negative GPU-hour cap."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise _fail(f"{where} must state a finite, non-negative number of GPU-hours")
    return value


def slurm_seconds(value: str) -> int:
    match = _SLURM_TIME.match(value) if isinstance(value, str) else None
    if not match:
        raise _fail(f"{value!r} is not a Slurm time of the form [D-]HH:MM:SS")
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    if minutes > 59 or seconds > 59:
        raise _fail(f"{value!r} is not a valid Slurm time")
    total = ((days * 24 + hours) * 60 + minutes) * 60 + seconds
    if total < 1:
        raise _fail("The time limit must be positive")
    return total


# ---------------------------------------------------------------- Platform profiles


def _check_field(where: str, field: Any) -> dict:
    field = _expect_keys(where, field, ("value", "origin"), ("evidence", "note"))
    if field["origin"] not in ORIGINS:
        raise _fail(f"{where}.origin must be one of {', '.join(ORIGINS)}")
    if field["origin"] == "measured" and not (
        isinstance(field.get("evidence"), str) and _DIGEST.match(field["evidence"])
    ):
        raise _fail(f"{where} is measured but cites no evidence (a report digest)")
    if field["origin"] in ("unknown", "native") and field["value"] is not None:
        raise _fail(f"{where} has origin {field['origin']} but a value")
    evidence = field.get("evidence")
    if evidence is not None and not isinstance(evidence, str):
        raise _fail(f"{where}.evidence must be a string")
    return field


def validate_step_options(
    where: str, options: Any, *, gpus_per_node: int | None = None, cpus_per_task: int | None = None
) -> dict:
    """
    Checks `srun` step options against the supported vocabulary and Nest's rank
    contract. Returns the options without unset (`None`) values.
    """
    if not isinstance(options, dict):
        raise _fail(f"{where} must be an object")
    unknown = sorted(set(options) - set(STEP_OPTIONS))
    if unknown:
        raise _fail(
            f"{where} has unsupported option(s): {', '.join(unknown)}; free-form "
            "Slurm flags are not accepted"
        )
    resolved = {key: value for key, value in options.items() if value is not None}
    allowed = {"cpu_bind": BIND_CPU, "mem_bind": BIND_MEM, "hint": HINTS}
    for key, values in allowed.items():
        if key in resolved and resolved[key] not in values:
            raise _fail(f"{where}.{key} must be one of {', '.join(values)}")
    if "gpu_bind" in resolved and resolved["gpu_bind"] != "none":
        raise _fail(
            f"{where}.gpu_bind may only be 'none': other values change which GPUs a "
            "rank sees, which Nest's rank contract (all node GPUs visible, LOCAL_RANK "
            "selection) does not permit without a reviewed launcher contract"
        )
    if "distribution" in resolved and not (
        isinstance(resolved["distribution"], str) and _DISTRIBUTION.match(resolved["distribution"])
    ):
        raise _fail(
            f"{where}.distribution must start with node-level 'block' (then "
            "block, cyclic or fcyclic), such as 'block:cyclic'"
        )
    if "threads_per_core" in resolved:
        _positive_int(f"{where}.threads_per_core", resolved["threads_per_core"], maximum=2)
    if "cpus_per_task" in resolved:
        _positive_int(f"{where}.cpus_per_task", resolved["cpus_per_task"])
        if cpus_per_task is not None and resolved["cpus_per_task"] > cpus_per_task:
            raise _fail(
                f"{where}.cpus_per_task ({resolved['cpus_per_task']}) exceeds the "
                f"allocation's {cpus_per_task} CPUs per task; step options cannot "
                "change the allocation"
            )
    if "hint" in resolved and ({"cpu_bind", "threads_per_core"} & set(resolved)):
        raise _fail(f"{where}.hint conflicts with cpu_bind and threads_per_core; set one")
    if gpus_per_node == 0 and "gpu_bind" in resolved:
        raise _fail(f"{where}.gpu_bind needs GPUs")
    return resolved


def capability_requirements(options: dict) -> dict:
    """The Platform capabilities each step option needs, as {capability: needed value}."""
    needs: dict[str, Any] = {}
    if options.get("cpu_bind", "none") != "none" or "distribution" in options:
        needs["task_affinity"] = True
    if options.get("mem_bind", "none") != "none":
        needs["task_affinity"] = True
        needs["numa_nodes_per_node"] = 1
    if "hint" in options:
        # Every --hint implies a CPU binding, which needs task/affinity to take effect.
        needs["task_affinity"] = True
    if options.get("threads_per_core") == 2 or options.get("hint") == "multithread":
        needs["smt"] = True
    return needs


def support(profile: dict, options: dict) -> tuple[str, list]:
    """
    Whether a profile's Platform supports step options: `supported`, `unverified`
    (a needed capability is unknown, so only a probe in the allocation can tell) or
    `unsupported`, with the reasons.
    """
    status, reasons = "supported", []
    capabilities = profile["capabilities"]
    for name, needed in sorted(capability_requirements(options).items()):
        value = capabilities[name]["value"]
        if value is None:
            status = "unverified" if status == "supported" else status
            reasons.append(f"{name} is unknown")
        elif (needed is True and value is not True) or (
            not isinstance(needed, bool) and (not isinstance(value, int) or value < needed)
        ):
            status = "unsupported"
            reasons.append(f"needs {name}={needed}, Platform has {value}")
    return status, reasons


def validate_profile(profile: Any) -> dict:
    """
    Checks a proposed Platform performance profile.

    A profile is data for the Platform default layer of E04's precedence (explicit
    authorized request > Project x Platform default > Platform profile > native). It
    never grants authority or changes allocation; it only proposes `srun` step
    defaults. A `reviewed` profile may set a step value only with measured evidence.
    """
    profile = _expect_keys(
        "profile",
        profile,
        (
            "schema",
            "platform",
            "profile",
            "version",
            "status",
            "applicability",
            "capabilities",
            "srun",
        ),
        ("description", "synthetic"),
    )
    if profile["schema"] != PROFILE_SCHEMA:
        raise _fail(f"profile.schema must be {PROFILE_SCHEMA}")
    for key in ("platform", "profile"):
        if not isinstance(profile[key], str) or not _NAME.match(profile[key]):
            raise _fail(f"profile.{key} must be a lowercase name")
    _positive_int("profile.version", profile["version"])
    if profile["status"] not in ("proposed", "reviewed"):
        raise _fail("profile.status must be proposed or reviewed")
    synthetic = profile.get("synthetic", False)
    if not isinstance(synthetic, bool):
        raise _fail("profile.synthetic must be a boolean")
    if synthetic and profile["status"] == "reviewed":
        raise _fail("A synthetic profile describes no real hardware and cannot be reviewed")
    applicability = profile["applicability"]
    if not isinstance(applicability, dict):
        raise _fail("profile.applicability must be an object")
    for key, field in applicability.items():
        _check_field(f"profile.applicability.{key}", field)
    capabilities = _expect_keys("profile.capabilities", profile["capabilities"], CAPABILITIES)
    for key in CAPABILITIES:
        field = _check_field(f"profile.capabilities.{key}", capabilities[key])
        value = field["value"]
        if key in ("task_affinity", "smt") and value is not None and not isinstance(value, bool):
            raise _fail(f"profile.capabilities.{key} must be true, false or null")
        if key not in ("task_affinity", "smt") and value is not None:
            _positive_int(f"profile.capabilities.{key}", value, zero=True)
        if synthetic and field["origin"] == "measured":
            raise _fail("A synthetic profile cannot contain measured values")
    srun = _expect_keys("profile.srun", profile["srun"], (), PROFILE_STEP_OPTIONS)
    values = {}
    for key, field in srun.items():
        field = _check_field(f"profile.srun.{key}", field)
        values[key] = field["value"]
        if (
            field["value"] is not None
            and profile["status"] == "reviewed"
            and (field["origin"] != "measured")
        ):
            raise _fail(
                f"profile.srun.{key}: a reviewed profile may set a step default only "
                "from measured evidence"
            )
    validate_step_options("profile.srun", values)
    status, reasons = support(profile, {k: v for k, v in values.items() if v is not None})
    if status == "unsupported":
        raise _fail("profile.srun needs capabilities the Platform lacks: " + "; ".join(reasons))
    return profile


def profile_defaults(profile: dict) -> dict:
    """The step options a profile sets (its non-native fields)."""
    return {
        key: field["value"] for key, field in profile["srun"].items() if field["value"] is not None
    }


# ---------------------------------------------------------------- Matrix and plan


@dataclass(frozen=True)
class Allocation:
    partition: str
    account: str
    qos: str | None
    nodes: int
    gpus_per_node: int
    cpus_per_task: int
    memory: str | None
    time: str

    @property
    def tasks_per_node(self) -> int:
        """One rank per GPU, or one per node without GPUs, as Nest launches them."""
        return self.gpus_per_node or 1

    @property
    def world_size(self) -> int:
        return self.nodes * self.tasks_per_node


def _allocation(value: Any) -> Allocation:
    value = _expect_keys(
        "matrix.allocation",
        value,
        ("partition", "account", "nodes", "gpus_per_node", "cpus_per_task", "time"),
        ("qos", "memory", "exclusive"),
    )
    if value.get("exclusive", False) is not False:
        raise _fail(
            "matrix.allocation.exclusive is not permitted: benchmark jobs never request "
            "--exclusive, so they share nodes as approved and stay inside the GPU budget"
        )
    if value["account"] is None:
        raise _fail(
            "matrix.allocation.account must be set to the operator-approved Slurm "
            "account before planning"
        )
    for key in ("partition", "account", "qos"):
        if value.get(key) is not None and not (
            isinstance(value[key], str) and _SLURM_NAME.match(value[key])
        ):
            raise _fail(f"matrix.allocation.{key} is not a valid Slurm name")
    memory = value.get("memory")
    if memory is not None and not (isinstance(memory, str) and _SLURM_SIZE.match(memory)):
        raise _fail("matrix.allocation.memory must be a Slurm size such as 200G")
    slurm_seconds(value["time"])
    return Allocation(
        partition=value["partition"],
        account=value["account"],
        qos=value.get("qos"),
        nodes=_positive_int("matrix.allocation.nodes", value["nodes"], maximum=MAX_NODES_PER_JOB),
        gpus_per_node=_positive_int(
            "matrix.allocation.gpus_per_node", value["gpus_per_node"], maximum=16, zero=True
        ),
        cpus_per_task=_positive_int(
            "matrix.allocation.cpus_per_task", value["cpus_per_task"], maximum=512
        ),
        memory=memory,
        time=value["time"],
    )


def _workload(value: Any, allocation: Allocation) -> dict:
    if not isinstance(value, dict) or value.get("name") not in WORKLOADS:
        raise _fail(f"Each workload needs a name among {', '.join(WORKLOADS)}")
    name = value["name"]
    optional = {
        "probe": (),
        "cpu-triad": ("elements",),
        "gpu-matmul": ("size", "dtype"),
        "nccl-allreduce": ("sizes_bytes",),
    }[name]
    value = _expect_keys(f"workload {name}", value, ("name",), optional)
    resolved = {"name": name}
    if name == "cpu-triad":
        resolved["elements"] = _positive_int(
            "cpu-triad.elements", value.get("elements", 20_000_000), maximum=10**9
        )
    elif name == "gpu-matmul":
        if not allocation.gpus_per_node:
            raise _fail("gpu-matmul needs GPUs in the allocation")
        resolved["size"] = _positive_int("gpu-matmul.size", value.get("size", 8192), maximum=65536)
        resolved["dtype"] = value.get("dtype", "bfloat16")
        if resolved["dtype"] not in ("bfloat16", "float16", "float32"):
            raise _fail("gpu-matmul.dtype must be bfloat16, float16 or float32")
    elif name == "nccl-allreduce":
        if not allocation.gpus_per_node or allocation.world_size < 2:
            raise _fail("nccl-allreduce needs at least two GPU ranks")
        sizes = value.get("sizes_bytes", [8, 1 << 20, 64 << 20, 1 << 30])
        if not isinstance(sizes, list) or not sizes or len(sizes) > 16:
            raise _fail("nccl-allreduce.sizes_bytes must list 1 to 16 sizes")
        for size in sizes:
            _positive_int("nccl-allreduce.sizes_bytes[]", size, maximum=8 << 30)
        resolved["sizes_bytes"] = sorted(set(sizes))
    return resolved


def williams_sequences(count: int) -> list:
    """
    Variant orders of a Williams design: across all sequences every variant runs in
    every position equally often and directly follows every other variant equally
    often, so drift within an allocation (clocks, temperature, caches, NCCL state)
    is not confounded with one variant. `count` sequences for an even count, twice
    as many for an odd one.
    """
    if count < 2:
        return [list(range(count))]
    first, low, high = [0], 1, count - 1
    while len(first) < count:
        if len(first) % 2:
            first.append(low)
            low += 1
        else:
            first.append(high)
            high -= 1
    rows = [[(item + shift) % count for item in first] for shift in range(count)]
    if count % 2:
        rows += [row[::-1] for row in rows]
    return rows


def build_plan(
    matrix: Any, profile: dict, *, harness_sha256: str, packages: dict[str, str]
) -> dict:
    """
    Resolves a matrix into a deterministic plan: variants with support status, the
    rotated step order of each job and the budget. Refuses a plan whose budget
    exceeds the matrix's own ceiling. `packages` is what the lock's project
    installs on the runner's target (`planned_packages`); the plan's digest, and
    so the approval, covers it.
    """
    matrix = _expect_keys(
        "matrix",
        matrix,
        (
            "schema",
            "name",
            "profile",
            "allocation",
            "runner",
            "workloads",
            "variants",
            "baseline",
            "jobs",
            "rounds",
            "warmup",
            "trials",
            "budget",
        ),
        ("description", "threshold", "candidate"),
    )
    if matrix["schema"] != MATRIX_SCHEMA:
        raise _fail(f"matrix.schema must be {MATRIX_SCHEMA}")
    if not isinstance(matrix["name"], str) or not _NAME.match(matrix["name"]):
        raise _fail("matrix.name must be a lowercase name")
    allocation = _allocation(matrix["allocation"])
    capabilities = profile["capabilities"]
    for key, have in (("gpus_per_node", allocation.gpus_per_node),):
        known = capabilities[key]["value"]
        if known is not None and have > known:
            raise _fail(f"matrix.allocation.{key} ({have}) exceeds the Platform's {known}")
    cpn = capabilities["cpus_per_node"]["value"]
    if cpn is not None and allocation.tasks_per_node * allocation.cpus_per_task > cpn:
        raise _fail(
            f"{allocation.tasks_per_node} tasks x {allocation.cpus_per_task} CPUs "
            f"exceed the Platform's {cpn} CPUs per node"
        )
    runner = _runner(matrix.get("runner"))
    runner["packages"] = dict(_package_map_or_empty(packages))
    workloads = matrix["workloads"]
    if not isinstance(workloads, list) or not workloads:
        raise _fail("matrix.workloads must be a non-empty list")
    workloads = [_workload(item, allocation) for item in workloads]
    if len({item["name"] for item in workloads}) != len(workloads):
        raise _fail("matrix.workloads lists a workload more than once")

    variants = []
    names = set()
    raw_variants = matrix["variants"]
    if not isinstance(raw_variants, list) or not raw_variants:
        raise _fail("matrix.variants must be a non-empty list")
    for item in raw_variants:
        item = _expect_keys("variant", item, ("name", "srun"), ("note",))
        if not isinstance(item["name"], str) or not _VARIANT.match(item["name"]):
            raise _fail("Each variant needs a lowercase name without dots")
        if item["name"] in names:
            raise _fail(f"Variant {item['name']} is listed more than once")
        names.add(item["name"])
        options = validate_step_options(
            f"variant {item['name']}.srun",
            item["srun"],
            gpus_per_node=allocation.gpus_per_node,
            cpus_per_task=allocation.cpus_per_task,
        )
        status, reasons = support(profile, options)
        variants.append(
            {
                "name": item["name"],
                "srun": options,
                "support": status,
                "reasons": reasons,
                "note": item.get("note", ""),
            }
        )
    if matrix["baseline"] not in names:
        raise _fail("matrix.baseline must name a variant")
    baseline = next(v for v in variants if v["name"] == matrix["baseline"])
    if baseline["srun"]:
        raise _fail(
            "The baseline variant must set no step options: it reproduces Nest's current launch"
        )

    jobs = _positive_int("matrix.jobs", matrix["jobs"], maximum=32)
    rounds = _positive_int("matrix.rounds", matrix["rounds"], maximum=50)
    warmup = _positive_int("matrix.warmup", matrix["warmup"], maximum=100, zero=True)
    trials = _positive_int("matrix.trials", matrix["trials"], maximum=1000)
    threshold = matrix.get("threshold", DEFAULT_THRESHOLD)
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not (0 < threshold < 1)
    ):
        raise _fail("matrix.threshold must be a fraction between 0 and 1")
    candidate = _candidate(matrix.get("candidate"))
    budget = _expect_keys("matrix.budget", matrix["budget"], ("max_jobs", "max_gpu_hours"))
    max_jobs = _positive_int("matrix.budget.max_jobs", budget["max_jobs"])
    max_gpu_hours = _cap("matrix.budget.max_gpu_hours", budget["max_gpu_hours"])

    runnable = [v for v in variants if v["support"] != "unsupported"]
    sequences = williams_sequences(len(runnable))
    order = []
    for job in range(jobs):
        # Each (job, round) takes the next variant order of the design; a variant's
        # workloads run together in plan order.
        order.append(
            [
                {"variant": runnable[i]["name"], "workload": w["name"], "round": r}
                for r in range(rounds)
                for i in sequences[(job * rounds + r) % len(sequences)]
                for w in workloads
            ]
        )
    used = jobs * rounds

    gpu_hours = gpu_hours_reserved(
        jobs, allocation.nodes, allocation.gpus_per_node, allocation.time
    )
    if jobs > max_jobs:
        raise _fail(f"The plan needs {jobs} job(s), above the budget's {max_jobs}")
    if reserved_gpu_seconds(jobs, allocation.nodes, allocation.gpus_per_node, allocation.time) > (
        max_gpu_hours * 3600
    ):
        raise _fail(
            f"The plan reserves up to {gpu_hours} GPU-hours, above the budget's {max_gpu_hours}"
        )

    plan = {
        "schema": PLAN_SCHEMA,
        "name": matrix["name"],
        "description": matrix.get("description", ""),
        "harness_sha256": harness_sha256,
        "candidate": candidate,
        "profile": {
            "platform": profile["platform"],
            "profile": profile["profile"],
            "version": profile["version"],
            "status": profile["status"],
            "synthetic": profile.get("synthetic", False),
            "digest": digest(profile),
        },
        "allocation": {
            "partition": allocation.partition,
            "account": allocation.account,
            "qos": allocation.qos,
            "nodes": allocation.nodes,
            "gpus_per_node": allocation.gpus_per_node,
            "tasks_per_node": allocation.tasks_per_node,
            "cpus_per_task": allocation.cpus_per_task,
            "memory": allocation.memory,
            "time": allocation.time,
            "world_size": allocation.world_size,
        },
        "runner": runner,
        "workloads": workloads,
        "variants": variants,
        "baseline": matrix["baseline"],
        "rounds": rounds,
        "warmup": warmup,
        "trials": trials,
        "threshold": threshold,
        "jobs": order,
        "order": {
            "design": "williams",
            "sequences": len(sequences),
            "used": used,
            "balanced": used % len(sequences) == 0,
            "note": "Balanced when jobs x rounds is a multiple of the design's sequences; "
            "otherwise some variants run in some positions more often than others.",
        },
        "budget": {
            "jobs": jobs,
            "max_jobs": max_jobs,
            "gpu_hours_reserved": gpu_hours,
            "max_gpu_hours": max_gpu_hours,
            "max_nodes_per_job": MAX_NODES_PER_JOB,
            "exclusive": False,
            "note": "Upper bound: every job may hold its whole time limit. CPU-only "
            "requests can still hold a GPU where the partition defaults one.",
        },
        "authorization": "Not authorized by itself. `submit` runs it only with an "
        "unexpired nest.bench.approval/v1 record bound to this plan's digest, "
        "Platform, budget, image file and environment lock.",
    }
    plan["digest"] = digest(plan)
    return plan


def srun_argv(plan: dict, variant: dict) -> list:
    """The `srun` words of a step: Nest's current launch plus the variant's options."""
    allocation = plan["allocation"]
    options = variant["srun"]
    argv = [
        "srun",
        "--kill-on-bad-exit=1",
        f"--ntasks-per-node={allocation['tasks_per_node']}",
        f"--cpus-per-task={options.get('cpus_per_task', allocation['cpus_per_task'])}",
    ]
    flags = (
        ("cpu_bind", "--cpu-bind"),
        ("mem_bind", "--mem-bind"),
        ("gpu_bind", "--gpu-bind"),
        ("distribution", "--distribution"),
        ("hint", "--hint"),
        ("threads_per_core", "--threads-per-core"),
    )
    for key, flag in flags:
        if key in options:
            argv.append(f"{flag}={options[key]}")
    return argv


def sbatch_options(plan: dict, index: int) -> list:
    """
    The allocation of job `index`, as `#SBATCH` directives and as the options
    `submit` passes to `sbatch`. Never `--exclusive`, always `--no-requeue`: see
    `check_budget`.
    """
    allocation = plan["allocation"]
    directives = [
        f"--job-name=nest-bench-{plan['name']}-{index}",
        f"--account={allocation['account']}",
        f"--partition={allocation['partition']}",
        f"--nodes={allocation['nodes']}",
        f"--ntasks-per-node={allocation['tasks_per_node']}",
        f"--cpus-per-task={allocation['cpus_per_task']}",
        f"--time={allocation['time']}",
        "--output=nest-bench-%j.out",
        # Slurm must never rerun a benchmark job on its own (no retries, §4.3).
        "--no-requeue",
    ]
    if allocation["qos"]:
        directives.insert(3, f"--qos={allocation['qos']}")
    if allocation["gpus_per_node"]:
        directives.append(f"--gpus-per-node={allocation['gpus_per_node']}")
    if allocation["memory"]:
        directives.append(f"--mem={allocation['memory']}")
    return directives


def _runner_check(plan: dict) -> list:
    """Script line checking the image file and lock on the host before any container."""
    files = (plan["runner"]["image"], plan["runner"]["environment_lock"])
    pairs = " ".join(f"{f['sha256']} {shlex.quote(f['path'])}" for f in files)
    return [
        (
            f'printf "%s  %s\\n" {pairs} | sha256sum -c --status - || '
            '{ echo "nest-bench: the approved image file or environment lock changed" >&2; '
            "exit 1; }"
        )
    ]


def container_argv(plan: dict, *, home: str, home_directory: str, directory: str) -> list:
    """
    The words that start one container of the plan's runner, without the script
    the interpreter then runs: the Platform's container program; a clean
    environment (`_pass_through` says how the task's shell adds the variables
    of `CONTAINER_PASSTHROUGH` back, under the program's own prefix); a home
    directory of this job and the plan directory
    bound into the container, and the directories of the image file and of the
    lock, so a process inside can read the files it proves; the runner's options;
    the image; and the interpreter, started by uv in the lock's project
    environment, isolated and without `site` (`-I -S`), so that no `PYTHON*`
    variable and no script directory adds to what it imports and no `.pth` file
    or `sitecustomize` of the environment runs at its start.
    """
    runner = plan["runner"]
    lock_directory = str(Path(runner["environment_lock"]["path"]).parent)
    argv = [
        runner["container"],
        "exec",
        "--cleanenv",
        "--home",
        home,
        "--bind",
        home_directory,
        "--bind",
        directory,
    ]
    for parent in sorted({str(Path(runner["image"]["path"]).parent), lock_directory}):
        argv += ["--bind", parent]
    return [
        *argv,
        *runner["options"],
        runner["image"]["path"],
        *_UV_RUN,
        lock_directory,
        *runner["command"],
        # The interpreter's own options, after its word: before it, `uv run` would
        # read `-I` as its `--isolated`, an environment of its own. `-S` beside it:
        # after the script the interpreter would not read it.
        "-I",
        "-S",
    ]


def _pass_through(plan: dict) -> str:
    """
    The shell words that, inside an srun task, put each variable of the fixed
    list into the container: a task's own scheduler variables (`SLURM_PROCID`
    and the like) are set when the task starts, never in the batch script that
    launches it. The task's shell first unsets every `APPTAINERENV_*` and
    `SINGULARITYENV_*` variable it finds, so one left over in the environment
    a job was submitted from reaches no container, then exports each variable
    of the list that is set with the prefix its container program reads. The
    value is never parsed: a variable given with `--env` is read by the number
    of `=` in its word (one: the whole word is one pair; two or more: a line of
    pairs split at commas), so a value that holds both an `=` and a comma does
    not arrive that way. Under the prefix it arrives as it is.
    """
    prefix = ENVIRONMENT_PREFIXES[Path(plan["runner"]["container"]).name]
    names = " ".join(CONTAINER_PASSTHROUGH)
    return (
        "runtime=$1; subcommand=$2; shift 2; "
        'for name in $(compgen -e); do case "$name" in '
        'APPTAINERENV_*|SINGULARITYENV_*) unset "$name";; esac; done; '
        f'for name in {names}; do if [ -n "${{!name+x}}" ]; then '
        f'export "{prefix}$name=${{!name}}"; fi; done; '
        'exec "$runtime" "$subcommand" "$@"'
    )


def container_command(plan: dict, **places: str) -> str:
    """
    The shell command of one container of the job, as `render_job` writes it:
    inside the task, each variable of the fixed list that is set is exported with
    the prefix the container program reads, from what the task's own shell
    holds; then the runtime starts the image with a clean environment and the
    interpreter, isolated and without `site`, in the lock's project.
    """
    return " ".join(
        _shell_word(word)
        for word in (
            "bash",
            "-c",
            _pass_through(plan),
            "nest-bench",
            *container_argv(plan, **places),
        )
    )


def _shell_word(word: str) -> str:
    """A word of `container_argv` as the job script spells it: the job's own
    directories are shell variables and stay in double quotes."""
    if word.startswith("$"):
        return f'"{word}"'
    return shlex.quote(word)


def plan_file_text(plan: dict) -> str:
    """`plan.json` exactly as `plan` writes it."""
    return json.dumps(plan, indent=2, sort_keys=True) + "\n"


def render_job(plan: dict, index: int) -> str:
    """
    One batch script running every step of job `index` in its rotated order. Before
    any step it checks that the plan directory's harness and `plan.json` are the
    planned ones, so a copy edited after submission never runs under the approval,
    and that the image file and lock on the host are the approved ones. Then every
    rank proves, inside the container it later runs the workload in, that the
    runtime started the approved image in the approved environment; a job that
    cannot prove both stops there, before any workload.
    """
    plan_sha = hashlib.sha256(plan_file_text(plan).encode()).hexdigest()
    variants = {v["name"]: v for v in plan["variants"]}
    directives = sbatch_options(plan, index)
    lines = (
        ["#!/bin/bash"]
        + [f"#SBATCH {d}" for d in directives]
        + [
            f"# Plan {plan['digest']} job {index}. Generated by nest_bench.py; do not edit.",
            "set -euo pipefail",
            'HERE="${SLURM_SUBMIT_DIR:?run with sbatch from the plan directory}"',
            (
                f'printf "%s  %s\\n" {plan["harness_sha256"]} "$HERE/nest_bench.py" '
                f'{plan_sha} "$HERE/plan.json" | sha256sum -c --status - || '
                '{ echo "nest-bench: the plan directory changed after planning" >&2; exit 1; }'
            ),
            *_runner_check(plan),
            # Every container of this job gets a fresh home directory, on the node's
            # own temporary storage: the operator's dotfiles and caches never reach a
            # measurement.
            '[[ "$SLURM_JOB_ID" =~ ^[0-9]+$ ]] || { echo "nest-bench: no Slurm job ID" >&2; exit 1; }',
            (
                'JOB_TMP=$(mktemp -d "${TMPDIR:-/tmp}/nest-bench-$SLURM_JOB_ID.XXXXXXXX") '
                '|| { echo "nest-bench: cannot create the job\'s temporary directory" >&2; exit 1; }'
            ),
            # Each task's shell reads the job's own directories, so they are exported.
            "export HERE JOB_TMP",
            # A directory this job made, never one an earlier job with the same ID left.
            'mkdir "$JOB_TMP/home"',
            "trap 'rm -rf -- \"$JOB_TMP\"' EXIT",
            'export CONTAINER_HOME="$JOB_TMP/home"',
            'RESULTS="$HERE/results/$SLURM_JOB_ID"',
            'mkdir -p "$RESULTS/nccl" "$RESULTS/proof"',
            (
                "{ srun --version; "
                + " ".join(_shell_word(w) for w in (plan["runner"]["container"], "--version"))
                + ' || true; } > "$RESULTS/versions.txt" 2>&1 || true'
            ),
            'scontrol show job --oneliner "$SLURM_JOB_ID" > "$RESULTS/job.txt" 2>&1 || true',
            'MASTER_ADDR="$(scontrol show hostnames "$SLURM_JOB_NODELIST")"',
            "MASTER_ADDR=\"${MASTER_ADDR%%$'\\n'*}\"",
            "export MASTER_ADDR",
            f'echo {shlex.quote(str(index))} > "$RESULTS/job-index"',
            f"export NEST_BENCH_JOB_INDEX={index}",
            "# The proof: one container per rank, started exactly as the workload's are.",
            (
                "if ! "
                + " ".join(_shell_word(w) for w in srun_argv(plan, {"srun": {}}))
                + " "
                + container_command(
                    plan, home="$CONTAINER_HOME", home_directory="$JOB_TMP", directory="$HERE"
                )
                + ' "$HERE/nest_bench.py" prove --plan "$HERE/plan.json" --results "$RESULTS"; '
                'then echo "nest-bench: this job cannot prove the approved image and '
                "environment lock; no workload ran (results/"
                "$SLURM_JOB_ID"
                '/proof)" >&2; '
                "exit 1; fi"
            ),
            "failed=0",
        ]
    )
    if plan["profile"]["synthetic"]:
        # A synthetic profile describes no real Platform: its plans exist for tests only.
        lines.insert(
            len(directives) + 1, 'echo "Synthetic profile: not for submission" >&2; exit 1'
        )
    runner = container_command(
        plan, home="$CONTAINER_HOME", home_directory="$JOB_TMP", directory="$HERE"
    )
    for step, item in enumerate(plan["jobs"][index]):
        variant = variants[item["variant"]]
        label = f"{item['variant']}.{item['workload']}.{item['round']}"
        command = " ".join(shlex.quote(part) for part in srun_argv(plan, variant))
        nccl = ""
        if item["workload"] == "nccl-allreduce":
            nccl = (
                "NCCL_DEBUG=INFO NCCL_DEBUG_SUBSYS=INIT,NET "
                f'NCCL_DEBUG_FILE="$RESULTS/nccl/{label}.%h.%p.log" '
            )
        lines += [
            # Distinct ports per step keep a closing step's sockets from blocking the next.
            f"export MASTER_PORT=$(( 20000 + (SLURM_JOB_ID * 131 + {step}) % 10000 ))",
            "status=0",
            (
                f'{nccl}{command} {runner} "$HERE/nest_bench.py" run --plan "$HERE/plan.json" '
                f'--results "$RESULTS" --variant {shlex.quote(item["variant"])} '
                f"--workload {shlex.quote(item['workload'])} --round {item['round']} || status=$?"
            ),
            f'echo {shlex.quote(label)} "$status" >> "$RESULTS/steps.txt"',
            '[ "$status" -eq 0 ] || failed=1',
        ]
    # A failed step fails the job, so `submit` stops before the next one.
    lines += ['echo "nest-bench job finished"', 'exit "$failed"']
    return "\n".join(lines) + "\n"


def write_plan(matrix_path: Path, out: Path) -> dict:
    """Writes a plan into the empty directory `out`; nothing is submitted."""
    _check_bindable("the plan directory (--out)", str(out))
    matrix = _load_json(matrix_path)
    if not isinstance(matrix, dict) or not isinstance(matrix.get("profile"), str):
        raise _fail("matrix.profile must be the path of a profile file")
    profile = validate_profile(_load_json((matrix_path.parent / matrix["profile"]).resolve()))
    harness = Path(__file__).resolve()
    harness_sha = hashlib.sha256(harness.read_bytes()).hexdigest()
    # Everything the matrix names, and the plan directory, is refused before uv runs.
    if out.exists() and any(out.iterdir()):
        raise _fail(f"{out} is not empty; plans are never overwritten")
    build_plan(matrix, profile, harness_sha256=harness_sha, packages={})
    runner = _runner(matrix.get("runner"))
    lock = Path(runner["environment_lock"]["path"])
    _approved_lock(lock, runner["environment_lock"]["sha256"])
    packages = planned_packages(lock.parent, runner["target"])
    # uv is told to read the lock and to change nothing; the approved file is
    # the one the list was made from, or there is no plan.
    _approved_lock(lock, runner["environment_lock"]["sha256"])
    plan = build_plan(matrix, profile, harness_sha256=harness_sha, packages=packages)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise _fail(f"{out} is not empty; plans are never overwritten")
    shutil.copyfile(harness, out / "nest_bench.py")
    (out / "profile.json").write_text(json.dumps(profile, indent=2, sort_keys=True) + "\n")
    (out / "plan.json").write_text(plan_file_text(plan))
    for index in range(len(plan["jobs"])):
        (out / f"job-{index}.sbatch").write_text(render_job(plan, index))
    return plan


def load_plan(path: Path) -> dict:
    plan = _load_json(path)
    if not isinstance(plan, dict) or plan.get("schema") != PLAN_SCHEMA:
        raise _fail(f"{path} is not a {PLAN_SCHEMA} plan")
    claimed = plan.pop("digest", None)
    if claimed != digest(plan):
        raise _fail(f"{path} does not match its digest; plans must not be edited")
    plan["digest"] = claimed
    return plan


def reserved_gpu_seconds(jobs: int, nodes: int, gpus_per_node: int, time_limit: str) -> int:
    """
    The most GPU-seconds `jobs` jobs can hold: each may run its whole time limit,
    which Slurm rounds up to whole minutes.
    """
    minutes = -(-slurm_seconds(time_limit) // 60)
    return jobs * nodes * gpus_per_node * minutes * 60


def gpu_hours_reserved(jobs: int, nodes: int, gpus_per_node: int, time_limit: str) -> float:
    """`reserved_gpu_seconds` in GPU-hours, rounded up to 0.001."""
    return math.ceil(reserved_gpu_seconds(jobs, nodes, gpus_per_node, time_limit) / 3.6) / 1000


_BIND_UNSAFE = {":", ","}
"""Characters that separate the sources and targets of a container's `--bind`, so
a bound directory may not have one in its path."""


def _check_bindable(where: str, path: str) -> None:
    found = sorted(set(path) & _BIND_UNSAFE)
    if found:
        raise _fail(
            f"{where} must not contain {' or '.join(repr(c) for c in found)}: the job "
            "binds the directory into its containers, and --bind reads those "
            "characters as separators"
        )


def _runner_file(where: str, value: Any) -> dict | None:
    """A file the runner names by absolute path and SHA-256."""
    if value is None:
        return None
    value = _expect_keys(where, value, ("path", "sha256"))
    path = value["path"]
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or set(path) & {"\n", "\r", "\0"}
        or len(path) > 4096
    ):
        raise _fail(f"{where}.path must be an absolute path on one line")
    _check_bindable(f"{where}.path", path)
    if not isinstance(value["sha256"], str) or not _SHA256.match(value["sha256"]):
        raise _fail(f"{where}.sha256 must be 64 lowercase hex digits")
    return {"path": path, "sha256": value["sha256"]}


def valid_container(value: Any) -> bool:
    """
    Whether `value` names a container program a runner may start: `apptainer`,
    `singularity`, or an absolute path to one of them, without `.` or `..`
    components. This is the rule for a Platform's `CONTAINER_EXECUTABLE`
    (`nest.config.container_executable`), which `scripts/worker.sbatch` checks too.
    """
    if not isinstance(value, str):
        return False
    if value in CONTAINER_PROGRAMS:
        return True
    if len(value) > 1024 or not _CONTAINER_PATH.fullmatch(value):
        return False
    parts = value.split("/")[1:]
    return parts[-1] in CONTAINER_PROGRAMS and not {".", ".."} & set(parts)


def _runner(value: Any) -> dict:
    """
    The structured runner a plan starts its containers with: the Platform's
    container program, the image file and the environment lock by absolute path and
    SHA-256, container options from a fixed vocabulary, and the interpreter uv
    starts in the lock's project environment. It also names the target the job
    runs for: the platform and the Python version that the packages of the plan
    are read for (`planned_packages`). It is never a command line: the harness
    renders it (`container_argv`), so no word of the runner can bring another
    image or environment into use.
    """
    value = _expect_keys(
        "matrix.runner",
        value,
        ("container", "image", "environment_lock", "interpreter_sha256", "target"),
        ("options", "command"),
    )
    if not valid_container(value["container"]):
        raise _fail(
            "matrix.runner.container must be the Platform's CONTAINER_EXECUTABLE: "
            "apptainer, singularity, or an absolute path to one of them"
        )
    options = value.get("options", [])
    if not isinstance(options, list) or not all(isinstance(o, str) for o in options):
        raise _fail("matrix.runner.options must be a list of container options")
    unknown = sorted(set(options) - set(CONTAINER_OPTIONS))
    if unknown:
        raise _fail(f"matrix.runner.options has unsupported option(s): {', '.join(unknown)}")
    if len(set(options)) != len(options):
        raise _fail("matrix.runner.options repeats an option")
    if "--no-oci" in options and value["container"].rsplit("/", 1)[-1] != "singularity":
        raise _fail("matrix.runner.options: --no-oci is a SingularityCE option")
    command = value.get("command", ["python"])
    if (
        not isinstance(command, list)
        or len(command) != 1
        or not isinstance(command[0], str)
        or not _INTERPRETER.fullmatch(command[0])
    ):
        raise _fail(
            'matrix.runner.command must name one interpreter, such as ["python"] or '
            '["python3"]: uv starts it in the lock\'s project environment'
        )
    image = _runner_file("matrix.runner.image", value["image"])
    lock = _runner_file("matrix.runner.environment_lock", value["environment_lock"])
    if image is None or lock is None:
        raise _fail("matrix.runner must name the image file and the environment lock")
    if not isinstance(value["interpreter_sha256"], str) or not _SHA256.match(
        value["interpreter_sha256"]
    ):
        raise _fail(
            "matrix.runner.interpreter_sha256 must be 64 lowercase hex digits: the "
            "SHA-256 of the image's Python interpreter"
        )
    if lock is not None and Path(lock["path"]).name != "uv.lock":
        raise _fail("matrix.runner.environment_lock.path must name a uv.lock file")
    target = value["target"]
    if not isinstance(target, dict) or set(target) != {"platform", "python"}:
        raise _fail("matrix.runner.target must be an object with the keys platform and python")
    platform_name, python_version = target["platform"], target["python"]
    if (
        not isinstance(platform_name, str)
        or len(platform_name) > 64
        or not _TARGET_PLATFORM.fullmatch(platform_name)
    ):
        raise _fail(
            "matrix.runner.target.platform must name a Linux target on x86_64 or "
            "aarch64 as uv names it for --python-platform, with the machine first, "
            "such as x86_64-manylinux_2_39 or aarch64-unknown-linux-gnu: another "
            "target cannot be proved"
        )
    if not isinstance(python_version, str) or not _TARGET_PYTHON.fullmatch(python_version):
        raise _fail(
            "matrix.runner.target.python must name the image's Python version, such as "
            "3.14 or 3.14.3"
        )
    return {
        "container": value["container"],
        "options": list(options),
        "image": image,
        "environment_lock": lock,
        "interpreter_sha256": value["interpreter_sha256"],
        "target": {"platform": platform_name, "python": python_version},
        "command": list(command),
    }


def _uv(arguments: list, directory: Path, stdin: str | None = None) -> str:
    """
    What `uv <arguments>` prints in `directory`, where it finds the lock's
    project, given `stdin` on its standard input. No `UV_*` variable of the operator's shell reaches uv: one could
    leave a group out, move the cache or name another Python. An empty uv cache
    needs the package index for the second command.
    """
    if not (directory / "pyproject.toml").is_file():
        # uv reads the project it finds in this directory or one above it.
        raise _fail(
            "cannot plan the packages: the lock's directory has no pyproject.toml, so uv "
            "would read another project's lock"
        )
    command = " ".join(["uv", *arguments])
    if shutil.which("uv") is None:
        raise _fail(f"cannot plan the packages: uv is not on PATH ({command} ...)")
    environment = {name: value for name, value in os.environ.items() if not name.startswith("UV_")}
    try:
        done = subprocess.run(
            ["uv", *arguments],
            cwd=directory,
            env=environment,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _fail(f"cannot plan the packages: {command} ... could not run: {error}") from None
    if done.returncode != 0:
        detail = " ".join(done.stderr.strip().splitlines()[-3:])[:400] or "nothing"
        raise _fail(
            f"cannot plan the packages: {command} ... failed with exit status "
            f"{done.returncode}: {detail}"
        )
    return done.stdout


def _approved_lock(lock: Path, approved: str) -> None:
    """Fails, naming both, unless the file at `lock` has the SHA-256 `approved`."""
    found = _file_sha256(lock)
    if found is None:
        raise _fail(f"cannot plan the packages: cannot read the environment lock {lock}")
    if found != approved:
        raise _fail(
            f"cannot plan the packages: the environment lock {lock} has SHA-256 {found}, "
            f"not the matrix's {approved}"
        )


def planned_packages(lock_directory: Path, target: dict) -> dict[str, str]:
    """
    The packages the lock's project installs for the target (`platform`, `python`),
    as `{name: version}` with names as Python normalizes them: what `uv export`
    names in the frozen lock, read by `uv pip compile` for the target, which
    evaluates each marker. Every line of the second output must be a pin that the
    first output also names; anything else, or a command that fails, is one named
    error and no package list.
    """
    target_words = ["--python-platform", target["platform"], "--python-version", target["python"]]
    exported = _uv(list(_EXPORT), lock_directory)
    compiled = _uv([*_COMPILE, *target_words], lock_directory, stdin=exported)
    pins = set()
    for line in exported.splitlines():
        found = _PIN.match(line.strip())
        if found:
            pins.add((_normalize_name(found["name"]), found["version"]))
    planned: dict[str, str] = {}
    for line in compiled.splitlines():
        found = _PIN.fullmatch(line.strip())
        if found is None or found["marker"]:
            raise _fail(
                "cannot plan the packages: uv names a requirement for the target "
                f"that is not a pin: {line.strip()!r}"
            )
        name, version = _normalize_name(found["name"]), found["version"]
        if (name, version) not in pins:
            raise _fail(
                f"cannot plan the packages: uv pins {name} {version} for the target, "
                "which the frozen lock does not name"
            )
        if name in planned:
            raise _fail(f"cannot plan the packages: uv pins {name} twice for the target")
        planned[name] = version
    return planned


def _package_map_or_empty(value: Any) -> dict[str, str]:
    """`value` when it maps package names to versions as the plan holds them, else an error."""
    if not isinstance(value, dict):
        raise _fail("the plan's packages must be an object of package names to versions")
    if _package_map(value) is None:
        raise _fail("the plan's packages must map normalized names to versions")
    return value


def _candidate(value: Any) -> dict:
    """
    The candidate a plan measures: the Nest commit and the runtime image's OCI
    digest, as provenance. The image file and lock it runs are the runner's
    (`_runner`): the approval binds them through the plan digest.
    """
    keys = ("nest_commit", "runtime_image")
    value = _expect_keys("matrix.candidate", {} if value is None else value, (), keys)
    candidate = {key: value.get(key) for key in keys}
    commit = candidate["nest_commit"]
    if commit is not None and not (isinstance(commit, str) and _COMMIT.match(commit)):
        raise _fail("matrix.candidate.nest_commit must be a full 40-character commit SHA")
    image = candidate["runtime_image"]
    if image is not None and not (isinstance(image, str) and _DIGEST.match(image)):
        raise _fail("matrix.candidate.runtime_image must be a sha256:<64 hex> digest")
    return candidate


def _read_bytes(path: Path) -> bytes | None:
    """A file's content, or None when it cannot be read."""
    try:
        return path.read_bytes()
    except OSError:
        return None


def _file_sha256(path: Path) -> str | None:
    digest_ = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest_.update(block)
    except OSError:
        return None
    return digest_.hexdigest()


def verify_runner_files(plan: dict) -> None:
    """The image file and environment lock on the host are the approved bytes."""
    for key, what in (("image", "image file"), ("environment_lock", "environment lock")):
        item = plan["runner"][key]
        found = _file_sha256(Path(item["path"]))
        if found != item["sha256"]:
            raise _fail(
                f"runner {what} {item['path']} "
                + ("is missing" if found is None else f"has SHA-256 {found}, not the approved one")
            )


def check_budget(plan: dict) -> None:
    """
    The Stage B budget rules, checked again from the (digest-verified) plan right
    before submission: at most `MAX_NODES_PER_JOB` nodes per job, no `--exclusive`,
    and a stated GPU-hour cap the plan's worst case fits in.
    """
    allocation, budget = plan["allocation"], plan["budget"]
    if allocation["nodes"] > MAX_NODES_PER_JOB:
        raise _fail(
            f"The plan asks for {allocation['nodes']} nodes per job, above the "
            f"limit of {MAX_NODES_PER_JOB}"
        )
    for index in range(len(plan["jobs"])):
        options = sbatch_options(plan, index)
        if any(option.startswith("--exclusive") for option in options):
            raise _fail(f"Job {index} would request --exclusive, which is not permitted")
        if "--no-requeue" not in options:
            raise _fail(f"Job {index} would let Slurm requeue it; benchmark jobs are never rerun")
    try:
        cap = _cap("budget.max_gpu_hours", budget.get("max_gpu_hours"))
    except BenchError:
        raise _fail("The plan states no finite GPU-hour cap (budget.max_gpu_hours)") from None
    shape = (allocation["nodes"], allocation["gpus_per_node"], allocation["time"])
    reserved = gpu_hours_reserved(len(plan["jobs"]), *shape)
    if reserved_gpu_seconds(len(plan["jobs"]), *shape) > cap * 3600:
        raise _fail(f"The plan reserves up to {reserved} GPU-hours, above its cap of {cap}")
    if len(plan["jobs"]) > budget["max_jobs"]:
        raise _fail(
            f"The plan has {len(plan['jobs'])} jobs, above its limit of {budget['max_jobs']}"
        )


def parse_time(where: str, value: Any) -> datetime:
    """A UTC timestamp written as `YYYY-MM-DDTHH:MM:SSZ`."""
    try:
        return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError) as error:
        raise _fail(f"{where} must be a UTC time such as 2026-01-31T09:00:00Z") from error


def format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(_TIME_FORMAT)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def approval_budget(plan: dict) -> dict:
    """The budget an approval of `plan` states: what the plan itself says it may use."""
    return {
        "jobs": len(plan["jobs"]),
        "nodes_per_job": plan["allocation"]["nodes"],
        "max_gpu_hours": plan["budget"]["max_gpu_hours"],
    }


def _check_plan_approvable(plan: dict) -> None:
    if plan["profile"]["synthetic"]:
        raise _fail(
            "A plan for a synthetic profile describes no real Platform and cannot be approved"
        )
    if not plan["allocation"]["gpus_per_node"]:
        raise _fail(
            "A plan without GPUs cannot be approved: on a GPU partition Slurm may still "
            "allocate a default GPU, so its GPU budget is not bounded (CPU-only tuning is "
            "out of scope for Stage B)"
        )
    candidate = plan.get("candidate") or {}
    missing = [key for key in ("nest_commit", "runtime_image") if not candidate.get(key)]
    if missing:
        raise _fail(
            "The plan names no candidate " + " or ".join(missing) + "; set matrix.candidate "
            "so the approval and report are bound to what was measured"
        )
    check_budget(plan)


def build_approval(
    plan: dict,
    *,
    approver: str,
    approved_at: datetime,
    expires_at: datetime,
    claims_dir: str,
    note: str = "",
) -> dict:
    """
    The operator's approval record for exactly one plan, its Platform and budget,
    and the one claims directory that records whether it was used.
    """
    _check_plan_approvable(plan)
    approval = {
        "schema": APPROVAL_SCHEMA,
        "approver": approver,
        "plan": plan["digest"],
        "platform": plan["profile"]["platform"],
        "budget": approval_budget(plan),
        "claims_dir": claims_dir,
        "approved_at": format_time(approved_at),
        "expires_at": format_time(expires_at),
        "note": note,
    }
    approval["digest"] = digest(approval)
    return validate_approval(approval)


def _verify_digest(where: str, value: dict) -> dict:
    body = {key: item for key, item in value.items() if key != "digest"}
    if value.get("digest") != digest(body):
        raise _fail(f"{where} does not match its digest; it must not be edited")
    return value


def validate_approval(value: Any) -> dict:
    approval = _expect_keys(
        "approval",
        value,
        (
            "schema",
            "approver",
            "plan",
            "platform",
            "budget",
            "claims_dir",
            "approved_at",
            "expires_at",
            "digest",
        ),
        ("note",),
    )
    claims = approval["claims_dir"]
    if (
        not isinstance(claims, str)
        or not claims.startswith("/")
        or set(claims) & {"\n", "\r", "\0"}
    ):
        raise _fail("approval.claims_dir must be an absolute path on one line")
    if approval["schema"] != APPROVAL_SCHEMA:
        raise _fail(f"approval.schema must be {APPROVAL_SCHEMA}")
    approver = approval["approver"]
    if (
        not isinstance(approver, str)
        or not approver.strip()
        or len(approver) > 128
        or (set(approver) & {"\n", "\r", "\0"})
    ):
        raise _fail("approval.approver must name the approving operator on one line")
    if not isinstance(approval["plan"], str) or not _DIGEST.match(approval["plan"]):
        raise _fail("approval.plan must be a plan digest")
    if not isinstance(approval["platform"], str) or not _NAME.match(approval["platform"]):
        raise _fail("approval.platform must be a lowercase Platform ID")
    budget = _expect_keys(
        "approval.budget", approval["budget"], ("jobs", "nodes_per_job", "max_gpu_hours")
    )
    _positive_int("approval.budget.jobs", budget["jobs"])
    _positive_int(
        "approval.budget.nodes_per_job", budget["nodes_per_job"], maximum=MAX_NODES_PER_JOB
    )
    _cap("approval.budget.max_gpu_hours", budget["max_gpu_hours"])
    approved = parse_time("approval.approved_at", approval["approved_at"])
    expires = parse_time("approval.expires_at", approval["expires_at"])
    if expires <= approved:
        raise _fail("approval.expires_at must be after approval.approved_at")
    return _verify_digest("The approval", approval)


def load_approval(path: Path) -> dict:
    return validate_approval(_load_json(path))


def check_approval(plan: dict, approval: dict) -> None:
    """Refuses an approval that is not for exactly this plan, Platform and budget."""
    _check_plan_approvable(plan)
    if approval["plan"] != plan["digest"]:
        raise _fail(
            f"The approval is for plan {approval['plan']}, not {plan['digest']}; "
            "an edited or different plan needs a new approval"
        )
    if approval["platform"] != plan["profile"]["platform"]:
        raise _fail(
            f"The approval is for Platform {approval['platform']}, "
            f"not {plan['profile']['platform']}"
        )
    if approval["budget"] != approval_budget(plan):
        raise _fail(
            f"The approved budget {canonical_json(approval['budget'])} does not match the "
            f"plan's {canonical_json(approval_budget(plan))}"
        )


def approval_in_force(approval: dict, at: datetime) -> bool:
    return (
        parse_time("approval.approved_at", approval["approved_at"])
        <= at
        < parse_time("approval.expires_at", approval["expires_at"])
    )


def check_plan_reproducible(plan: dict, profile: dict) -> None:
    """
    Refuses a plan that `build_plan` would not produce from its own fields and
    profile: every field is validated again, so a hand-made `plan.json` with a
    self-consistent digest cannot carry an unchecked name, runner or option.
    """
    if plan.get("schema") != PLAN_SCHEMA:
        raise _fail(f"The plan is not a {PLAN_SCHEMA} plan")
    profile = validate_profile(profile)
    if digest(profile) != plan["profile"]["digest"]:
        raise _fail("profile.json is not the profile the plan was made with")
    allocation = plan["allocation"]
    matrix = {
        "schema": MATRIX_SCHEMA,
        "name": plan["name"],
        "description": plan["description"],
        "profile": "profile.json",
        "candidate": plan["candidate"],
        "runner": {key: value for key, value in plan["runner"].items() if key != "packages"},
        "allocation": {
            key: allocation[key]
            for key in (
                "partition",
                "account",
                "qos",
                "nodes",
                "gpus_per_node",
                "cpus_per_task",
                "memory",
                "time",
            )
        },
        "workloads": plan["workloads"],
        "variants": [
            {"name": v["name"], "srun": v["srun"], "note": v["note"]} for v in plan["variants"]
        ],
        "baseline": plan["baseline"],
        "jobs": len(plan["jobs"]),
        "rounds": plan["rounds"],
        "warmup": plan["warmup"],
        "trials": plan["trials"],
        "threshold": plan["threshold"],
        "budget": {
            "max_jobs": plan["budget"]["max_jobs"],
            "max_gpu_hours": plan["budget"]["max_gpu_hours"],
        },
    }
    # The package list is not made again here: it needs uv and, on an empty cache, the
    # package index. The plan's digest binds it.
    rebuilt = build_plan(
        matrix,
        profile,
        harness_sha256=plan["harness_sha256"],
        packages=plan["runner"]["packages"],
    )
    if rebuilt["digest"] != plan["digest"]:
        raise _fail("The plan is not what `plan` produces from its own fields; make a new plan")


def load_checked_plan(directory: Path) -> dict:
    """A plan directory's `plan.json`, re-validated against its `profile.json`."""
    plan = load_plan(directory / "plan.json")
    try:
        check_plan_reproducible(plan, _load_json(directory / "profile.json"))
    except (KeyError, TypeError, AttributeError) as error:
        raise _fail(f"The plan is malformed: {error!r}") from error
    return plan


def verify_plan_directory(directory: Path, plan: dict) -> None:
    """The plan directory can be bound into the job's containers and holds the
    planned harness and unedited batch scripts."""
    _check_bindable("the plan directory", str(directory))
    harness = directory / "nest_bench.py"
    try:
        harness_sha = hashlib.sha256(harness.read_bytes()).hexdigest()
    except OSError as error:
        raise _fail(f"Cannot read {harness}: {error}") from error
    if harness_sha != plan["harness_sha256"]:
        raise _fail(f"{harness} is not the harness the plan was made with")
    for index in range(len(plan["jobs"])):
        script = directory / f"job-{index}.sbatch"
        if _read(script) != render_job(plan, index):
            raise _fail(f"{script} is missing or differs from the plan; scripts must not be edited")


# ---------------------------------------------------------------- In-allocation probe


def parse_cpu_list(text: str) -> list:
    """`0-3,8,10-11` → [0, 1, 2, 3, 8, 10, 11]."""
    cpus: set[int] = set()
    for part in text.strip().split(","):
        if not part:
            continue
        low, _, high = part.partition("-")
        start = int(low)
        cpus.update(range(start, int(high or start) + 1))
    return sorted(cpus)


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


def numa_nodes(sysfs: Path) -> dict:
    """{NUMA node: CPUs} from sysfs; empty where the kernel exposes none."""
    nodes = {}
    base = sysfs / "devices" / "system" / "node"
    if base.is_dir():
        for entry in sorted(base.glob("node[0-9]*")):
            text = _read(entry / "cpulist")
            if text is not None:
                nodes[int(entry.name[4:])] = parse_cpu_list(text)
    return nodes


def smt_threads(sysfs: Path, cpu: int) -> int | None:
    text = _read(
        sysfs / "devices" / "system" / "cpu" / f"cpu{cpu}" / "topology" / "thread_siblings_list"
    )
    return len(parse_cpu_list(text)) if text else None


def memory_policy(proc: Path) -> dict:
    """The task's allowed memory nodes and the policies its mappings use."""
    allowed = None
    status = _read(proc / "self" / "status") or ""
    for line in status.splitlines():
        if line.startswith("Mems_allowed_list:"):
            allowed = parse_cpu_list(line.split(":", 1)[1])
    policies = set()
    for line in (_read(proc / "self" / "numa_maps") or "").splitlines()[:256]:
        words = line.split()
        if len(words) > 1:
            policies.add(words[1])
    return {"mems_allowed": allowed, "policies": sorted(policies)}


def _gpu_numa(sysfs: Path, bus_id: str | None) -> int | None:
    if not bus_id:
        return None
    text = _read(sysfs / "bus" / "pci" / "devices" / bus_id.lower() / "numa_node")
    try:
        value = int(text) if text is not None else None
    except ValueError:
        return None
    return value if value is not None and value >= 0 else None


def probe_layout(
    env: dict,
    *,
    sysfs: Path = Path("/sys"),
    proc: Path = Path("/proc"),
    affinity: list | None = None,
) -> dict:
    """Where this rank runs: Slurm task identity, CPUs, NUMA, memory policy and GPUs."""

    def number(name: str) -> int | None:
        value = env.get(name, "")
        return int(value) if value.isdigit() else None

    cpus = sorted(affinity if affinity is not None else os.sched_getaffinity(0))
    nodes = numa_nodes(sysfs)
    cpu_nodes = sorted({node for node, members in nodes.items() if set(members) & set(cpus)})
    visible = env.get("CUDA_VISIBLE_DEVICES")
    devices = [d for d in visible.split(",") if d] if visible is not None else None
    rdma = sysfs / "class" / "infiniband"
    return {
        "hostname": env.get("SLURMD_NODENAME") or socket.gethostname(),
        "rank": number("SLURM_PROCID"),
        "local_rank": number("SLURM_LOCALID"),
        "node_rank": number("SLURM_NODEID"),
        "world_size": number("SLURM_NTASKS"),
        "tasks_per_node": number("SLURM_NTASKS_PER_NODE"),
        "cpus_per_task": number("SLURM_CPUS_PER_TASK"),
        "job_id": number("SLURM_JOB_ID"),
        "step_id": env.get("SLURM_STEP_ID"),
        "cpu_bind_reported": env.get("SLURM_CPU_BIND"),
        "mem_bind_reported": env.get("SLURM_MEM_BIND"),
        "cpus": cpus,
        "cpu_numa_nodes": cpu_nodes,
        "numa_nodes_on_host": len(nodes),
        "threads_per_core": smt_threads(sysfs, cpus[0]) if cpus else None,
        "memory": memory_policy(proc),
        "visible_gpus": devices,
        "rdma_devices_visible": sorted(p.name for p in rdma.iterdir()) if rdma.is_dir() else [],
    }


def _optional(module: str) -> Any:
    try:
        return importlib.import_module(module)
    except ImportError:
        return None


def environment_versions() -> dict:
    versions: dict[str, Any] = {"python": sys.version.split()[0]}
    torch = _optional("torch")
    if torch is not None:
        versions["torch"] = torch.__version__
        versions["cuda_build"] = torch.version.cuda
        try:
            nccl = torch.cuda.nccl.version() if torch.cuda.is_available() else None
            versions["nccl"] = ".".join(str(part) for part in nccl) if nccl else None
        except (AttributeError, RuntimeError):
            versions["nccl"] = None
    numpy = _optional("numpy")
    if numpy is not None:
        versions["numpy"] = numpy.__version__
    return versions


class Unavailable(RuntimeError):
    """A workload cannot run here (for example, without PyTorch or a GPU)."""


def _gpu_device(torch: Any, layout: dict) -> Any:
    if torch is None or not torch.cuda.is_available():
        raise Unavailable("PyTorch with CUDA is not available")
    local_rank = layout["local_rank"] or 0
    torch.cuda.set_device(local_rank)
    props = torch.cuda.get_device_properties(local_rank)
    bus = getattr(props, "pci_bus_id", None)
    domain = getattr(props, "pci_domain_id", None)
    device = getattr(props, "pci_device_id", None)
    if bus is not None and domain is not None and device is not None:
        layout["gpu_pci"] = f"{domain:04x}:{bus:02x}:{device:02x}.0"
    layout["gpu_name"] = props.name
    layout["gpu_selected"] = local_rank
    return torch.device("cuda", local_rank)


def workload_cpu_triad(spec: dict, warmup: int, trials: int) -> list:
    numpy = _optional("numpy")
    if numpy is None:
        raise Unavailable("NumPy is not available")
    n = spec["elements"]
    b, c = numpy.ones(n), numpy.full(n, 2.0)
    a = numpy.empty(n)
    samples = []
    for i in range(warmup + trials):
        start = time.perf_counter()
        numpy.multiply(c, 3.0, out=a)
        numpy.add(a, b, out=a)
        elapsed = time.perf_counter() - start
        if i >= warmup:
            samples.append(3 * 8 * n / elapsed / 1e9)
    return [
        {
            "name": "triad_bandwidth",
            "unit": "GB/s",
            "higher_is_better": True,
            "aggregate": "min-rank",
            "samples": samples,
        }
    ]


def workload_gpu_matmul(spec: dict, warmup: int, trials: int, layout: dict) -> list:
    torch = _optional("torch")
    device = _gpu_device(torch, layout)
    dtype = getattr(torch, spec["dtype"])
    n = spec["size"]
    x = torch.randn(n, n, device=device, dtype=dtype)
    y = torch.randn(n, n, device=device, dtype=dtype)
    samples = []
    for i in range(warmup + trials):
        torch.cuda.synchronize()
        start = time.perf_counter()
        torch.matmul(x, y)
        torch.cuda.synchronize()
        elapsed = time.perf_counter() - start
        if i >= warmup:
            samples.append(2 * n**3 / elapsed / 1e12)
    return [
        {
            "name": f"matmul_{spec['dtype']}_{n}",
            "unit": "TFLOP/s",
            "higher_is_better": True,
            "aggregate": "min-rank",
            "samples": samples,
        }
    ]


def workload_nccl(spec: dict, warmup: int, trials: int, layout: dict, env: dict) -> list:
    torch = _optional("torch")
    device = _gpu_device(torch, layout)
    dist = torch.distributed
    rank, world = layout["rank"], layout["world_size"]
    if rank is None or world is None or "MASTER_ADDR" not in env or "MASTER_PORT" not in env:
        raise Unavailable("Not inside a planned srun step (rank or MASTER_* unset)")
    dist.init_process_group(
        "nccl",
        init_method=f"tcp://{env['MASTER_ADDR']}:{env['MASTER_PORT']}",
        rank=rank,
        world_size=world,
        device_id=device,
    )
    metrics = []
    try:
        for size in spec["sizes_bytes"]:
            elements = max(size // 4, 1)
            tensor = torch.ones(elements, device=device, dtype=torch.float32)
            iterations = 20 if size <= (64 << 20) else 5
            latency, busbw = [], []
            for i in range(warmup + trials):
                dist.barrier()
                torch.cuda.synchronize()
                start = time.perf_counter()
                for _ in range(iterations):
                    dist.all_reduce(tensor)
                torch.cuda.synchronize()
                elapsed = torch.tensor(
                    [(time.perf_counter() - start) / iterations], device=device, dtype=torch.float64
                )
                # The slowest rank bounds the collective.
                dist.all_reduce(elapsed, op=dist.ReduceOp.MAX)
                if i >= warmup:
                    seconds = float(elapsed.item())
                    latency.append(seconds * 1e6)
                    busbw.append(elements * 4 / seconds / 1e9 * 2 * (world - 1) / world)
            label = _size_label(elements * 4)
            metrics.append(
                {
                    "name": f"allreduce_busbw_{label}",
                    "unit": "GB/s",
                    "higher_is_better": True,
                    "aggregate": "rank0",
                    "samples": busbw,
                }
            )
            metrics.append(
                {
                    "name": f"allreduce_latency_{label}",
                    "unit": "us",
                    "higher_is_better": False,
                    "aggregate": "rank0",
                    "samples": latency,
                }
            )
    finally:
        dist.destroy_process_group()
    return metrics if rank == 0 else []


def _size_label(size: int) -> str:
    for unit, scale in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if size >= scale and size % scale == 0:
            return f"{size // scale}{unit}"
    return f"{size}B"


def _job_index(env: dict, plan: dict) -> int | None:
    value = env.get("NEST_BENCH_JOB_INDEX", "")
    return int(value) if value.isdigit() and int(value) < len(plan["jobs"]) else None


def _reported_image(env: dict) -> tuple[str | None, list]:
    """(the image file the container runtime says it started, problems)."""
    reported = {env.get(name) for name in IMAGE_VARIABLES if env.get(name)}
    if not reported:
        return None, [
            "no container runtime reported the image it started (none of "
            + ", ".join(IMAGE_VARIABLES)
            + " is set), so the process does not run in a container the runner started"
        ]
    if len(reported) > 1:
        return None, [
            f"the container runtime reports two images: {sorted(str(i) for i in reported)}"
        ]
    return reported.pop(), []


def _file_identity(path: Path) -> dict | None:
    """What names a file's content on a shared file system without reading it."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return {"inode": stat.st_ino, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def installed_packages(prefix: Path) -> tuple[dict[str, str], list[str]]:
    """
    The distributions installed in the environment at `prefix`, as
    `{name: version}`, and the problems met: an unreadable distribution or two
    of one name. Reads the environment's own site-packages, not `sys.path`, which
    could hold directories of another environment.
    """
    installed: dict[str, str] = {}
    problems = []
    try:
        paths = [str(path) for path in site.getsitepackages(prefixes=[str(prefix)])]
    except (OSError, ValueError) as error:
        return {}, [f"cannot list the environment's packages: {error}"]
    try:
        found = [
            (dist.metadata["Name"], dist.version)
            for dist in importlib.metadata.distributions(path=paths)
        ]
    except Exception as error:  # noqa: BLE001 - an unreadable distribution is a failed proof
        return {}, [f"cannot read what the environment holds: {type(error).__name__}: {error}"]
    for name, version in found:
        if not isinstance(name, str) or not isinstance(version, str):
            problems.append("the environment holds a distribution without a name or version")
            continue
        key = _normalize_name(name)
        if key in installed and installed[key] != version:
            problems.append(f"the environment holds two distributions named {key}")
        installed[key] = version
    return installed, problems


_SITE_DIRECTORY = re.compile(r"(^|/)(site-packages|dist-packages)(/|$)")


def _real(path: str) -> Path:
    return Path(os.path.realpath(path))


def _within(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def _outside_library(place: Path | None, library: set[Path], sites: list[Path]) -> str:
    """The entry of `sys.path` when the process may not import from it, else ""."""
    if place is not None and (place in library or any(_within(place, d) for d in sites)):
        return ""
    return (
        f"the process would import from {place or 'its own directory'}, which is neither "
        "the interpreter's library nor the environment's own site directories"
    )


def library_directories() -> list[str]:
    """
    The interpreter's own library, as real paths: the `sysconfig` `stdlib` and
    `platstdlib` paths, the dynamic modules below the standard library and the
    standard library's zip, each below the base prefix (in a virtual environment
    `sysconfig` names the environment's own `lib/python<version>` as its
    `platstdlib`, which is not the interpreter's). Nothing else below the base
    prefix is the interpreter's: a directory an administrator or a `.pth` file
    added there is not, and `sys.path` may not hold it.
    """
    paths = [sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib")]
    paths.append(str(Path(paths[0]) / "lib-dynload"))
    version = f"python{sys.version_info.major}{sys.version_info.minor}"
    for folder in {sysconfig.get_config_var("platlibdir") or "lib", "lib", "lib64"}:
        paths.append(str(Path(sys.base_prefix) / folder / f"{version}.zip"))
    base = _real(sys.base_prefix)
    return sorted(
        {
            str(_real(path))
            for path in paths
            if path and _within(_real(path), base) and not _SITE_DIRECTORY.search(path)
        }
    )


def _listed(dist: importlib.metadata.Distribution) -> set[str]:
    """
    The paths the `RECORD` of `dist` says it installed: a row with a hash or a
    size, as `importlib.metadata` reads it (a row with neither names a file
    that was not installed). None when the `RECORD` cannot be read.
    """
    try:
        text = dist.read_text("RECORD")
    except Exception:  # noqa: BLE001 - a distribution whose RECORD cannot be read lists nothing
        return set()
    if text is None:
        return set()
    return {row[0] for row in csv.reader(text.splitlines()) if len(row) == 3 and (row[1] or row[2])}


_OWN_BYTE_CODE = re.compile(rf"\.{re.escape(sys.implementation.cache_tag)}(?:\.opt-[1-3])?\.pyc$")
"""A `__pycache__` file this interpreter would load: named for its cache tag."""


def unowned_entries(sites: list[Path]) -> list[str]:
    """
    Every entry of the environment's site directories that the `RECORD` of no
    installed distribution lists: a loose module, a package directory left
    without its `dist-info`, a `.pth` or `sitecustomize.py` of nobody's. A
    directory is kept when a listed file lies below it. A distribution's own
    `dist-info` directory is its own. The byte-code in `__pycache__` is kept
    when a listed source stands next to it: a file this interpreter would load
    is refused when it is of the hash-based kind Python does not check against
    the source, and a file named for another interpreter or for a tool is not
    read. Nothing else
    is allowed: uv 0.13.0 writes no file into an environment's site
    directories when it makes one, so there is no file to name and check.
    """
    owned: set[str] = set()
    for dist in importlib.metadata.distributions(path=[str(folder) for folder in sites]):
        owned |= _listed(dist)
    below = {parent for path in owned for parent in Path(path).parents} - {Path(".")}
    unowned: list[str] = []

    def problem_with(entry: Path, folder: Path) -> str | None:
        relative = entry.relative_to(folder).as_posix()
        if relative in owned:
            return None
        if entry.name.endswith(".pyc") and entry.parent.name == "__pycache__":
            # Python loads a `__pycache__` file only next to its source. One named
            # for this interpreter is read: it passes unless it is of the
            # hash-based kind Python does not check. One named for another
            # interpreter, or for a tool (pytest's rewrite caches), is never
            # loaded by an import and is not read.
            source = entry.parent.parent / (entry.name.partition(".")[0] + ".py")
            if source.relative_to(folder).as_posix() not in owned:
                return f", whose byte code is kept although no RECORD lists {source.name}"
            if not source.is_file():
                return f", whose byte code is kept although its source {source.name} is missing"
            if _OWN_BYTE_CODE.search(entry.name):
                with entry.open("rb") as code:
                    flags = int.from_bytes(code.read(8)[4:8], "little")
                # Parentheses: `&` binds less tightly than `==`.
                if (flags & 0b11) == 0b01:
                    return ", which is a hash-based byte-code file that Python does not check"
            return None
        if entry.is_dir() and not entry.is_symlink():
            # A `__pycache__` holds byte-code only, which is judged below.
            if Path(relative) in below or entry.name == "__pycache__":
                return None
            return ", under which no installed distribution's RECORD lists a file"
        return ", which no installed distribution's RECORD lists"

    for folder in sites:
        if not folder.is_dir():
            continue  # nothing is installed where the interpreter would look
        stack = [folder]
        while stack:
            directory = stack.pop()
            try:
                entries = sorted(directory.iterdir(), key=lambda path: path.name)
            except OSError as error:
                unowned.append(f"{directory}, which cannot be read ({error})")
                continue
            for entry in entries:
                # A distribution's own `dist-info` directory is its: metadata
                # and its `RECORD`, which nothing imports.
                if (
                    entry.is_dir()
                    and not entry.is_symlink()
                    and entry.name.endswith(".dist-info")
                    and (entry / "METADATA").is_file()
                ):
                    continue
                problem = problem_with(entry, folder)
                if problem:
                    unowned.append(f"{entry}{problem}")
                elif entry.is_dir() and not entry.is_symlink():
                    stack.append(entry)
    return sorted(unowned)


def own_environment() -> Path:
    """
    The environment this process was started from: the directory of
    `sys.executable`, whose `pyvenv.cfg` `import_account` reads. `sys.prefix` is
    not read: without `site` (`-S`) older Pythons leave it the interpreter's own
    prefix, not the environment's.
    """
    return Path(sys.executable).absolute().parent.parent.resolve()


def import_account(prefix: Path, host_directories: list[Path]) -> tuple[dict, list[str]]:
    """
    (what the process imports from, the problems). The process may import only
    from the interpreter's own library and from the site directories of the
    environment at `prefix`. Problems: any other place on `sys.path`; an
    environment whose `pyvenv.cfg` does not say `include-system-site-packages =
    false`; and an interpreter whose real path (`sys.executable`, `sys.base_prefix`)
    is below a directory the job binds from the host.
    """
    found: dict[str, Any] = {
        "executable": str(_real(sys.executable)),
        "base_prefix": str(_real(sys.base_prefix)),
        "sha256": _file_sha256(_real(sys.executable)),
        "library": library_directories(),
        "site_directories": [],
        "unowned": [],
        "sys_path": [str(entry) for entry in sys.path],
        "system_site_packages": None,
        "python_version": platform.python_version(),
        "machine": platform.machine().lower(),
        "system": platform.system(),
    }
    problems = []
    try:
        found["site_directories"] = sorted(
            {str(_real(str(path))) for path in site.getsitepackages(prefixes=[str(prefix)])}
        )
    except (OSError, ValueError) as error:
        problems.append(f"cannot list the environment's site directories: {error}")
    found["unowned"] = unowned_entries([Path(path) for path in found["site_directories"]])
    problems += [f"the environment's site directory holds {entry}" for entry in found["unowned"]]
    try:
        config = (prefix / "pyvenv.cfg").read_text()
    except (OSError, UnicodeDecodeError):
        config = ""
    settings = {}
    for line in config.splitlines():
        name, _, value = line.strip().partition("=")
        if value:
            settings[name.strip()] = value.strip()
    found["system_site_packages"] = (
        None
        if "include-system-site-packages" not in settings
        else settings["include-system-site-packages"].lower() == "true"
    )
    if found["system_site_packages"] is not False:
        problems.append("the environment does not refuse the system's site-packages (pyvenv.cfg)")
    library, sites = (
        {Path(d) for d in found["library"]},
        [Path(d) for d in found["site_directories"]],
    )
    for entry in found["sys_path"]:
        problem = _outside_library(_real(entry) if entry else None, library, sites)
        if problem:
            problems.append(problem)
    for name in ("executable", "base_prefix"):
        for directory in host_directories:
            if _within(Path(found[name]), _real(str(directory))):
                problems.append(
                    f"the interpreter {found[name]} ({name.replace('_', ' ')}) is below "
                    f"{directory}, a directory the job binds from the host"
                )
                break
    return found, problems


def recorded_import_problems(found: dict, host_directories: list[Path]) -> list[str]:
    """The rules of `import_account` read again on what a proof record holds."""
    problems = []
    if found["system_site_packages"] is not False:
        problems.append("the environment does not refuse the system's site-packages (pyvenv.cfg)")
    library, sites = (
        {Path(d) for d in found["library"]},
        [Path(d) for d in found["site_directories"]],
    )
    for path in sorted(library):
        if _SITE_DIRECTORY.search(str(path)) or any(
            _within(path, _real(str(d))) for d in host_directories
        ):
            problems.append(
                f"its library path {path} is a site directory or below a directory the job "
                "binds from the host"
            )
    for entry in found["sys_path"]:
        problem = _outside_library(_real(entry) if entry else None, library, sites)
        if problem:
            problems.append(f"it records that {problem}")
    problems += [
        f"it records that the environment's site directory holds {entry}"
        for entry in found["unowned"]
    ]
    for name in ("executable", "base_prefix"):
        if any(_within(Path(found[name]), _real(str(d))) for d in host_directories):
            problems.append(
                f"its interpreter {found[name]} ({name.replace('_', ' ')}) is below a "
                "directory the job binds from the host"
            )
    return problems


_SYSTEMS = (
    ("windows", "Windows"),
    ("darwin", "Darwin"),
    ("apple", "Darwin"),
    ("macos", "Darwin"),
    ("linux", "Linux"),
    ("manylinux", "Linux"),
    ("manylinux2014", "Linux"),
    ("musl", "Linux"),
)
"""The words of a `--python-platform` value that name an operating system (`linux`
of `unknown-linux-gnu`, `manylinux` of `manylinux_2_39`, `manylinux2014`), and how
`platform.system()` names it."""


def target_problems(target: dict, found: dict) -> list[str]:
    """What keeps the interpreter a proof found (`found`) from being the plan's `target`."""
    found_text = (
        f"the interpreter is Python {found['python_version']} on {found['machine']} "
        f"({found['system']})"
    )
    planned_text = f"the plan's target is {target['platform']} with Python {target['python']}"
    problems = []
    length = target["python"].count(".") + 1
    if ".".join(found["python_version"].split(".")[:length]) != target["python"]:
        problems.append(f"{found_text}, but {planned_text}")
    words = target["platform"].split("-")
    # A machine or a system the target does not name is not the interpreter's: the
    # check is never skipped.
    machine = words[0]
    names = [part for word in words for part in word.split("_")]
    system = next((named for word, named in _SYSTEMS if word in names), None)
    if found["machine"] != machine:
        problems.append(f"{found_text}, but {planned_text}")
    if found["system"] != system:
        problems.append(f"{found_text}, but {planned_text}")
    return problems


def environment_problems(installed: dict[str, str], planned: dict[str, str]) -> list[str]:
    """What keeps `installed` from being exactly the packages the plan names (`planned`)."""
    problems = []
    for name in sorted(set(planned) - set(installed)):
        problems.append(
            f"the environment is missing {name} {planned[name]}, which the plan installs "
            "on the job's platform"
        )
    for name in sorted(set(installed) - set(planned)):
        problems.append(
            f"the environment holds {name} {installed[name]}, which the plan does not "
            "install on the job's platform"
        )
    for name in sorted(set(installed) & set(planned)):
        if installed[name] != planned[name]:
            problems.append(
                f"the environment holds {name} {installed[name]}; the plan installs "
                f"{planned[name]} on the job's platform"
            )
    return problems


def bound_directories(plan: dict, env: dict, image: str | None) -> list[Path]:
    """
    The directories the job binds from the host, as far as the plan and the
    process say where they are: the image file's and the lock's directories, the
    directory of the script the process runs and the parent of the container's
    home. The interpreter must not be below any of them.
    """
    lock = plan["runner"]["environment_lock"]["path"]
    bound = [
        Path(image or "").parent,
        Path(lock).parent,
        Path(sys.argv[0]).resolve().parent,
    ]
    if env.get("CONTAINER_HOME"):
        bound.append(Path(env["CONTAINER_HOME"]).resolve().parent)
    return [directory for directory in bound if directory.name]


def prove_runtime(plan: dict, results: Path, *, env: dict | None = None) -> tuple[dict, int]:
    """
    Proves, from inside the container the job's workload later runs in, what is in
    use, and writes one `proof/rank<N>.json`. The image is the file the container
    runtime reports it started, not a path from any command line: its SHA-256 is
    read here. The lock is the approved lock file, read here too. The environment
    is the directory of this process's `sys.executable`: it must be the lock's project environment and
    hold exactly the packages the plan names for the job's platform, which uv's
    words do not check (an environment that is missing, empty or partly
    installed runs all the same). The interpreter must be the image's own, by its
    SHA-256, and the process may import only from the interpreter's library and
    the environment's site directories. Returns the record and its exit status:
    0 when all are the approved ones, 1 else.
    """
    env = dict(os.environ if env is None else env)
    rank = env.get("SLURM_PROCID", "")
    if not rank.isdigit():
        raise _fail("prove runs inside one srun task of a planned job")
    runner = plan["runner"]
    image, problems = _reported_image(env)
    image_sha = _file_sha256(Path(image)) if image else None
    if image and image_sha is None:
        problems.append(f"cannot read the image file {image} inside the container")
    elif image and image_sha != runner["image"]["sha256"]:
        problems.append(
            f"the image file {image} the runtime started has SHA-256 {image_sha}, "
            f"not the approved {runner['image']['sha256']}"
        )
    lock = runner["environment_lock"]["path"]
    lock_data = _read_bytes(Path(lock))
    lock_sha = hashlib.sha256(lock_data).hexdigest() if lock_data is not None else None
    if lock_data is None:
        problems.append(f"cannot read the environment lock {lock} inside the container")
    elif lock_sha != runner["environment_lock"]["sha256"]:
        problems.append(
            f"the environment lock {lock} has SHA-256 {lock_sha}, "
            f"not the approved {runner['environment_lock']['sha256']}"
        )
    prefix = own_environment()
    expected = (Path(lock).parent / ENVIRONMENT_NAME).resolve()
    if prefix != expected:
        problems.append(
            f"the process runs in the environment {prefix}, not the lock's project "
            f"environment {expected}"
        )
    imports, own = import_account(prefix, bound_directories(plan, env, image))
    problems += own
    if imports["sha256"] != runner["interpreter_sha256"]:
        problems.append(
            f"the interpreter {imports['executable']} has SHA-256 {imports['sha256']}, "
            f"not the approved {runner['interpreter_sha256']}"
        )
    installed, own = installed_packages(prefix)
    problems += own
    problems += environment_problems(installed, runner["packages"])
    problems += target_problems(runner["target"], imports)
    record = {
        "schema": PROOF_SCHEMA,
        "plan": plan["digest"],
        "job_index": _job_index(env, plan),
        "rank": int(rank),
        "hostname": env.get("SLURMD_NODENAME") or socket.gethostname(),
        "method": PROOF_METHOD,
        "image": {
            "path": image,
            "sha256": image_sha,
            "identity": _file_identity(Path(image)) if image else None,
        },
        "environment_lock": {"path": lock, "sha256": lock_sha},
        "environment": {
            "prefix": str(prefix),
            "expected": str(expected),
            "installed": installed,
            **imports,
        },
        "problems": problems,
        "matches": not problems,
    }
    record["digest"] = digest(record)
    results.mkdir(parents=True, exist_ok=True)
    (results / "proof").mkdir(exist_ok=True)
    # Published by one rename: a rank stopped while writing (another rank's failure
    # ends the step) leaves no half-written proof behind.
    proof = results / "proof" / f"rank{int(rank)}.json"
    temporary = proof.with_name(proof.name + ".tmp")
    temporary.write_text(json.dumps(record, sort_keys=True) + "\n")
    os.replace(temporary, proof)
    return record, 0 if not problems else 1


def runtime_attestation(plan: dict, env: dict) -> tuple[dict, str | None]:
    """
    (what the process runs in, or why that is unknown). A workload process reads
    no image: it names the image file the runtime reports and what identifies that
    file, the lock's SHA-256 and its environment, which the report then compares
    with the job's proof.
    """
    image, problem = _reported_image(env)
    problem = "; ".join(problem) or None
    identity = _file_identity(Path(image)) if image else None
    if image and identity is None:
        problem = f"cannot read the image file {image} the runtime reports"
    lock_sha = _file_sha256(Path(plan["runner"]["environment_lock"]["path"]))
    if lock_sha is None:
        problem = f"cannot read the lock {plan['runner']['environment_lock']['path']}"
    found = {
        "image_path": image,
        "image": identity,
        "environment_lock_sha256": lock_sha,
        "environment": str(own_environment()),
    }
    return found, problem


_RECORD_KEYS = {
    "schema",
    "plan",
    "variant",
    "workload",
    "round",
    "job_index",
    "layout",
    "runtime",
    "versions",
    "status",
    "metrics",
    "error",
}
_RECORD_STATUSES = ("ok", "failed", "unavailable")
_METRIC_KEYS = {"name", "unit", "higher_is_better", "aggregate", "samples"}
_LAYOUT_NUMBERS = ("rank", "local_rank", "node_rank", "job_id")


def _layout_problems(layout: Any) -> list[str]:
    """Where the `layout` of a workload record is not what the report reads: a
    host's name, whole numbers for the ranks, a list of whole numbers for the CPUs
    and a list for the GPUs."""
    if not isinstance(layout, dict):
        return ["its layout is not an object"]
    problems = []
    if not isinstance(layout.get("hostname"), str):
        problems.append("its layout does not name a host")
    for key in (*_LAYOUT_NUMBERS, "gpu_selected", "gpu_numa_node"):
        if layout.get(key) is not None and type(layout[key]) is not int:
            problems.append(f"its layout.{key} is not a whole number or null")
    if not isinstance(layout.get("cpus"), list) or not all(
        type(cpu) is int for cpu in layout["cpus"]
    ):
        problems.append("its layout.cpus is not a list of whole numbers")
    if layout.get("visible_gpus") is not None and not isinstance(layout["visible_gpus"], list):
        problems.append("its layout.visible_gpus is not a list or null")
    return problems


def record_problems(value: Any) -> list[str]:
    """
    Where `value` is not shaped as a workload record; [] when it is. Every key
    is required and no other is allowed, and each value has its type; what
    reads a record may then index it without a check of its own.
    """
    if not isinstance(value, dict):
        return ["it is not an object"]
    if set(value) != _RECORD_KEYS:
        return ["its keys are not those of a workload record"]
    problems = []
    if value["schema"] != RECORD_SCHEMA:
        problems.append("it is not a workload record of this harness")
    for key in ("plan", "variant", "workload"):
        if not isinstance(value[key], str):
            problems.append(f"its {key} is not a text")
    # `job_index` may hold anything: a record that names no planned job index
    # (another one, or none) is a reconciliation problem, not a crash.
    if type(value["round"]) is not int:
        problems.append("its round is not a whole number")
    problems += _layout_problems(value["layout"])
    found = value["runtime"]
    if found is not None:
        if not isinstance(found, dict) or set(found) != {
            "image_path",
            "image",
            "environment_lock_sha256",
            "environment",
        }:
            problems.append("its runtime is not an object with the keys of a runtime attestation")
        elif not (
            isinstance(found["image_path"], str)
            and (
                found["image"] is None
                or (
                    isinstance(found["image"], dict)
                    and set(found["image"]) == {"inode", "size", "mtime_ns"}
                    and all(type(number) is int for number in found["image"].values())
                )
            )
            and isinstance(found["environment_lock_sha256"], str)
            and isinstance(found["environment"], str)
        ):
            problems.append("its runtime does not name an image file, a lock and an environment")
    if value["versions"] is not None and not isinstance(value["versions"], dict):
        problems.append("its versions is not an object or null")
    if value["status"] not in _RECORD_STATUSES:
        problems.append(f"its status {value['status']!r} is not one of {_RECORD_STATUSES}")
    metrics = value["metrics"]
    if not isinstance(metrics, list) or not all(isinstance(metric, dict) for metric in metrics):
        problems.append("its metrics are not a list of objects")
    else:
        for metric in metrics:
            # What the report reads without a check of its own.
            if (
                set(metric) != _METRIC_KEYS
                or not all(isinstance(metric[k], str) for k in ("name", "unit", "aggregate"))
                or type(metric["higher_is_better"]) is not bool
                or not isinstance(metric["samples"], list)
                or not all(type(sample) in (int, float) for sample in metric["samples"])
            ):
                problems.append("a metric is not a named unit with its samples")
    if value["error"] is not None and not isinstance(value["error"], str):
        problems.append("its error is not a text or null")
    return problems


def check_attestations(proofs: list, records: list) -> list:
    """
    Problems of records whose process did not run in the image, lock and
    environment the job's proofs established. Empty when they all did.
    """
    problems = []
    images = {canonical_json(p["image"]["identity"]) for p in proofs if p["image"]["identity"]}
    locks = {p["environment_lock"]["sha256"] for p in proofs}
    environments = {p["environment"]["prefix"] for p in proofs}
    for record in records:
        if record_problems(record):
            problems.append("a record that is not a well-formed workload record")
            continue
        found = record["runtime"]
        rank = record["layout"].get("rank")
        if not isinstance(found, dict):
            problems.append(f"rank {rank}: left no runtime attestation")
            continue
        if canonical_json(found.get("image")) not in images:
            problems.append(f"rank {rank}: ran in an image file other than the proved one")
        if found.get("environment_lock_sha256") not in locks:
            problems.append(f"rank {rank}: read a lock other than the proved one")
        if found.get("environment") not in environments:
            problems.append(f"rank {rank}: ran in an environment other than the proved one")
    return problems


def _package_map(value: Any) -> dict[str, str] | None:
    """`value` when it maps package names to versions as a proof records them, else None."""
    if not isinstance(value, dict):
        return None
    for name, version in value.items():
        if (
            not isinstance(name, str)
            or _normalize_name(name) != name
            or not isinstance(version, str)
        ):
            return None
    return value


_PROOF_TEXTS = ("schema", "plan", "hostname", "digest")
_PROOF_MAPS = ("image", "environment_lock", "environment")


def _shape_problems(value: Any, plan: dict, index: int | None) -> list[str]:
    """Where `value` is not shaped as a proof record of this plan and job; else []."""
    if set(value) != {
        *_PROOF_TEXTS,
        "job_index",
        "rank",
        "method",
        *_PROOF_MAPS,
        "problems",
        "matches",
    }:
        return ["its keys are not those of a runtime proof"]
    problems = [f"{key} is not a text" for key in _PROOF_TEXTS if not isinstance(value[key], str)]
    if value["method"] != PROOF_METHOD:
        problems.append("its method is not the proof's")
    if type(value["rank"]) is not int:
        problems.append(f"its rank {value['rank']!r} is not a whole number")
    if type(value["job_index"]) is not int:
        problems.append(f"its job index {value['job_index']!r} is not a whole number")
    elif index is None:
        problems.append("the job's own index is unknown, so its job index cannot be checked")
    elif value["job_index"] != index:
        problems.append(f"its job index {value['job_index']} is not job {index}'s")
    image, lock, environment = (value[key] for key in _PROOF_MAPS)
    for name, found, keys in (
        ("image", image, {"path", "sha256", "identity"}),
        ("environment_lock", lock, {"path", "sha256"}),
    ):
        if not isinstance(found, dict) or set(found) != keys:
            problems.append(f"its {name} is not an object with the keys {sorted(keys)}")
            continue
        problems += [
            f"its {name}.{key} is not a text or null"
            for key in ("path", "sha256")
            if found[key] is not None and not isinstance(found[key], str)
        ]
    identity = image.get("identity") if isinstance(image, dict) else None
    if identity is not None and not (
        isinstance(identity, dict)
        and set(identity) == {"inode", "size", "mtime_ns"}
        and all(type(number) is int for number in identity.values())
    ):
        problems.append("its image.identity is not an object of three integers")
    environment_keys = {
        "prefix",
        "expected",
        "installed",
        "executable",
        "base_prefix",
        "sha256",
        "library",
        "site_directories",
        "unowned",
        "sys_path",
        "system_site_packages",
        "python_version",
        "machine",
        "system",
    }
    if not isinstance(environment, dict) or set(environment) != environment_keys:
        problems.append(
            f"its environment is not an object with the keys {sorted(environment_keys)}"
        )
    else:
        for key in (
            "prefix",
            "expected",
            "executable",
            "base_prefix",
            "python_version",
            "machine",
            "system",
        ):
            if not isinstance(environment[key], str):
                problems.append(f"its environment.{key} is not a text")
        if _package_map(environment["installed"]) is None:
            problems.append("its environment.installed is not a map of names to versions")
        if environment["sha256"] is not None and not (
            isinstance(environment["sha256"], str) and _SHA256.match(environment["sha256"])
        ):
            problems.append("its environment.sha256 is not 64 hex digits or null")
        for key in ("library", "site_directories", "unowned", "sys_path"):
            if not isinstance(environment[key], list) or not all(
                isinstance(entry, str) for entry in environment[key]
            ):
                problems.append(f"its environment.{key} is not a list of texts")
        if not isinstance(environment["system_site_packages"], bool):
            problems.append("its environment.system_site_packages is not true or false")
    if not isinstance(value["problems"], list) or not all(
        isinstance(problem, str) for problem in value["problems"]
    ):
        problems.append("its problems are not a list of texts")
    elif value["matches"] is not (not value["problems"]):
        problems.append("its matches does not follow from its problems")
    return problems


def job_proofs(plan: dict, results: Path, index: int | None = None) -> tuple[list, list]:
    """
    ((the proof records that are this plan's, unedited, and establish the approved
    image, lock and environment), problems). A record is first checked for its
    shape: exact keys and types at every level, `problems` a list, `matches` what
    its problems give, and `job_index` the job's own (`index`, or what the job
    wrote to `results/job-index`). The match is then computed again from what
    the record observed, never read from its `matches`: the image, lock and
    interpreter digests and the environment's path against the plan, what the
    record says the environment holds against the packages the plan names, and
    what it says the process could import.
    """
    runner = plan["runner"]
    if index is None:
        written = (_read(results / "job-index") or "").strip()
        index = int(written) if written.isdigit() else None
    proofs, problems, seen = [], [], set()
    for path in sorted(results.glob("proof/*.json")):
        try:
            record = json.loads(path.read_text(), parse_constant=_reject_constant)
        except (OSError, ValueError):
            problems.append(f"{path.name}: unreadable proof")
            continue
        if not isinstance(record, dict) or record.get("schema") != PROOF_SCHEMA:
            problems.append(f"{path.name}: not a runtime proof")
            continue
        try:
            _verify_digest(path.name, record)
        except BenchError as error:
            problems.append(f"{path.name}: {error}")
            continue
        shape = _shape_problems(record, plan, index)
        if shape:
            problems.append(f"{path.name}: not a well-formed proof: {'; '.join(shape)}")
            continue
        rank = record["rank"]
        if record.get("plan") != plan["digest"]:
            problems.append(f"{path.name}: proves another plan")
            continue
        if type(rank) is not int or not 0 <= rank < plan["allocation"]["world_size"]:
            problems.append(f"{path.name}: rank {rank!r} is not one of this allocation's")
            continue
        if rank in seen:
            problems.append(f"rank {rank}: two proofs ({path.name})")
            continue
        seen.add(rank)
        observed = record["image"]
        # Where the environment must be comes from the plan, never from the record.
        expected = str(
            (Path(runner["environment_lock"]["path"]).parent / ENVIRONMENT_NAME).resolve()
        )
        found = record["environment"]
        prefix = found["prefix"]
        # What the job binds from the host, as far as the plan and the results
        # directory name them: the image's and the lock's directories and the plan
        # directory, under which the job writes its results.
        bound = [
            Path(runner["image"]["path"]).parent,
            Path(runner["environment_lock"]["path"]).parent,
            results.resolve().parent.parent,
        ]
        own = list(record["problems"])
        if (
            observed["sha256"] != runner["image"]["sha256"]
            or record["environment_lock"]["sha256"] != runner["environment_lock"]["sha256"]
            or found["sha256"] != runner["interpreter_sha256"]
            or prefix != expected
        ):
            own = own or ["the proof does not establish the approved runtime"]
        elif not own:
            own = environment_problems(found["installed"], runner["packages"])
            own += target_problems(runner["target"], found)
        own += recorded_import_problems(found, bound)
        if own:
            problems += [f"rank {rank}: {problem}" for problem in own]
            continue
        proofs.append(record)
    missing = [rank for rank in range(plan["allocation"]["world_size"]) if rank not in seen]
    if missing:
        problems.append(
            f"rank(s) {missing} left no proof of this plan: {len(seen)} of "
            f"{plan['allocation']['world_size']} ranks proved the runtime"
        )
    return proofs, problems


def proof_summary(proofs: list, problems: list) -> dict:
    """What a job's proofs establish: the values every matching rank proved."""
    first = proofs[0] if proofs else None
    return {
        "ranks": len(proofs),
        "image_sha256": first["image"]["sha256"] if first else None,
        "environment_lock_sha256": first["environment_lock"]["sha256"] if first else None,
        "environment": first["environment"]["prefix"] if first else None,
        "matches": not problems,
        "problems": problems,
    }


def unavailable_errors(results: Path) -> list[str]:
    """`<record>: <error>` of every record under `results` that says `unavailable`."""
    named = []
    for path in sorted(results.glob("*.json")):
        try:
            record = json.loads(path.read_text(), parse_constant=_reject_constant)
        except (OSError, ValueError):
            continue
        if (
            isinstance(record, dict)
            and record.get("schema") == RECORD_SCHEMA
            and record.get("status") == "unavailable"
        ):
            named.append(f"{path.name}: {record.get('error')}")
    return named


def check_job_proof(plan: dict, results: Path, index: int | None = None) -> tuple[dict, list]:
    """(the proof summary of the job whose results are in `results`, its problems)."""
    proofs, problems = job_proofs(plan, results, index)
    return proof_summary(proofs, problems), problems


def _proved_runtime(
    plan: dict, results: Path, rank: int | None, found: dict, index: int | None
) -> str | None:
    """
    Why this rank's process does not run in the runtime it proved, read before any
    workload runs; "" when it does: the image file, the lock and the environment
    it names, then (`_other_environment`) the interpreter, the import path and
    the packages read again. The proof record is this rank's own and is checked
    as the job's proofs are.
    """
    if type(rank) is not int:
        return f"rank {rank!r} is not one of this allocation's"
    proofs, _ = job_proofs(plan, results, index)
    proof = next((proof for proof in proofs if proof["rank"] == rank), None)
    if proof is None:
        return f"rank {rank} has no proof of the approved runtime"
    proved = {
        "image": proof["image"]["identity"],
        "environment_lock_sha256": proof["environment_lock"]["sha256"],
        "environment": proof["environment"]["prefix"],
    }
    for key, what in (
        ("image", "an image file other than the proved one"),
        ("environment_lock_sha256", "a lock other than the proved one"),
        ("environment", "an environment other than the proved one"),
    ):
        if canonical_json(found.get(key)) != canonical_json(proved[key]):
            return f"this process would run in {what}"
    return _other_environment(plan, proof)


def _other_environment(plan: dict, proof: dict) -> str | None:
    """
    Why this process's interpreter, import path or packages are not those its
    rank proved, read again before any workload runs; "" when they are. Reads the
    environment again, not the image file.
    """
    env = dict(os.environ)
    image, _ = _reported_image(env)
    prefix = own_environment()
    imports, own = import_account(prefix, bound_directories(plan, env, image))
    if own:
        return "a process that could import as its rank did not prove: " + "; ".join(own)
    proved = proof["environment"]
    if imports["sha256"] != proved["sha256"]:
        return "an interpreter other than the proved one"
    installed, own = installed_packages(prefix)
    if own:
        return "an environment whose packages cannot be read: " + "; ".join(own)
    if installed != proved["installed"]:
        return "an environment holding other packages than the proved one"
    return None


def run_step(
    plan: dict,
    results: Path,
    variant: str,
    workload: str,
    round_index: int,
    *,
    env: dict | None = None,
    layout: dict | None = None,
) -> tuple[dict, int]:
    """
    Runs one rank of one step and writes its record, published by one rename as
    the proof record is: a rank stopped while writing leaves no record under the
    final name. Returns the record and the exit status. Until this rank's proof
    has accepted the runtime, nothing of the environment is imported:
    `environment_versions` imports `torch` and `numpy`, so it runs after the
    proof, and the record of a refused rank has `versions` null. The interpreter
    starts without `site`, so the site directories this rank proved are added
    to `sys.path` only after its proof holds; what they hold then runs as at any
    start with `site`.
    """
    env = dict(os.environ if env is None else env)
    variants = {v["name"]: v for v in plan["variants"]}
    workloads = {w["name"]: w for w in plan["workloads"]}
    if variant not in variants or workload not in workloads:
        raise _fail("The variant or workload is not part of this plan")
    layout = probe_layout(env) if layout is None else layout
    record: dict[str, Any] = {
        "schema": RECORD_SCHEMA,
        "plan": plan["digest"],
        "variant": variant,
        "workload": workload,
        "round": round_index,
        "job_index": _job_index(env, plan),
        "layout": layout,
        "runtime": None,
        "versions": None,
        "status": "ok",
        "metrics": [],
        "error": None,
    }
    status = 0
    spec = workloads[workload]
    try:
        record["runtime"], unproved = runtime_attestation(plan, env)
        if unproved:
            raise Unavailable(f"cannot attest the runtime: {unproved}")
        unproved = _proved_runtime(
            plan, results, layout.get("rank"), record["runtime"], record["job_index"]
        )
        if unproved:
            raise Unavailable(f"cannot attest the runtime: {unproved}")
        proofs, _ = job_proofs(plan, results, record["job_index"])
        proved = next(proof for proof in proofs if proof["rank"] == layout.get("rank"))
        for directory in proved["environment"]["site_directories"]:
            site.addsitedir(directory)
        record["versions"] = environment_versions()
        if workload == "cpu-triad":
            record["metrics"] = workload_cpu_triad(spec, plan["warmup"], plan["trials"])
        elif workload == "gpu-matmul":
            record["metrics"] = workload_gpu_matmul(spec, plan["warmup"], plan["trials"], layout)
        elif workload == "nccl-allreduce":
            record["metrics"] = workload_nccl(spec, plan["warmup"], plan["trials"], layout, env)
        if "gpu_pci" in layout:
            layout["gpu_numa_node"] = _gpu_numa(Path("/sys"), layout["gpu_pci"])
    except Unavailable as error:
        record["status"], record["error"], status = "unavailable", str(error), 3
    except Exception as error:  # noqa: BLE001 - a failed trial is a result, not a crash
        record["status"], record["error"], status = "failed", f"{type(error).__name__}: {error}", 1
    rank = layout.get("rank")
    name = f"{variant}.{workload}.{round_index}.rank{rank if rank is not None else 'x'}.json"
    results.mkdir(parents=True, exist_ok=True)
    final = results / name
    temporary = final.with_name(final.name + ".tmp")
    temporary.write_text(json.dumps(record, sort_keys=True) + "\n")
    os.replace(temporary, final)
    return record, status


# ---------------------------------------------------------------- Submission and accounting


def _write_json(path: Path, value: Any) -> None:
    """Writes atomically, so an interrupted run never leaves a half-written ledger."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def scheduler_environment() -> list:
    """Names of variables in this environment that would change a Slurm command."""
    return sorted(
        k for k in os.environ if k.startswith(SCHEDULER_ENVIRONMENT) and k not in KEPT_ENVIRONMENT
    )


def _command(
    argv: list,
    *,
    cwd: Path | None = None,
    stdin: str | None = None,
    extra_env: dict | None = None,
    timeout: float = SBATCH_TIMEOUT,
) -> tuple:
    """
    Runs a Slurm command without the scheduler variables of `SCHEDULER_ENVIRONMENT`,
    so only its argv decides what it requests. Returns (exit status or None when it
    did not finish, stdout, stderr).
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k in KEPT_ENVIRONMENT or not k.startswith(SCHEDULER_ENVIRONMENT)
    }
    env.update(extra_env or {})
    try:
        done = subprocess.run(
            argv,
            cwd=cwd,
            input=stdin,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, "", str(error)
    return done.returncode, done.stdout, done.stderr


def sacct_rows(job_ids: list, fields: tuple = ACCOUNTING_FIELDS) -> list:
    """
    `sacct -X --duplicates` allocation records of `job_ids`, one dict per line.
    `--duplicates` lists every run under a job ID (requeued runs, reused IDs), which
    plain `sacct --jobs` hides. Times are epoch seconds (`SLURM_TIME_FORMAT=%s`).
    """
    if not job_ids:
        return []
    status, out, err = _command(
        [
            "sacct",
            "-X",
            "--duplicates",
            "-n",
            "-P",
            "--jobs=" + ",".join(str(job) for job in job_ids),
            "--format=" + ",".join(fields),
        ],
        extra_env={"SLURM_TIME_FORMAT": "%s"},
    )
    if status != 0:
        raise _fail(f"sacct failed: {err.strip() or status}")
    rows = []
    for line in out.splitlines():
        if line.strip():
            values = line.split("|")
            if len(values) != len(fields):
                raise _fail(f"Unexpected sacct line: {line!r}")
            rows.append(dict(zip(fields, values)))
    return rows


def _state(text: str) -> str:
    """`CANCELLED by 123` → `CANCELLED`."""
    return text.split()[0] if text.split() else ""


def wait_for_job(
    job_id: int, *, poll_seconds: float, max_wait_seconds: float, sleep: Any = time.sleep
) -> tuple:
    """
    (terminal `sacct` state, the job's accounting records), or (`UNKNOWN`, []) once
    the bounded wait runs out.
    """
    deadline = time.monotonic() + max_wait_seconds
    while True:
        try:
            rows = [r for r in sacct_rows([job_id]) if r["JobIDRaw"] == str(job_id)]
        except BenchError:
            rows = []
        if rows and _state(rows[-1]["State"]) in TERMINAL_STATES:
            return _state(rows[-1]["State"]), rows
        if time.monotonic() >= deadline:
            return "UNKNOWN", []
        sleep(poll_seconds)


_TRES_PART = re.compile(r"^([a-z][a-z0-9_/:.-]*)=(\S+)$")


def parse_tres(text: str) -> dict:
    """
    `cpu=24,mem=400G,node=1,gres/gpu=2` → {"cpu": "24", ...}. Refuses a malformed
    part, a repeated key, or a non-integer CPU, node or GPU count.
    """
    tres: dict[str, str] = {}
    for part in (text or "").split(","):
        match = _TRES_PART.match(part)
        if not match:
            raise _fail(f"malformed AllocTRES part {part!r}")
        key, value = match.groups()
        if key in tres:
            raise _fail(f"AllocTRES repeats {key}")
        if (key in ("cpu", "node") or key.startswith("gres/gpu")) and not value.isdigit():
            raise _fail(f"AllocTRES {key}={value} is not a count")
        tres[key] = value
    return tres


def tres_gpus(tres: dict) -> int:
    """Allocated GPUs: `gres/gpu`, else the sum of typed `gres/gpu:<type>` entries."""
    if "gres/gpu" in tres:
        return int(tres["gres/gpu"])
    return sum(int(v) for k, v in tres.items() if k.startswith("gres/gpu:"))


def _current_records(entry: dict, rows: list) -> list:
    """The records of `entry`'s job ID, without earlier jobs that had the same ID."""
    since = parse_time("submitted_at", entry["submitted_at"]).timestamp()
    return [
        r
        for r in rows
        if r["JobIDRaw"] == str(entry["job_id"])
        and not (r["Submit"].isdigit() and int(r["Submit"]) < since - SUBMIT_CLOCK_SKEW)
    ]


def check_job(plan: dict, approval: dict, entry: dict, records: list) -> tuple:
    """
    One submitted job against the plan and its own `sacct` records: (job summary,
    problems, GPU-seconds used). A job passes only with exactly one record that is
    `COMPLETED` with exit code `0:0`, submitted when the ledger says, with the
    planned job name, account, partition, QoS, nodes and GPUs (and at least the
    planned CPUs), the cluster `sbatch` reported, and an elapsed time within the
    limit.
    """
    allocation = plan["allocation"]
    index, job_id = entry["index"], entry["job_id"]
    where = f"job {index}" + (f" (Slurm job {job_id})" if job_id is not None else "")
    problems = []
    if entry["argv"] != ["sbatch", "--parsable", *sbatch_options(plan, index)]:
        problems.append(f"{where}: the recorded sbatch command is not the planned one")
    submitted = parse_time("submitted_at", entry["submitted_at"])
    if not approval_in_force(approval, submitted):
        problems.append(f"{where}: submitted outside the approval's validity")
    job: dict[str, Any] = {
        "index": index,
        "job_id": job_id,
        "cluster": entry["cluster"],
        "submitted_at": entry["submitted_at"],
        "records": len(records),
    }
    if job_id is None:
        return job, problems + [f"{where}: submission outcome unknown (no job ID)"], 0
    if not records:
        return job, problems + [f"{where}: not in Slurm accounting"], 0
    if len(records) > 1:
        problems.append(f"{where}: {len(records)} accounting records (requeued or duplicated)")
    row = records[-1]  # the latest run; earlier ones are requeued runs
    state = _state(row["State"])
    job.update(
        state=state,
        exit_code=row["ExitCode"],
        account=row["Account"],
        partition=row["Partition"],
        qos=row["QOS"],
        user=row["User"],
        alloc_tres=row["AllocTRES"],
        nodes=row["NodeList"],
        elapsed_seconds=None,
        gpu_hours=None,
    )
    since = submitted.timestamp()
    for record in records:
        stamp = record["Submit"]
        if not stamp.isdigit():
            problems.append(f"{where}: accounting gives no Submit time in epoch seconds")
        elif int(stamp) > since + SUBMIT_CLOCK_SKEW + SBATCH_TIMEOUT:
            problems.append(f"{where}: accounting Submit time is not this submission's")
    if state != "COMPLETED":
        problems.append(
            f"{where}: "
            + ("ended " if state in TERMINAL_STATES else "not finished: ")
            + (row["State"] or "no state")
        )
    if row["ExitCode"] != "0:0":
        problems.append(f"{where}: exit code {row['ExitCode']!r}, not 0:0")
    expected_name = f"nest-bench-{plan['name']}-{index}"
    if row["JobName"] != expected_name:
        problems.append(f"{where}: job name {row['JobName']!r}, planned {expected_name!r}")
    if entry["cluster"] is not None and row["Cluster"] != entry["cluster"]:
        problems.append(
            f"{where}: cluster {row['Cluster']!r}, sbatch reported {entry['cluster']!r}"
        )
    for key, field in (("account", "Account"), ("partition", "Partition")):
        if row[field] != allocation[key]:
            problems.append(f"{where}: {key} {row[field]!r}, planned {allocation[key]!r}")
    if allocation["qos"] and row["QOS"] != allocation["qos"]:
        problems.append(f"{where}: QoS {row['QOS']!r}, planned {allocation['qos']!r}")
    want_gpus = allocation["nodes"] * allocation["gpus_per_node"]
    want_cpus = allocation["nodes"] * allocation["tasks_per_node"] * allocation["cpus_per_task"]
    gpu_seconds, seconds, gpus = 0, 0, None
    for record in records:
        try:
            tres = parse_tres(record["AllocTRES"])
        except BenchError as error:
            problems.append(f"{where}: {error}")
            gpus = None
            continue
        count = tres_gpus(tres)
        if record is row:
            gpus = count
            if tres.get("node") != str(allocation["nodes"]):
                problems.append(
                    f"{where}: AllocTRES node={tres.get('node')}, planned {allocation['nodes']}"
                )
            if count != want_gpus:
                problems.append(f"{where}: AllocTRES holds {count} GPU(s), planned {want_gpus}")
            if int(tres.get("cpu", "0")) < want_cpus:
                problems.append(
                    f"{where}: AllocTRES cpu={tres.get('cpu')}, planned at least {want_cpus}"
                )
        elapsed = record["ElapsedRaw"]
        if not elapsed.isdigit():
            problems.append(f"{where}: no elapsed time in accounting")
            continue
        seconds += int(elapsed)
        # Every accounted run counts toward the budget, including requeued ones.
        gpu_seconds += int(elapsed) * count
    limit = slurm_seconds(allocation["time"])
    job["elapsed_seconds"] = seconds
    job["gpu_hours"] = math.ceil(gpu_seconds / 0.36) / 10000
    if seconds > -(-limit // 60) * 60:
        problems.append(f"{where}: ran {seconds} s, above the {limit} s time limit")
    if gpus is None:
        problems.append(f"{where}: no usable AllocTRES")
    return job, problems, gpu_seconds


def check_job_results(plan: dict, results: Path, index: int) -> list:
    """
    What one job left in `results/<job>`: every planned step listed in `steps.txt`
    in order with status 0, each step's records complete, `ok` and within the rank
    contract, a proof from every rank that it ran the approved image, lock and
    environment, and each record from that runtime. Problems; empty when the job's
    evidence is usable.
    """
    planned = [f"{s['variant']}.{s['workload']}.{s['round']}" for s in plan["jobs"][index]]
    lines = [line.split() for line in (_read(results / "steps.txt") or "").splitlines()]
    proofs, problems = job_proofs(plan, results, index)
    if [line[0] for line in lines if line] != planned:
        problems.append("steps.txt does not list exactly the planned steps")
    failed = [line[0] for line in lines if len(line) != 2 or line[1] != "0"]
    if failed:
        problems.append(f"step(s) {failed} failed")
    variants = {v["name"]: v for v in plan["variants"]}
    for step in plan["jobs"][index]:
        label = f"{step['variant']}.{step['workload']}.{step['round']}"
        records = []
        for path in sorted(results.glob(f"{label}.rank*.json")):
            try:
                record = json.loads(path.read_text(), parse_constant=_reject_constant)
            except ValueError:
                problems.append(f"{label}: unreadable record {path.name}")
                continue
            shape = record_problems(record)
            if shape:
                problems.append(
                    f"{label}: {path.name} is not a well-formed record: " + "; ".join(shape)
                )
                continue
            if record.get("plan") != plan["digest"] or record.get("job_index") != index:
                problems.append(f"{label}: record {path.name} is not this plan's job {index}")
            elif record.get("status") != "ok":
                problems.append(f"{label}: status {record.get('status')}")
            records.append(record)
        if len(records) != plan["allocation"]["world_size"]:
            problems.append(
                f"{label}: {len(records)} rank record(s), planned {plan['allocation']['world_size']}"
            )
            continue
        violations, _ = check_layout(plan, variants[step["variant"]], records)
        problems += [f"{label}: {v}" for v in violations]
        if proofs:
            problems += [f"{label}: {v}" for v in check_attestations(proofs, records)]
    return problems


def claim_plan(plan: dict, approval: dict, directory: Path, at: datetime) -> Path:
    """
    Claims the plan once, durably, in the claims directory the approval names: a
    second `submit` of the same approval, concurrent or from a copied plan
    directory, fails here before any `sbatch`. The claim is fsynced, with its
    directory, before it counts.
    """
    claims = Path(approval["claims_dir"])
    claims.mkdir(parents=True, exist_ok=True)
    path = claims / f"{plan['digest'].split(':', 1)[1]}.claim"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        raise _fail(
            f"Plan {plan['digest']} was already submitted ({path} exists); nothing is "
            "resubmitted without a new plan, approval and GO"
        ) from None
    with os.fdopen(fd, "w") as claim:
        claim.write(
            canonical_json(
                {
                    "plan": plan["digest"],
                    "approval": approval["digest"],
                    "directory": str(directory.resolve()),
                    "claimed_at": format_time(at),
                }
            )
            + "\n"
        )
        claim.flush()
        os.fsync(claim.fileno())
    parent = os.open(claims, os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    return path


def _approvable_plan(directory: Path) -> dict:
    """A re-validated plan whose candidate files on disk are the planned ones."""
    plan = load_checked_plan(directory)
    _check_plan_approvable(plan)
    verify_runner_files(plan)
    return plan


def default_claims() -> Path:
    return Path.home() / ".nest-bench" / "claims"


def _reload_approval(path: Path, approval_digest: str, plan: dict) -> dict:
    """The approval file as it is now: unchanged, still the GO's, still for this plan."""
    approval = load_approval(path)
    if approval["digest"] != approval_digest:
        raise _fail(
            f"The approval's digest {approval['digest']} is not the approved {approval_digest}"
        )
    check_approval(plan, approval)
    return approval


def submit_plan(
    directory: Path,
    approval_path: Path,
    approval_digest: str,
    *,
    poll_seconds: float = 60,
    max_wait_seconds: float = 48 * 3600,
    now: Any = utc_now,
    sleep: Any = time.sleep,
) -> dict:
    """
    Submits an approved plan's jobs one at a time and records each in
    `submissions.json`. Refuses before any `sbatch` unless the approval file is the
    one the GO named (`approval_digest`), matches the plan, is in force, the budget
    rules hold, the image file and lock are the approved ones and the plan has not
    been claimed in the approval's claims directory. Before each job it reloads the
    approval and checks the plan directory and those files again; after each
    job it reconciles the job with `sacct`, checks its runtime proof and its results
    and the remaining budget, and stops at the first problem. Nothing is retried or
    resubmitted.
    """
    plan = load_checked_plan(directory)
    approval = _reload_approval(approval_path, approval_digest, plan)
    start = now()
    if not approval_in_force(approval, start):
        raise _fail(
            f"The approval is not in force now (valid from {approval['approved_at']} "
            f"until {approval['expires_at']})"
        )
    verify_plan_directory(directory, plan)
    verify_runner_files(plan)
    check_budget(plan)
    ledger_path = directory / "submissions.json"
    if ledger_path.exists():
        raise _fail(
            f"{ledger_path} exists: this plan was already submitted, and nothing is "
            "resubmitted without a new plan and approval"
        )
    claim_plan(plan, approval, directory, start)
    try:
        os.close(os.open(ledger_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
    except FileExistsError:
        raise _fail(f"{ledger_path} appeared while claiming the plan") from None
    ledger: dict[str, Any] = {
        "schema": SUBMISSIONS_SCHEMA,
        "plan": plan["digest"],
        "approval": approval["digest"],
        "scrubbed_environment": scheduler_environment(),
        "slurm_conf": os.environ.get("SLURM_CONF"),
        "entries": [],
        "stopped": None,
        "finished": False,
    }
    _write_json(ledger_path, ledger)
    allocation = plan["allocation"]
    per_job = reserved_gpu_seconds(
        1, allocation["nodes"], allocation["gpus_per_node"], allocation["time"]
    )
    cap_seconds = approval["budget"]["max_gpu_hours"] * 3600
    used = 0
    for index in range(len(plan["jobs"])):
        at = now()
        try:
            approval = _reload_approval(approval_path, approval_digest, plan)
            if not approval_in_force(approval, at):
                raise _fail(f"the approval expired before job {index} was submitted")
            current = load_checked_plan(directory)
            if current["digest"] != plan["digest"]:
                raise _fail("plan.json changed during the run")
            verify_plan_directory(directory, plan)
            verify_runner_files(plan)
        except BenchError as error:
            ledger["stopped"] = f"before job {index}: {error}"
            break
        # The script goes on stdin, rendered from the verified plan, so what Slurm
        # spools is exactly the approved script whatever happens to the files.
        argv = ["sbatch", "--parsable", *sbatch_options(plan, index)]
        entry: dict[str, Any] = {
            "index": index,
            "job_id": None,
            "cluster": None,
            "submitted_at": format_time(at),
            "argv": argv,
            "state": None,
            "problems": [],
        }
        # Recorded before sbatch runs, so a crash leaves an attempt of unknown outcome.
        ledger["entries"].append(entry)
        _write_json(ledger_path, ledger)
        status, out, err = _command(argv, cwd=directory, stdin=render_job(plan, index))
        job, _, cluster = (out.strip() if status == 0 else "").partition(";")
        if not job.isdigit():
            ledger["stopped"] = (
                f"job {index}: sbatch failed or returned no job ID "
                f"({(err or out).strip() or status}); its outcome is unknown, so check "
                "squeue and sacct before anything else"
            )
            break
        entry["job_id"], entry["cluster"] = int(job), cluster or None
        _write_json(ledger_path, ledger)
        entry["state"], rows = wait_for_job(
            int(job), poll_seconds=poll_seconds, max_wait_seconds=max_wait_seconds, sleep=sleep
        )
        _, problems, gpu_seconds = check_job(plan, approval, entry, _current_records(entry, rows))
        if entry["state"] == "UNKNOWN":
            problems.insert(0, f"job {index}: state still unknown after the bounded wait")
        if entry["state"] == "COMPLETED":
            problems += [
                f"job {index} results: {p}"
                for p in check_job_results(plan, directory / "results" / job, index)
            ]
        elif entry["state"] in TERMINAL_STATES and (directory / "results" / job).is_dir():
            # A job that stopped at its proof says why, from the proofs it left, and
            # one whose steps found another runtime, from the records they wrote.
            problems += [
                f"job {index} proof: {p}"
                for p in check_job_proof(plan, directory / "results" / job, index)[1]
            ]
            problems += [
                f"job {index} results: {named}"
                for named in unavailable_errors(directory / "results" / job)
            ]
        used += gpu_seconds
        remaining = len(plan["jobs"]) - index - 1
        if used + remaining * per_job > cap_seconds:
            problems.append(
                f"{used / 3600:.4f} GPU-hours used, so the {remaining} remaining job(s) could "
                f"exceed the approved {approval['budget']['max_gpu_hours']}"
            )
        entry["problems"] = problems
        _write_json(ledger_path, ledger)
        if problems:
            ledger["stopped"] = f"job {index} (Slurm job {job}): " + "; ".join(problems)
            break
    else:
        ledger["finished"] = True
    _write_json(ledger_path, ledger)
    return ledger


def load_submissions(path: Path) -> dict:
    """A `submissions.json` ledger, with every field's type checked."""
    ledger = _expect_keys(
        "submissions",
        _load_json(path),
        (
            "schema",
            "plan",
            "approval",
            "scrubbed_environment",
            "slurm_conf",
            "entries",
            "stopped",
            "finished",
        ),
    )
    if ledger["schema"] != SUBMISSIONS_SCHEMA:
        raise _fail(f"{path} is not a {SUBMISSIONS_SCHEMA} ledger")
    if not isinstance(ledger["entries"], list) or not isinstance(ledger["finished"], bool):
        raise _fail(f"{path}: entries must be a list and finished a boolean")
    if ledger["stopped"] is not None and not isinstance(ledger["stopped"], str):
        raise _fail(f"{path}: stopped must be a string or null")
    for entry in ledger["entries"]:
        entry = _expect_keys(
            "submission",
            entry,
            ("index", "job_id", "cluster", "submitted_at", "argv", "state", "problems"),
        )
        _positive_int("submission.index", entry["index"], zero=True)
        if entry["job_id"] is not None:
            _positive_int("submission.job_id", entry["job_id"])
        parse_time("submission.submitted_at", entry["submitted_at"])
        if not isinstance(entry["argv"], list) or not all(
            isinstance(w, str) for w in entry["argv"]
        ):
            raise _fail("submission.argv must be a list of strings")
        for key in ("cluster", "state"):
            if entry[key] is not None and not isinstance(entry[key], str):
                raise _fail(f"submission.{key} must be a string or null")
    return ledger


def reconcile_accounting(
    plan: dict, approval: dict, ledger: dict, rows: list, *, proofs: dict | None = None
) -> dict:
    """
    Every submitted job against its `sacct` records (`check_job`) and its runtime
    proof (`proofs`: per planned job index what `check_job_proof` found; a completed
    job without one is a problem), and the run as a whole: one submission per
    planned job and distinct job IDs, a finished run, one Slurm user for every job,
    and GPU-hours used within the approved cap.
    """
    check_approval(plan, approval)
    if ledger["plan"] != plan["digest"] or ledger["approval"] != approval["digest"]:
        raise _fail("The submissions ledger belongs to another plan or approval")
    problems, jobs, used = [], [], 0
    indexes = [e["index"] for e in ledger["entries"]]
    ids = [e["job_id"] for e in ledger["entries"] if e["job_id"] is not None]
    if len(set(indexes)) != len(indexes):
        problems.append("a planned job was submitted more than once")
    if len(set(ids)) != len(ids):
        problems.append("two submissions share a Slurm job ID")
    for entry in ledger["entries"]:
        if not 0 <= entry["index"] < len(plan["jobs"]):
            problems.append(f"submission index {entry['index']} is not a planned job")
            continue
        job, found, gpu_seconds = check_job(plan, approval, entry, _current_records(entry, rows))
        where = f"job {entry['index']}" + (
            f" (Slurm job {entry['job_id']})" if entry["job_id"] is not None else ""
        )
        proof = (proofs or {}).get(entry["index"])
        if proof is not None:
            job["proof"] = proof
            problems += [f"{where}: {problem}" for problem in proof["problems"]]
        elif job.get("state") == "COMPLETED":
            problems.append(f"{where}: no proof of the approved image and environment lock")
        jobs.append(job)
        problems += found
        used += gpu_seconds
    missing = [i for i in range(len(plan["jobs"])) if i not in indexes]
    if missing:
        problems.append(f"planned job(s) {missing} were never submitted")
    if len(ledger["entries"]) > approval["budget"]["jobs"]:
        problems.append(
            f"{len(ledger['entries'])} submissions, above the approved {approval['budget']['jobs']}"
        )
    if ledger["stopped"]:
        problems.append(f"the run stopped: {ledger['stopped']}")
    elif not ledger["finished"]:
        problems.append("the run did not finish")
    users = sorted({j["user"] for j in jobs if "user" in j})
    if len(users) > 1:
        problems.append(f"jobs ran as different Slurm users {users}")
    used_hours = math.ceil(used / 0.36) / 10000
    if used > approval["budget"]["max_gpu_hours"] * 3600:
        problems.append(
            f"over budget: {used_hours} GPU-hours used, above the approved "
            f"{approval['budget']['max_gpu_hours']}"
        )
    accounting = {
        "schema": ACCOUNTING_SCHEMA,
        "plan": plan["digest"],
        "harness_sha256": plan["harness_sha256"],
        "candidate": plan["candidate"],
        "approval": {
            key: approval[key]
            for key in ("digest", "approver", "platform", "budget", "approved_at", "expires_at")
        },
        "jobs": jobs,
        "gpu_hours_used": used_hours,
        "problems": problems,
        "reconciled": not problems,
    }
    accounting["digest"] = digest(accounting)
    return accounting


def reconcile_plan(directory: Path, approval: dict) -> dict:
    """
    Queries `sacct` for every job in `submissions.json` and reads each job's
    runtime proof, then reconciles them.
    """
    plan = load_checked_plan(directory)
    ledger = load_submissions(directory / "submissions.json")
    proofs = {}
    for entry in ledger["entries"]:
        results = directory / "results" / str(entry["job_id"])
        if entry["job_id"] is not None and results.is_dir():
            proofs[entry["index"]], _ = check_job_proof(plan, results, entry["index"])
    ids = sorted({e["job_id"] for e in ledger["entries"] if e["job_id"] is not None})
    accounting = reconcile_accounting(plan, approval, ledger, sacct_rows(ids), proofs=proofs)
    _write_json(directory / "accounting.json", accounting)
    return accounting


def load_accounting(path: Path) -> dict:
    accounting = _load_json(path)
    if not isinstance(accounting, dict) or accounting.get("schema") != ACCOUNTING_SCHEMA:
        raise _fail(f"{path} is not a {ACCOUNTING_SCHEMA} record")
    return _verify_digest(str(path), accounting)


# ---------------------------------------------------------------- Report

_NCCL_CHANNEL = re.compile(r"via (P2P|SHM|NET|CollNet)(/[A-Za-z0-9_]+)?(?:/[^\s]*)?")
_NCCL_NETWORK = re.compile(r"Using network (\S+)")


def nccl_transports(text: str) -> dict:
    """
    The transports NCCL reported using (`NCCL_DEBUG=INFO`): intra-node P2P/SHM and
    inter-node NET with its plugin (IB, Socket, ...), plus GPUDirect RDMA when named.
    Visible RDMA devices are recorded separately; only these lines show actual use.
    """
    used, networks, gdr = set(), set(), False
    for line in text.splitlines():
        for match in _NCCL_CHANNEL.finditer(line):
            kind, sub = match.group(1), (match.group(2) or "")[1:]
            used.add(f"{kind}/{sub}" if kind == "NET" and sub else kind)
            gdr = gdr or "GDRDMA" in match.group(0)
        network = _NCCL_NETWORK.search(line)
        if network:
            networks.add(network.group(1))
    inter = sorted(t for t in used if t.startswith("NET") or t == "CollNet")
    return {
        "channels": sorted(used),
        "networks": sorted(networks),
        "inter_node": inter,
        "gpudirect_rdma": gdr,
        "socket_fallback": bool(inter) and all(t == "NET/Socket" for t in inter),
    }


def summarize(samples: list) -> dict:
    values = [float(v) for v in samples if isinstance(v, (int, float)) and math.isfinite(v)]
    if not values:
        return {"n": 0}
    mean = statistics.fmean(values)
    stdev = statistics.stdev(values) if len(values) > 1 else 0.0
    ordered = sorted(values)
    return {
        "n": len(values),
        "median": statistics.median(values),
        "mean": mean,
        "stdev": stdev,
        "cv": stdev / mean if mean else None,
        "min": ordered[0],
        "max": ordered[-1],
    }


def compare(candidate: dict, baseline: dict, *, higher_is_better: bool, threshold: float) -> dict:
    """
    The candidate's median change against the baseline, positive when better. An
    improvement or regression must exceed both the threshold and twice the larger
    coefficient of variation; anything smaller is `inconclusive`.
    """
    if candidate.get("n", 0) < MIN_SAMPLES or baseline.get("n", 0) < MIN_SAMPLES:
        return {"outcome": "insufficient-samples", "change": None}
    if not baseline["median"]:
        return {"outcome": "inconclusive", "change": None}
    change = (candidate["median"] - baseline["median"]) / abs(baseline["median"])
    if not higher_is_better:
        change = -change
    noise = 2 * max(candidate.get("cv") or 0.0, baseline.get("cv") or 0.0)
    bar = max(threshold, noise)
    outcome = (
        "improvement" if change >= bar else "regression" if change <= -bar else ("inconclusive")
    )
    return {"outcome": outcome, "change": change, "bar": bar}


def check_layout(plan: dict, variant: dict, records: list) -> tuple[list, list]:
    """
    The records of one step against the rank contract: violations (wrong rank layout
    or GPU visibility, which invalidate the step) and warnings (a requested binding
    that had no observable effect).
    """
    allocation = plan["allocation"]
    findings, warnings = [], []
    ranks = sorted(r["layout"]["rank"] for r in records if r["layout"].get("rank") is not None)
    if ranks != list(range(allocation["world_size"])):
        findings.append(f"ranks {ranks} != 0..{allocation['world_size'] - 1}")
    by_host: dict[str, list] = {}
    for record in records:
        by_host.setdefault(record["layout"]["hostname"], []).append(record["layout"])
    if len(by_host) != allocation["nodes"]:
        findings.append(f"ranks ran on {len(by_host)} host(s), expected {allocation['nodes']}")
    node_ranks: dict[Any, str] = {}
    for host, layouts in sorted(by_host.items()):
        local = sorted(layout["local_rank"] for layout in layouts)
        if local != list(range(allocation["tasks_per_node"])):
            findings.append(f"{host}: local ranks {local}")
        # Node-level block distribution: one node rank per host, global ranks contiguous.
        hosts_node = {layout.get("node_rank") for layout in layouts}
        if len(hosts_node) != 1:
            findings.append(f"{host}: node ranks {sorted(hosts_node, key=str)}")
        else:
            node = hosts_node.pop()
            if node in node_ranks:
                findings.append(f"{host} and {node_ranks[node]} share node rank {node}")
            node_ranks[node] = host
        for layout in layouts:
            node, local_rank, rank = (layout.get(k) for k in ("node_rank", "local_rank", "rank"))
            if None not in (node, local_rank, rank) and (
                rank != node * allocation["tasks_per_node"] + local_rank
            ):
                findings.append(
                    f"{host} rank {rank}: not node_rank x tasks_per_node + local_rank "
                    f"({node} x {allocation['tasks_per_node']} + {local_rank})"
                )
        if allocation["gpus_per_node"]:
            lists = {tuple(layout.get("visible_gpus") or ()) for layout in layouts}
            if len(lists) > 1:
                findings.append(f"{host}: ranks see different GPU lists {sorted(lists)}")
            for devices in lists:
                if len(set(devices)) != len(devices):
                    findings.append(f"{host}: GPU list {list(devices)} repeats a device")
            for layout in layouts:
                visible = layout.get("visible_gpus")
                if visible is None or len(visible) != allocation["gpus_per_node"]:
                    findings.append(
                        f"{host} rank {layout['rank']}: sees GPUs {visible}, "
                        f"expected all {allocation['gpus_per_node']} of its node"
                    )
                selected = layout.get("gpu_selected")
                if selected is not None and selected != layout["local_rank"]:
                    findings.append(f"{host} rank {layout['rank']}: selected GPU {selected}")
        bind = variant["srun"].get("cpu_bind", "none")
        if bind in ("cores", "threads") and len(layouts) > 1:
            seen: set[int] = set()
            for layout in layouts:
                if seen & set(layout["cpus"]):
                    warnings.append(
                        f"{host}: cpu_bind={bind} but ranks share CPUs (binding not effective)"
                    )
                    break
                seen.update(layout["cpus"])
    return findings, warnings


_JOB_FIELD = re.compile(r"(?:^|\s)(JobState|AllocTRES|NodeList)=(\S*)")


def observed_allocations(results: Path) -> dict:
    """
    Each job's `scontrol show job` fields as captured when its batch step started
    (`results/<job>/job.txt`): the allocation actually granted. The job's terminal
    state is not known here; reconcile it separately with `sacct`.
    """
    allocations = {}
    for path in sorted(results.rglob("job.txt")):
        if path.parent.name.isdigit():
            fields = dict(_JOB_FIELD.findall(_read(path) or ""))
            allocations[path.parent.name] = {
                "state_at_start": fields.get("JobState"),
                "alloc_tres": fields.get("AllocTRES"),
                "nodes": fields.get("NodeList"),
            }
    return allocations


def reconcile_jobs(plan: dict, results: Path, records: list) -> dict:
    """
    Matches the Slurm jobs that left results against the plan's job indexes, from
    each record's `job_index` and each job directory's `job-index` file. Complete
    only when every planned index ran exactly once and every job has one index.
    """
    indexes: dict[Any, set] = {}
    for marker in sorted(results.rglob("job-index")):
        if marker.parent.name.isdigit():
            text = (_read(marker) or "").strip()
            indexes.setdefault(int(marker.parent.name), set()).add(
                int(text) if text.isdigit() and int(text) < len(plan["jobs"]) else None
            )
    for record in records:
        # A record's index counts only if it names a planned job; anything else
        # (out of range, not an integer) leaves its job ID unindexed.
        index = record.get("job_index")
        planned = type(index) is int and 0 <= index < len(plan["jobs"])
        indexes.setdefault(record["layout"].get("job_id"), set()).add(index if planned else None)
    observed: dict[str, list] = {}
    unindexed, conflicting = [], []
    for job, found in sorted(indexes.items(), key=lambda item: (item[0] is None, item[0])):
        known = {index for index in found if index is not None}
        if job is None or None in found or not known:
            unindexed.append(job)
        if len(known) > 1:
            conflicting.append(job)
        for index in known:
            observed.setdefault(str(index), []).append(job)
    missing = [i for i in range(len(plan["jobs"])) if str(i) not in observed]
    duplicate = sorted(int(i) for i, jobs in observed.items() if len(jobs) > 1)
    return {
        "planned_jobs": len(plan["jobs"]),
        "observed": observed,
        "missing_job_indexes": missing,
        "duplicate_job_indexes": duplicate,
        "unindexed_job_ids": unindexed,
        "conflicting_job_ids": conflicting,
        "complete": not (missing or duplicate or unindexed or conflicting),
    }


def _job_versions(results: Path, job_id: Any) -> list:
    """The `srun --version` and container program version lines a job saved."""
    text = _read(results / str(job_id) / "versions.txt") or ""
    return [line.strip() for line in text.splitlines() if line.strip()][:8]


def check_accounting(
    plan: dict,
    accounting: dict | None,
    result_jobs: set,
    observed_indexes: dict | None = None,
    proofs: dict | None = None,
) -> list:
    """
    Problems that keep the report from being evidence; empty when it may be used.
    `proofs` is what each job's results prove, per job ID: the accounting record
    must say the same.
    """
    if accounting is None:
        return ["no sacct reconciliation: run `reconcile` and pass --accounting"]
    if accounting["plan"] != plan["digest"]:
        raise _fail(f"The accounting record is for plan {accounting['plan']}, not {plan['digest']}")
    problems = list(accounting["problems"])
    accounted = {j["job_id"] for j in accounting["jobs"]}
    extra = sorted(result_jobs - accounted, key=str)
    if extra:
        problems.append(f"results from job(s) {extra} that were not submitted under the approval")
    observed = observed_indexes or {}
    swapped = sorted(
        j["job_id"]
        for j in accounting["jobs"]
        if j["job_id"] in result_jobs and j["job_id"] not in observed.get(str(j["index"]), [])
    )
    if swapped:
        problems.append(f"job(s) {swapped} left results for a different planned job")
    silent = sorted(
        j["job_id"]
        for j in accounting["jobs"]
        if j.get("state") == "COMPLETED" and j["job_id"] not in result_jobs
    )
    if silent:
        problems.append(f"job(s) {silent} completed but left no results")
    differed = sorted(
        j["job_id"]
        for j in accounting["jobs"]
        if j["job_id"] in result_jobs and j.get("proof") != (proofs or {}).get(j["job_id"])
    )
    if differed:
        problems.append(f"job(s) {differed}: their runtime proof differs from the accounting's")
    return problems


def build_report(plan: dict, results: Path, accounting: dict | None = None) -> dict:
    """
    Aggregates a plan's records. The report is evidence (`verdict: ok`) only with an
    `accounting` record that reconciled every submitted job against `sacct` within
    the approved budget, a proof from every rank of every job that it ran the
    approved image in the approved environment, records that come from that runtime
    and match those jobs, and no variant with a failed step; otherwise every variant
    that would be `ok` is `unreconciled`. The proof and how each value was obtained
    are in `proof`.
    """
    records = []
    for path in sorted(results.rglob("*.json")):
        try:
            record = json.loads(path.read_text())
        except ValueError as error:
            raise _fail(f"{path} is not JSON: {error}") from error
        if not isinstance(record, dict) or record.get("schema") != RECORD_SCHEMA:
            shape = record_problems(record)
            if ".rank" in path.name and shape:
                raise _fail(f"{path} is not a well-formed workload record: {shape[0]}")
            continue
        shape = record_problems(record)
        if shape:  # a record of this schema with a key missing or of another type
            raise _fail(f"{path} is not a well-formed workload record: {shape[0]}")
        if record.get("plan") != plan["digest"]:
            raise _fail(f"{path} belongs to another plan ({record.get('plan')})")
        records.append(record)
    reconciliation = reconcile_jobs(plan, results, records)
    result_jobs = {r["layout"].get("job_id") for r in records} | {
        int(marker.parent.name)
        for marker in results.rglob("job-index")
        if marker.parent.name.isdigit()
    }
    proofs: dict = {}
    proved: dict = {}
    unproved: list = []
    for job in sorted(result_jobs - {None}, key=str):
        # The job's own index is what the job wrote beside its proofs.
        proofs[job], found = check_job_proof(plan, results / str(job))
        proved[job], _ = job_proofs(plan, results / str(job))
        unproved += [f"job {job}: {problem}" for problem in found]
    problems = (
        check_accounting(
            plan,
            accounting,
            {j for j in result_jobs if j is not None},
            reconciliation["observed"],
            proofs,
        )
        + unproved
    )
    if not reconciliation["complete"]:
        problems.append("the jobs that left results do not match the plan's job indexes")
    if None in result_jobs:
        problems.append("records without a Slurm job ID")
    steps: dict[tuple, list] = {}
    for record in records:
        key = (
            record["layout"].get("job_id"),
            record["variant"],
            record["workload"],
            record["round"],
        )
        steps.setdefault(key, []).append(record)

    transports: dict[str, dict] = {}
    for log in sorted(results.rglob("nccl/*.log")):
        variant = log.name.split(".", 1)[0]
        found = nccl_transports(log.read_text(errors="replace"))
        merged = transports.setdefault(
            variant,
            {"channels": set(), "networks": set(), "inter_node": set(), "gpudirect_rdma": False},
        )
        for key in ("channels", "networks", "inter_node"):
            merged[key].update(found[key])
        merged["gpudirect_rdma"] = merged["gpudirect_rdma"] or found["gpudirect_rdma"]

    variants = {v["name"]: v for v in plan["variants"]}
    pooled: dict[tuple, dict[str, Any]] = {}
    entries: dict[str, Any] = {}
    for name, variant in variants.items():
        entries[name] = {
            "srun": variant["srun"],
            "support": variant["support"],
            "reasons": variant["reasons"],
            "status": "ok",
            "violations": [],
            "warnings": [],
            "steps": {"complete": 0, "failed": 0, "unavailable": 0, "missing": 0},
            "unavailable_workloads": [],
            "metrics": {},
        }
        if variant["support"] == "unsupported":
            entries[name]["status"] = "unsupported"
    seen_steps = set()
    jobs = sorted({key[0] for key in steps}, key=lambda j: (j is None, j))
    unavailable: dict[str, set] = {}
    for (job, variant, workload, round_index), step in sorted(
        steps.items(), key=lambda item: (item[0][0] is None, item[0])
    ):
        seen_steps.add((job, variant, workload, round_index))
        entry = entries[variant]
        statuses = {r["status"] for r in step}
        if "failed" in statuses:
            entry["steps"]["failed"] += 1
            continue
        if "unavailable" in statuses:
            entry["steps"]["unavailable"] += 1
            unavailable.setdefault(variant, set()).add(workload)
            continue
        violations, warnings = check_layout(plan, variants[variant], step)
        where = f"job {job} {workload} round {round_index}"
        if proved.get(job):
            violations += check_attestations(proved[job], step)
        entry["violations"].extend(f"{where}: {f}" for f in violations)
        entry["warnings"].extend(f"{where}: {f}" for f in warnings)
        if violations:
            entry["steps"]["failed"] += 1
            continue
        entry["steps"]["complete"] += 1
        per_metric: dict[str, list] = {}
        for record in step:
            for metric in record["metrics"]:
                per_metric.setdefault(metric["name"], []).append(metric)
        for metric_name, parts in per_metric.items():
            first = parts[0]
            if first["aggregate"] == "min-rank" and len(parts) > 1:
                pick = min if first["higher_is_better"] else max
                samples = [pick(values) for values in zip(*(p["samples"] for p in parts))]
            else:
                samples = list(first["samples"])
            slot = pooled.setdefault(
                (variant, workload, metric_name),
                {
                    "unit": first["unit"],
                    "higher_is_better": first["higher_is_better"],
                    "samples": [],
                },
            )
            slot["samples"].extend(samples)
    # Every planned job index must have produced its steps under each job ID that ran
    # it; a planned job that never ran misses all of its steps.
    for index, planned in enumerate(plan["jobs"]):
        job_ids = reconciliation["observed"].get(str(index)) or [None]
        for job in job_ids:
            for item in planned:
                key = (job, item["variant"], item["workload"], item["round"])
                if job is None or key not in seen_steps:
                    entries[item["variant"]]["steps"]["missing"] += 1
    for variant, names in unavailable.items():
        entries[variant]["unavailable_workloads"] = sorted(names)
    # A job can end well while one of its steps failed, or after a record of it was
    # edited: the accounting does not show it, so the variants' failed steps do.
    for name, entry in sorted(entries.items()):
        if entry["steps"]["failed"]:
            problems.append(f"variant {name}: {entry['steps']['failed']} of its steps failed")
    verdict = "ok" if not problems else "unreconciled" if accounting is None else "failed"

    for (variant, workload, metric_name), slot in sorted(pooled.items()):
        entries[variant]["metrics"][f"{workload}/{metric_name}"] = {
            "unit": slot["unit"],
            "higher_is_better": slot["higher_is_better"],
            **summarize(slot["samples"]),
        }
    for entry in entries.values():
        if entry["status"] == "unsupported":
            continue
        if entry["steps"]["failed"]:
            entry["status"] = "failed"
        elif verdict != "ok":
            entry["status"] = "unreconciled"
        elif entry["steps"]["unavailable"]:
            entry["status"] = "unavailable"
        elif entry["steps"]["missing"] or not entry["steps"]["complete"]:
            entry["status"] = "incomplete"
        elif entry["warnings"]:
            entry["status"] = "binding-not-effective"
    baseline = entries[plan["baseline"]]
    for name, entry in entries.items():
        if entry["status"] == "unsupported" or name == plan["baseline"]:
            continue
        for metric_name, stats in entry["metrics"].items():
            reference = baseline["metrics"].get(metric_name)
            stats["vs_baseline"] = (
                compare(
                    stats,
                    reference or {"n": 0},
                    higher_is_better=stats["higher_is_better"],
                    threshold=plan["threshold"],
                )
                if reference
                else {"outcome": "no-baseline"}
            )
        outcomes = {s["vs_baseline"]["outcome"] for s in entry["metrics"].values()}
        if entry["status"] != "ok" or baseline["status"] != "ok":
            # Partial evidence never counts as an improvement or regression.
            entry["summary"] = "not-comparable"
            continue
        entry["summary"] = (
            "regression"
            if "regression" in outcomes
            else "improvement"
            if outcomes == {"improvement"}
            else "mixed"
            if "improvement" in outcomes
            else "inconclusive"
        )
    for name, merged in transports.items():
        if name in entries:
            entries[name]["nccl_transport"] = {
                key: sorted(value) if isinstance(value, set) else value
                for key, value in merged.items()
            }
            inter = entries[name]["nccl_transport"]["inter_node"]
            entries[name]["nccl_transport"]["socket_fallback"] = bool(inter) and all(
                t == "NET/Socket" for t in inter
            )
            if plan["allocation"]["nodes"] < 2:
                entries[name]["nccl_transport"]["scope"] = (
                    "single-node: not evidence of inter-node transport"
                )

    environments = sorted({canonical_json(r["versions"]) for r in records})
    hosts = sorted({r["layout"]["hostname"] for r in records})
    rdma = sorted({d for r in records for d in r["layout"].get("rdma_devices_visible", [])})
    provenance = [
        {**job, "versions": _job_versions(results, job["job_id"])}
        for job in (accounting["jobs"] if accounting else [])
    ]
    report = {
        "schema": REPORT_SCHEMA,
        "plan": plan["digest"],
        "verdict": verdict,
        "problems": problems,
        "harness_sha256": plan["harness_sha256"],
        "candidate": plan["candidate"],
        "approval": accounting["approval"] if accounting else None,
        "accounting": (
            {
                "digest": accounting["digest"],
                "reconciled": accounting["reconciled"],
                "gpu_hours_used": accounting["gpu_hours_used"],
            }
            if accounting
            else None
        ),
        "provenance": provenance,
        "proof": {
            "approved": {
                "container": plan["runner"]["container"],
                "image": plan["runner"]["image"],
                "environment_lock": plan["runner"]["environment_lock"],
                "interpreter_sha256": plan["runner"]["interpreter_sha256"],
                "target": plan["runner"]["target"],
                "packages": plan["runner"]["packages"],
            },
            "method": PROOF_METHOD,
            "jobs": {str(job): proofs[job] for job in sorted(proofs, key=str)},
        },
        "name": plan["name"],
        "profile": plan["profile"],
        "allocation": plan["allocation"],
        "baseline": plan["baseline"],
        "threshold": plan["threshold"],
        "jobs": [j for j in jobs if j is not None],
        "reconciliation": reconciliation,
        "allocations": observed_allocations(results),
        "order": plan["order"],
        "hosts": hosts,
        "environments": [json.loads(e) for e in environments],
        "rdma_devices_visible": rdma,
        "variants": entries,
        "caveat": "Measurements apply only to this plan's Platform, allocation, runtime and "
        "workloads, and only when verdict is ok. RDMA devices being visible does not "
        "show NCCL used them; see each variant's nccl_transport. Terminal job states "
        "and AllocTRES under provenance come from sacct; allocations are what each job "
        "saw when it started. Measurements count only from jobs whose proof matches "
        "the approved image and environment lock.",
    }
    report["digest"] = digest(report)
    return report


# ---------------------------------------------------------------- CLI


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nest_bench.py", description=__doc__.split("\n")[1])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("validate-profile", help="Check a Platform profile")
    check.add_argument("profile", type=Path)
    plan = commands.add_parser("plan", help="Render a plan and its batch scripts (no submission)")
    plan.add_argument("matrix", type=Path)
    plan.add_argument("--out", type=Path, required=True)
    prove = commands.add_parser(
        "prove", help="Prove the image and lock a rank runs (inside srun, once per job)"
    )
    prove.add_argument("--plan", type=Path, required=True)
    prove.add_argument("--results", type=Path, required=True)
    run = commands.add_parser("run", help="Run one rank of one step (inside srun)")
    run.add_argument("--plan", type=Path, required=True)
    run.add_argument("--results", type=Path, required=True)
    run.add_argument("--variant", required=True)
    run.add_argument("--workload", required=True)
    run.add_argument("--round", type=int, required=True)
    approve = commands.add_parser("approve", help="Write the operator approval of one plan")
    approve.add_argument("--plan", type=Path, required=True)
    approve.add_argument("--approver", required=True)
    approve.add_argument("--expires", required=True, help="UTC, such as 2026-01-31T09:00:00Z")
    approve.add_argument("--approved-at", help="UTC; defaults to now")
    approve.add_argument("--note", default="")
    approve.add_argument(
        "--claims-dir",
        type=Path,
        help="Persistent, operator-only directory where submit claims the plan once; "
        "bound into the approval (default ~/.nest-bench/claims)",
    )
    approve.add_argument("--out", type=Path, required=True)
    submit = commands.add_parser(
        "submit", help="Submit an approved plan (sbatch, one job at a time)"
    )
    submit.add_argument("--plan", type=Path, required=True)
    submit.add_argument("--approval", type=Path, required=True)
    submit.add_argument("--approval-digest", required=True, help="The approval digest the GO names")
    submit.add_argument("--poll-seconds", type=float, default=60)
    submit.add_argument("--max-wait-hours", type=float, default=48)
    reconcile = commands.add_parser("reconcile", help="Reconcile submitted jobs with sacct")
    reconcile.add_argument("--plan", type=Path, required=True)
    reconcile.add_argument("--approval", type=Path, required=True)
    report = commands.add_parser("report", help="Aggregate the records of a plan")
    report.add_argument("--plan", type=Path, required=True)
    report.add_argument("--results", type=Path, required=True)
    report.add_argument("--accounting", type=Path)
    report.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "validate-profile":
            profile = validate_profile(_load_json(args.profile))
            print(
                f"{args.profile}: {profile['platform']}/{profile['profile']} "
                f"v{profile['version']} ({profile['status']}) is valid"
            )
        elif args.command == "plan":
            result = write_plan(args.matrix, args.out)
            budget = result["budget"]
            skipped = [v["name"] for v in result["variants"] if v["support"] == "unsupported"]
            print(
                f"Plan {result['digest']} written to {args.out}: {budget['jobs']} job(s), "
                f"at most {budget['gpu_hours_reserved']} GPU-hours. Nothing was submitted."
            )
            if skipped:
                print(f"Unsupported on this Platform (not planned): {', '.join(skipped)}")
            order = result["order"]
            if not order["balanced"]:
                print(
                    f"Warning: jobs x rounds = {order['used']} is not a multiple of the "
                    f"{order['sequences']} variant orders; positions are not balanced."
                )
        elif args.command == "approve":
            if args.out.exists():
                raise _fail(f"{args.out} exists; approvals are never overwritten")
            approved_at = (
                parse_time("--approved-at", args.approved_at) if args.approved_at else utc_now()
            )
            approval = build_approval(
                _approvable_plan(args.plan.parent),
                approver=args.approver,
                approved_at=approved_at,
                expires_at=parse_time("--expires", args.expires),
                claims_dir=str((args.claims_dir or default_claims()).expanduser().resolve()),
                note=args.note,
            )
            _write_json(args.out, approval)
            print(f"Approval {approval['digest']} of plan {approval['plan']} written to {args.out}")
        elif args.command == "submit":
            if args.poll_seconds <= 0 or args.max_wait_hours <= 0:
                raise _fail("--poll-seconds and --max-wait-hours must be positive")
            ledger = submit_plan(
                args.plan.parent,
                args.approval,
                args.approval_digest,
                poll_seconds=args.poll_seconds,
                max_wait_seconds=args.max_wait_hours * 3600,
            )
            for entry in ledger["entries"]:
                print(f"job {entry['index']}: Slurm job {entry['job_id']} {entry['state']}")
            if not ledger["finished"]:
                print(f"Stopped: {ledger['stopped']}", file=sys.stderr)
                return 1
            print("All planned jobs completed; run `reconcile` next.")
        elif args.command == "reconcile":
            accounting = reconcile_plan(args.plan.parent, load_approval(args.approval))
            print(
                f"Accounting {accounting['digest']}: {len(accounting['jobs'])} job(s), "
                f"{accounting['gpu_hours_used']} GPU-hours used"
            )
            if not accounting["reconciled"]:
                for problem in accounting["problems"]:
                    print(f"Unreconciled: {problem}", file=sys.stderr)
                return 1
        elif args.command == "prove":
            _, status = prove_runtime(load_plan(args.plan), args.results)
            return status
        elif args.command == "run":
            _, status = run_step(
                load_plan(args.plan), args.results, args.variant, args.workload, args.round
            )
            return status
        else:
            accounting = load_accounting(args.accounting) if args.accounting else None
            result = build_report(load_plan(args.plan), args.results, accounting)
            text = json.dumps(result, indent=2, sort_keys=True) + "\n"
            if args.out:
                args.out.write_text(text)
            else:
                sys.stdout.write(text)
            if result["verdict"] != "ok":
                for problem in result["problems"]:
                    print(f"Report {result['verdict']}: {problem}", file=sys.stderr)
                return 1
    except BenchError as error:
        print(f"nest_bench: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
