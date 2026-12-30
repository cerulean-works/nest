"""A local stand-in for an HPC login node used by end-to-end runtime tests.

`FakeHpc` writes shim executables for `ssh`, `sbatch`, `srun`, `squeue`, `sacct`,
`scancel`, `scontrol`, `sinfo`, `apptainer`, `singularity`, `uv`, and `flock` into a directory that is placed first
on `PATH`. The real Controller, `SlurmBackend`, and `scripts/*.sbatch` files
then run unmodified:

- `ssh -o BatchMode=yes <host> <command>` runs `<command>` with local bash.
- `sbatch` runs the batch script synchronously and records its final state, and
  copies its output where the script's `#SBATCH --output` names.
- `sacct` honors `--format` for the fields the accounting queries read, and
  `--jobs=<id>,<id>,...`; without `-X` it adds each job's `.batch` step line,
  which carries `MaxRSS`. `ExitCode` is the batch script's exit status (or killing
  signal), unless `FakeHpc.set_exit_code` set it. `FakeHpc.hide_accounting`
  leaves a job out, as while slurmdbd lags; `FakeHpc.requeue` adds an earlier
  `REQUEUED` run and gives the final run a new `Submit`.
  `FakeHpc.accounting_from_request` makes `AllocTRES` follow the job's request
  (nodes, tasks, CPUs, GPUs and memory) as Slurm records it, and lists a requeued
  job's earlier runs only with `-D`/`--duplicates`, as real `sacct` does;
  `SLURM_TIME_FORMAT=%s` prints times as epoch seconds;
  `FakeHpc.set_accounting` overrides any field of one job's allocation record.
- `sbatch` emulates the node's GPU allocation: `--gpus-per-node` (typed or not), or the script's
  `#SBATCH --gpus-per-node` default, sets `SLURM_GPUS_ON_NODE`, `SLURM_JOB_GPUS`,
  and `CUDA_VISIBLE_DEVICES` as Slurm does. `FakeHpc.gpu_environment` overrides them.
- `sbatch --nodes=N --ntasks-per-node=T` exports Slurm's task layout
  (`SLURM_NNODES`, `SLURM_NTASKS`, `SLURM_NTASKS_PER_NODE`, `SLURM_JOB_NODELIST`), and
  `srun` runs all N x T tasks locally at once with `SLURM_PROCID`, `SLURM_LOCALID` and
  `SLURM_NODEID`, each in its own process group. With `--kill-on-bad-exit=1`, the
  first task to exit non-zero has the others killed (`SIGKILL` to their groups) and
  sets srun's status, as Slurm does. `FakeHpc.kill_rank` makes one rank die without
  reporting. `scontrol show hostnames` expands `fake-node[1-N]`, one per line.
- `sinfo` and `scontrol show partition --oneliner` print what
  `FakeHpc.partitions` set, and fail until it is set.
- `FakeHpc.container_starts` makes `apptainer` and `singularity` start another image
  than the one on the command line, and `FakeHpc.container_replaces` makes them
  overwrite a file before each container starts, or from a given start on.
- `apptainer exec --bind SRC:DST` rewrites `DST` to `SRC` in the command and in
  `--env` values. The fake reads one `--env` word as the real flag does, by the
  number of `=` in the word: one pair when there is one (commas included), a line
  of pairs split at commas when there are more, and a word without `=` is refused.
  `--home SRC` sets HOME (the directory must exist), `--pwd` the working
  directory; an exec with neither `--home` nor `--no-home` fails, since it
  would mount the host home directory. `--nv`
  puts a fake NVIDIA driver (`libcuda.so.1`, built with `cc`) on `LD_LIBRARY_PATH`;
  `FakeHpc.nvidia_driver` makes it fail or removes it. Every container inspects a
  fake root for the interconnect preflight (`NEST_INTERCONNECT_ROOT`), with no RDMA
  device until `FakeHpc.fabric` adds HCAs and, optionally, a fake `libibverbs.so.1`.
- `singularity` is the same shim as SingularityCE 4: it logs as `singularity`,
  accepts `--no-oci`, and `--version` prints `singularity-ce version 4.6.0-noble`
  (or `<state>/singularity-version.txt`). Each reads the host variables its program
  documents: `APPTAINER_*`/`APPTAINERENV_*` then the legacy `SINGULARITY_*`/
  `SINGULARITYENV_*` for Apptainer, only the `SINGULARITY` ones for SingularityCE
  (`<PREFIX>ENV_<NAME>` sets `<NAME>` in the container, `<PREFIX>_NV` turns on `--nv`).
  A host `SINGULARITY_OCI` with `--no-oci` fails as SingularityCE does; without it,
  and with `SINGULARITY_NO_COMPAT`, a one-path `--home` fails, since OCI mode would
  mount the host home there.
- `uv export --frozen` and `uv pip compile - --python-platform P --python-version V`
  answer the benchmark harness when it plans: every package of the lock as one
  requirement, with the marker of a dependency on it, then those requirements for
  the target, where `packaging` evaluates each marker.
- `uv run ... python` uses the test interpreter, which has Nest installed;
  `uv run --project <dir> python` runs `<dir>/.venv`'s interpreter and, as uv does
  when that environment is missing, creates an empty one first (nothing installed;
  starts that find it missing together make it once, under a lock);
  `uv sync` creates a real virtual environment at `UV_PROJECT_ENVIRONMENT`. With
  `UV_OFFLINE=1` it fails, as uv does, unless the uv cache already holds the
  package it installs (from an earlier build). Each
  call logs its HOME, uv cache, and Git and SSH environment variables.
- `flock -x FD` and `flock -u FD` really lock and unlock the inherited descriptor,
  so concurrent builds of one environment are serialized as on a real node.

Every shim appends its invocation to a JSON-lines log so tests can assert the
exact commands the Controller sends to the cluster.

Failure injection, for timeout and ambiguity regressions:

- `FakeHpc.hang_ssh(match)` makes SSH commands containing `match` hang, either
  before running (nothing happens remotely) or after running (the remote command
  took effect, but the caller never hears back). After running, the command runs
  to its end in its own session even if the caller kills SSH, as on a real host;
  `FakeHpc.wait_for_hung_command()` waits for that and returns its exit status.
- `FakeHpc.drop_ssh(match)` runs the command, then exits with status 255 as if the
  connection dropped.
- `FakeHpc.hold_jobs(state, reason)` makes `sbatch` record `state` (for example
  `PENDING`, `RUNNING`, or `TIMEOUT`) instead of running the batch script, and
  `squeue` report `reason` (for example `Priority` or `MaxGRESPerAccount`).
  `FakeHpc.set_job_state` then moves a held job on.
- `FakeHpc.scancel_keeps_final_states()` makes `scancel` refuse a finished job, as
  Slurm does, instead of recording it cancelled.
"""

import atexit
import contextlib
import copy
import functools
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import weakref
from collections.abc import Generator
from pathlib import Path
from unittest import mock

REPOSITORY = Path(__file__).resolve().parent.parent


def build_worker_bundle(
    directory: Path, *, marker: str | None = None, distribution: str = "nest"
) -> Path:
    """
    Builds a worker bundle from this checkout for the fake cluster.

    Its `site/` holds a copy of the installed `nest` package and its metadata; the fake runtime image's interpreter (the
    test interpreter) supplies the dependencies. `marker` adds a file, which gives the
    bundle another ID, as a new Nest version would. `distribution` names the
    package's metadata: `cerulean-nest` as after the PyPI rename (#370).

    Returns:
        `Path`: `directory`, sealed (see `nest.worker_bundle.seal`).
    """
    import platform

    import nest
    from nest.worker_bundle import SCRIPTS, seal

    (directory / "scripts").mkdir(parents=True)
    for name in SCRIPTS:
        shutil.copy2(REPOSITORY / "scripts" / name, directory / "scripts" / name)
    # The installed package: `src/nest` in a checkout, site-packages in the image.
    shutil.copytree(
        Path(nest.__file__).parent,
        directory / "site" / "nest",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    # Its metadata, as the wheel install in scripts/build-worker-bundle.sh leaves it
    # beside the package (#395).
    from importlib import metadata

    installed = metadata.distribution("cerulean-nest")
    info = directory / "site" / f"{distribution.replace('-', '_')}-{installed.version}.dist-info"
    info.mkdir()
    text = installed.read_text("METADATA") or ""
    text = re.sub(r"(?m)^Name: .*$", f"Name: {distribution}", text, count=1)
    (info / "METADATA").write_text(text, encoding="utf-8")
    if marker is not None:
        (directory / "site" / "marker.txt").write_text(marker)
    seal(directory, machine=platform.machine(), python=sys.implementation.cache_tag)
    return directory


def nest_git_lock(
    *, without: tuple[str, ...] = (), extra: str = "", distribution: str = "nest"
) -> str:
    """
    A uv.lock as the Main quickstart makes it (#375): `nest` from Git, its locked
    runtime dependencies (the test interpreter's, transitively) and `six` from PyPI,
    for the project `demo`. `without` leaves packages out, as a lock made for an
    older `nest` would; `extra` is appended. `distribution` names Nest's package:
    `cerulean-nest` after its PyPI rename.
    """
    from importlib import metadata

    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    from nest.worker import NEST_DISTRIBUTIONS

    # The installed Nest's dependencies, under whichever name it is installed (#370).
    installed = []
    for name in NEST_DISTRIBUTIONS:
        try:
            installed.append(canonicalize_name(metadata.distribution(name).metadata["Name"]))
        except metadata.PackageNotFoundError:
            continue
    done: set[tuple[str, str]] = set()
    pending = [(installed[0], "")]
    while pending:
        item = pending.pop()
        if item in done:
            continue
        done.add(item)
        for line in metadata.distribution(item[0]).requires or ():
            requirement = Requirement(line)
            if requirement.marker and not requirement.marker.evaluate({"extra": item[1]}):
                continue
            dependency = canonicalize_name(requirement.name)
            pending += [(dependency, e) for e in ("", *requirement.extras)]
    names = {name for name, _ in done} - {*NEST_DISTRIBUTIONS, *without}
    lock = 'version = 1\nrequires-python = ">=3.14"\n\n'
    lock += '[[package]]\nname = "demo"\nversion = "0"\nsource = { virtual = "." }\n\n'
    lock += (
        f'[[package]]\nname = "{distribution}"\nversion = "0.1.0a5"\nsource = {{ git = '
        '"https://github.com/cerulean-works/nest?rev=main#c9e1b0e4f2a1d3c5b7e9f0a2c4d6e8f1a3b5c7d9" }\n'
    )
    for name in sorted(names | {"six"}):
        lock += (
            f'\n[[package]]\nname = "{name}"\nversion = "0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
        )
    return lock + extra


_COMMON = """\
import json, os, sys, time
from pathlib import Path

STATE = Path(os.environ["FAKE_HPC_STATE"])


def log(tool, **fields):
    with open(STATE / "calls.jsonl", "a") as f:
        f.write(json.dumps({"tool": tool, **fields}) + "\\n")


def job_flag(args):
    for arg in args:
        if arg.startswith("--jobs="):
            return arg.split("=", 1)[1]
    sys.exit("missing --jobs")


def state_file(job_id):
    return STATE / f"job-{job_id}.state"


def meta(job_id):
    path = STATE / f"job-{job_id}.json"
    return json.loads(path.read_text()) if path.exists() else {}
"""

_SHIMS = {
    # Two thirds of all the programs a run starts are this one, so it is the only one
    # without `_COMMON`: without a fault it imports nothing that a bare Python has not.
    "ssh": """
import os, sys
from _json import encode_basestring_ascii as quote

args = sys.argv[1:]
with open(os.environ["FAKE_HPC_STATE"] + "/calls.jsonl", "a") as f:
    f.write('{"tool": "ssh", "argv": [' + ", ".join(map(quote, args)) + "]}\\n")
options = []
while args and args[0] in ("-o", "-F", "-i", "-p", "-l"):
    options.append((args[0], args[1]))
    args = args[2:]
if len(args) != 2:
    sys.exit("fake ssh expects exactly one host and one command")
# The login user (`-l`), whose jobs sacct reports under `User`.
os.environ["FAKE_HPC_LOGIN_USER"] = dict(options).get("-l", os.environ.get("USER", "nest"))
host, command = args
if host != os.environ["FAKE_HPC_HOST"]:
    print(f"ssh: Could not resolve hostname {host}", file=sys.stderr)
    sys.exit(255)
fault = None
if os.path.exists(os.environ["FAKE_HPC_STATE"] + "/ssh-fault.json"):
    import json, subprocess, time
    from pathlib import Path

    STATE = Path(os.environ["FAKE_HPC_STATE"])
    fault = json.loads((STATE / "ssh-fault.json").read_text())
if fault and fault["match"] in command:
    with open(STATE / "calls.jsonl", "a") as f:
        record = {"tool": "ssh-fault", "mode": fault["mode"], "command": command}
        f.write(json.dumps(record) + "\\n")
    if fault["mode"] == "after":
        # A remote host runs the command to its end even when the SSH client is
        # killed: run it in its own session, with its output in files rather than the
        # client's pipes (which close when the client dies), then announce its exit
        # status on the FIFO `FakeHpc.wait_for_hung_command` reads. `1<>` opens the
        # FIFO read-write, so the write never waits for a reader. The `.running` file
        # lets `FakeHpc` kill a command a failed test left behind. The ready marker,
        # named after this SSH process, is written just before the command starts, so
        # the caller's timeout can only begin once it has.
        notify = (
            'run="$3/after-$$"; marker="$FAKE_SSH_READY"; unset FAKE_SSH_READY; '
            ': > "$run.running"; : > "$marker"; '
            'bash -c "$1" > "$run.out" 2> "$run.err"; status=$?; '
            'rm -f "$run.running"; echo $status 1<>"$2"'
        )
        remote = subprocess.Popen(
            ["bash", "-c", notify, "remote", command, str(STATE / "after-done"), str(STATE)],
            stdin=sys.stdin,
            start_new_session=True,
            env={**os.environ, "FAKE_SSH_READY": str(STATE / f"ssh-ready-{os.getpid()}")},
        )
        remote.wait()
        # While the client lives, it sees the output as before.
        for name, stream in (("out", sys.stdout), ("err", sys.stderr)):
            try:
                stream.buffer.write((STATE / f"after-{remote.pid}.{name}").read_bytes())
                stream.flush()
            except BrokenPipeError:
                pass
    elif fault["mode"] == "drop":
        (STATE / f"ssh-ready-{os.getpid()}").touch()
        subprocess.run(["bash", "-c", command], stdin=sys.stdin)
        sys.stdout.flush()
    if fault["mode"] == "drop":
        print(f"Connection to {host} closed by remote host.", file=sys.stderr)
        sys.exit(255)
    if fault["mode"] == "before":
        (STATE / f"ssh-ready-{os.getpid()}").touch()
    # The caller's SSH timeout kills this process.
    time.sleep(3600)
with open(os.environ["FAKE_HPC_STATE"] + "/ssh-ready-" + str(os.getpid()), "w"):
    pass
os.execvp("bash", ["bash", "-c", command])
""",
    "sbatch": """
import fcntl
import subprocess


def run(job_id, info):
    # Runs the spooled copy of the script, as Slurm runs the copy it took at
    # submission, never the file at the submitted path.
    options, spool = info["options"], info["spool"]
    # Command-line options override the script's #SBATCH defaults, as in Slurm.
    gpus = options.get("gpus-per-node")
    if gpus is None:
        for line in Path(spool).read_text().splitlines():
            if line.startswith("#SBATCH --gpus-per-node="):
                gpus = line.split("=", 1)[1].strip()
    if gpus:
        # A typed request (`<gres_type>:<n>`) allocates <n> GPUs of that type.
        gpus = gpus.rsplit(":", 1)[-1]
    env = {**os.environ, "SLURM_JOB_ID": str(job_id), "SLURM_SUBMIT_DIR": info["cwd"]}
    for name in ("SLURM_GPUS_ON_NODE", "SLURM_JOB_GPUS", "CUDA_VISIBLE_DEVICES"):
        env.pop(name, None)
    # The task layout Slurm exports to the batch step; srun's shim runs the ranks.
    nodes = int(options.get("nodes", "1"))
    env.update(
        SLURM_NNODES=str(nodes),
        SLURM_JOB_NODELIST=f"fake-node[1-{nodes}]" if nodes > 1 else "fake-node1",
    )
    if "ntasks-per-node" in options:
        per_node = int(options["ntasks-per-node"])
        env.update(SLURM_NTASKS_PER_NODE=str(per_node), SLURM_NTASKS=str(nodes * per_node))
    if "cpus-per-task" in options:
        env["SLURM_CPUS_PER_TASK"] = options["cpus-per-task"]
    if gpus and int(gpus) > 0:
        ids = ",".join(str(i) for i in range(int(gpus)))
        env.update(SLURM_GPUS_ON_NODE=gpus, SLURM_JOB_GPUS=ids, CUDA_VISIBLE_DEVICES=ids)
    override = STATE / "gpu-env.json"
    if override.exists():
        for name, value in json.loads(override.read_text()).items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
    state_file(job_id).write_text("RUNNING")
    with open(STATE / f"job-{job_id}.out", "w") as out:
        code = subprocess.run(
            ["bash", spool, *info["args"]],
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            cwd=info["cwd"],
        ).returncode
    state_file(job_id).write_text("COMPLETED" if code == 0 else f"FAILED")
    # Slurm's ExitCode: the batch script's status, or the signal that killed it.
    (STATE / f"job-{job_id}.exit").write_text(f"{code}:0" if code >= 0 else f"0:{-code}")
    # Slurm writes the job's output where `sbatch --output` names, else where the
    # script's #SBATCH --output does, from the submission directory.
    names = [info.get("options", {}).get("output")]
    if names[0] is None:
        names = [
            line.split("=", 1)[1].strip()
            for line in Path(spool).read_text().splitlines()
            if line.startswith("#SBATCH --output=")
        ]
    for name in names:
        name = name.replace("%j", str(job_id))
        (Path(info["cwd"]) / name).write_bytes((STATE / f"job-{job_id}.out").read_bytes())


args = sys.argv[1:]
if args and args[0].startswith("--fake-run="):
    # `FakeHpc.release_job`: a held job starts now.
    job_id = int(args[0].split("=", 1)[1])
    run(job_id, meta(job_id))
    sys.exit(0)
flags = []
while args and args[0].startswith("--"):
    flags.append(args.pop(0))
# Without a script argument, sbatch reads the batch script from stdin, as Slurm does.
script, script_args = (args[0], args[1:]) if args else (None, [])
# Concurrent sbatch calls must each get a distinct job ID, as from Slurm.
with open(STATE / "next-job-id", "a+") as counter:
    fcntl.flock(counter, fcntl.LOCK_EX)
    counter.seek(0)
    job_id = int(counter.read() or 1000)
    counter.seek(0)
    counter.truncate()
    counter.write(str(job_id + 1))
log(
    "sbatch",
    cwd=os.getcwd(),
    flags=flags,
    script=script,
    args=script_args,
    job_id=job_id,
    # Variables that would change what sbatch requests (SBATCH_EXCLUSIVE, ...).
    scheduler_env=sorted(k for k in os.environ if k.startswith(("SBATCH_", "SLURM_"))),
)
hold = STATE / "hold-state"
options = dict(flag[2:].split("=", 1) for flag in flags if "=" in flag)
hold_reason = STATE / "hold-reason"
spool = STATE / f"job-{job_id}.sbatch"
spool.write_bytes(Path(script).read_bytes() if script else sys.stdin.buffer.read())
info = {
    "partition": options.get("partition", ""),
    "account": options.get("account", ""),
    # Slurm's QoS: the requested one, else the association's default ("normal").
    "qos": options.get("qos", "normal"),
    "exclusive": "--exclusive" in flags,
    "reason": hold_reason.read_text() if hold_reason.exists() else "None",
    "gpus": options.get("gpus-per-node", "0"),
    # squeue's %o: the batch script's path.
    "command": os.path.abspath(script) if script else "",
    # sacct's SubmitLine: the command line, words joined by single spaces.
    "submit_line": " ".join(["sbatch", *flags, *([script] if script else []), *script_args]),
    "comment": options.get("comment", ""),
    "options": options,
    "args": script_args,
    "cwd": os.getcwd(),
    "spool": str(spool),
}
(STATE / f"job-{job_id}.json").write_text(json.dumps(info))
if hold.exists():
    state_file(job_id).write_text(hold.read_text())
elif script and Path(script).name.startswith("pending"):
    state_file(job_id).write_text("PENDING")
else:
    run(job_id, info)
print(f"{job_id};fake-cluster" if "--parsable" in flags else f"Submitted batch job {job_id}")
""",
    "squeue": """
log("squeue", argv=sys.argv[1:])
if not any(a.startswith("--jobs=") for a in sys.argv[1:]):
    if (STATE / "squeue-fails").exists():
        print("squeue: error: Unable to contact slurm controller", file=sys.stderr)
        sys.exit(1)
    # `squeue --user=U --format=%o`: the scripts of every queued or running job.
    assert any(a.startswith("--user=") for a in sys.argv[1:]), sys.argv
    assert "--format=%o" in sys.argv[1:], sys.argv
    for path in sorted(STATE.glob("job-*.state")):
        if path.read_text() in ("PENDING", "RUNNING", "CONFIGURING", "COMPLETING"):
            print(meta(path.name[4:-6]).get("command", ""))
    sys.exit(0)
if (STATE / "squeue-jobs-fails").exists():
    print("squeue: error: Unable to contact slurm controller", file=sys.stderr)
    sys.exit(1)
if (STATE / "squeue-jobs-silent").exists():
    # Failed without a word, as a wrapper or a killed command does.
    sys.exit(1)
named = job_flag(sys.argv[1:]).split(",")
fmt = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--format=")), "%T")
listed = 0
listed_all = 0
# FakeHpc.drop_queue_rows: jobs this answer leaves out whatever their state, while
# `squeue-jobs-error` is the error it prints after the rows.
lost_file = STATE / "squeue-rows-lost"
lost = set(lost_file.read_text().split()) if lost_file.exists() else frozenset()
error_file = STATE / "squeue-jobs-error"
for job_id in named:
    path = state_file(job_id)
    state = path.read_text() if path.exists() else None
    # Real Slurm forgets finished jobs after MinJobAge. With several jobs named it
    # lists those still active, leaves the others out and ends well; asked for one
    # job it no longer knows, it says so and ends with an error (below).
    listed_all += 1
    if state not in ("PENDING", "RUNNING", "CONFIGURING", "COMPLETING") or job_id in lost:
        continue
    listed += 1
    info = meta(job_id)
    reason = info.get("reason", "None") if state == "PENDING" else "None"
    fields = {
        "%i": job_id,
        "%T": state,
        "%r": reason,
        "%P": info.get("partition", ""),
        "%q": info.get("qos", "normal"),
        "%a": info.get("account", ""),
        # Allocated nodes once started; empty while pending, as in Slurm.
        "%N": "fake-node1" if state != "PENDING" else "",
    }
    print("|".join(fields[field] for field in fmt.split("|")))
if error_file.exists() and lost & set(named):
    # The rows were printed first, then the error FakeHpc.drop_queue_rows named.
    sys.stdout.flush()
    print(error_file.read_text(), file=sys.stderr)
    sys.exit(1)
if listed < listed_all and len(named) == 1:
    print("slurm_load_jobs error: Invalid job id specified", file=sys.stderr)
    sys.exit(1)
""",
    "sacct": """
log(
    "sacct",
    argv=sys.argv[1:],
    scheduler_env=sorted(
        k for k in os.environ if k.startswith(("SBATCH_", "SLURM_")) and k != "SLURM_TIME_FORMAT"
    ),
)
fmt = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--format=")), "State")
allocations_only = "-X" in sys.argv[1:]
if not any(a.startswith("--jobs=") for a in sys.argv[1:]):
    # A search by user and window (`--user=U --starttime=S --endtime=E`): every job
    # of U submitted in the window, including the records FakeHpc.add_accounting_record
    # wrote, in job ID order.
    import datetime
    if (STATE / "sacct-search-fails").exists():
        print("sacct: error: Problem talking to the database", file=sys.stderr)
        sys.exit(1)
    flags = dict(a[2:].split("=", 1) for a in sys.argv[1:] if a.startswith("--") and "=" in a)
    login = os.environ.get("FAKE_HPC_LOGIN_USER", os.environ.get("USER", "nest"))
    bounds = [
        datetime.datetime.fromisoformat(flags[name]).replace(tzinfo=datetime.UTC)
        for name in ("starttime", "endtime")
    ]
    rows = []
    for path in STATE.glob("job-*.json"):
        job_id = path.name[4:-5]
        if not job_id.isdigit() or (STATE / f"job-{job_id}.sacct-hidden").exists():
            continue
        info = json.loads(path.read_text())
        stamp = info.get("submit") or datetime.datetime.fromtimestamp(
            path.stat().st_mtime, datetime.UTC
        ).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")
        submitted = datetime.datetime.fromisoformat(stamp).replace(tzinfo=datetime.UTC)
        user = info.get("user", login)
        if user != flags["user"] or not bounds[0] <= submitted <= bounds[1]:
            continue
        state = state_file(job_id).read_text() if state_file(job_id).exists() else "COMPLETED"
        fields = {
            "JobIDRaw": job_id,
            "Submit": stamp,
            "Account": info.get("account", ""),
            "User": user,
            "State": state,
            "Comment": info.get("comment", ""),
            "SubmitLine": info.get("submit_line", ""),
        }
        rows.append((int(job_id), "|".join(fields[field] for field in fmt.split(","))))
    for _, row in sorted(rows):
        print(row)
    sys.exit(0)
if (STATE / "sacct-jobs-fails").exists():
    print("sacct: error: Problem talking to the database", file=sys.stderr)
    sys.exit(1)
for job_id in job_flag(sys.argv[1:]).split(","):
    path = state_file(job_id)
    # A job slurmdbd has not recorded yet (FakeHpc.hide_accounting) is absent.
    if not path.exists() or (STATE / f"job-{job_id}.sacct-hidden").exists():
        continue
    info = meta(job_id)
    state = path.read_text()
    exit_file = STATE / f"job-{job_id}.exit"
    final = state not in ("PENDING", "RUNNING", "CONFIGURING", "COMPLETING")
    import datetime
    meta_path = STATE / f"job-{job_id}.json"
    stamp = (meta_path if meta_path.exists() else path).stat().st_mtime
    submitted = datetime.datetime.fromtimestamp(stamp, datetime.UTC).replace(microsecond=0)
    started, ran = datetime.timedelta(seconds=5), datetime.timedelta(seconds=1)
    fields = {
        "JobID": job_id,
        "JobIDRaw": job_id,
        "State": state,
        "ExitCode": (
            exit_file.read_text() if exit_file.exists()
            else "0:0" if state == "COMPLETED" else "1:0"
        ),
        # In UTC, from when sbatch recorded the job, so the record falls in the
        # attempt's own submission window.
        "Submit": submitted.strftime("%Y-%m-%dT%H:%M:%S"),
        "Start": (submitted + started).strftime("%Y-%m-%dT%H:%M:%S")
        if state != "PENDING" else "Unknown",
        "End": (submitted + started + ran).strftime("%Y-%m-%dT%H:%M:%S")
        if final else "Unknown",
        "Elapsed": "00:00:01",
        "ElapsedRaw": "1",
        "Account": info.get("account", ""),
        "User": os.environ.get("FAKE_HPC_LOGIN_USER", os.environ.get("USER", "nest")),
        "NodeList": "fake-node1",
        "AllocTRES": f"cpu=1,gres/gpu={info.get('gpus', '0')},mem=1G,node=1",
        "TotalCPU": "00:00.500",
        "MaxRSS": "",
        "Partition": info.get("partition", ""),
        "QOS": info.get("qos", "normal"),
        "Cluster": "fake-cluster",
        "JobName": info.get("options", {}).get("job-name", ""),
    }
    if (STATE / "tres-from-request").exists():
        # FakeHpc.accounting_from_request: the whole allocation, summed over nodes.
        options = info.get("options", {})
        nodes = int(options.get("nodes", "1"))
        tasks = nodes * int(options.get("ntasks-per-node", "1"))
        gpus = int(str(info.get("gpus") or "0").rsplit(":", 1)[-1])
        fields["AllocTRES"] = (
            f"cpu={tasks * int(options.get('cpus-per-task', '1'))},"
            f"mem={options.get('mem', '1G')},node={nodes},gres/gpu={nodes * gpus}"
        )
    override = STATE / f"job-{job_id}.sacct.json"
    if override.exists():
        fields.update(json.loads(override.read_text()))
    def formatted(record):
        # sacct formats its times with SLURM_TIME_FORMAT; `%s` is epoch seconds.
        if os.environ.get("SLURM_TIME_FORMAT") == "%s":
            record = dict(record)
            for name in ("Submit", "Start", "End"):
                if record[name] != "Unknown":
                    record[name] = str(int(datetime.datetime.strptime(
                        record[name], "%Y-%m-%dT%H:%M:%S"
                    ).replace(tzinfo=datetime.UTC).timestamp()))
        return "|".join(record[field] for field in fmt.split(","))
    requeued = STATE / f"job-{job_id}.requeued"
    # Real sacct lists a requeued job's earlier runs only with -D/--duplicates. In
    # FakeHpc.accounting_from_request mode the shim does the same; otherwise it lists
    # them always, as earlier tests expect.
    realistic = (STATE / "tres-from-request").exists()
    duplicates = "-D" in sys.argv[1:] or "--duplicates" in sys.argv[1:]
    if requeued.exists() and (duplicates or not realistic):
        # An earlier run Slurm requeued (FakeHpc.requeue): its own record, ended
        # when the final run's Submit was set.
        earlier_state, seconds = requeued.read_text().split()
        ran_for = datetime.timedelta(seconds=int(seconds))
        earlier = {
            **fields,
            "State": earlier_state,
            "ExitCode": "0:0",
            "Start": (submitted + started).strftime("%Y-%m-%dT%H:%M:%S"),
            "End": (submitted + ran_for).strftime("%Y-%m-%dT%H:%M:%S"),
            "NodeList": "fake-node2",
        }
        print(formatted(earlier))
        resubmitted = submitted + ran_for
        fields["Submit"] = resubmitted.strftime("%Y-%m-%dT%H:%M:%S")
        fields["Start"] = (resubmitted + started).strftime("%Y-%m-%dT%H:%M:%S")
        if final:
            fields["End"] = (resubmitted + started + ran).strftime("%Y-%m-%dT%H:%M:%S")
    print(formatted(fields))
    if not allocations_only:
        step = {**fields, "JobID": f"{job_id}.batch", "JobIDRaw": f"{job_id}.batch",
                "MaxRSS": "2048K", "AllocTRES": "cpu=1,mem=1G,node=1"}
        print(formatted(step))
""",
    "scancel": """
job_id = sys.argv[1]
log("scancel", job_id=job_id)
path = state_file(job_id)
if not path.exists():
    print(f"scancel: error: Invalid job id {job_id}", file=sys.stderr)
    sys.exit(1)
if (STATE / "scancel-keeps-final").exists() and path.read_text() not in (
    "PENDING", "RUNNING", "CONFIGURING", "COMPLETING"
):
    print(
        f"scancel: error: Kill job error on job id {job_id}: "
        "Job/step already completing or completed",
        file=sys.stderr,
    )
    sys.exit(1)
path.write_text("CANCELLED by 0")
""",
    "srun": """
import subprocess

# Runs every task of the job's layout locally and at once, as srun runs one per
# allocated slot, with the per-task variables Slurm sets.
args = sys.argv[1:]
flags = []
while args and args[0].startswith("--"):
    flags.append(args.pop(0))
log("srun", flags=flags, argv=args)
if flags == ["--version"] and not args:
    # `srun --version` prints Slurm's version and runs nothing.
    version = STATE / "srun-version.txt"
    print(version.read_text() if version.exists() else "slurm 25.11.1")
    sys.exit(0)
nodes = int(os.environ["SLURM_NNODES"])
per_node = int(os.environ["SLURM_NTASKS_PER_NODE"])
for flag in flags:
    if flag.startswith("--ntasks-per-node="):
        per_node = int(flag.split("=", 1)[1])
kill = STATE / "srun-kill-rank"
fail_rank = kill.read_text() if kill.exists() else None
world = nodes * per_node
processes = [None] * world
running = {}


def start(rank, command):
    env = {
        **os.environ,
        "SLURM_PROCID": str(rank),
        "SLURM_LOCALID": str(rank % per_node),
        "SLURM_NODEID": str(rank // per_node),
        "SLURMD_NODENAME": f"fake-node{rank // per_node + 1}",
    }
    # Each task in its own process group, so killing it reaches everything it started.
    processes[rank] = subprocess.Popen(command, env=env, start_new_session=True)
    running[processes[rank].pid] = rank


def terminate(signum, frame):
    # Like srun, which ends the step's tasks when it is signalled (for example by
    # `timeout`): each task runs in its own process group, so signal each group.
    for rank in list(running.values()):
        try:
            os.killpg(processes[rank].pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    log("srun-terminated", signal=signum)
    os._exit(128 + signum)


import signal
signal.signal(signal.SIGTERM, terminate)
for rank in range(world):
    if str(rank) != fail_rank:
        start(rank, args)
# --kill-on-bad-exit=1: the first task to exit non-zero gets the others killed, and
# srun exits with that task's status.
kill_on_bad_exit = "--kill-on-bad-exit=1" in flags
codes = [None] * world
killed = []
first_bad = 0
while running or (fail_rank is not None and codes[int(fail_rank)] is None):
    if not running:
        # The injected rank dies (as if killed out of memory) without reporting, once
        # the others have ended, so which ranks are lost does not depend on timing.
        start(int(fail_rank), ["bash", "-c", "exit 137"])
    pid, status = os.wait()
    rank = running.pop(pid, None)
    if rank is None:
        continue
    codes[rank] = processes[rank].returncode = os.waitstatus_to_exitcode(status)
    if codes[rank] != 0 and not first_bad:
        first_bad = codes[rank] if codes[rank] > 0 else 128 - codes[rank]
        if kill_on_bad_exit:
            import signal
            for other in running.values():
                killed.append(other)
                try:
                    os.killpg(processes[other].pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
log("srun-exit", codes=codes, killed=sorted(killed))
sys.exit(first_bad)
""",
    "scontrol": """
args = sys.argv[1:]
log("scontrol", argv=args)
if args[:2] == ["show", "hostnames"]:
    import re
    match = re.fullmatch(r"(.*)\\[(\\d+)-(\\d+)\\]", args[2])
    if match:
        for i in range(int(match.group(2)), int(match.group(3)) + 1):
            print(f"{match.group(1)}{i}")
    else:
        print("\\n".join(args[2].split(",")))
    sys.exit(0)
if args == ["show", "partition", "--oneliner"]:
    path = STATE / "scontrol-partitions.txt"
    if not path.exists():
        sys.exit("slurm_load_partitions error: Unable to contact slurm controller")
    print(path.read_text(), end="")
    sys.exit(0)
if args[:3] != ["show", "job", "--oneliner"]:
    sys.exit("fake scontrol supports only show job --oneliner")
job_id = args[3]
path = state_file(job_id)
if not path.exists():
    print("slurm_load_jobs error: Invalid job id specified", file=sys.stderr)
    sys.exit(1)
info = meta(job_id)
print(
    f"JobId={job_id} JobState={path.read_text()} Reason={info.get('reason')} "
    f"Partition={info.get('partition')} Account={info.get('account')} "
    f"ReqTRES=cpu=1,node=1,gres/gpu={info.get('gpus')}"
)
""",
    "sinfo": """
args = sys.argv[1:]
log("sinfo", argv=args)
path = STATE / "sinfo.txt"
if not path.exists():
    sys.exit("slurm_load_partitions: Unable to contact slurm controller")
print(path.read_text(), end="")
""",
    "apptainer": """
# Also installed as `singularity` (SingularityCE 4): the tool logs under its own name.
tool = Path(sys.argv[0]).name
singularity = tool == "singularity"
args = sys.argv[1:]
if args == ["--version"]:
    version = STATE / f"{tool}-version.txt"
    default = "singularity-ce version 4.6.0-noble" if singularity else "apptainer version 1.4.5"
    print(version.read_text() if version.exists() else default)
    log(tool, argv=args)
    sys.exit(0)
if args.pop(0) != "exec":
    sys.exit(f"fake {tool} supports only exec and --version")
clean, nv, extra_env, binds, home, pwd = False, False, {}, [], None, None
no_oci = False
while args[0].startswith("--"):
    flag = args.pop(0)
    if flag == "--no-oci" and singularity:
        no_oci = True
    elif flag == "--cleanenv":
        clean = True
    elif flag == "--nv":
        nv = True
    elif flag == "--home":
        home = args.pop(0)
    elif flag == "--no-home":
        home = ""
    elif flag == "--pwd":
        pwd = args.pop(0)
    elif flag == "--env":
        # As the real `--env`, a `StringToString` flag of `pflag`, reads one word by
        # the number of `=` in it: one makes the whole word one pair, commas included;
        # two or more make it one comma-separated line of pairs; a pair without `=` is
        # refused.
        word = args.pop(0)
        import csv

        listed = [word] if word.count("=") == 1 else next(csv.reader([word]), [])
        pairs = [pair.split("=", 1) for pair in listed]
        if not pairs or any(len(pair) != 2 for pair in pairs):
            sys.exit(f'invalid argument "{word}" for "--env" flag: must be in KEY=VALUE form')
        for key, value in pairs:
            extra_env[key] = value
    elif flag == "--bind":
        # `--bind <path>` mounts a path at the same path; `<path>:<target>` elsewhere.
        source, _, target = args.pop(0).partition(":")
        binds.append((source, target or source))
    else:
        sys.exit(f"unsupported {tool} flag {flag}")
image, command = args[0], args[1:]
# What a site's wrapper or an image link repointed after the job's own check made the
# program start: `FakeHpc.container_starts` and `FakeHpc.container_replaces`.
import fcntl

settings = STATE / "container-start.json"
# Each start counts, under a lock, so ranks that start together each see their own.
with open(STATE / "container-start.lock", "w") as lock_file:
    fcntl.flock(lock_file, fcntl.LOCK_EX)
    start = json.loads(settings.read_text()) if settings.exists() else {}
    number = start.get("starts", 0) + 1
    start["starts"] = number
    settings.write_text(json.dumps(start))
if number >= start.get("replace_from", 1):
    for path, data in start.get("replace", []):
        Path(path).write_text(data)
image = start.get("image", image)
if not Path(image).is_file():
    sys.exit(f"image not found: {image}")
# Host variables each program reads, from its documentation (see test_container_executable):
# Apptainer honors APPTAINER_* and, when unset, the legacy SINGULARITY_* and
# SINGULARITYENV_*; SingularityCE reads only the SINGULARITY prefixes.
prefixes = ("SINGULARITY",) if singularity else ("APPTAINER", "SINGULARITY")
host_flag = lambda name: next(  # noqa: E731
    (os.environ[p + "_" + name] for p in prefixes if os.environ.get(p + "_" + name)), ""
)
if host_flag("NV").lower() in ("1", "true", "yes"):
    nv = True
if singularity:
    oci = host_flag("OCI").lower() in ("1", "true", "yes")
    if oci and no_oci:
        sys.exit("FATAL:   --oci and --no-oci cannot be used together")
    if oci and host_flag("NO_COMPAT").lower() in ("1", "true", "yes") and ":" not in (home or ""):
        # SingularityCE's OCI mode with --no-compat binds the host home for a one-path --home.
        sys.exit("fake singularity: OCI mode would mount the host home directory")
if home is None:
    # Apptainer's default, `mount home = yes`, would mount the host home directory.
    sys.exit("fake apptainer: refusing to mount the host home directory")
if home and not Path(home.split(":", 1)[0]).is_dir():
    sys.exit(f"home directory not found: {home}")


def outside(value):
    for source, target in binds:
        value = value.replace(target, source)
    return value


command = [outside(part) for part in command]
log(tool, argv=sys.argv[1:], image=image, env=extra_env, clean=clean, nv=nv, home=home, pwd=pwd)
extra_env = {key: outside(value) for key, value in extra_env.items()}
keep = ("PATH", "HOME", "TMPDIR") + tuple(k for k in os.environ if k.startswith("FAKE_HPC_"))
env = {k: v for k, v in os.environ.items() if k in keep} if clean else dict(os.environ)
# <PREFIX>ENV_<NAME> reaches the container as <NAME>, --cleanenv or not; the first
# prefix wins, and --env wins over both. HOME can never be set this way.
for prefix in reversed(prefixes):
    for key, value in os.environ.items():
        if key.startswith(prefix + "ENV_") and key[len(prefix) + 4 :] not in ("", "HOME"):
            env[key[len(prefix) + 4 :]] = value
env.update(extra_env)
if home:
    # Like Apptainer, which mounts the home directory and sets HOME to it.
    env["HOME"] = outside(home.split(":", 1)[-1])
# Like the runtime, which tells the process it starts which image file it opened: the
# absolute, link-resolved path, as the container sees it.
env[("SINGULARITY" if singularity else "APPTAINER") + "_CONTAINER"] = outside(
    os.path.realpath(image)
)
if pwd:
    os.chdir(outside(pwd))
driver = STATE / "nvidia-driver.json"
driver = json.loads(driver.read_text()) if driver.exists() else {}
if nv and driver.get("present", True):
    # Like Apptainer, which binds the host driver libraries and adds them to the path.
    libs = os.environ["FAKE_HPC_NVIDIA_LIBS"]
    env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [libs, env.get("LD_LIBRARY_PATH")]))
    for key in ("init_error", "device_count"):
        if key in driver:
            env[f"FAKE_CUDA_{key.upper()}"] = str(driver[key])
# The node's network as the container sees it: a fake root for the interconnect
# preflight, and the fake verbs library when the image has one.
env["NEST_INTERCONNECT_ROOT"] = str(STATE / "fabric")
verbs = STATE / "fabric-verbs.json"
if verbs.exists():
    verbs = json.loads(verbs.read_text())
    libs = os.environ["FAKE_HPC_RDMA_LIBS"]
    env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [libs, env.get("LD_LIBRARY_PATH")]))
    env["FAKE_IBV_DEVICES"] = ",".join(verbs["devices"])
    if verbs.get("hang"):
        env["FAKE_IBV_HANG"] = "1"
if "nest.interconnect summarize" in " ".join(command):
    if (STATE / "fabric-summary-hangs").exists():
        import time
        time.sleep(600)
    if (STATE / "fabric-summary-fails").exists():
        sys.exit(f"fake {tool}: interconnect summary failed")
os.execvpe(command[0], command, env)
""",
    "nvidia-smi": """
args = sys.argv[1:]
log("nvidia-smi", argv=args)
config_path = STATE / "gpu.json"
gpu = json.loads(config_path.read_text()) if config_path.exists() else {}
if not gpu.get("nvidia_smi", True):
    print("NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.", file=sys.stderr)
    sys.exit(9)
# Like the real nvidia-smi (NVML), list the whole node, never filtered by
# CUDA_VISIBLE_DEVICES. The node's GPU count is configured independently.
node_gpus = int(gpu.get("gpu_count", 1))
model = gpu.get("model", "NVIDIA H100 80GB HBM3")
driver_version = gpu.get("driver", "570.86.15")
cuda = gpu.get("cuda", "13.2")
def per_gpu(name):
    raw = gpu.get(name, 0)
    if isinstance(raw, list):
        return lambda index: raw[index] if index < len(raw) else 0
    return lambda index: raw
if args[:1] == ["--query-gpu=index,name,uuid,driver_version,memory.total"]:
    for index in range(node_gpus):
        print(f"{index}, {model}, GPU-00000000-0000-0000-0000-{index:012d}, {driver_version}, 81559")
    sys.exit(0)
if args[:1] == ["--query-gpu=index,mig.mode.current"]:
    query = gpu.get("mig_query", "ok")
    if query == "fail":
        print("NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.", file=sys.stderr)
        sys.exit(9)
    if query == "empty":
        sys.exit(0)
    mode = "Enabled" if gpu.get("mig_mode") else "Disabled"
    for index in range(node_gpus):
        print(f"{index}, {mode}")
    sys.exit(0)
if args[:1] == ["--query-gpu=index,ecc.errors.uncorrected.volatile.total,ecc.errors.corrected.volatile.total"]:
    uncorrected = per_gpu("ecc_uncorrected")
    corrected = per_gpu("ecc_corrected")
    for index in range(node_gpus):
        print(f"{index}, {uncorrected(index)}, {corrected(index)}")
    sys.exit(0)
if args == ["nvlink", "-s"]:
    links = int(gpu.get("nvlink_links", 1))
    raw_active = gpu.get("nvlink_active", links)
    if isinstance(raw_active, list):
        active_for = lambda index: raw_active[index] if index < len(raw_active) else 0
    else:
        active_for = lambda index: int(raw_active)
    for index in range(node_gpus):
        active = active_for(index)
        print(f"GPU {index}: {model}")
        for link in range(links):
            speed = "25.781 GB/s" if link < active else "inactive"
            print(f"\\tLink {link}: {speed}")
    sys.exit(0)
if args == ["topo", "-m"]:
    print("        GPU0")
    print("GPU0     X")
    sys.exit(0)
if not args:
    print("+-----------------------------------------------------------------------------+")
    print(f"| NVIDIA-SMI {driver_version}    Driver Version: {driver_version}    CUDA Version: {cuda} |")
    print("+-----------------------------------------------------------------------------+")
    sys.exit(0)
sys.exit(f"fake nvidia-smi: unsupported arguments {args}")
""",
    "dmesg": """
args = sys.argv[1:]
log("dmesg", argv=args)
config_path = STATE / "gpu.json"
gpu = json.loads(config_path.read_text()) if config_path.exists() else {}
if not gpu.get("dmesg", True):
    print("dmesg: read kernel buffer failed: Operation not permitted", file=sys.stderr)
    sys.exit(1)
xid_lines = gpu.get("xid_lines")
if xid_lines is not None:
    for line in xid_lines:
        print(line)
else:
    for code in gpu.get("xid_codes", []):
        print(f"[12345.678901] NVRM: Xid (PCI:0000:01:00): {code}, fake XID")
""",
    "uv": """
import subprocess

args = sys.argv[1:]
ENV_KEYS = (
    "HOME",
    "UV_CACHE_DIR",
    "UV_LINK_MODE",
    "UV_PYTHON_INSTALL_DIR",
    "UV_PYTHON_PREFERENCE",
    "UV_PYTHON_DOWNLOADS",
    "UV_OFFLINE",
    "SSH_AUTH_SOCK",
)
env = {k: v for k, v in os.environ.items() if k in ENV_KEYS or k.startswith("GIT_")}
log("uv", argv=args, cwd=os.getcwd(), env=env)
if args[0] not in ("export", "pip") and "--frozen" not in args:
    sys.exit("Nest must always use a frozen lock")
if args[0] == "export" or args[:2] == ["pip", "compile"]:
    # What the benchmark harness asks when it plans: the frozen lock as one
    # requirement per line, then that export read for a target platform and
    # Python version, where each marker is evaluated (`packaging` is the test
    # interpreter's). As uv does, the export fails where the project is not.
    import json as json_module
    import re

    if not Path("pyproject.toml").is_file() or not Path("uv.lock").is_file():
        sys.exit("error: No `pyproject.toml` found in current directory or any parent directory")
    blocks = Path("uv.lock").read_text().split("[[package]]")[1:]
    requirements = []
    for block in blocks:
        name = re.search(r'^name = "([^"]+)"', block, re.M)
        if not name or re.search(r"^source = [{] (virtual|editable) = ", block, re.M):
            continue
        version = re.search(r'^version = "([^"]+)"', block, re.M)
        marker = re.search(
            '[{] name = "' + re.escape(name.group(1)) + r'", marker = "(.*)" }', "\\n".join(blocks)
        )
        line = f"{name.group(1)}=={version.group(1)}"
        if marker:
            line += " ; " + json_module.loads('"' + marker.group(1) + '"')
        requirements.append(line)
    if args[0] == "export":
        sys.stdout.write("".join(line + "\\n" for line in requirements))
        sys.exit(0)
    name = args[args.index("--python-platform") + 1]
    python = args[args.index("--python-version") + 1]
    family = (
        "windows" if "windows" in name else ("darwin" if "macos" in name or "darwin" in name else "linux")
    )
    from packaging.markers import Marker

    target = {
        "sys_platform": {"windows": "win32", "darwin": "darwin", "linux": "linux"}[family],
        "os_name": "nt" if family == "windows" else "posix",
        "platform_system": {"windows": "Windows", "darwin": "Darwin", "linux": "Linux"}[family],
        "platform_machine": name.split("-")[0],
        "platform_python_implementation": "CPython",
        "implementation_name": "cpython",
        "python_version": ".".join(python.split(".")[:2]),
        "python_full_version": python if python.count(".") >= 2 else python + ".0",
    }
    sys.stdout.write(
        "".join(
            pin + "\\n"
            for pin, _, marker in (line.partition(" ; ") for line in sys.stdin.read().splitlines())
            if not marker or Marker(marker).evaluate(target)
        )
    )
    sys.exit(0)
if args[0] == "run":
    python = args.index("python")
    if "--project" in args:
        # `uv run --project <dir>` runs in the project's environment, `<dir>/.venv` unless
        # `UV_PROJECT_ENVIRONMENT` names another one, as uv picks it.
        target = os.environ.get("UV_PROJECT_ENVIRONMENT")
        target = target or os.path.join(args[args.index("--project") + 1], ".venv")
        interpreter = os.path.join(target, "bin", "python")
        if not Path(interpreter).is_file():
            # Like uv, which with a missing environment makes one and, without a sync,
            # installs nothing into it: an empty environment, not a refusal. The ranks of
            # a step start together and each finds none: one makes it under a lock, and
            # the others then find it made.
            with open(STATE / "uv-environment.lock", "w") as lock_file:
                import fcntl

                fcntl.flock(lock_file, fcntl.LOCK_EX)
                if not Path(interpreter).is_file():
                    subprocess.run(
                        [os.environ["FAKE_HPC_PYTHON"], "-m", "venv", "--without-pip", target],
                        check=True,
                    )
        os.execv(interpreter, [interpreter, *args[python + 1:]])
    os.execv(os.environ["FAKE_HPC_PYTHON"], [os.environ["FAKE_HPC_PYTHON"], *args[python + 1:]])
if args[0] == "sync":
    for name in ("pyproject.toml", "uv.lock"):
        if not Path(name).is_file():
            sys.exit(f"missing {name}")
    import re

    # Like uv, clone each Git package it installs with git, and fail without one.
    skipped = {args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--no-install-package"}
    locked = {}
    for block in Path("uv.lock").read_text().split("[[package]]")[1:]:
        name = re.search(r'^name = "([^"]+)"', block, re.M)
        if name:
            locked[name.group(1)] = re.search(r"^source = \\{ git = ", block, re.M) is not None
    if any(git for name, git in locked.items() if name not in skipped):
        if subprocess.run(["git", "--version"], capture_output=True).returncode != 0:
            sys.exit("error: Git executable not found. Ensure that Git is installed and available.")
    # Like uv with UV_OFFLINE=1: only what the cache holds, never a download.
    cached = Path(os.environ["UV_CACHE_DIR"]) / "fake_package.py"
    if os.environ.get("UV_OFFLINE") == "1" and not cached.exists():
        sys.exit(
            "error: Network connectivity is disabled, but the requested data wasn't found "
            "in the cache"
        )
    target = os.environ["UV_PROJECT_ENVIRONMENT"]
    subprocess.run(
        [os.environ["FAKE_HPC_PYTHON"], "-m", "venv", "--without-pip", target], check=True
    )
    # Each locked package uv would install, if the test interpreter has it: its
    # files, linked into the venv. A package the lock lacks is not there.
    from importlib import metadata
    [site] = Path(target).glob("lib/python*/site-packages")
    for name in sorted(set(locked) - skipped):
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        for top in sorted({f.parts[0] for f in dist.files or () if f.parts[0] != ".."}):
            source = Path(dist.locate_file(top))
            if source.exists() and not (site / top).exists() and not top.endswith(".pth"):
                (site / top).symlink_to(source)
    # One installed file, put in the venv from the cache as the link mode says.
    cached = Path(os.environ["UV_CACHE_DIR"]) / "fake_package.py"
    if not cached.exists():
        cached.parent.mkdir(parents=True, exist_ok=True)
        # Large enough to show in the size line, which counts in tenths of a MiB.
        cached.write_text("VALUE = 1\\n" + "#" * (1 << 20))
    installed = Path(target) / "lib" / cached.name
    if os.environ["UV_LINK_MODE"] == "hardlink":
        os.link(cached, installed)
    else:
        installed.write_bytes(cached.read_bytes())
    sys.exit(0)
sys.exit(f"unsupported uv command {args[0]}")
""",
    "flock": """
import fcntl
# `flock -x FD`, `flock -s FD` and `flock -u FD` act on the descriptor inherited from
# the calling shell, as util-linux flock(1) does: the lock stays held after this
# process exits, until the shell unlocks or closes the descriptor.
# `-w SECONDS` gives up with status 1 after that long, as flock(1) does.
args = sys.argv[1:]
modes = {"-x": fcntl.LOCK_EX, "-s": fcntl.LOCK_SH, "-u": fcntl.LOCK_UN}
wait = None
if len(args) == 4 and args[1] == "-w":
    wait = float(args[2])
    args = [args[0], args[3]]
if len(args) != 2 or args[0] not in modes or not args[1].isdigit():
    sys.exit(f"fake flock supports only -x, -s and -u [-w N] with an FD, got {sys.argv[1:]}")
log("flock", mode=args[0], wait=wait)
if wait is None:
    fcntl.flock(int(args[1]), modes[args[0]])
else:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(int(args[1]), modes[args[0]] | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() > deadline:
                sys.exit(1)
            time.sleep(0.05)
""",
}


_FAKE_LIBCUDA = r"""
#include <stdlib.h>
#include <string.h>

static int env_int(const char *name, int fallback) {
    const char *value = getenv(name);
    return value && *value ? atoi(value) : fallback;
}

int cuInit(unsigned int flags) { (void)flags; return env_int("FAKE_CUDA_INIT_ERROR", 0); }

int cuDriverGetVersion(int *version) { *version = 13020; return 0; }

int cuDeviceGetCount(int *count) {
    const char *visible = getenv("CUDA_VISIBLE_DEVICES");
    int devices = 0;
    if (visible && *visible) {
        devices = 1;
        for (const char *c = visible; *c; c++) devices += *c == ',';
    }
    *count = env_int("FAKE_CUDA_DEVICE_COUNT", devices);
    return 0;
}

int cuGetErrorName(int code, const char **name) {
    *name = code == 100 ? "CUDA_ERROR_NO_DEVICE" : code == 999 ? "CUDA_ERROR_UNKNOWN" : 0;
    return *name ? 0 : 1;
}
"""


_FAKE_LIBIBVERBS = r"""
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

struct device { char name[64]; };
static struct device devices[16];
static struct device *list[17];

struct device **ibv_get_device_list(int *count) {
    const char *names = getenv("FAKE_IBV_DEVICES");
    char buffer[1024];
    int n = 0;
    if (getenv("FAKE_IBV_HANG")) sleep(3600);
    if (names && *names) {
        strncpy(buffer, names, sizeof buffer - 1);
        buffer[sizeof buffer - 1] = 0;
        for (char *name = strtok(buffer, ","); name && n < 16; name = strtok(NULL, ",")) {
            strncpy(devices[n].name, name, sizeof devices[n].name - 1);
            list[n] = &devices[n];
            n++;
        }
    }
    list[n] = NULL;
    *count = n;
    return list;
}

const char *ibv_get_device_name(struct device *device) { return device->name; }

void ibv_free_device_list(struct device **devices) { (void)devices; }
"""


def _compile(directory: Path, name: str, source_text: str, purpose: str) -> Path:
    import subprocess

    directory.mkdir(parents=True, exist_ok=True)
    source = directory / f"{name}.c"
    source.write_text(source_text)
    compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if compiler is None:
        raise RuntimeError(f"FakeHpc needs a C compiler (cc) to build its {purpose}")
    library = directory / f"{name}.so.1"
    subprocess.run([compiler, "-shared", "-fPIC", "-o", str(library), str(source)], check=True)
    return library


@functools.cache
def _shared() -> Path:
    """This process's folder of files every fake cluster copies, removed when it exits."""
    folder = tempfile.TemporaryDirectory(prefix="fake-hpc-")
    atexit.register(folder.cleanup)
    return Path(folder.name)


@functools.cache
def _shared_bundle() -> Path:
    return build_worker_bundle(_shared() / "bundle")


def _compile_once(directory: Path, name: str, source_text: str, purpose: str) -> Path:
    """`_compile`, run once per process for the same source; `directory` gets its own copy."""
    digest = hashlib.sha256(source_text.encode()).hexdigest()
    built = _shared() / f"{name}-{digest[:16]}"
    if not (built / f"{name}.so.1").exists():
        _compile(built, name, source_text, purpose)
    shutil.copytree(built, directory, dirs_exist_ok=True)
    return directory / f"{name}.so.1"


def build_fake_libcuda(directory: Path) -> Path:
    """Compiles the fake NVIDIA driver library into `directory`/`libcuda.so.1`."""
    return _compile_once(directory, "libcuda", _FAKE_LIBCUDA, "fake NVIDIA driver")


def build_fake_libibverbs(directory: Path) -> Path:
    """Compiles a fake `libibverbs.so.1` listing `FAKE_IBV_DEVICES` into `directory`."""
    return _compile_once(directory, "libibverbs", _FAKE_LIBIBVERBS, "fake verbs library")


def _runs_hung_command(pid: int, state: Path) -> bool:
    """Whether `pid` is still the shell that the fake ssh of `state` started for a command."""
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]
        leads = os.getpgid(pid) == os.getsid(pid) == pid != os.getpgrp()
    except OSError:
        return False
    # bash -c SCRIPT remote COMMAND FIFO STATE
    return leads and len(command) == 7 and command[-1] == os.fsencode(state)


def _kill_hung_commands(state: Path) -> None:
    """Kills the sessions of `hang_ssh(after=True)` commands that are still running.

    A `.running` file can outlive its command, and its PID be another process's by now:
    only a process that is provably the command's own shell gets a signal."""
    for marker in state.glob("after-*.running"):
        try:
            pid = int(marker.name.split("-")[1].split(".")[0])
            if _runs_hung_command(pid, state):
                os.killpg(pid, signal.SIGKILL)
        except ValueError, ProcessLookupError, PermissionError:
            pass


def _is_fake_ssh(process: subprocess.Popen, state: Path) -> bool:
    """Whether `process` runs the fake `ssh` shim of the fake cluster at `state`."""
    args = process.args
    if not isinstance(args, (list, tuple)) or not args:
        return False
    command = os.fsdecode(args[0])
    fake_ssh = os.path.abspath(state.parent / "bin" / "ssh")
    if os.path.abspath(command) == fake_ssh:
        return True
    if Path(command).name != "ssh":
        return False
    resolved = shutil.which(command, path=os.environ.get("PATH"))
    return resolved is not None and os.path.abspath(resolved) == fake_ssh


def _kill_and_reap_process(process: subprocess.Popen) -> None:
    """Kills and reaps a process the guard cannot return, closing its pipes."""
    try:
        if process.poll() is None:
            process.kill()
    finally:
        try:
            process.wait()
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()


def _wait_for_ssh_ready(
    process: subprocess.Popen, state: Path, *, ready_timeout: float = 60.0
) -> float:
    """Waits for a fake SSH process's ready marker; returns the seconds waited."""
    started = time.monotonic()
    if _is_fake_ssh(process, state):
        marker = state / f"ssh-ready-{process.pid}"
        if not marker.exists() and process.poll() is None:
            deadline = started + ready_timeout
            while process.poll() is None and not marker.exists():
                if time.monotonic() > deadline:
                    raise AssertionError(
                        f"the fake SSH command did not start in {ready_timeout:g}s"
                    )
                time.sleep(0.01)
    return time.monotonic() - started


def _matches_hang_fault(state: Path, command: str) -> bool:
    """Whether `command` is one `hang_ssh` at `state` makes hang."""
    try:
        fault = json.loads((state / "ssh-fault.json").read_text())
    except OSError, ValueError:
        return False
    return fault.get("mode") in ("after", "before") and str(fault.get("match", "")) in command


@contextlib.contextmanager
def timeout_from_ssh_ready(state: Path, *, ready_timeout: float = 60.0) -> Generator[None]:
    """
    Within it, a fake SSH command's timeout starts when its ready marker exists.

    The marker is named for the fake SSH process's PID and written at command start
    for normal and dropped commands, at remote command start for `hang_ssh(after=True)`,
    and when parked for `hang_ssh(after=False)`. Creating a fake SSH process waits for
    its marker, up to `ready_timeout` seconds; any other process is not delayed, nor is
    a fake SSH process that exits before writing its marker.

    Each thread's transport clock is shifted by that thread's waits, because a bounded
    command (`run_bounded`) sets its deadline before it starts the process. Only a
    command that a hang fault intercepts keeps the transport's own timeout; a normal
    command with no explicit timeout uses at least the product default SSH timeout.
    An explicit timeout is kept as passed.
    """
    from nest.backends import transport as transport_module
    from nest.config import DEFAULT_SSH_TIMEOUT

    popen = subprocess.Popen

    class ThreadOffsets(threading.local):
        seconds: float = 0.0

    offsets = ThreadOffsets()

    class ReadyPopen(popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            try:
                offsets.seconds += _wait_for_ssh_ready(self, state, ready_timeout=ready_timeout)
            except BaseException:
                _kill_and_reap_process(self)
                raise

    class TransportTime:
        def __init__(self):
            self._module = transport_module.time

        def monotonic(self):
            return self._module.monotonic() - offsets.seconds

        def __getattr__(self, name):
            return getattr(self._module, name)

    process = transport_module._OpenSSHTransport._process
    bounded = transport_module._OpenSSHTransport.run_bounded

    def process_with_default_timeout(
        self, command: str, input: bytes | None = None, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        if timeout is None and not _matches_hang_fault(state, command):
            timeout = max(self.timeout, DEFAULT_SSH_TIMEOUT)
        return process(self, command, input, timeout=timeout)

    def bounded_with_default_timeout(self, command: str, limit: int) -> bytes:
        if _matches_hang_fault(state, command) or self.timeout >= DEFAULT_SSH_TIMEOUT:
            return bounded(self, command, limit)
        extended = copy.copy(self)
        extended.timeout = DEFAULT_SSH_TIMEOUT
        return bounded(extended, command, limit)

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(subprocess, "Popen", ReadyPopen))
        stack.enter_context(mock.patch.object(transport_module, "time", TransportTime()))
        stack.enter_context(
            mock.patch.object(
                transport_module._OpenSSHTransport, "_process", process_with_default_timeout
            )
        )
        stack.enter_context(
            mock.patch.object(
                transport_module._OpenSSHTransport, "run_bounded", bounded_with_default_timeout
            )
        )
        yield


class FakeHpc:
    """A fake Slurm login node rooted in a temporary directory.

    Attributes:
        host (`str`): SSH alias the shim accepts.
        base (`Path`): Nest work directory (`NEST_SLURM_WORKDIR`).
        image (`Path`): Deployed Apptainer image inside `base`.
        bin (`Path`): Directory containing the shim executables.
        state (`Path`): Job states, job output, and the call log.
    """

    host = "fake-hpc"

    def __init__(self, root: Path, *, nvidia_driver: bool = True, project_checkout: bool = True):
        """
        Args:
            root (`Path`): Empty directory to build the fake login node in.
            nvidia_driver (`bool`, *optional*, defaults to `True`): Build the fake
                NVIDIA driver `apptainer exec --nv` exposes, which needs a C
                compiler. Tests that never run a worker container can skip it.
        """
        self.base = root / "nest"
        self.bin = root / "bin"
        self.state = root / "state"
        self._after_done: int | None = None
        self._after_buffer = b""
        weakref.finalize(self, _kill_hung_commands, self.state)
        for path in (self.base / "images", self.base / "jobs", self.bin, self.state):
            path.mkdir(parents=True)
        # The deployed Apptainer image that the backend and batch scripts expect.
        self.image = self.base / "images" / "uv-python314.sif"
        self.image.write_bytes(b"fake apptainer image")
        # A legacy Nest checkout, which Controllers without a worker bundle use.
        if project_checkout:
            (self.base / "project").mkdir()
            shutil.copytree(REPOSITORY / "scripts", self.base / "project" / "scripts")
        # The worker bundle `controller_settings` gives the Controller.
        self.bundle = Path(shutil.copytree(_shared_bundle(), root / "bundle"))
        self.legacy = False

        self.nvidia_libs = root / "nvidia"
        self.rdma_libs = root / "rdma"
        if nvidia_driver:
            build_fake_libcuda(self.nvidia_libs)
            build_fake_libibverbs(self.rdma_libs)
        # No high-speed network until `fabric` describes one.
        (self.state / "fabric").mkdir()
        self.gpu_diagnostics()

        for name, body in {**_SHIMS, "singularity": _SHIMS["apptainer"]}.items():
            path = self.bin / name
            # Most tests start dozens of these, so they start light: without `site`, whose
            # packages only `uv` reads.
            options = "" if name == "uv" else " -S"
            path.write_text(
                f"#!{sys.executable}{options}\n"
                + ("" if name == "ssh" else _COMMON)
                + textwrap.dedent(body),
                encoding="utf-8",
            )
            path.chmod(0o755)
        # The runtime image's interpreter, which a bundle job runs: the test interpreter.
        # It logs as `python`, with the Python variables a job sets.
        python = self.bin / f"python{sys.version_info.major}.{sys.version_info.minor}"
        python.write_text(
            f"#!{sys.executable} -S\n"
            + _COMMON
            + textwrap.dedent(
                """
                args = sys.argv[1:]
                env = {k: v for k, v in os.environ.items() if k.startswith("PYTHON")}
                log("python", argv=args, cwd=os.getcwd(), env=env)
                python = os.environ["FAKE_HPC_PYTHON"]
                os.execv(python, [python, *args])
                """
            ),
            encoding="utf-8",
        )
        python.chmod(0o755)

    @property
    def bundle_id(self) -> str:
        """The ID of the worker bundle `controller_settings` gives the Controller."""
        return hashlib.sha256((self.bundle / "SHA256SUMS").read_bytes()).hexdigest()

    def use_legacy_checkout(self) -> None:
        """Makes `controller_settings` set no worker bundle: jobs run `project/`."""
        self.legacy = True

    def controller_settings(self) -> dict[str, str]:
        """Returns Controller environment variables for this fake cluster."""
        settings = {
            "NEST_EXECUTOR": "slurm",
            "NEST_SLURM_HOST": self.host,
            "NEST_SLURM_ACCOUNT": "test-account",
            "NEST_SLURM_WORKDIR": str(self.base),
            "NEST_WORKER_BUNDLE": str(self.bundle),
            "NEST_LOG_LEVEL": "INFO",
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_HPC_HOST": self.host,
            "FAKE_HPC_STATE": str(self.state),
            "FAKE_HPC_PYTHON": sys.executable,
            "FAKE_HPC_NVIDIA_LIBS": str(self.nvidia_libs),
            "FAKE_HPC_RDMA_LIBS": str(self.rdma_libs),
        }
        if self.legacy:
            # Empty, not absent: the Controller image sets its own bundle.
            settings["NEST_WORKER_BUNDLE"] = ""
        return settings

    def fabric(
        self,
        hcas: dict[str, tuple[str, str]],
        *,
        verbs: list[str] | None = None,
        verbs_hang: bool = False,
        uverbs: bool = True,
    ) -> None:
        """Describes the high-speed network every node's container sees.

        Args:
            hcas (`dict[str, tuple[str, str]]`): HCA name to its port 1 state and link
                layer, such as `{"mlx5_0": ("4: ACTIVE", "InfiniBand")}`. Each gets a
                `/dev/infiniband/uverbsN` device and an IPoIB interface.
            verbs (`list[str]`, *optional*): Devices the image's `libibverbs.so.1`
                lists. `None`: the image has no verbs library (none is added, though a
                host library outside the fake root may still load).
            verbs_hang (`bool`, *optional*): Make `ibv_get_device_list` hang.
            uverbs (`bool`, *optional*, defaults to `True`): Create the `uverbs` devices.
        """
        root = self.state / "fabric"
        (root / "dev" / "infiniband").mkdir(parents=True, exist_ok=True)
        (root / "dev" / "infiniband" / "rdma_cm").write_text("")
        for index, (name, (state, link_layer)) in enumerate(hcas.items()):
            if uverbs:
                (root / "dev" / "infiniband" / f"uverbs{index}").write_text("")
            port = root / "sys" / "class" / "infiniband" / name / "ports" / "1"
            port.mkdir(parents=True)
            (port / "state").write_text(state + "\n")
            (port / "link_layer").write_text(link_layer + "\n")
            (port / "rate").write_text("400 Gb/sec (4X NDR)\n")
            net = root / "sys" / "class" / "net" / f"ib{index}"
            net.mkdir(parents=True)
            (net / "type").write_text("32\n")
            (net / "operstate").write_text("up\n")
        if verbs is not None:
            (self.state / "fabric-verbs.json").write_text(
                json.dumps({"devices": verbs, "hang": verbs_hang})
            )

    def fail_interconnect_summary(self) -> None:
        """Makes the worker script's interconnect `summarize` step exit with an error."""
        (self.state / "fabric-summary-fails").write_text("")

    def hang_interconnect_summary(self) -> None:
        """Makes the worker script's interconnect `summarize` step hang."""
        (self.state / "fabric-summary-hangs").write_text("")

    def gpu_diagnostics(
        self,
        *,
        model: str = "NVIDIA H100 80GB HBM3",
        driver: str = "570.86.15",
        cuda: str = "13.2",
        ecc_uncorrected: int | list[int] = 0,
        ecc_corrected: int | list[int] = 0,
        xid_codes: list[int] | None = None,
        xid_lines: list[str] | None = None,
        nvlink_links: int = 1,
        nvlink_active: int | list[int] | None = None,
        gpu_count: int = 1,
        mig_mode: bool = False,
        mig_query: str = "ok",
        peermem: bool = True,
        nvidia_smi: bool = True,
        dmesg: bool = True,
    ) -> None:
        """Describes the GPU health every node's container sees.

        Writes fake NVIDIA procfs entries and `nvidia_peermem` under the
        interconnect root, and the state the fake `nvidia-smi` and `dmesg` shims
        read. A clean GPU passes every readable check by default.

        Args:
            model (`str`): GPU model reported by procfs and `nvidia-smi`.
            driver (`str`): Driver version reported by procfs and `nvidia-smi`.
            cuda (`str`): CUDA version reported by `nvidia-smi`.
            ecc_uncorrected (`int | list[int]`): Uncorrected volatile ECC errors per
                listed GPU: one value for every GPU or a value per GPU index.
            ecc_corrected (`int | list[int]`): Corrected volatile ECC errors per GPU,
                the same way.
            xid_codes (`list[int]`, *optional*): XID codes `dmesg` reports.
            xid_lines (`list[str]`, *optional*): Raw `dmesg` lines reported instead of
                `xid_codes`, for describing XID entries in tests.
            nvlink_links (`int`): NVLink links `nvidia-smi nvlink -s` lists per GPU.
            nvlink_active (`int | list[int]`, *optional*): Active links per GPU: one
                value for every GPU or a value per GPU index; defaults to all.
            gpu_count (`int`, *optional*, defaults to `1`): GPUs `nvidia-smi` lists on
                the node, regardless of `CUDA_VISIBLE_DEVICES`.
            mig_mode (`bool`, *optional*, defaults to `False`): Whether
                `nvidia-smi` reports MIG mode enabled for the node's GPUs.
            mig_query (`str`, *optional*, defaults to `"ok"`): How
                `nvidia-smi --query-gpu=index,mig.mode.current` answers: `"ok"`,
                `"fail"` (exit non-zero) or `"empty"` (print no rows).
            peermem (`bool`, *optional*, defaults to `True`): Whether
                `nvidia_peermem` is in `/sys/module`.
            nvidia_smi (`bool`, *optional*, defaults to `True`): Whether
                `nvidia-smi` succeeds.
            dmesg (`bool`, *optional*, defaults to `True`): Whether `dmesg` succeeds.
        """
        root = self.state / "fabric"
        modules = root / "sys" / "module"
        modules.mkdir(parents=True, exist_ok=True)
        module = modules / "nvidia_peermem"
        if peermem:
            module.mkdir(exist_ok=True)
        elif module.exists():
            module.rmdir()
        proc = root / "proc" / "driver" / "nvidia"
        gpu_dir = proc / "gpus" / "0000:01:00.0"
        gpu_dir.mkdir(parents=True, exist_ok=True)
        (proc / "version").write_text(
            f"NVRM version: NVIDIA UNIX x86_64 Kernel Module  {driver}  fake\n"
        )
        (gpu_dir / "information").write_text(f"Model: \t\t {model}\n")
        config = {
            "model": model,
            "driver": driver,
            "cuda": cuda,
            "ecc_uncorrected": (
                list(ecc_uncorrected) if isinstance(ecc_uncorrected, list) else ecc_uncorrected
            ),
            "ecc_corrected": (
                list(ecc_corrected) if isinstance(ecc_corrected, list) else ecc_corrected
            ),
            "xid_codes": list(xid_codes or []),
            "xid_lines": list(xid_lines) if xid_lines is not None else None,
            "nvlink_links": nvlink_links,
            "nvlink_active": (
                list(nvlink_active)
                if isinstance(nvlink_active, list)
                else nvlink_links
                if nvlink_active is None
                else nvlink_active
            ),
            "gpu_count": gpu_count,
            "mig_mode": mig_mode,
            "mig_query": mig_query,
            "nvidia_smi": nvidia_smi,
            "dmesg": dmesg,
        }
        (self.state / "gpu.json").write_text(json.dumps(config))

    def container_starts(self, image: Path) -> None:
        """Makes `apptainer` and `singularity` start `image`, whatever image the command names.

        A site wrapper, or an image link repointed after the job's own check, has this
        effect: the approved path is on the command line and another runtime runs.

        Args:
            image (`Path`): The image file the programs start instead.
        """
        self._container_start(image=str(image))

    def container_replaces(self, path: Path, data: str, *, from_start: int = 1) -> None:
        """Makes `apptainer` and `singularity` overwrite `path` before a container starts.

        The file then differs from what the job checked just before, on the host.

        Args:
            path (`Path`): The file to overwrite.
            data (`str`): What it holds from then on.
            from_start (`int`): The start of a container, counted over both programs
                from the fake's first, from which on the file is overwritten
                (1, the default, is every start).
        """
        self._container_start(replace=[[str(path), data]], replace_from=from_start)

    def _container_start(self, **changes) -> None:
        path = self.state / "container-start.json"
        start = json.loads(path.read_text()) if path.exists() else {}
        start.update(changes)
        path.write_text(json.dumps(start))

    def gpu_environment(self, **variables: str | None) -> None:
        """Overrides the GPU allocation variables later batch jobs start with.

        Args:
            **variables (`str | None`): Values such as `CUDA_VISIBLE_DEVICES="GPU-..."`;
                `None` unsets the variable, as on a cluster that does not set it.
        """
        (self.state / "gpu-env.json").write_text(json.dumps(variables))

    def nvidia_driver(
        self,
        *,
        present: bool = True,
        init_error: int | None = None,
        device_count: int | None = None,
    ) -> None:
        """Configures the fake NVIDIA driver that `apptainer --nv` exposes.

        Args:
            present (`bool`, *optional*, defaults to `True`): Whether `--nv` finds a driver.
            init_error (`int`, *optional*): CUDA error code `cuInit` returns.
            device_count (`int`, *optional*): Devices the driver reports, instead of the
                number listed in `CUDA_VISIBLE_DEVICES`.
        """
        driver: dict[str, object] = {"present": present}
        if init_error is not None:
            driver["init_error"] = init_error
        if device_count is not None:
            driver["device_count"] = device_count
        (self.state / "nvidia-driver.json").write_text(json.dumps(driver))

    def hang_ssh(self, match: str, *, after: bool = False) -> None:
        """Makes SSH commands containing `match` hang until the caller kills SSH.

        Args:
            match (`str`): Substring of the remote command to intercept.
            after (`bool`, *optional*, defaults to `False`): Run the command first, so
                it takes effect remotely before the connection hangs.
        """
        fault = {"match": match, "mode": "after" if after else "before"}
        if after and self._after_done is None:
            fifo = self.state / "after-done"
            os.mkfifo(fifo)
            # Read-write, so the FIFO always has a writer and `select` waits for an
            # exit status instead of reporting end of file.
            self._after_done = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            weakref.finalize(self, os.close, self._after_done)
        (self.state / "ssh-fault.json").write_text(json.dumps(fault))

    def wait_for_hung_command(self, timeout: float = 60) -> int:
        """
        Waits until a command that `hang_ssh(match, after=True)` intercepted has run to
        its end on the fake login node, whether or not the caller killed SSH first.

        Args:
            timeout (`float`, *optional*, defaults to `60`): Seconds before the wait
                fails; a deadline for a broken test, not a delay.

        Returns:
            `int`: The command's exit status. Each call returns the next command's.
        """
        if self._after_done is None:
            raise AssertionError("hang_ssh(match, after=True) was not called")
        deadline = time.monotonic() + timeout
        while b"\n" not in self._after_buffer:
            remaining = deadline - time.monotonic()
            ready, _, _ = select.select([self._after_done], [], [], max(remaining, 0))
            if not ready:
                raise AssertionError(f"the hung SSH command did not finish in {timeout}s")
            self._after_buffer += os.read(self._after_done, 4096)
        line, _, self._after_buffer = self._after_buffer.partition(b"\n")
        return int(line)

    @contextlib.contextmanager
    def timeout_from_hung_command(self, *, ready_timeout: float = 60.0) -> Generator[None]:
        """
        Within it, a short SSH timeout starts only once each fake SSH command is at a
        point where it may fire: at the start of a normal or dropped command, once the
        remote command has started for `hang_ssh(match, after=True)`, and when the fake
        SSH is parked before the command for `hang_ssh(match, after=False)`. Without
        this a short timeout could kill the fake SSH, a Python script, before it has
        started the command, which then never runs. Only a process running this fake
        cluster's `ssh` is waited for: any other process is not delayed, nor is a fake
        SSH process that exits before its marker appears. `ready_timeout` bounds the
        wait for a fake SSH marker.
        """
        with timeout_from_ssh_ready(self.state, ready_timeout=ready_timeout):
            yield

    def drop_ssh(self, match: str) -> None:
        """Runs SSH commands containing `match`, then fails with SSH's exit status 255."""
        (self.state / "ssh-fault.json").write_text(json.dumps({"match": match, "mode": "drop"}))

    def hold_jobs(self, state: str | None, reason: str | None = None) -> None:
        """Makes later `sbatch` calls record `state` without running their script.

        Args:
            state (`str | None`): Slurm state to record, such as `PENDING`; `None`
                lets later jobs run, as they do until the first hold.
            reason (`str`, *optional*): Pending reason `squeue` reports, such as
                `MaxGRESPerAccount`. Unset reports `None`, as Slurm does.
        """
        if state is None:
            (self.state / "hold-state").unlink(missing_ok=True)
        else:
            (self.state / "hold-state").write_text(state)
        if reason is not None:
            (self.state / "hold-reason").write_text(reason)

    def partitions(self, sinfo: str | None, scontrol: str | None) -> None:
        """
        Sets what `sinfo` and `scontrol show partition --oneliner` print, for
        automatic placement's discovery; `None` makes that command fail, as when
        the Slurm controller is unreachable.
        """
        for name, text in (("sinfo.txt", sinfo), ("scontrol-partitions.txt", scontrol)):
            path = self.state / name
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(text)

    def release_job(self, job_id: int) -> None:
        """Starts a held job now and runs it to its end, from its spooled script."""
        subprocess.run(
            [str(self.bin / "sbatch"), f"--fake-run={job_id}"],
            env={**os.environ, **self.controller_settings()},
            check=True,
        )

    def fail_squeue(self) -> None:
        """Makes `squeue --user` (the queue listing) fail, as when the Slurm
        controller is unreachable; per-job queries still answer."""
        (self.state / "squeue-fails").write_text("")

    def kill_rank(self, rank: int) -> None:
        """
        Makes `srun` run rank `rank` as a process that dies (status 137) without
        reporting, once the other ranks have ended.
        """
        (self.state / "srun-kill-rank").write_text(str(rank))

    def scancel_keeps_final_states(self) -> None:
        """Makes `scancel` refuse a job that already finished, as Slurm does."""
        (self.state / "scancel-keeps-final").write_text("1")

    def set_job_state(self, job_id: int, state: str) -> None:
        """Records a job's state, as if Slurm had moved it (for example to `COMPLETED`)."""
        (self.state / f"job-{job_id}.state").write_text(state)

    def requeue(self, job_id: int, after_seconds: int = 3600, state: str = "REQUEUED") -> None:
        """Makes `sacct` report the job as requeued once: an earlier run in `state`
        (`REQUEUED`, or `PREEMPTED` / `NODE_FAIL` as Slurm logs a requeue after a
        preemption or node failure) that ended `after_seconds` after submission,
        and the final run with a new `Submit` at that moment, as slurmdbd records
        it."""
        (self.state / f"job-{job_id}.requeued").write_text(f"{state} {after_seconds}")

    def add_accounting_record(
        self,
        job_id: int,
        submit_line: str,
        *,
        submitted: str,
        account: str = "proj",
        user: str = "nestop",
        comment: str = "",
        state: str = "FAILED",
    ) -> None:
        """
        Adds a job that only Slurm accounting knows, as a `sacct` search reports
        it: submitted at `submitted` (`%Y-%m-%dT%H:%M:%S`, UTC) with that
        `SubmitLine`. It is never run and `squeue` does not list it.
        """
        (self.state / f"job-{job_id}.state").write_text(state)
        (self.state / f"job-{job_id}.json").write_text(
            json.dumps(
                {
                    "account": account,
                    "user": user,
                    "comment": comment,
                    "submit_line": submit_line,
                    "submit": submitted,
                }
            )
        )

    def accounting_from_request(self) -> None:
        """Makes `sacct` report accounting as Slurm does: each job's `AllocTRES` from
        its request (CPUs for every task, the memory per node, the node count and every
        GPU), and a requeued job's earlier runs only with `-D`/`--duplicates`."""
        (self.state / "tres-from-request").write_text("")

    def set_accounting(self, job_id: int, **fields: str) -> None:
        """Overrides fields of one job's `sacct` allocation record, such as
        `AllocTRES`, `ElapsedRaw`, `Account` or `State`."""
        (self.state / f"job-{job_id}.sacct.json").write_text(json.dumps(fields))

    def fail_sacct_search(self) -> None:
        """Makes a `sacct` search by user and window fail, as when slurmdbd is down."""
        (self.state / "sacct-search-fails").write_text("")

    def drop_queue_rows(self, job_ids: list[int], error: str) -> None:
        """Makes `squeue --jobs=…` print no row for `job_ids` whatever their state,
        then print `error` and exit unsuccessfully: a job it was asked for and could
        not read."""
        (self.state / "squeue-rows-lost").write_text("\n".join(map(str, job_ids)))
        (self.state / "squeue-jobs-error").write_text(error)

    def clear_queue_rows(self) -> None:
        """Ends what `drop_queue_rows` set up."""
        for name in ("squeue-rows-lost", "squeue-jobs-error"):
            (self.state / name).unlink(missing_ok=True)

    def silence_queue(self, silent: bool = True) -> None:
        """Makes `squeue --jobs=…` end with an error and print nothing, as a
        wrapper that gives up silently or a killed command does."""
        marker = self.state / "squeue-jobs-silent"
        if silent:
            marker.write_text("")
        else:
            marker.unlink(missing_ok=True)

    def hide_accounting(self, job_id: int, hidden: bool = True) -> None:
        """Makes `sacct` omit a job, as while slurmdbd has not recorded it yet."""
        marker = self.state / f"job-{job_id}.sacct-hidden"
        if hidden:
            marker.write_text("")
        else:
            marker.unlink(missing_ok=True)

    def set_exit_code(self, job_id: int, exit_code: str) -> None:
        """Records the `ExitCode` `sacct` reports for a job, such as `"0:15"`."""
        (self.state / f"job-{job_id}.exit").write_text(exit_code)

    def log_file(self, job_id: int, prefix: str = "worker") -> Path:
        """
        A job's Slurm output file: where its `sbatch --output` named (an attempt's
        own directory), else `<prefix>-<job_id>.out` in the work directory. For a
        reused job ID, the latest job's.
        """
        info = self.state / f"job-{job_id}.json"
        if info.exists():
            output = json.loads(info.read_text()).get("options", {}).get("output")
            if output is not None:
                return Path(output.replace("%j", str(job_id)))
        return self.base / f"{prefix}-{job_id}.out"

    def write_log_at(self, path: Path, data: bytes) -> Path:
        """Writes a file where a job's Slurm output could be; returns its path."""
        path.write_bytes(data)
        return path

    def write_log(self, job_id: int, data: bytes) -> Path:
        """Writes a worker job's Slurm output file, as Slurm would; returns its path."""
        path = self.log_file(job_id)
        path.write_bytes(data)
        return path

    def job_state(self, job_id: int) -> str | None:
        """Returns the recorded state of a job, or `None` if it was never submitted."""
        path = self.state / f"job-{job_id}.state"
        return path.read_text() if path.exists() else None

    def calls(self, tool: str) -> list[dict]:
        """Returns the logged invocations of one shim, oldest first."""
        log = self.state / "calls.jsonl"
        if not log.exists():
            return []
        records = [json.loads(line) for line in log.read_text().splitlines()]
        return [record for record in records if record["tool"] == tool]

    def request_ssh_calls(self) -> list[dict]:
        """SSH calls other than worker bundle staging, which a Controller starts on
        its own at startup (see `nest.controller.stage_worker_bundle`)."""
        return [c for c in self.calls("ssh") if "nest-bundle:" not in c["argv"][-1]]

    def sbatch_ssh_attempts(self) -> list[dict]:
        """SSH commands that tried an `sbatch --parsable` submission, oldest first.

        The ssh shim logs each invocation before any fault detaches it, so a hung
        submission and any automatic retry are each counted once.
        """
        return [
            call
            for call in self.calls("ssh")
            if call["argv"] and "sbatch --parsable" in call["argv"][-1]
        ]

    def job_output(self, job_id: int) -> str:
        """Returns the captured stdout and stderr of a batch job."""
        return (self.state / f"job-{job_id}.out").read_text()
