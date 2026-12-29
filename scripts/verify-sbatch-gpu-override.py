#!/usr/bin/env python3
"""
Held-job site check for the command-line GPU overrides considered in #468.

This script submits real Slurm jobs. Run it manually only on a site login node
after the maintainer has approved the check; never run it from tests or CI
(tests use fake `sbatch`, `scontrol` and `scancel` stand-ins). Nothing is
submitted without `--approved`.

For each case (a batch script whose `#SBATCH` line asks for one GPU family, plus
a script with no GPU request) and each command-line candidate (one flag or a
pair of flags), it:

1. submits the script with `sbatch --parsable --hold ...` (the job is held and
   must never run);
2. reads the held job's requested TRES with `scontrol show job <job id>`;
3. cancels exactly that job id with `scancel <job id>`.

The script only cancels job ids printed by its own accepted `sbatch` calls. It
never releases a job. If `sbatch` accepts a job but prints no valid job id, the
script stops rather than submit more jobs; if `scancel` fails, it stops for the
same reason. The table shows `accepted` or `refused` and `ReqTRES` (`-` when
refused, `unknown` when unreadable). It never prints raw Slurm output, host
names, accounts, paths or job ids.

Usage:

    python3 scripts/verify-sbatch-gpu-override.py --approved \\
        [--partition PARTITION] [--account ACCOUNT] [--qos QOS] \\
        [--timeout SECONDS]

`--partition`, `--account` and `--qos` are optional and passed unchanged to
every `sbatch` call; they are never printed. `--timeout` bounds each Slurm
command (default 60 seconds).

Exit codes: 0 every accepted job was read and cancelled and every case was
answered accepted or refused; 1 a read, parse, cleanup or command failure
(rows collected so far are still printed); 2 usage error, missing approval, or
a missing Slurm command (nothing was submitted).

Needs only Python 3.9+ and the standard library.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Case:
    """One test batch script: its table label and its GPU-request directive."""

    label: str
    directive: str | None = None

    def script(self) -> str:
        """The batch script submitted for this case."""
        lines = ["#!/bin/bash"]
        if self.directive is not None:
            lines.append(f"#SBATCH {self.directive}")
        lines.append("true")
        return "\n".join(lines) + "\n"


# Each non-baseline directive was checked against the CPU-only batch parser on
# dev 3be414a9: all are detected as GPU requests (or, for `-G1`, refused by the
# strict directive grammar). `--tres-per-task=gres/shard=1` and
# `--tres-per-task=gres/mps=25` cover the other GPU-family TRES items.
CASES = (
    Case("no GPU request"),
    Case("--gpus=1", "--gpus=1"),
    Case("--gpus-per-node=1", "--gpus-per-node=1"),
    Case("--gpus-per-task=1", "--gpus-per-task=1"),
    Case("--gpus-per-socket=1", "--gpus-per-socket=1"),
    Case("--gres=gpu:1", "--gres=gpu:1"),
    Case("--gres=shard:1", "--gres=shard:1"),
    Case("--gres=mps:50", "--gres=mps:50"),
    Case("--tres-per-task=gres/gpu=1", "--tres-per-task=gres/gpu=1"),
    Case("--tres-per-task=gres/shard=1", "--tres-per-task=gres/shard=1"),
    Case("--tres-per-task=gres/mps=25", "--tres-per-task=gres/mps=25"),
    Case("-G 1", "-G 1"),
    Case("-G1", "-G1"),
    Case("--mem-per-gpu=10G", "--mem-per-gpu=10G"),
    Case("--cpus-per-gpu=4", "--cpus-per-gpu=4"),
)

# Command-line candidates: each flag alone, then each pair.
CANDIDATES = (
    ("--gres=none",),
    ("--gpus=0",),
    ("--gpus-per-node=0",),
    ("--gres=none", "--gpus=0"),
    ("--gres=none", "--gpus-per-node=0"),
    ("--gpus=0", "--gpus-per-node=0"),
)

_JOB_ID = re.compile(r"[1-9][0-9]{0,19}")
_SITE_VALUE = re.compile(r"[A-Za-z0-9_.:/@%+-]+")
_REQ_TRES = re.compile(r"(?:^|\s)ReqTRES=(\S+)")
_TRES_ITEM = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]*=[A-Za-z0-9][A-Za-z0-9_./:+-]*")


@dataclass(frozen=True)
class Row:
    """One table row: a case/candidate result without private data."""

    case: str
    candidate: str
    result: str
    tres: str


@dataclass(frozen=True)
class CommandResult:
    """A finished command's exit code and stdout; stderr is discarded."""

    returncode: int
    stdout: str


def parse_job_id(output: str) -> int | None:
    """
    Parses the job id from `sbatch --parsable` output, ignoring an optional
    `;<cluster>` suffix. Returns `None` for anything that is not one line whose
    first `;`-separated field is a positive decimal job id.
    """
    line = output.strip()
    if not line or "\n" in line or "\r" in line:
        return None
    identifier = line.split(";", 1)[0]
    if _JOB_ID.fullmatch(identifier) is None:
        return None
    return int(identifier)


def parse_tres(output: str) -> str | None:
    """
    Extracts a well-formed `ReqTRES` value from `scontrol show job` output.
    Returns `None` when it is missing, repeated, overlong, or not a
    comma-separated list of `name=value` TRES items (so raw output is never
    copied into the table).
    """
    matches = _REQ_TRES.findall(output)
    if len(matches) != 1:
        return None
    value = matches[0]
    if len(value) > 200:
        return None
    items = value.split(",")
    if not all(_TRES_ITEM.fullmatch(item) for item in items):
        return None
    return value


def _run(argv: Sequence[str], timeout: float) -> CommandResult | None:
    """Runs one Slurm command without a shell and without keeping stderr."""
    try:
        completed = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return CommandResult(completed.returncode, completed.stdout or "")


def _submit(
    script: Path,
    candidate: Sequence[str],
    site_args: Sequence[str],
    timeout: float,
) -> CommandResult | None:
    return _run(
        ("sbatch", "--parsable", "--hold", *site_args, *candidate, str(script)),
        timeout,
    )


def _read_tres(job_id: int, timeout: float) -> str | None:
    result = _run(("scontrol", "show", "job", str(job_id)), timeout)
    if result is None or result.returncode != 0:
        return None
    return parse_tres(result.stdout)


def _cancel(job_id: int, timeout: float) -> bool:
    result = _run(("scancel", str(job_id)), timeout)
    return result is not None and result.returncode == 0


def _print_table(rows: Sequence[Row]) -> None:
    print("| Case | Command-line candidate | Result | ReqTRES |")
    print("| --- | --- | --- | --- |")
    for row in rows:
        print(f"| {row.case} | {row.candidate} | {row.result} | {row.tres} |")


def _positive_seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if value <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return value


def _site_value(raw: str) -> str:
    if not raw or _SITE_VALUE.fullmatch(raw) is None:
        raise argparse.ArgumentTypeError("contains unsupported characters")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Site check for #468: submit each GPU-request case with every "
            "command-line override candidate on hold, read its ReqTRES, and "
            "cancel it."
        ),
        epilog=(
            "Requires the maintainer's approval and manual invocation on the "
            "site; never run from tests or CI. Each case is submitted with "
            "--hold, read with 'scontrol show job <id>', and cancelled with "
            "'scancel <id>'. No job is ever released."
        ),
    )
    parser.add_argument(
        "--approved",
        action="store_true",
        help="confirm the maintainer approved this live site check (required)",
    )
    parser.add_argument(
        "--partition",
        type=_site_value,
        metavar="PARTITION",
        help="pass --partition=PARTITION to every sbatch call (never printed)",
    )
    parser.add_argument(
        "--account",
        type=_site_value,
        metavar="ACCOUNT",
        help="pass --account=ACCOUNT to every sbatch call (never printed)",
    )
    parser.add_argument(
        "--qos",
        type=_site_value,
        metavar="QOS",
        help="pass --qos=QOS to every sbatch call (never printed)",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_seconds,
        default=60.0,
        metavar="SECONDS",
        help="timeout for each Slurm command (default: 60)",
    )
    return parser


def _check(timeout: float, site_args: Sequence[str]) -> int:
    rows: list[Row] = []
    pending: list[int] = []
    attempted_cancel: set[int] = set()
    failed = False
    stopped = False
    with tempfile.TemporaryDirectory(prefix="nest-gpu-override-") as tmp:
        scripts = []
        for number, case in enumerate(CASES, start=1):
            path = Path(tmp) / f"case-{number:02d}.sbatch"
            path.write_text(case.script(), encoding="utf-8")
            scripts.append((case, path))
        try:
            for case, script_path in scripts:
                if stopped:
                    break
                for candidate in CANDIDATES:
                    if stopped:
                        break
                    candidate_label = " ".join(candidate)
                    submitted = _submit(script_path, candidate, site_args, timeout)
                    if submitted is None:
                        print(
                            "Could not run sbatch; stopping. Check held jobs for this "
                            "site manually.",
                            file=sys.stderr,
                        )
                        failed = True
                        stopped = True
                        break
                    if submitted.returncode != 0:
                        rows.append(Row(case.label, candidate_label, "refused", "-"))
                        continue
                    job_id = parse_job_id(submitted.stdout)
                    if job_id is None:
                        rows.append(Row(case.label, candidate_label, "accepted", "unknown"))
                        print(
                            "sbatch accepted a job but printed no valid job id; stopping. "
                            "Check held jobs for this site manually.",
                            file=sys.stderr,
                        )
                        failed = True
                        stopped = True
                        break
                    pending.append(job_id)
                    tres: str | None = None
                    cancelled = False
                    try:
                        tres = _read_tres(job_id, timeout)
                    finally:
                        cancelled = _cancel(job_id, timeout)
                        attempted_cancel.add(job_id)
                        if job_id in pending:
                            pending.remove(job_id)
                    rows.append(
                        Row(
                            case.label,
                            candidate_label,
                            "accepted",
                            tres if tres is not None else "unknown",
                        )
                    )
                    if tres is None:
                        failed = True
                    if not cancelled:
                        print(
                            "scancel failed for a submitted job; stopping. A held job "
                            "may remain queued; check held jobs for this site manually.",
                            file=sys.stderr,
                        )
                        failed = True
                        stopped = True
                        break
        finally:
            for job_id in pending:
                if job_id not in attempted_cancel:
                    _cancel(job_id, timeout)
                    attempted_cancel.add(job_id)
    _print_table(rows)
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.approved:
        print(
            "Refusing to submit: --approved is required (the site check needs the "
            "maintainer's approval). Nothing was submitted.",
            file=sys.stderr,
        )
        return 2
    missing = [tool for tool in ("sbatch", "scontrol", "scancel") if shutil.which(tool) is None]
    if missing:
        print(
            f"Required Slurm command not found: {', '.join(missing)}. Nothing was submitted.",
            file=sys.stderr,
        )
        return 2
    site_args = []
    for flag, value in (
        ("--partition", args.partition),
        ("--account", args.account),
        ("--qos", args.qos),
    ):
        if value is not None:
            site_args.append(f"{flag}={value}")
    try:
        return _check(args.timeout, site_args)
    except KeyboardInterrupt:
        print(
            "Interrupted; stopping and cancelling any tracked held jobs.",
            file=sys.stderr,
        )
        return 130
    except Exception:  # noqa: BLE001 - never print raw exception text (paths or output)
        print(
            "Site check failed before completion; no raw tool output is shown.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
