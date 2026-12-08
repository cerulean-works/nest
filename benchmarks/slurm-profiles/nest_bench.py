#!/usr/bin/env python3
"""
Reproducible Slurm launch-setting benchmark for Nest performance profiles (#167).

Standalone and standard-library only, so it runs on a login node, inside the HPC
runtime image or in a test, without installing Nest. It never submits, cancels or
inspects jobs on its own: `plan` writes batch scripts an operator submits after
separate approval, `run` executes inside one `srun` task of such a script, and
`report` aggregates what the tasks wrote.

    nest_bench.py validate-profile PROFILE.json
    nest_bench.py plan MATRIX.json --out DIR
    nest_bench.py run --plan DIR/plan.json --results DIR --variant V --workload W --round R
    nest_bench.py report --plan DIR/plan.json --results DIR [--out report.json]

Every variant of a plan runs in the same allocation, interleaved in a rotated order,
so allocation, nodes and workload stay constant while only the `srun` step options
change. The baseline variant reproduces `scripts/worker.sbatch`'s distributed launch
(`srun --kill-on-bad-exit=1 --ntasks-per-node=N --cpus-per-task=C`), and every
variant keeps Nest's managed rank contract: one rank per GPU, each rank seeing all
of its node's GPUs and selecting `LOCAL_RANK`.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import re
import shlex
import shutil
import socket
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MATRIX_SCHEMA = "nest.bench.matrix/v1"
PLAN_SCHEMA = "nest.bench.plan/v1"
RECORD_SCHEMA = "nest.bench.record/v1"
REPORT_SCHEMA = "nest.bench.report/v1"
PROFILE_SCHEMA = "nest.bench.profile/v1"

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


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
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
        ("qos", "memory"),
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
        nodes=_positive_int("matrix.allocation.nodes", value["nodes"], maximum=64),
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


def build_plan(matrix: Any, profile: dict, *, harness_sha256: str) -> dict:
    """
    Resolves a matrix into a deterministic plan: variants with support status, the
    rotated step order of each job and the budget. Refuses a plan whose budget
    exceeds the matrix's own ceiling.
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
        ("description", "threshold"),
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
    runner = matrix["runner"]
    if (
        not isinstance(runner, list)
        or not runner
        or not all(
            isinstance(part, str) and part and not set(part) & {"\n", "\0"} for part in runner
        )
    ):
        raise _fail(
            "matrix.runner must be a non-empty list of command words, such as "
            '["python3"] or an `apptainer exec` prefix ending in the interpreter'
        )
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
    budget = _expect_keys("matrix.budget", matrix["budget"], ("max_jobs", "max_gpu_hours"))
    max_jobs = _positive_int("matrix.budget.max_jobs", budget["max_jobs"])
    max_gpu_hours = budget["max_gpu_hours"]
    if (
        isinstance(max_gpu_hours, bool)
        or not isinstance(max_gpu_hours, (int, float))
        or (max_gpu_hours < 0)
    ):
        raise _fail("matrix.budget.max_gpu_hours must be a non-negative number")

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

    hours = slurm_seconds(allocation.time) / 3600
    gpu_hours = round(jobs * allocation.nodes * allocation.gpus_per_node * hours, 3)
    if jobs > max_jobs:
        raise _fail(f"The plan needs {jobs} job(s), above the budget's {max_jobs}")
    if gpu_hours > max_gpu_hours:
        raise _fail(
            f"The plan reserves up to {gpu_hours} GPU-hours, above the budget's {max_gpu_hours}"
        )

    plan = {
        "schema": PLAN_SCHEMA,
        "name": matrix["name"],
        "description": matrix.get("description", ""),
        "harness_sha256": harness_sha256,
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
            "note": "Upper bound: every job may hold its whole time limit. CPU-only "
            "requests can still hold a GPU where the partition defaults one.",
        },
        "authorization": "Not authorized. This plan is a proposal; submitting it needs "
        "separate operator approval of the exact budget, Platform, "
        "partition, account and identity.",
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


def render_job(plan: dict, index: int) -> str:
    """One batch script running every step of job `index` in its rotated order."""
    allocation = plan["allocation"]
    variants = {v["name"]: v for v in plan["variants"]}
    directives = [
        f"--job-name=nest-bench-{plan['name']}-{index}",
        f"--account={allocation['account']}",
        f"--partition={allocation['partition']}",
        f"--nodes={allocation['nodes']}",
        f"--ntasks-per-node={allocation['tasks_per_node']}",
        f"--cpus-per-task={allocation['cpus_per_task']}",
        f"--time={allocation['time']}",
        "--output=nest-bench-%j.out",
    ]
    if allocation["qos"]:
        directives.insert(3, f"--qos={allocation['qos']}")
    if allocation["gpus_per_node"]:
        directives.append(f"--gpus-per-node={allocation['gpus_per_node']}")
    if allocation["memory"]:
        directives.append(f"--mem={allocation['memory']}")
    lines = (
        ["#!/bin/bash"]
        + [f"#SBATCH {d}" for d in directives]
        + [
            f"# Plan {plan['digest']} job {index}. Generated by nest_bench.py; do not edit.",
            "set -euo pipefail",
            'HERE="${SLURM_SUBMIT_DIR:?run with sbatch from the plan directory}"',
            'RESULTS="$HERE/results/$SLURM_JOB_ID"',
            'mkdir -p "$RESULTS/nccl"',
            '{ srun --version; apptainer --version || true; } > "$RESULTS/versions.txt" 2>&1 || true',
            'scontrol show job --oneliner "$SLURM_JOB_ID" > "$RESULTS/job.txt" 2>&1 || true',
            'MASTER_ADDR="$(scontrol show hostnames "$SLURM_JOB_NODELIST")"',
            "MASTER_ADDR=\"${MASTER_ADDR%%$'\\n'*}\"",
            "export MASTER_ADDR",
            f'echo {shlex.quote(str(index))} > "$RESULTS/job-index"',
            f"export NEST_BENCH_JOB_INDEX={index}",
        ]
    )
    if plan["profile"]["synthetic"]:
        # A synthetic profile describes no real Platform: its plans exist for tests only.
        lines.insert(
            len(directives) + 1, 'echo "Synthetic profile: not for submission" >&2; exit 1'
        )
    runner = " ".join(shlex.quote(part) for part in plan["runner"])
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
        ]
    lines.append('echo "nest-bench job finished"')
    return "\n".join(lines) + "\n"


def write_plan(matrix_path: Path, out: Path) -> dict:
    matrix = _load_json(matrix_path)
    if not isinstance(matrix, dict) or not isinstance(matrix.get("profile"), str):
        raise _fail("matrix.profile must be the path of a profile file")
    profile = validate_profile(_load_json((matrix_path.parent / matrix["profile"]).resolve()))
    harness = Path(__file__).resolve()
    harness_sha = hashlib.sha256(harness.read_bytes()).hexdigest()
    plan = build_plan(matrix, profile, harness_sha256=harness_sha)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise _fail(f"{out} is not empty; plans are never overwritten")
    shutil.copyfile(harness, out / "nest_bench.py")
    (out / "profile.json").write_text(json.dumps(profile, indent=2, sort_keys=True) + "\n")
    (out / "plan.json").write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n")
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
    """Runs one rank of one step and writes its record. Returns it and the exit status."""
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
        "versions": environment_versions(),
        "status": "ok",
        "metrics": [],
        "error": None,
    }
    status = 0
    spec = workloads[workload]
    try:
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
    (results / name).write_text(json.dumps(record, sort_keys=True) + "\n")
    return record, status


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


def build_report(plan: dict, results: Path) -> dict:
    records = []
    for path in sorted(results.rglob("*.json")):
        try:
            record = json.loads(path.read_text())
        except ValueError as error:
            raise _fail(f"{path} is not JSON: {error}") from error
        if not isinstance(record, dict) or record.get("schema") != RECORD_SCHEMA:
            continue
        if record.get("plan") != plan["digest"]:
            raise _fail(f"{path} belongs to another plan ({record.get('plan')})")
        records.append(record)
    reconciliation = reconcile_jobs(plan, results, records)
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
        elif not reconciliation["complete"]:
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
    report = {
        "schema": REPORT_SCHEMA,
        "plan": plan["digest"],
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
        "workloads. RDMA devices being visible does not show NCCL used them; see "
        "each variant's nccl_transport. Terminal job states are not in this report: "
        "reconcile every job ID with sacct.",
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
    run = commands.add_parser("run", help="Run one rank of one step (inside srun)")
    run.add_argument("--plan", type=Path, required=True)
    run.add_argument("--results", type=Path, required=True)
    run.add_argument("--variant", required=True)
    run.add_argument("--workload", required=True)
    run.add_argument("--round", type=int, required=True)
    report = commands.add_parser("report", help="Aggregate the records of a plan")
    report.add_argument("--plan", type=Path, required=True)
    report.add_argument("--results", type=Path, required=True)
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
        elif args.command == "run":
            _, status = run_step(
                load_plan(args.plan), args.results, args.variant, args.workload, args.round
            )
            return status
        else:
            result = build_report(load_plan(args.plan), args.results)
            text = json.dumps(result, indent=2, sort_keys=True) + "\n"
            if args.out:
                args.out.write_text(text)
            else:
                sys.stdout.write(text)
    except BenchError as error:
        print(f"nest_bench: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
