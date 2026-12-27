# Run distributed functions on several nodes

Pass `nodes=` to run one function as a distributed job across several nodes. Nest
starts one process (rank) per GPU on every node, sets the variables that
`torch.distributed`, NCCL and similar libraries read, and returns **rank 0's**
return value.

```python
import nest


@nest.remote(gpu=8, nodes=2)
def train():
    import os

    import torch
    import torch.distributed as dist

    dist.init_process_group("nccl")  # reads MASTER_ADDR, MASTER_PORT, RANK, WORLD_SIZE
    local_rank = int(os.environ["LOCAL_RANK"])
    torch.cuda.set_device(local_rank)
    x = torch.ones(1, device="cuda")
    dist.all_reduce(x)
    dist.destroy_process_group()
    return x.item()  # only rank 0's value comes back


print(train.remote())  # 16.0
```

`gpu` is still the number of GPUs **per node**, so the call above uses 16 GPUs.
The function, its arguments and the project are sent once. Every rank runs the
same function, so write it the way you would write a `torchrun` script.

## Requirements

- **A Controller from Nest v0.1.0a5 or later.** Before a call with `nodes`, the
  SDK asks the Controller's `GetCapabilities` whether it honors `distributed`
  (once per connection), then sends the call only through `ExecuteDistributed` or
  `SubmitDistributed`. An older Controller answers `UNIMPLEMENTED`, and the SDK
  raises `nest.errors.DistributedUnsupportedError` (an `UnsupportedFeatureError`)
  before anything is submitted:

  ```text
  Nest Controller at <address> does not support nodes=: it answered
  GetCapabilities with UNIMPLEMENTED, so it predates them. nodes= needs a Nest
  Controller from v0.1.0a5 or later, whose Platform runs worker protocol 3.
  Nothing was submitted; ask the Controller's operator to upgrade it, or run
  without nodes=.
  ```

  The SDK never falls back to `Execute` or `SubmitExecution`: an older Controller
  would drop `nodes` and run the function as one process. The same check covers
  `time=` (feature `walltime`) and `memory=` (feature `memory`). Calls with none of them make no extra request and work
  as before on older Controllers.
- **Worker protocol 3**: the Platform's `scripts/worker.sbatch` must declare
  protocol 3, or the call is refused with `WorkerProtocolError` before staging.
- **A deliberate memory per node**: `@nest.remote(memory=...)` on the call, or
  `NEST_SLURM_MEMORY_PER_GPU` (or `NEST_PLATFORM_<ID>_MEMORY_PER_GPU`) set on the
  Platform; with neither, the call is refused with `FAILED_PRECONDITION`
  (`shape_memory_unset`).

See [Limits and refusals](#limits-and-refusals) for every refusal.

## What each rank sees

| Variable | Value |
| --- | --- |
| `RANK` | Global rank, `0` to `WORLD_SIZE - 1` (Slurm's `SLURM_PROCID`) |
| `LOCAL_RANK` | Rank on its node, `0` to `LOCAL_WORLD_SIZE - 1` |
| `NODE_RANK` | Index of its node, `0` to `NNODES - 1` |
| `WORLD_SIZE` | `nodes × gpu` (or `nodes` for a CPU-only call) |
| `LOCAL_WORLD_SIZE` | Ranks per node: `gpu`, or `1` for a CPU-only call |
| `NNODES` | `nodes` |
| `MASTER_ADDR` | The first node of the allocation |
| `MASTER_PORT` | `20000 + job ID mod 10000` (20000 to 29999, below Linux's ephemeral port range), the same on every rank |
| `NEST_DISTRIBUTED` | `1` |

Every rank on a node sees **all** of that node's GPUs in `CUDA_VISIBLE_DEVICES`;
pick yours with `LOCAL_RANK`, as above. Nest does not give each rank only its own
GPU, because NCCL needs to see the node's other GPUs for peer-to-peer transfers.

`nodes=1` also runs as ranks (`WORLD_SIZE == gpu`), so code tried on one node
behaves the same on more. Without `nodes`, a call is a single process as before.

## Results and errors

- **Return value:** rank 0's. The other ranks' return values are discarded on
  the node without being serialized, so they may return anything, even objects
  that cannot be pickled.
- **An exception** in any rank is raised as `RemoteExecutionError`. Its message
  starts with the rank, for example `rank 3 of 16: CUDA out of memory`. If several
  ranks raise, the lowest rank's exception wins. A raised exception is an
  application error: the Slurm job still completes.
- **A rank that raises** records its error, then exits non-zero. Nest runs the
  ranks with `srun --kill-on-bad-exit=1`, so Slurm kills the other ranks at once
  instead of leaving them blocked in a collective until a timeout, and the call
  returns that rank's `RemoteExecutionError` as soon as the step ends. A killed
  rank reports nothing, so it never replaces the exception that caused the kill.
  A rank that raises on its own before being killed (for example a collective
  that fails because its peer is gone) is still a raising rank, and the lowest one
  wins.
- **A rank that dies** without reporting (a segfault, `kill -9`, an out-of-memory
  kill, a lost node) ends the whole step the same way. If no rank raised, the call
  fails with `SlurmJobError`, never with a partial result.
- Hangs inside a collective (for example a rank that skips an `all_reduce`) are
  bounded only by the job's time limit and `NEST_RESULT_TIMEOUT`; set a timeout on
  your process group.

## How Nest runs it

For `@nest.remote(gpu=G, cpu=C, nodes=N)` the Controller submits:

```text
sbatch --nodes=N --ntasks-per-node=G --gpus-per-node=G --cpus-per-task=C [--mem=...] worker.sbatch ... distributed
```

and the worker script:

1. syncs the project's environment **once**, in the batch step, before any rank
   starts (the shared filesystem holds one copy; ranks never run `uv sync`);
2. for every GPU call, runs the
   [interconnect preflight](#interconnect-preflight) on each allocated node
   before the function or ranks start (directly for a single-node call, one
   `srun` task per node for a multi-node call);
3. starts every rank with
   `srun --kill-on-bad-exit=1 --ntasks-per-node=G --cpus-per-task=C`, each in its
   own `apptainer exec --cleanenv --nv` with the variables above passed
   explicitly with `--env` (`--cleanenv` would otherwise drop them);
4. gives each rank its own output directory, `jobs/<job>/ranks/<rank>/`;
5. merges the ranks' outcomes into the job's single result, as described above.

`cpu=0` uses the Platform's `NEST_SLURM_DISTRIBUTED_CPUS` per rank (1 when
unset), `gpu=0` runs one CPU-only rank per node. Nest never asks for
`--gpus-per-task` or `--gpu-bind`.

## Apptainer and the interconnect

Apptainer runs the same image on every node; it does not need the image unpacked
on each node. Things that differ from a single-node call:

- **InfiniBand.** Apptainer binds `/dev/infiniband` into the container, but NCCL
  and MPI also need the user-space verbs libraries in the image. The HPC runtime
  image carries `rdma-core`, `libibverbs1` and `ibverbs-providers` (see
  [Build and roll out the HPC runtime image](runtime-image)). With an older image,
  NCCL silently falls back to TCP sockets: correct, but slow. The
  [interconnect preflight](#interconnect-preflight) reports this as `WARN`. To see
  what NCCL actually chose, check the log of rank 0 with `NCCL_DEBUG=INFO`:
  `NET/IB` means InfiniBand, `NET/Socket` means TCP.
- **NCCL settings.** Nest sets no `NCCL_*` variable. Set the ones your site needs
  in your function before the process group starts, for example
  `os.environ.setdefault("NCCL_IB_HCA", "mlx5_0,mlx5_3,...")`. On NCHC Nano4's
  H200 nodes, a read-only probe found one InfiniBand HCA per GPU
  (`mlx5_0`, `mlx5_3` to `mlx5_9`) and two RoCE ports on a bonded Ethernet
  interface (`mlx5_1`, `mlx5_2`); confirm the right values with your site.
- **Ports.** Rank 0 listens on `MASTER_PORT` on the first node. A site firewall
  between compute nodes must allow it; on a shared node, two jobs whose IDs
  differ by a multiple of 10000 would pick the same port.
- **Memory.** `memory=` is the memory of **each node**, shared by its ranks:
  `@nest.remote(gpu=8, nodes=2, memory="1600G")` asks for `--mem=1638400M` on
  both nodes. Without `memory=`, Nest asks for `--mem=G × MEMORY_PER_GPU` per node
  (`G` is `gpu`, or the worker script's default of 1 for a CPU-only call). With
  neither `memory=` nor `NEST_SLURM_MEMORY_PER_GPU` (or
  `NEST_PLATFORM_<ID>_MEMORY_PER_GPU`), every node would get the worker script's
  `#SBATCH --mem=1G`, so Nest refuses the call (see below).
- **Architecture.** Every node must run the image's architecture. The runtime
  image is x86_64; Arm nodes such as NVIDIA GB200 are not supported.

## Interconnect preflight

After Slurm allocates the nodes and before the function or any rank starts, the
worker runs a lightweight, read-only check on every allocated node of a GPU call:
single-process, single-node and multi-node alike, inside the same image and
`--cleanenv` environment as the function or ranks. A single-node call checks its
one node directly in the batch step; a multi-node call runs one `srun` task per
node. CPU-only calls (`gpu=0`) and Platforms with the policy `off` are recorded
as `SKIPPED`. The check reads, and never sends traffic:

- GPU visibility and the expected GPU count, GPU model, driver and CUDA version
  (from `nvidia-smi` when present and from the driver's procfs files where
  readable);
- ECC error counts and XID error state where readable (a bounded `dmesg` or
  kernel-log fallback). XID entries are always information only: the kernel log
  covers the whole boot and every GPU on the node, and its timestamps cannot be
  compared reliably with the job's start. ECC errors decide a result only when
  `nvidia-smi` lists this job's own GPUs — the number of GPUs it lists on the
  node equals the number the job holds there and none is in MIG mode; otherwise
  they are recorded as information only;
- NVLink state (`nvidia-smi nvlink -s`), where available, subject to the same
  attribution rule as ECC. `nvidia-smi` ignores `CUDA_VISIBLE_DEVICES`, so on a
  site that does not limit a job to its GPUs (for example with device cgroups),
  ECC and NVLink are information only for jobs that hold part of a node. The
  topology output is only used to tell whether the tool works; its lines are not
  recorded;
- whether the `nvidia_peermem` module is loaded;
- the RDMA devices in `/dev/infiniband`;
- each HCA in `/sys/class/infiniband`, with its ports' state, link layer
  (`InfiniBand`, or `Ethernet` for RoCE) and rate;
- whether the image's `libibverbs.so.1` loads and which devices it lists;
- the names of the `NCCL_*` variables the function or ranks will see; values
  are never recorded. The batch step also logs the names of `NCCL_*` variables
  set on the host, which `--cleanenv` does not pass in — never their values;
- which communication libraries the image provides and their versions:
  `libibverbs.so.1` (the file the loader resolved, which names its version, and
  the verbs providers beside it), `libnccl.so.2` (with `ncclGetVersion`, which
  needs no GPU), `libucp.so.0` (UCX) and `libmpi.so.40` (Open MPI). These are the
  libraries on the image's library path; an NCCL that the user's environment
  bundles, such as PyTorch's `nvidia-nccl` wheel, is not inspected;
- when each node's check started and finished.

Each node, and the call (its worst node), gets one of:

| Result | Meaning |
| --- | --- |
| `PASS` | Every applicable required check passed: the requested GPUs are visible and healthy on a single-node call, and on a multi-node call HCAs are also visible, the verbs library loads and lists them, and at least one port is active. The stack NCCL needs for RDMA is present; whether NCCL uses it is not checked. |
| `WARN` | An applicable, readable health check reports a problem — for example uncorrected ECC errors when `nvidia-smi` lists the job's own GPUs, inactive NVLink links when the job holds two or more of the node's GPUs and `nvidia-smi` lists them all and none is in MIG mode, or `nvidia_peermem` not loaded on a multi-node call — or on a multi-node call HCAs are visible but the fabric stack is incomplete, for example the image lacks `libibverbs` or its provider, there is no `uverbs` device, or no port is active. NCCL would likely fall back to TCP sockets. Like every result, this is a static capability check, not the transport the application actually uses. XID entries are recorded as `WARN` in the node's checks for information only and never decide the call's status. |
| `UNSUPPORTED` | No RDMA device is visible in the container for a multi-node call, or an optional diagnostic (a tool or file such as `nvidia-smi`, ECC/XID state, NVLink, peermem) is unavailable or unreadable. An unsupported check is not success and never becomes `PASS`; an unavailable optional check on its own does not downgrade an otherwise passing call. |
| `INCONCLUSIVE` | The check could not finish: a node did not report within the time limit, a required value or port state was unreadable, or the check itself failed. |
| `SKIPPED` | Not checked: a CPU-only call (`gpu=0`) or the Platform set `off`. An older worker that wrote no report leaves the attempt unset instead. |

On a single-node call the inter-node fabric checks are informational: a node
with no RDMA device or no active port does not fail or warn a single-node GPU
call. `nvidia_peermem` matters only across nodes, and NVLink only when the job
holds two or more GPUs on the node. ECC and NVLink decide the result only when
`nvidia-smi` lists the job's own GPUs: it ignores `CUDA_VISIBLE_DEVICES`, so the
node must list exactly as many GPUs as the job holds there and none may be in MIG
mode. Otherwise the observed ECC and NVLink results are information only, and a
call that would pass records the `gpu_scope_unattributed` reason code: "ECC and
NVLink are information only because the GPUs on the node cannot be told apart
from this job's GPUs". This means that on a site that does not limit a job to
its GPUs (for example with device cgroups), ECC and NVLink are information only
for jobs that hold part of a node. XID errors are always information only and
never change the status, in `warn` and `fail` alike: the kernel log covers the
whole boot and every GPU on the node, and its timestamps cannot be compared
reliably with the job's start. The same rules apply in `warn` and `fail`, so a
healthy single-GPU call is not shown as `WARN` for checks that do not apply to
it: in `fail` mode a single-GPU call on a node without `nvidia_peermem`, with any
XID entry, with inactive NVLink, on a node listing more GPUs than the job holds,
or in MIG mode still passes and runs, while an uncorrected ECC error on a node
listing only the job's GPU is a `WARN` that refuses the call. Required GPU
visibility and health, and (on a multi-node call) the fabric classification,
decide the result. A node's individual result can be `UNSUPPORTED` for an
optional check while the call still passes on its required checks.

The result is logged in the job's output (`Interconnect preflight status=...`,
plus one `Interconnect node=...` line per node) and written to
`interconnect.json` in the attempt's artifact directory, next to `output.pkl`.
Besides the per-node reports, the file records the Platform ID, the Slurm job ID,
the runtime image's SHA-256 (reusing the hash the worker already computes for a
project environment's runtime identity; when the call has no project environment,
the worker caches a digest by the image file's size, mtime and inode for preflight
provenance only so repeated calls do not hash the whole SIF again, while the
runtime identity always hashes the image itself), and when the preflight started
and finished (UTC, ISO 8601). It never
records or logs node hostnames, runtime image paths, network interface names,
NVLink topology lines or `NCCL_*` values; nodes are identified by their number
(0, 1, …). A `SKIPPED` record has the Slurm job ID, when it was written and, for
a distributed call, the Platform ID.

The Controller re-validates that untrusted file when the attempt reaches a final
state (including a `fail`-mode refusal and a run whose function or ranks failed)
and stores the bounded, sanitized report with the attempt (migration
`0056_attempt_interconnect`; see [Database](database#0056-interconnect-preflight-results)).
The report JSON is bounded in size and nesting depth (at most 32 levels), so a
malformed or deeply nested file is rejected without affecting the run's outcome.
The Controller records `recorded_at` (and `interconnect_recorded_at`) from its own
collection clock, never from the worker's timestamps, so a forged future time in
the worker report cannot place a result in the Platform's recent-results list.
A missing, unreadable or malformed report is logged (by exception type only) and
leaves the attempt unset; it is never backfilled. The report is written inside
the job's own container, and the job's own code runs in the same attempt
directory after the preflight, so its code can change the file before the
Controller collects it. Its trust boundary is simple: the report is what the job says about its node; its author can write into it, so it is no proof.

Retained report text must fit one format table, used both when `parse_report`
validates the worker file and when a stored report is read: statuses, modes,
reason codes, port states, link layers, check names and statuses and library
names are fixed lists (reason phrases are always the Controller's constant
phrases for closed reason codes); device, HCA and provider names use letters,
digits, `_`, `-` and `.`, starting with a letter or digit, with `:` only where a
PCI address belongs and `/` only in a pre-R470 MIG device id
(`MIG-GPU-<uuid>/<n>/<n>`); rates are a number with `Gb/sec` and an optional
speed name (`10 Gb/sec (4X)`, `400 Gb/sec (4X NDR)`); versions are digits with
their fixed separators; GPU models use
letters, digits, spaces and `()._+-`, starting with a letter or digit; and
timestamps, platform IDs, Slurm job IDs, SHA-256 digests and `NCCL_*` variable
names use their fixed shapes. No field allows `/`, `\`, `=`, `@`, quotes or line
breaks, except that a rate contains `Gb/sec` and a pre-R470 MIG device id
contains `/`. A value that does not fit is
dropped from its field and counted in the report's `dropped_values` counter; the
rest of the report stays, and a dropped value never changes a status or the
run's result. Common real values are retained, including GPU models such as
`NVIDIA H100 80GB HBM3`, `NVIDIA H200`, `NVIDIA L40S`, `V100-SXM2`,
`NVIDIA RTX 6000 Ada Generation` and `MIG 1g.10gb`, rates such as
`10 Gb/sec (4X)` and `2.5 Gb/sec (1X)`, device ids such as
`MIG-GPU-11111111-1111-2222-3333-444444444444/7/0`, and names such as `mlx5_0`,
`mlx5_bond_0`, `bnxt_re0` and `irdma0`. Stored reports from earlier shapes are
sanitized on read the same way: values that do not fit the format table are
dropped and counted, hostnames, interface names, NVLink topology lines, `NCCL_*`
values and the image path are dropped, `NCCL_*` variable names are kept, and a
missing `reason_code` is filled from the constant phrase. Attempts that have a
stored report show it as metadata (`run.read`),
without needing permission to read the run's output:

- `GetExecution` returns it in `ExecutionStatus.interconnect` (field 28), and
  the SDK exposes the same normalized report as `ExecutionStatus.interconnect`;
  each report and node carries the constant English `reason` phrase and its
  closed `reason_code` (proto fields 13 and 21), so clients can localize text
  without parsing the phrase, and the report carries `dropped_values` (proto
  field 14) beside the fields that passed the format table. `nest execution
  status <ID>` prints
  `interconnect: <STATUS> — <reason> (<N> nodes)` and includes the full report
  in `--json`;
- the Console's run page shows a compact status badge that expands to per-node
  details (GPU, driver/CUDA, ECC/XID, NVLink, peermem, RDMA/HCA, libraries and
  `NCCL_*` variable names); nodes are labeled by number, and a stored report is
  shape-checked before display so legacy or malformed fields are never rendered;
  attempts without a report show nothing;
- the channel execution detail API (`/api/executions/...`) includes the report
  as each attempt's `interconnect` metadata;
- Platform administrators read recent summary rows for a Platform through
  `GET /api/admin/platforms/<platform>/interconnect`; its `reason_code` is the
  same closed reason code as the execution API, or `null`, with the same
  constant-phrase fallback for an older stored report that lacks a code. The
  Console's Platform status page shows the same recent results beside run
  storage health and localizes each reason directly by that code, with a
  generic localized sentence for an unknown code. See
  [Privileged API](privileged-api).

In `warn` mode the preflight never stops a call: if the summary step itself fails
or times out, the job log says so and the function or ranks start anyway. The
probe step and the summary step each get their own `INTERCONNECT_PREFLIGHT_TIMEOUT`
limit (with a 10-second kill grace), so the worst case is about 2 × (timeout + 10 s).
In `fail` mode such a failure fails the job before the function or any rank
starts, and any result other than `PASS` (`WARN`, `UNSUPPORTED` or
`INCONCLUSIVE`) refuses the call before the function or any rank starts.

The operator chooses the policy with `NEST_SLURM_INTERCONNECT_PREFLIGHT` (or
`NEST_PLATFORM_<ID>_INTERCONNECT_PREFLIGHT`): `warn` by default, `fail` to refuse
a call that does not pass, or `off`; see
[Interconnect preflight settings](configuration#interconnect-preflight). A refused
call fails like a GPU check failure: Slurm reports the job `COMPLETED`, no
function or rank started, and the caller gets a `RemoteExecutionError` whose
`remote_type` is `nest.interconnect.InterconnectPreflightError`, recorded as a
`remote_application_error` naming that type. The refusal message names the node
number (or numbers) and the constant phrase of the reason code only — never a
hostname or the worker's free text. This applies to single-node and
single-process GPU calls as well as multi-node calls.

On a runtime image without `libibverbs`, a Nano4 node reports `WARN`: eight InfiniBand HCAs and two RoCE ports visible, verbs library
missing.

**Upgrading.** A Controller from before this change does not pass the
preflight arguments (9 to 11) to a single-process GPU call. With this release's
worker script, that call uses the script's defaults (`${9:-warn}`, 60 seconds,
empty Platform ID), so it is checked and writes a preflight report even on a Platform
configured `off` until a current Controller submits it. Conversely, an older
worker script with a `fail`-mode Platform is refused with `WorkerProtocolError`
before staging. The protocol markers (`nest-worker-interconnect-preflight`,
`nest-worker-interconnect-preflight-all-gpu`) let the Controller detect either.

## Limits and refusals

Nest leaves capacity to Slurm: it does not cap `nodes`, GPUs or CPUs below what
Slurm allows unless an operator sets `NEST_LIMIT_NODES_PER_REQUEST` or another
[admission limit](admission-limits). It refuses only requests that Slurm would
accept but could **never** start, so they do not wait in the queue forever. The
operator describes the Platform with these settings (`NEST_SLURM_*`, or
`NEST_PLATFORM_<ID>_*`); each one left unset checks nothing:

| Setting | Refused when | Status (`nest-error-kind`) |
| --- | --- | --- |
| `NEST_SLURM_MAX_GPUS` | `nodes × gpu` is larger, for example above the account's QoS `MaxTRESPA=gres/gpu=256` | `INVALID_ARGUMENT` (`shape_gpus`) |
| `NEST_SLURM_CPUS_PER_NODE` | `gpu × cpu` (the CPUs on one node) is larger | `INVALID_ARGUMENT` (`shape_cpus_per_node`) |
| `NEST_SLURM_MAX_NODES` | `nodes` is larger than the partition | `INVALID_ARGUMENT` (`shape_nodes`) |

Nothing is registered or submitted for a refused request. Everything else is
Slurm's to decide: a request above a QoS or association limit waits (`PENDING`)
or is refused by Slurm, and Nest reports Slurm's answer.

Other refusals:

- `nodes` with the local executor: `FAILED_PRECONDITION` (`distributed_unavailable`).
- `nodes` without `memory=` on a Platform without `NEST_SLURM_MEMORY_PER_GPU` (or
  `NEST_PLATFORM_<ID>_MEMORY_PER_GPU`): `FAILED_PRECONDITION`
  (`shape_memory_unset`), before anything is registered or submitted. Set
  `memory=` on the call, or the operator sets the memory per GPU; single-process
  calls are not affected.
- `nodes` against a deployed worker script older than protocol 3:
  `WorkerProtocolError`, before anything is staged. Only a Controller without a
  [worker bundle](deploy#worker-bundle) can hit this: update `scripts/worker.sbatch`
  in the Platform's legacy `project/` checkout.
- A GPU call when the Platform sets `INTERCONNECT_PREFLIGHT=fail` but the
  deployed worker script does not run the preflight: `WorkerProtocolError`,
  before anything is staged.
- `nodes=0` or a negative count: `ValueError` in the decorator.
- `nodes` against a Controller older than this release, or one whose
  `GetCapabilities` does not list `distributed`: `DistributedUnsupportedError` in
  the SDK, before anything is submitted (see [Requirements](#requirements)).
- `nodes` above 0 sent through `Execute` or `SubmitExecution` (an SDK built from
  `dev` before the distributed RPCs): `FAILED_PRECONDITION`
  (`distributed_rpc_required`), before anything is registered. Upgrade the SDK.

## Accounting

A distributed call reserves its whole allocation: `nodes × gpu` GPUs and
`nodes × ranks × cpu` CPUs, and counts against the per-request and per-Project
[admission limits](admission-limits) with those totals.

## Limitations

- Only rank 0's return value comes back; gather results to rank 0 yourself.
- One rank per GPU, the same count on every node. Other layouts (several GPUs per
  rank, heterogeneous nodes, MPI launchers) are not supported yet; `SubmitJob`
  batch scripts remain available to trusted users for those.
- `MASTER_ADDR` is the first node's host name as Slurm lists it; the interface
  NCCL and Gloo use for bootstrap is whatever that name resolves to.
- Detached calls (`.submit()`) accept `nodes` too, with the same rules.
- The CI suite runs ranks with an emulated `srun` on one machine, and the
  interconnect preflight against a fake device tree and verbs library. InfiniBand,
  NCCL, the preflight on real HCAs and cross-node behavior are verified only by
  live checks on an authorized allocation.
