#!/usr/bin/env python3
"""
Held-job site check for the command-line GPU overrides considered in #468.

Run manually on a login node only after maintainer approval; never from tests
or CI. Nothing is submitted without `--approved`. Jobs are held with
`sbatch --hold`, read with `scontrol show job`, cancelled with `scancel`, and
confirmed `CANCELLED` before the next; only one is pending at a time. A unique
job name with squeue/scancel recovery commands is printed before the first
submission, and each case checks a no-override control. On an unclear
submission, timeout, signal or failed confirmation the script stops, prints
known job ids or the job name commands and rows so far, and exits non-zero.
Raw Slurm output, host names, accounts and paths are never printed.

Usage: python3 scripts/verify-sbatch-gpu-override.py --approved
[--partition PARTITION] [--account ACCOUNT] [--qos QOS] [--timeout SECONDS]
Exit codes: 0 success; 1 problem or signal; 2 usage/approval/tool error.
Python 3.9+ standard library only.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Case:
    label: str
    directives: tuple[str, ...] = ()

    def script(self) -> str:
        return (
            "#!/bin/bash\n"
            + "".join(f"#SBATCH {directive}\n" for directive in self.directives)
            + "true\n"
        )


# Per-task directives need --ntasks and per-socket needs --sockets-per-node;
# otherwise Slurm refuses the base script before any override is considered.
CASES = (
    Case("no GPU request"),
    Case("--gpus=1", ("--gpus=1",)),
    Case("--gpus-per-node=1", ("--gpus-per-node=1",)),
    Case("--gpus-per-task=1", ("--gpus-per-task=1", "--ntasks=1")),
    Case("--gpus-per-socket=1", ("--gpus-per-socket=1", "--sockets-per-node=1")),
    Case("--gres=gpu:1", ("--gres=gpu:1",)),
    Case("--gres=shard:1", ("--gres=shard:1",)),
    Case("--gres=mps:50", ("--gres=mps:50",)),
    Case("--tres-per-task=gres/gpu=1", ("--tres-per-task=gres/gpu=1", "--ntasks=1")),
    Case("--tres-per-task=gres/shard=1", ("--tres-per-task=gres/shard=1", "--ntasks=1")),
    Case("--tres-per-task=gres/mps=25", ("--tres-per-task=gres/mps=25", "--ntasks=1")),
    Case("-G 1", ("-G 1",)),
    Case("-G1", ("-G1",)),
    Case("--mem-per-gpu=10G", ("--mem-per-gpu=10G",)),
    Case("--cpus-per-gpu=4", ("--cpus-per-gpu=4",)),
)
CANDIDATES = (
    ("--gres=none",),
    ("--gpus=0",),
    ("--gpus-per-node=0",),
    ("--gres=none", "--gpus=0"),
    ("--gres=none", "--gpus-per-node=0"),
    ("--gpus=0", "--gpus-per-node=0"),
)


SCRUB_PREFIXES = ("SBATCH_", "SLURM_", "SALLOC_", "SRUN_", "SCANCEL_", "SCONTROL_", "SQUEUE_")
JOB_NUM = re.compile(r"[1-9][0-9]{0,19}")
CLUSTER_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
SITE_VALUE = re.compile(r"[A-Za-z0-9_.:/@%+-]+")
TRES_FIELDS = (
    "ReqTRES",
    "TRES",
    "TresPerJob",
    "TresPerNode",
    "TresPerSocket",
    "TresPerTask",
    "CpusPerTres",
    "MemPerTres",
)
TRES_ITEM = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]*=[A-Za-z0-9][A-Za-z0-9_./:+-]*")
OTHER_ITEM = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]*(?:[=:][A-Za-z0-9][A-Za-z0-9_./:+-]*)?")
GPU_ITEM = re.compile(r"gres[/:](?:gpu|shard|mps)(?::[a-z0-9_.-]+)*(?:=[a-z0-9_.+-]+)?")
JOB_ID_LINE = re.compile(r"^\s*JobId=(\d+)(?:\s|$)")
JOB_STATE_LINE = re.compile(r"^\s*JobState=([A-Z_]+)(?:\s|$)")
LIMIT_STDERR = re.compile(r"MaxSubmit\w*|submit\s+limit|limit.*submit", re.IGNORECASE)
SITE_STDERR = re.compile(
    r"invalid\s+(?:account|partition|qos)|missing\s+.*(?:account|partition|qos)|time\s*limit|"
    r"Socket timed out|slurm_receive_msg|unable to contact|"
    r"connection (?:refused|timed out|reset)|no route to host|cluster.*not found",
    re.IGNORECASE,
)
SERVER_REFUSALS = {
    "Requested node configuration is not available": "gres",
    "Invalid generic resource (gres) specification": "gres",
    "Invalid GRES specification (with and without type identification)": "gres",
    "Requested GRES option unsupported by configured SelectType plugin": "gres",
    "Invalid Trackable RESource (TRES) specification": "gres",
}
SBATCH_PREFIX = r"^(?:sbatch:\s*(?:error:\s*)?)?"
SUBMISSION_FAILED = re.compile(
    SBATCH_PREFIX + r"Batch job submission failed:\s*(?P<message>.+?)\s*$"
)
OPTION_REFUSAL = re.compile(
    SBATCH_PREFIX + r"(?:"
    r"(?:(?:invalid|unrecognized|unrecognised) option|bad option|option (?:'[^']*' )?"
    r"requires an argument)\b.*|"
    r"[Ii]nvalid directive found in batch script: .*|"
    r'Invalid (?:numeric value ".*" for --(?:gpus|gpus-per-node|gpus-per-task|'
    r"gpus-per-socket|gres|tres-per-task|mem-per-gpu|cpus-per-gpu|ntasks|"
    r"sockets-per-node|time)\.|"
    r"--(?:gpus|gpus-per-node|gpus-per-task|gpus-per-socket|gres|tres-per-task|"
    r"mem-per-gpu|cpus-per-gpu|time) specification\.?|"
    r"--tres-per-task=.*|TRES for --tres-per-task: .*)|"
    r"--(?:gpus-per-task or --tres-per-task|tres-per-task) used without .*is not allowed\.|"
    r"--gpus-per-socket option requires --sockets-per-node specification|"
    r"Failed to (?:ensure --.*|validate job spec.*)|"
    r"Requested (?:mem|cpus)_per_tres=.* did not request any GPU\.|"
    r"cpus_per_gres also requires specifying the same gres"
    r")$"
)
INVALID_JOB_GONE = re.compile(
    r"^(?:slurm_load_jobs error:\s*|scontrol:\s*error:\s*)?Invalid job id specified$"
)
CANCEL_TRIES = 3
CANCEL_PAUSE = 0.2
ERROR_MESSAGE = "Site check failed before completion; no raw tool output is shown."


@dataclass(frozen=True)
class JobRef:
    number: int
    cluster: str | None = None

    @property
    def cluster_args(self) -> tuple[str, ...]:
        return (f"--clusters={self.cluster}",) if self.cluster else ()

    @property
    def show_argv(self) -> tuple[str, ...]:
        return ("scontrol", *self.cluster_args, "show", "job", str(self.number))

    @property
    def cancel_argv(self) -> tuple[str, ...]:
        return ("scancel", *self.cluster_args, str(self.number))

    @property
    def cancel_command(self) -> str:
        return " ".join(self.cancel_argv)


@dataclass(frozen=True)
class JobData:
    tres: str
    gpu_items: tuple[str, ...] = ()


@dataclass(frozen=True)
class Row:
    case: str
    candidate: str
    result: str
    reason: str = "-"
    tres: str = "-"
    gpu_items: tuple[str, ...] = ()


@dataclass(frozen=True)
class CommandResult:
    code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass(frozen=True)
class Attempt:
    result: str
    reason: str = "-"
    job: JobRef | None = None
    data: JobData | None = None
    stop: bool = False


@dataclass
class Run:
    job_name: str
    timeout: float
    site_args: tuple[str, ...]
    rows: list[Row] = field(default_factory=list)
    current: JobRef | None = None
    started: bool = False
    failed: bool = False
    stopped: bool = False


class _Stop(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


_stop_signal: int | None = None
_defer_signals = False
_active_run: Run | None = None


def _signal_handler(signum: int, _frame: object) -> None:
    global _stop_signal
    if _stop_signal is None:
        _stop_signal = signum
        if not _defer_signals:
            raise _Stop(signum)


def parse_job_id(output: str) -> JobRef | None:
    line = output.strip()
    if not line or "\n" in line or "\r" in line:
        return None
    number, sep, cluster = line.partition(";")
    if JOB_NUM.fullmatch(number) is None:
        return None
    if sep and CLUSTER_NAME.fullmatch(cluster) is None:
        return None
    return JobRef(int(number), cluster if sep else None)


def _fields(output: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for token in output.split():
        key, sep, value = token.partition("=")
        if sep and (key in TRES_FIELDS or key == "JobState"):
            found.setdefault(key, []).append(value)
    return found


def _valid_items(value: str, pattern: re.Pattern[str]) -> bool:
    return (
        bool(value)
        and len(value) <= 200
        and all(
            pattern.fullmatch(item) or GPU_ITEM.fullmatch(item.lower()) for item in value.split(",")
        )
    )


def _parse_job(output: str) -> JobData | None:
    values = _fields(output)
    primary = None
    gpu: list[str] = []
    for name in TRES_FIELDS:
        entries = values.get(name)
        if entries is None:
            continue
        if len(entries) != 1:
            return None
        value = entries[0]
        if name in ("ReqTRES", "TRES"):
            if not _valid_items(value, TRES_ITEM):
                return None
            if primary is None:
                primary = value
        elif not _valid_items(value, OTHER_ITEM):
            return None
        for part in value.split(","):
            if OTHER_ITEM.fullmatch(part) and GPU_ITEM.fullmatch(part.lower()):
                shown = f"{name}={part}"
                if shown not in gpu:
                    gpu.append(shown)
    if primary is None:
        return None
    return JobData(primary, tuple(gpu))


def _confirmed_cancelled(output: str, job: JobRef) -> bool:
    lines = output.splitlines()
    if not lines:
        return False
    ids = [m.group(1) for line in lines if (m := JOB_ID_LINE.match(line))]
    states = [m.group(1) for line in lines if (m := JOB_STATE_LINE.match(line))]
    return (
        JOB_ID_LINE.match(lines[0]) is not None
        and ids == [str(job.number)]
        and states == ["CANCELLED"]
    )


def _invalid_job_gone(result: CommandResult) -> bool:
    lines = (result.stderr + "\n" + result.stdout).splitlines()
    return any(INVALID_JOB_GONE.fullmatch(line.strip()) for line in lines if line.strip())


def _scrubbed_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key == "SLURM_CONF" or not key.startswith(SCRUB_PREFIXES)
    }


def _decode(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _run(argv: Sequence[str], timeout: float) -> CommandResult:
    try:
        done = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_scrubbed_env(),
            timeout=timeout,
            check=False,
        )
    except OSError:
        return CommandResult(None, "", "")
    except subprocess.TimeoutExpired as exc:
        return CommandResult(None, _decode(exc.stdout), _decode(exc.stderr), True)
    return CommandResult(done.returncode, _decode(done.stdout), _decode(done.stderr))


def _refusal_reason(stderr: str) -> str | None:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    batch = [
        match.group("message")
        for line in lines
        if (match := SUBMISSION_FAILED.fullmatch(line)) is not None
    ]
    if batch:
        if len(batch) != 1:
            return None
        return SERVER_REFUSALS.get(batch[0])
    if sum(OPTION_REFUSAL.fullmatch(line) is not None for line in lines) == 1:
        return "option"
    return None


def _classify_submit(result: CommandResult) -> Attempt:
    job = parse_job_id(result.stdout) if result.stdout else None
    if result.timed_out or result.code is None or result.code < 0:
        return Attempt("unclear", "other", job=job)
    if result.code == 0:
        return Attempt("accepted", "-", job=job) if job else Attempt("unclear", "other")
    if job is not None:
        return Attempt("unclear", "other", job=job)
    stderr = result.stderr
    if LIMIT_STDERR.search(stderr):
        return Attempt("unclear", "limit")
    if SITE_STDERR.search(stderr):
        return Attempt("unclear", "site")
    reason = _refusal_reason(stderr)
    if reason is not None:
        return Attempt("refused", reason)
    return Attempt("unclear", "other")


def _submit_argv(run: Run, script: Path, candidate: Sequence[str]) -> tuple[str, ...]:
    return (
        "sbatch",
        "--parsable",
        "--hold",
        f"--job-name={run.job_name}",
        "--output=/dev/null",
        "--time=00:01:00",
        *run.site_args,
        *candidate,
        str(script),
    )


def _name_commands(run: Run, lead: str) -> None:
    print(
        f"{lead}\nList jobs: squeue --me --name={run.job_name}\n"
        f'Cancel jobs: scancel --user="$USER" --name={run.job_name}',
        file=sys.stderr,
    )


def _report_job(job: JobRef) -> None:
    print(
        f"A held job may remain. Job {job.number}; cancel/check with: {job.cancel_command}",
        file=sys.stderr,
    )


def _read_job(job: JobRef, timeout: float) -> JobData | None:
    result = _run(job.show_argv, timeout)
    if result.code != 0:
        return None
    return _parse_job(result.stdout)


def _cancel_and_confirm(job: JobRef, timeout: float) -> bool:
    for attempt in range(CANCEL_TRIES):
        result = _run(job.cancel_argv, timeout)
        if result.code == 0:
            check = _run(job.show_argv, timeout)
            if check.code == 0 and _confirmed_cancelled(check.stdout, job):
                return True
            if check.code != 0 and _invalid_job_gone(check):
                return True
        if attempt + 1 < CANCEL_TRIES:
            time.sleep(CANCEL_PAUSE)
    return False


def _lookup_by_name(run: Run) -> list[JobRef] | None:
    result = _run(
        ("squeue", "--me", f"--name={run.job_name}", "--noheader", "--format=%i"),
        run.timeout,
    )
    if result.code != 0:
        return None
    refs: list[JobRef] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        ref = parse_job_id(line)
        if ref is None:
            return None
        refs.append(ref)
    return refs


def _cleanup_ref(run: Run, job: JobRef) -> bool:
    run.current = job
    try:
        cleaned = _cancel_and_confirm(job, run.timeout)
    except Exception:  # noqa: BLE001 - keep cleanup best effort
        cleaned = False
    run.current = None
    if not cleaned:
        run.failed = True
        _report_job(job)
    return cleaned


def _finish_job(run: Run, job: JobRef) -> tuple[JobData | None, bool]:
    run.current = job
    try:
        data = _read_job(job, run.timeout)
    finally:
        cleaned = _cleanup_ref(run, job)
    if data is None:
        run.failed = True
    return data, cleaned


def _cleanup_unclear(run: Run, submitted: Attempt, found: list[JobRef] | None) -> Attempt:
    run.failed = run.stopped = True
    refs = [submitted.job] if submitted.job is not None else []
    if found is not None:
        refs.extend(ref for ref in found if ref not in refs)
    if found is None or not refs:
        _name_commands(run, "A held job may remain.")
    for ref in refs:
        _cleanup_ref(run, ref)
    return Attempt("could not tell", submitted.reason, stop=True)


def _attempt(run: Run, script: Path, candidate: Sequence[str]) -> Attempt:
    run.started = True
    submitted = _classify_submit(_run(_submit_argv(run, script, candidate), run.timeout))
    if submitted.result == "accepted":
        assert submitted.job is not None
        run.current = submitted.job
        data, cleaned = _finish_job(run, submitted.job)
        if data is None:
            return Attempt("could not tell", "other", stop=True)
        return Attempt("accepted", "-", data=data, stop=not cleaned)
    found = _lookup_by_name(run)
    if submitted.result == "refused" and found == []:
        return Attempt("refused", submitted.reason)
    return _cleanup_unclear(run, submitted, found)


def _baseline_rows(run: Run, case: Case) -> None:
    run.rows.extend(
        Row(case.label, " ".join(candidate), "could not tell", "baseline")
        for candidate in CANDIDATES
    )
    run.failed = True


def _run_matrix(run: Run) -> None:
    with tempfile.TemporaryDirectory(prefix="nest-gpu-override-") as tmp:
        scripts = []
        for number, case in enumerate(CASES, start=1):
            path = Path(tmp) / f"case-{number:02d}.sbatch"
            path.write_text(case.script(), encoding="utf-8")
            scripts.append((case, path))
        _name_commands(run, f"Run job name: {run.job_name}")
        steps = [("", ())]
        steps.extend((" ".join(candidate), candidate) for candidate in CANDIDATES)
        for case, script in scripts:
            if run.stopped:
                break
            for label, candidate in steps:
                if run.stopped:
                    break
                attempt = _attempt(run, script, candidate)
                if label == "":
                    if attempt.result == "could not tell":
                        run.rows.append(Row(case.label, "", attempt.result, attempt.reason))
                        run.failed = run.stopped = True
                        break
                    if attempt.result == "refused":
                        if case.label == "no GPU request":
                            print(
                                "The script without an override was refused; stopping.",
                                file=sys.stderr,
                            )
                            run.failed = run.stopped = True
                        else:
                            _baseline_rows(run, case)
                        break
                    assert attempt.result == "accepted" and attempt.data is not None
                    if attempt.stop:
                        run.failed = run.stopped = True
                        break
                    if case.label != "no GPU request" and not attempt.data.gpu_items:
                        _baseline_rows(run, case)
                        break
                    continue
                if attempt.result == "accepted":
                    assert attempt.data is not None
                    row = Row(
                        case.label,
                        label,
                        "accepted",
                        "-",
                        attempt.data.tres,
                        attempt.data.gpu_items,
                    )
                else:
                    row = Row(case.label, label, attempt.result, attempt.reason)
                run.rows.append(row)
                if attempt.stop:
                    run.failed = run.stopped = True
                    break


def _cleanup_current(run: Run) -> None:
    if run.current is not None:
        _cleanup_ref(run, run.current)
        return
    if not run.started:
        return
    found = _lookup_by_name(run)
    if found is None or not found:
        run.failed = True
        _name_commands(run, "A held job may remain.")
        return
    for ref in found:
        _cleanup_ref(run, ref)


def _print_table(rows: Sequence[Row]) -> None:
    print("| Case | Command-line candidate | Result | Reason | TRES | GPU TRES |")
    print("| --- | --- | --- | --- | --- | --- |")
    for row in rows:
        gpu = ", ".join(row.gpu_items) if row.gpu_items else "-"
        print(
            f"| {row.case} | {row.candidate} | {row.result} | {row.reason} | {row.tres} | {gpu} |"
        )


def _positive_seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be positive and finite")
    return value


def _site_value(raw: str) -> str:
    if not raw or SITE_VALUE.fullmatch(raw) is None:
        raise argparse.ArgumentTypeError("contains unsupported characters")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Held-job site check for #468; maintainer approval required, manual "
            "login-node use only, never from tests or CI; jobs use sbatch --hold, "
            "scontrol show job and scancel; no job is released."
        )
    )
    parser.add_argument(
        "--approved",
        action="store_true",
        help="confirm the maintainer approved this live site check (required)",
    )
    for flag in ("partition", "account", "qos"):
        parser.add_argument(
            f"--{flag}",
            type=_site_value,
            metavar=flag.upper(),
            help=f"pass --{flag}=... to every sbatch call (never printed)",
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
    global _active_run, _stop_signal, _defer_signals
    _stop_signal = None
    _defer_signals = False
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, _signal_handler)
        except (ValueError, OSError):
            pass
    run = Run(f"nest-gpu-check-{secrets.token_hex(4)}", timeout, tuple(site_args))
    _active_run = run
    exit_code: int | None = None
    try:
        try:
            _run_matrix(run)
            if not any(row.result == "accepted" for row in run.rows):
                run.failed = True
        except (_Stop, Exception) as exc:  # noqa: BLE001 - never print raw exception text
            _defer_signals = True
            _cleanup_current(run)
            run.failed = True
            if isinstance(exc, _Stop):
                exit_code = 128 + exc.signum
            else:
                print(ERROR_MESSAGE, file=sys.stderr)
        _defer_signals = True
        _print_table(run.rows)
        if _stop_signal is not None:
            exit_code = 128 + _stop_signal
    finally:
        _defer_signals = False
    if exit_code is not None:
        return exit_code
    return 1 if run.failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    global _active_run, _defer_signals
    args = build_parser().parse_args(argv)
    if not args.approved:
        print(
            "Refusing to submit: --approved is required (the site check needs the "
            "maintainer's approval). Nothing was submitted.",
            file=sys.stderr,
        )
        return 2
    required = ("sbatch", "scontrol", "scancel", "squeue")
    missing = [tool for tool in required if shutil.which(tool) is None]
    if missing:
        print(
            f"Required Slurm command not found: {', '.join(missing)}. Nothing was submitted.",
            file=sys.stderr,
        )
        return 2
    site_args = []
    for flag in ("partition", "account", "qos"):
        value = getattr(args, flag)
        if value is not None:
            site_args.append(f"--{flag}={value}")
    try:
        code = _check(args.timeout, site_args)
        _active_run = None
        return code
    except (_Stop, KeyboardInterrupt, Exception) as exc:  # noqa: BLE001
        _defer_signals = True
        run = _active_run
        _active_run = None
        if run is not None:
            _cleanup_current(run)
        if isinstance(exc, _Stop):
            if run is None:
                run = Run(
                    f"nest-gpu-check-{secrets.token_hex(4)}",
                    args.timeout,
                    tuple(site_args),
                )
            _name_commands(run, "A held job may remain.")
            _print_table(run.rows)
            return 128 + exc.signum
        if isinstance(exc, KeyboardInterrupt):
            print(
                "Interrupted; stopping. Rows collected so far were printed above.", file=sys.stderr
            )
            return 130
        print(ERROR_MESSAGE, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
