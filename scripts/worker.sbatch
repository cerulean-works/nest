#!/bin/bash
#SBATCH --job-name=nest-worker
#SBATCH --partition=h200_256gpu
#SBATCH --gpus-per-node=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=1G
#SBATCH --time=00:05:00
#SBATCH --output=worker-%j.out
#
# The Controller reads the next line before submitting; see nest.outcome.WORKER_PROTOCOL.
# Protocol 3 adds distributed calls (the eighth argument); see nest.outcome.DISTRIBUTED_PROTOCOL.
# Protocol 4 adds the caller's source archive; see nest.outcome.SOURCE_PROTOCOL.
# Protocol 5: the worker writes the function's own output to jobs/<path>/user.out (per
# rank ranks/<rank>/user.out); see nest.outcome.USER_OUTPUT_PROTOCOL.
# Protocol 6: a call in a project environment imports the worker's own nest, not the
# one its uv.lock pins; see nest.outcome.SUPPLIED_NEST_PROTOCOL.
# nest-worker-protocol: 7
# The next line says this script honors the interconnect preflight arguments (ninth
# to eleventh); see nest.interconnect. It runs on every GPU call: single-process and
# single-node (GPU health, model, driver/CUDA, ECC/XID, NVLink, peermem, settings)
# and multi-node (also the RDMA fabric check).
# nest-worker-interconnect-preflight: 1
# The next line says this script runs the preflight on every GPU call, single-process
# and single-node included, not only distributed calls.
# nest-worker-interconnect-preflight-all-gpu: 1
# The twelfth argument names the worker bundle the job runs: the Controller staged it
# at <work directory>/releases/<bundle ID>/ and submitted this script from there.
# Unset or empty (a Controller without a bundle) runs the legacy project/ checkout.
# The next line says this script applies the thirteenth argument: the structured srun
# step options of a distributed call's ranks (see nest.slurm_options).
# nest-worker-srun-options: 1
# The next line says this script runs the container program named by the fourteenth
# argument, the Platform's CONTAINER_EXECUTABLE. Unset or empty runs apptainer.
# nest-worker-container-executable: 1

set -euo pipefail

# When this job started, so the preflight can tell XID errors since this job started
# from older errors in the kernel log.
JOB_STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"
export JOB_STARTED_AT

# Receive unique execution ID
JOB_ID="${1:?Missing execution ID}"

echo "Received execution ID: [$JOB_ID]"
echo "Length: ${#JOB_ID}"
printf 'Shell-escaped value: %q\n' "$JOB_ID"

# Validate UUID format
if [[ ! "$JOB_ID" =~ ^[0-9a-f]{32}$ ]]; then
    echo "Invalid execution ID"
    exit 1
fi

# Receive optional environment ID
ENV_ID="${2:-}"
REQUEST_ID="${4:-}"
LOG_LEVEL="${5:-INFO}"
# GPUs per node the caller requested; unset when an older Controller submitted the job.
GPU_REQUEST="${6-}"
# Attempt number: its artifacts live in jobs/<execution ID>/attempts/<attempt>.
# Unset or empty (an older Controller, or the legacy jobs path) uses jobs/<execution ID>.
ATTEMPT="${7-}"
# `distributed`: run one rank per task with srun (protocol 3). Unset or empty: one process.
MODE="${8-}"

if [[ -n "$MODE" && "$MODE" != distributed ]]; then
    printf 'Invalid worker mode: %q\n' "$MODE"
    exit 1
fi

# Interconnect preflight of a distributed call: off, warn or fail, and its time limit
# in seconds. Unset (an older Controller) checks and warns. The Platform ID is
# recorded in the report only.
PREFLIGHT_MODE="${9:-warn}"
PREFLIGHT_TIMEOUT="${10:-60}"
PLATFORM_ID="${11-}"
if [[ ! "$PREFLIGHT_MODE" =~ ^(off|warn|fail)$ || ! "$PREFLIGHT_TIMEOUT" =~ ^[1-9][0-9]{0,2}$ ||
    ! "$PLATFORM_ID" =~ ^[a-z0-9_-]{0,64}$ ]]; then
    printf 'Invalid interconnect preflight: %q %q %q\n' "$PREFLIGHT_MODE" "$PREFLIGHT_TIMEOUT" "$PLATFORM_ID"
    exit 1
fi

# Structured srun options of the ranks' step, space-separated, such as
# "--cpu-bind=cores --mem-bind=local". Unset or empty passes none. Each word must be
# one of the closed vocabulary of nest.slurm_options; anything else stops the job
# before a rank starts. read -a never globs, so "*" in a distribution stays literal.
STEP_OPTIONS=()
if [[ "${13-}" == *$'\n'* ]]; then
    echo "Invalid srun step options: more than one line"
    exit 1
fi
read -r -a STEP_OPTIONS <<< "${13-}" || true
DISTRIBUTION_LEVEL='(block|cyclic|fcyclic|\*)'
# Guarded: bash before 4.4 treats an empty "${a[@]}" as unbound under set -u.
for option in ${STEP_OPTIONS[@]+"${STEP_OPTIONS[@]}"}; do
    if [[ ! "$option" =~ ^--(cpu-bind=(none|cores|threads|sockets|ldoms)|mem-bind=(none|local)|gpu-bind=none|hint=(compute_bound|memory_bound|multithread|nomultithread))$ &&
        ! "$option" =~ ^--distribution=(block|\*)(:$DISTRIBUTION_LEVEL){0,2}$ ]]; then
        printf 'Invalid srun step option: %q\n' "$option"
        exit 1
    fi
done
if (( ${#STEP_OPTIONS[@]} )) && [[ "$MODE" != distributed ]]; then
    echo "srun step options need a distributed call"
    exit 1
fi

if [[ -n "$ATTEMPT" ]]; then
    if [[ ! "$ATTEMPT" =~ ^[1-9][0-9]{0,8}$ ]]; then
        printf 'Invalid attempt number: %q\n' "$ATTEMPT"
        exit 1
    fi
    JOB_PATH="$JOB_ID/attempts/$ATTEMPT"
else
    JOB_PATH="$JOB_ID"
fi
echo "Artifact directory: jobs/$JOB_PATH"

echo "Nest worker job_id=${SLURM_JOB_ID:-unknown} execution_id=$JOB_ID request_id=${REQUEST_ID:-none} environment_id=${ENV_ID:-none}"

if [[ -n "$ENV_ID" ]]; then
    if [[ ! "$ENV_ID" =~ ^[0-9a-f]{64}$ ]]; then
        echo "Invalid environment ID"
        exit 1
    fi

    echo "Environment ID: [$ENV_ID]"
else
    echo "Environment ID: none"
fi

# The container program: apptainer, singularity (SingularityCE 4 or later), or an
# absolute path to either, of characters no shell interprets. Checked before anything
# runs, like every other argument, by the Controller's own rule
# (config.container_executable). The check runs in the C locale: under another locale
# a bracket range such as A-Z can match letters that are not ASCII.
CONTAINER="${14:-apptainer}"
if ! (
    LC_ALL=C
    [[ "$CONTAINER" =~ ^(apptainer|singularity|(/[A-Za-z0-9_.+-]{1,255}){0,63}/(apptainer|singularity))$ &&
        "/$CONTAINER/" != *"/./"* && "/$CONTAINER/" != *"/../"* && ${#CONTAINER} -le 1024 ]]
); then
    printf 'Invalid container executable: %q\n' "$CONTAINER"
    exit 1
fi

# Receive work directory from Controller
BASE="${3:?Missing Nest work directory}"

# Validate work directory
if [[ "$BASE" != /* ]]; then
    echo "Nest work directory must be an absolute path: $BASE"
    exit 1
fi

if [[ ! -d "$BASE" ]]; then
    echo "Nest work directory does not exist: $BASE"
    exit 1
fi

# Every container runs through container_exec: a clean environment, the work directory
# at /workspace, and none of the host home directory. HOME, the uv cache and the XDG
# cache are this deployment's own, under its work directory. Neither Apptainer nor
# SingularityCE lets --env set HOME, so --home names it; the job's host working
# directory is not in the container, so --pwd starts it in /workspace. srun tasks get
# it, and container_program, with `declare -f`.
#
# container_program sets CONTAINER_RUN to the program and options every container
# starts with, on the node it runs on: `apptainer` exactly as before; for SingularityCE,
# `--no-oci`, so its native runtime runs whatever the host sets (SINGULARITY_OCI or
# `oci mode` in singularity.conf), where the options above mean what they mean for
# Apptainer. A missing program stops the job before any container starts with 127,
# as a missing command does; a `singularity` that is neither SingularityCE 4 or later
# nor Apptainer stops it with 1.
container_program() {
    local path version
    if ! path=$(command -v -- "$CONTAINER"); then
        container_missing
    fi
    # The default runs as before: `apptainer exec`, looked up on PATH.
    [[ "$CONTAINER" == apptainer ]] && path=apptainer
    CONTAINER_RUN=("$path" exec)
    # Only a program named `singularity` is asked its version: Apptainer installs a
    # `singularity` link to itself.
    [[ "${CONTAINER##*/}" == singularity ]] || return 0
    version=$("$path" --version 2>/dev/null) || version=""
    if [[ "$version" =~ ^singularity-ce\ version\ ([4-9]|[1-9][0-9]+)\. ]]; then
        CONTAINER_RUN=("$path" exec --no-oci)
    elif [[ ! "$version" =~ ^apptainer\ version\  ]]; then
        echo "error: $CONTAINER on $(hostname) is neither Apptainer nor SingularityCE 4 or later (it reports '${version:0:80}')." >&2
        echo "hint: set the Platform's CONTAINER_EXECUTABLE (NEST_SLURM_CONTAINER_EXECUTABLE or NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE) to one that is." >&2
        exit 1
    fi
}
container_missing() {
    echo "error: ${CONTAINER##*/} not found on $(hostname) (looked for '$CONTAINER')." >&2
    echo "hint: set the Platform's CONTAINER_EXECUTABLE (NEST_SLURM_CONTAINER_EXECUTABLE or NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE) to the container program's absolute path on the compute nodes, or WORKER_EXCLUDE to keep jobs off nodes without it." >&2
    exit 127
}
mkdir -p "$BASE/home" "$BASE/cache/uv"
container_exec() {
    local -a CONTAINER_RUN
    container_program
    "${CONTAINER_RUN[@]}" \
        --cleanenv \
        --home "$BASE/home" \
        --pwd /workspace \
        --env "UV_CACHE_DIR=/workspace/cache/uv" \
        --env "XDG_CACHE_HOME=/workspace/cache" \
        --bind "$BASE:/workspace" \
        "$@"
}

# Worker bundle: verified before any of its code runs, so a copy that was changed,
# or is incomplete, is never used.
BUNDLE="${12-}"
BUNDLE_PY=""
verify_bundle() {
    # $1: directory, $2: bundle ID. Succeeds only for an exact, complete copy.
    [ -f "$1/SHA256SUMS" ] && [ ! -L "$1" ] || return 1
    [ "$(sha256sum < "$1/SHA256SUMS" | cut -d' ' -f1)" = "$2" ] || return 1
    (cd "$1" && sha256sum --quiet --strict --check SHA256SUMS) >/dev/null 2>&1 || return 1
    [ -z "$(find "$1" ! -type f ! -type d -print -quit)" ] || return 1
    [ -z "$(find "$1" -perm -0002 -print -quit)" ] || return 1
    [ "$(find "$1" -type f | wc -l)" -eq "$(( $(wc -l < "$1/SHA256SUMS") + 1 ))" ] || return 1
}
if [[ -n "$BUNDLE" ]]; then
    if [[ ! "$BUNDLE" =~ ^[0-9a-f]{64}$ ]]; then
        echo "Invalid worker bundle ID"
        exit 1
    fi
    BUNDLE_DIR="$BASE/releases/$BUNDLE"
    if ! verify_bundle "$BUNDLE_DIR" "$BUNDLE"; then
        echo "Worker bundle $BUNDLE_DIR is missing or does not match its checksums; nothing ran." >&2
        echo "hint: the Controller's log and diagnostics report the staged bundle." >&2
        exit 1
    fi
    read -r BUNDLE_MACHINE BUNDLE_PYTHON < "$BUNDLE_DIR/platform"
    if [[ "$(uname -m)" != "$BUNDLE_MACHINE" || ! "$BUNDLE_PYTHON" =~ ^cpython-3[0-9]{1,2}$ ]]; then
        echo "Worker bundle $BUNDLE is built for $BUNDLE_MACHINE $BUNDLE_PYTHON, but this node is $(uname -m)" >&2
        exit 1
    fi
    # The runtime image's interpreter for the bundle's compiled dependencies.
    BUNDLE_PY="python3.${BUNDLE_PYTHON#cpython-3}"
    echo "Worker bundle: [$BUNDLE] $BUNDLE_MACHINE $BUNDLE_PY"
else
    echo "Worker bundle: none; running the project/ checkout"
fi

# Resolve user Python environment
IMAGE="$BASE/images/uv-python314.sif"

# The runtime image's SHA-256, computed from the image itself. Prints the digest;
# returns 1 when the image cannot be read or hashed.
image_real_sha256() {
    local hash
    hash="$(sha256sum "$IMAGE" | cut -d' ' -f1)" || return 1
    [[ "$hash" =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '%s\n' "$hash"
}

# The runtime image's SHA-256 for preflight provenance only, cached under the work
# directory by its size, mtime and inode so repeated GPU calls without a project
# environment do not hash the whole image again. Never used for the environment's
# runtime identity. Prints the digest; returns 1 when the image cannot be stat'ed
# or hashed.
image_digest_cached() {
    local stamp cache cached_stamp="" cached_hash="" hash tmp
    stamp="$(stat -c '%s:%Y:%i' "$IMAGE")" || return 1
    cache="$BASE/cache/image-sha256"
    if [[ -f "$cache" ]]; then
        { IFS= read -r cached_stamp; IFS= read -r cached_hash; } < "$cache" || true
        if [[ "$cached_stamp" == "$stamp" && "$cached_hash" =~ ^[0-9a-f]{64}$ ]]; then
            printf '%s\n' "$cached_hash"
            return 0
        fi
    fi
    hash="$(image_real_sha256)" || return 1
    if tmp="$(mktemp "$BASE/cache/image-sha256.XXXXXX" 2>/dev/null)"; then
        if printf '%s\n%s\n' "$stamp" "$hash" > "$tmp" 2>/dev/null &&
            mv -f "$tmp" "$cache" 2>/dev/null; then
            :
        else
            rm -f "$tmp" 2>/dev/null || true
        fi
    fi
    printf '%s\n' "$hash"
}

if [[ -n "$ENV_ID" ]]; then

    # Calculate runtime identity from the real image digest, never the cache.
    IMAGE_HASH="$(image_real_sha256)"
    ARCH=$(uname -m)

    RUNTIME_ID=$(
        printf '%s:%s' "$IMAGE_HASH" "$ARCH" |
        sha256sum |
        cut -d' ' -f1
    )

    # Resolve environment directory
    RUNTIME_DIR="$BASE/environments/$ENV_ID/runtimes/$RUNTIME_ID"

    READY="$RUNTIME_DIR/.ready"
    USER_PYTHON="$RUNTIME_DIR/.venv/bin/python"

    # Verify environment is ready
    if [[ ! -f "$READY" ]]; then
        echo "Environment is not ready: $RUNTIME_DIR"
        exit 1
    fi

    # Python may be a symlink into the container image
    if [[ ! -L "$USER_PYTHON" && ! -f "$USER_PYTHON" ]]; then
        echo "Environment Python not found: $USER_PYTHON"
        exit 1
    fi

    echo "Runtime ID: [$RUNTIME_ID]"
    echo "User Python: [$USER_PYTHON]"
    echo "Environment verified"
fi

# Resolve Python path inside the container
USER_PYTHON_CONTAINER=""

if [[ -n "$ENV_ID" ]]; then
    USER_PYTHON_CONTAINER="/workspace/environments/$ENV_ID/runtimes/$RUNTIME_ID/.venv/bin/python"

    echo "User Python (container): [$USER_PYTHON_CONTAINER]"
fi

# Decide GPU passthrough from the request and Slurm's allocation of the node a task
# runs on.
#
# The `#SBATCH --gpus-per-node` directive above is only a default: the job can hold
# GPUs that the caller did not ask for. NVIDIA passthrough (`--nv`) is enabled only
# for an explicit request, and the container sees exactly the devices Slurm assigned
# (`CUDA_VISIBLE_DEVICES`, copied verbatim across `--cleanenv`). Slurm's cgroup
# device constraints remain the isolation boundary; environment variables are not.
if [[ -z "$GPU_REQUEST" ]]; then
    echo "GPU request: not passed by the Controller; running CPU-only without NVIDIA passthrough"
    GPU_REQUEST=0
elif [[ ! "$GPU_REQUEST" =~ ^(0|[1-9][0-9]{0,3})$ ]]; then
    printf 'Invalid GPU request: %q\n' "$GPU_REQUEST"
    exit 1
fi

gpu_error() {
    echo "GPU allocation error: $*" >&2
    echo "No GPU was exposed and the user function did not run." >&2
    exit 1
}

# Sets GPU_ARGS for this node's allocation. A distributed call runs it in every task,
# on every node, since each node has its own allocation.
gpu_setup() {
    GPU_ARGS=()

    if (( GPU_REQUEST == 0 )); then
        if [[ "${SLURM_GPUS_ON_NODE:-0}" != 0 ]]; then
            echo "CPU-only request: the ${SLURM_GPUS_ON_NODE} GPU(s) this job holds are not exposed"
        fi

        # Hide devices from CUDA even if a library inside the image could reach them.
        GPU_ARGS=(--env "CUDA_VISIBLE_DEVICES=")
        echo "GPU mode: disabled (gpu=0)"
        return
    fi

    [[ -n "${SLURM_JOB_ID:-}" ]] ||
        gpu_error "gpu=$GPU_REQUEST requires a Slurm allocation, but SLURM_JOB_ID is unset"

    local allocated="${SLURM_GPUS_ON_NODE-}"
    [[ "$allocated" =~ ^[0-9]+$ ]] ||
        gpu_error "Slurm did not report the GPUs allocated on this node" \
            "(SLURM_GPUS_ON_NODE=${SLURM_GPUS_ON_NODE-<unset>})"

    (( allocated >= GPU_REQUEST )) ||
        gpu_error "gpu=$GPU_REQUEST was requested, but Slurm allocated $allocated GPU(s) on this node"

    [[ -n "${CUDA_VISIBLE_DEVICES+set}" ]] ||
        gpu_error "Slurm did not set CUDA_VISIBLE_DEVICES for this allocation; Nest will not" \
            "expose GPUs without the scheduler's device mapping"

    [[ -n "$CUDA_VISIBLE_DEVICES" ]] ||
        gpu_error "CUDA_VISIBLE_DEVICES is empty although Slurm allocated $allocated GPU(s)"

    local -a visible
    local -A seen=()
    local device
    IFS=, read -r -a visible <<< "$CUDA_VISIBLE_DEVICES"

    for device in "${visible[@]}"; do
        # Ordinals, or GPU and MIG UUIDs as Slurm writes them.
        [[ "$device" =~ ^([0-9]+|(GPU|MIG)-[0-9A-Za-z/-]+)$ ]] ||
            gpu_error "CUDA_VISIBLE_DEVICES contains an unrecognized device '$device'"
        [[ -z "${seen[$device]+set}" ]] ||
            gpu_error "CUDA_VISIBLE_DEVICES lists device '$device' more than once"
        seen[$device]=1
    done

    (( ${#visible[@]} == allocated )) ||
        gpu_error "CUDA_VISIBLE_DEVICES lists ${#visible[@]} device(s), but Slurm allocated" \
            "$allocated GPU(s) on this node"

    if (( allocated > GPU_REQUEST )); then
        echo "GPU allocation: Slurm allocated $allocated GPU(s) for gpu=$GPU_REQUEST; exposing the allocation as assigned"
    fi

    GPU_ARGS=(--nv --env "CUDA_VISIBLE_DEVICES=$CUDA_VISIBLE_DEVICES")

    # Device numbering depends on the order the site configured, so keep it.
    if [[ -n "${CUDA_DEVICE_ORDER:-}" ]]; then
        [[ "$CUDA_DEVICE_ORDER" =~ ^(FASTEST_FIRST|PCI_BUS_ID)$ ]] ||
            gpu_error "CUDA_DEVICE_ORDER has an unsupported value '$CUDA_DEVICE_ORDER'"
        GPU_ARGS+=(--env "CUDA_DEVICE_ORDER=$CUDA_DEVICE_ORDER")
    fi

    if ! command -v nvidia-smi >/dev/null 2>&1 && [[ ! -e /dev/nvidiactl ]]; then
        echo "GPU warning: no nvidia-smi or /dev/nvidiactl on $(hostname); the NVIDIA driver may be missing" >&2
    fi

    echo "GPU mode: enabled requested=$GPU_REQUEST allocated=$allocated CUDA_VISIBLE_DEVICES=$CUDA_VISIBLE_DEVICES"
}

# Runs Nest's own Python in the container: `nest_python SYNC [container options] --
# [python arguments]`. A bundle job runs the image's interpreter on the bundle's
# site directory, writing nothing into the bundle. A legacy job runs `uv run` in the
# project/ checkout; SYNC `no-sync` adds --no-sync there.
nest_python() {
    local sync="$1"
    shift
    local -a container=()
    while (( $# )) && [[ "$1" != -- ]]; do container+=("$1"); shift; done
    (( $# )) && shift

    if [[ -n "$BUNDLE" ]]; then
        container_exec \
            "${container[@]}" \
            --env "PYTHONPATH=/workspace/releases/$BUNDLE/site" \
            --env PYTHONNOUSERSITE=1 \
            --env PYTHONDONTWRITEBYTECODE=1 \
            --env PYTHONSAFEPATH=1 \
            "$IMAGE" \
            sh -c 'cd /workspace && exec "$@"' sh "$BUNDLE_PY" "$@"
    else
        local -a uv=(--frozen --no-dev)
        [[ "$sync" == no-sync ]] && uv+=(--no-sync)
        container_exec \
            "${container[@]}" \
            "$IMAGE" \
            sh -c 'cd /workspace/project && exec uv run "$@"' sh "${uv[@]}" python "$@"
    fi
}

# Runs `nest.worker` once in the container, writing the result to jobs/<path>/<$1>.
# The second argument is `sync` or `no-sync` (see nest_python); further arguments are
# extra `container_exec` options.
run_worker() {
    local output="$1" sync="$2"
    shift 2

    nest_python "$sync" \
        "${GPU_ARGS[@]}" \
        "$@" \
        --env "NEST_GPU_REQUESTED=$GPU_REQUEST" \
        --env "NEST_REQUEST_ID=$REQUEST_ID" \
        --env "NEST_LOG_LEVEL=$LOG_LEVEL" \
        -- -m nest.worker \
        "/workspace/jobs/$JOB_PATH/input.pkl" \
        "/workspace/jobs/$JOB_PATH/$output" \
        ${USER_PYTHON_CONTAINER:+"$USER_PYTHON_CONTAINER"}
}

# One rank of a distributed call, run by srun in each task. Every rank sees all of its
# node's GPUs (the job holds them per node, never per task) and picks one by
# LOCAL_RANK, so NCCL can use peer-to-peer transfers between them.
run_rank() {
    local rank="${SLURM_PROCID-}" local_rank="${SLURM_LOCALID-}" node_rank="${SLURM_NODEID-}"
    [[ "$rank" =~ ^[0-9]+$ && "$local_rank" =~ ^[0-9]+$ && "$node_rank" =~ ^[0-9]+$ ]] || {
        echo "srun did not set SLURM_PROCID, SLURM_LOCALID and SLURM_NODEID" >&2
        exit 1
    }
    gpu_setup
    mkdir -p "$BASE/jobs/$JOB_PATH/ranks/$rank"
    local -a ranks=(
        --env "NEST_DISTRIBUTED=1"
        --env "RANK=$rank"
        --env "LOCAL_RANK=$local_rank"
        --env "NODE_RANK=$node_rank"
        --env "WORLD_SIZE=$NEST_WORLD_SIZE"
        --env "LOCAL_WORLD_SIZE=$NEST_TASKS_PER_NODE"
        --env "NNODES=$NEST_NNODES"
        --env "MASTER_ADDR=$NEST_MASTER_ADDR"
        --env "MASTER_PORT=$NEST_MASTER_PORT"
    )
    if (( rank > 0 )); then
        # Only rank 0's value is returned: the others record only whether they raised.
        ranks+=(--env "NEST_DISCARD_RESULT=1")
    fi
    # The batch step already synced a legacy checkout: ranks only read it.
    run_worker "ranks/$rank/output.pkl" no-sync "${ranks[@]}"
}

# Records that the interconnect preflight did not run, and why (a constant phrase).
skip_preflight() {
    local report="$BASE/jobs/$JOB_PATH/interconnect.json"
    printf '{"nest_interconnect":1,"status":"SKIPPED","reason":"%s","platform_id":"%s","slurm_job_id":"%s","recorded_at":"%s"}\n' \
        "$1" "$PLATFORM_ID" "${SLURM_JOB_ID:-}" "$(date -u +%Y-%m-%dT%H:%M:%S+00:00)" > "$report.tmp"
    mv -f "$report.tmp" "$report"
    echo "Interconnect preflight status=SKIPPED: $1"
}

# Records what the function/ranks' container sees of one node: GPU visibility and
# health, communication environment and RDMA fabric (see nest.interconnect). Reads
# only; opens no device. Run once per node via srun for multi-node calls, or directly
# on the batch node for single-process and single-node calls (node 0). $1 overrides
# the node number; unset uses Slurm's SLURM_NODEID in an srun task.
probe_node() {
    local node="${1:-${SLURM_NODEID:?}}"
    gpu_setup
    nest_python no-sync "${GPU_ARGS[@]}" \
        --env "NEST_GPU_REQUESTED=$GPU_REQUEST" \
        --env "NEST_INTERCONNECT_NODES=${NEST_PREFLIGHT_NODES:-1}" \
        --env "NEST_PREFLIGHT_JOB_STARTED_AT=$JOB_STARTED_AT" -- \
        -m nest.interconnect probe \
        "/workspace/jobs/$JOB_PATH/interconnect/node-${node}.json"
}

# Summarizes the per-node reports in the container. Runs under `timeout` in
# run_preflight, which exports the helper functions it declares and passes these
# six arguments plus the Slurm job ID.
summarize_preflight() {
    local mode="$1" nodes="$2" probe_status="$3" image_sha256="$4" started_at="$5"
    local platform="$6" slurm_job="$7"
    nest_python no-sync --env "CUDA_VISIBLE_DEVICES=" --env "NEST_LOG_LEVEL=$LOG_LEVEL" \
        --env "NEST_PREFLIGHT_PLATFORM=$platform" \
        --env "NEST_PREFLIGHT_SLURM_JOB=$slurm_job" \
        --env "NEST_PREFLIGHT_IMAGE_SHA256=$image_sha256" \
        --env "NEST_PREFLIGHT_STARTED_AT=$started_at" -- \
        -m nest.interconnect summarize "/workspace/jobs/$JOB_PATH" "$mode" \
        "$nodes" "$probe_status"
}

# Runs the preflight for a GPU call of $1 nodes, before the function or ranks start.
# In fail mode a result other than PASS publishes a classified error as the call's
# result (exit status 3). Warn mode records a failed summary and proceeds; off mode
# and CPU-only calls never call this. Both probe and summary are bounded by the
# Platform's preflight timeout.
run_preflight() {
    local nodes="$1"
    export NEST_PREFLIGHT_NODES="$nodes"
    rm -rf "$BASE/jobs/$JOB_PATH/interconnect"
    mkdir -p "$BASE/jobs/$JOB_PATH/interconnect"
    PREFLIGHT_STARTED_AT="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"
    echo "Interconnect preflight mode=$PREFLIGHT_MODE timeout=${PREFLIGHT_TIMEOUT}s nodes=$nodes"
    HOST_NCCL="$(compgen -e NCCL_ || true)"
    if [[ -n "$HOST_NCCL" ]]; then
        echo "Host NCCL settings not passed into the containers (--cleanenv): ${HOST_NCCL//$'\n'/,}"
    fi
    local probe_status=0
    if (( nodes > 1 )); then
        timeout --kill-after=10 "$PREFLIGHT_TIMEOUT" \
            srun --ntasks="$nodes" --ntasks-per-node=1 --cpus-per-task=1 \
            bash -c "set -euo pipefail; $(declare -f container_program container_missing container_exec gpu_error gpu_setup nest_python probe_node); probe_node" ||
            probe_status=$?
    else
        timeout --kill-after=10 "$PREFLIGHT_TIMEOUT" \
            bash -c "set -euo pipefail; $(declare -f container_program container_missing container_exec gpu_error gpu_setup nest_python probe_node); probe_node 0" ||
            probe_status=$?
    fi
    # Preflight provenance: reuse the real hash the runtime step computed, else
    # use the cached digest only for the report's image_sha256.
    local image_sha256="${IMAGE_HASH:-}"
    if [[ -z "$image_sha256" ]]; then
        image_sha256="$(image_digest_cached 2>/dev/null || true)"
    fi
    local preflight_status=0
    timeout --kill-after=10 "$PREFLIGHT_TIMEOUT" \
        bash -c "set -euo pipefail; $(declare -f container_program container_missing container_exec nest_python summarize_preflight); summarize_preflight \"\$@\"" _ \
        "$PREFLIGHT_MODE" "$nodes" "$probe_status" "$image_sha256" "$PREFLIGHT_STARTED_AT" \
        "$PLATFORM_ID" "${SLURM_JOB_ID:-}" ||
        preflight_status=$?
    if (( preflight_status != 0 && preflight_status != 3 )); then
        echo "Interconnect preflight could not be summarized status=$preflight_status" >&2
        if [[ "$PREFLIGHT_MODE" == fail ]]; then
            exit 1
        fi
        # warn never stops the call: start the function/ranks without a report.
        if [[ "$MODE" == distributed ]]; then
            echo "Interconnect preflight mode=warn: starting the ranks anyway" >&2
        else
            echo "Interconnect preflight mode=warn: starting the function anyway" >&2
        fi
        preflight_status=0
    fi
    PREFLIGHT_STATUS=$preflight_status
}

# Protocol 4: verify and extract the caller's source archive, once per job, before the
# call or any rank starts; the worker puts it on sys.path. Jobs without source skip it.
if [[ -f "$BASE/jobs/$JOB_PATH/source.json" ]]; then
    nest_python sync --env "CUDA_VISIBLE_DEVICES=" --env "NEST_LOG_LEVEL=$LOG_LEVEL" -- \
        -m nest.worker --extract-source "/workspace/jobs/$JOB_PATH"
fi

if [[ "$MODE" != distributed ]]; then
    gpu_setup
    export CONTAINER BASE IMAGE BUNDLE BUNDLE_PY JOB_PATH USER_PYTHON_CONTAINER GPU_REQUEST REQUEST_ID LOG_LEVEL
    PREFLIGHT_STATUS=0
    if [[ "$PREFLIGHT_MODE" == off ]]; then
        skip_preflight "disabled by the Platform"
    elif (( GPU_REQUEST == 0 )); then
        skip_preflight "CPU-only call"
    else
        run_preflight 1
    fi
    if (( PREFLIGHT_STATUS == 3 )); then
        # The refusal is the call's result, already published with its outcome.
        test -s "$BASE/jobs/$JOB_PATH/output.pkl"
        test -s "$BASE/jobs/$JOB_PATH/outcome.json"
        echo "Interconnect preflight refused the call; no function was started"
        exit 0
    fi
    run_worker output.pkl sync
else
    NEST_NNODES="${SLURM_NNODES:?Slurm did not set SLURM_NNODES}"
    NEST_WORLD_SIZE="${SLURM_NTASKS:?Slurm did not set SLURM_NTASKS}"
    NEST_TASKS_PER_NODE="${SLURM_NTASKS_PER_NODE:?Slurm did not set SLURM_NTASKS_PER_NODE}"
    [[ "$NEST_NNODES$NEST_WORLD_SIZE$NEST_TASKS_PER_NODE" =~ ^[0-9]+$ ]] || {
        echo "Unexpected Slurm task layout: nodes=$NEST_NNODES tasks=$NEST_WORLD_SIZE per_node=$NEST_TASKS_PER_NODE" >&2
        exit 1
    }
    # Rank 0 runs on the first node; a port derived from the job ID keeps two jobs
    # sharing that node apart. 20000-29999 stays below Linux's ephemeral port range
    # (32768 and up), where an outbound connection could already hold the port.
    # Read the whole list: `| head -n 1` under pipefail fails the job whenever head
    # exits before scontrol finishes writing (SIGPIPE).
    NEST_MASTER_ADDR="$(scontrol show hostnames "$SLURM_JOB_NODELIST")"
    NEST_MASTER_ADDR="${NEST_MASTER_ADDR%%$'\n'*}"
    [[ -n "$NEST_MASTER_ADDR" ]] || { echo "Cannot resolve the first node of $SLURM_JOB_NODELIST" >&2; exit 1; }
    NEST_MASTER_PORT=$(( 20000 + SLURM_JOB_ID % 10000 ))
    echo "Distributed call nodes=$NEST_NNODES world_size=$NEST_WORLD_SIZE tasks_per_node=$NEST_TASKS_PER_NODE master=$NEST_MASTER_ADDR:$NEST_MASTER_PORT"

    # A legacy checkout: sync its environment once, here, so the ranks never write it
    # at once. A bundle has nothing to sync.
    GPU_ARGS=(--env "CUDA_VISIBLE_DEVICES=")
    if [[ -z "$BUNDLE" ]]; then
        nest_python sync "${GPU_ARGS[@]}" -- -c ""
    fi

    export CONTAINER BASE IMAGE BUNDLE BUNDLE_PY JOB_PATH USER_PYTHON_CONTAINER GPU_REQUEST REQUEST_ID LOG_LEVEL \
        NEST_NNODES NEST_WORLD_SIZE NEST_TASKS_PER_NODE NEST_MASTER_ADDR NEST_MASTER_PORT

    # Interconnect preflight, before any rank starts. Off and CPU-only calls record
    # SKIPPED; single-node and multi-node GPU calls are checked (single-node uses
    # one direct probe, multi-node one srun task per node).
    PREFLIGHT_STATUS=0
    if [[ "$PREFLIGHT_MODE" == off ]]; then
        skip_preflight "disabled by the Platform"
    elif (( GPU_REQUEST == 0 )); then
        skip_preflight "CPU-only call"
    else
        run_preflight "$NEST_NNODES"
    fi

    if (( PREFLIGHT_STATUS == 3 )); then
        # The refusal is the call's result, already published with its outcome.
        test -s "$BASE/jobs/$JOB_PATH/output.pkl"
        test -s "$BASE/jobs/$JOB_PATH/outcome.json"
        echo "Interconnect preflight refused the call; no rank was started"
        exit 0
    fi

    # One task per rank. A rank that exits non-zero kills the rest (--kill-on-bad-exit),
    # instead of leaving them blocked in a collective until the time limit. That
    # includes a rank whose function raised: it records the error, then exits with
    # nest.outcome.RANK_RAISED_EXIT. A non-zero srun status therefore does not fail
    # the job by itself; the merge below decides.
    # The call's structured step options, validated above, apply to the ranks only,
    # never to the interconnect probe.
    SRUN_STATUS=0
    if (( ${#STEP_OPTIONS[@]} )); then
        echo "Rank step options: ${STEP_OPTIONS[*]}"
    fi
    srun --kill-on-bad-exit=1 \
        --ntasks-per-node="$NEST_TASKS_PER_NODE" \
        --cpus-per-task="${SLURM_CPUS_PER_TASK:-1}" \
        ${STEP_OPTIONS[@]+"${STEP_OPTIONS[@]}"} \
        bash -c "set -euo pipefail; $(declare -f container_program container_missing container_exec gpu_error gpu_setup nest_python run_worker run_rank); run_rank" ||
        SRUN_STATUS=$?
    echo "Ranks finished srun_status=$SRUN_STATUS"

    # The call's result: rank 0's value, or the lowest raising rank's error, which
    # completes the job as an application error. With a lost rank and no raised one,
    # the merge fails and so does the job.
    GPU_ARGS=(--env "CUDA_VISIBLE_DEVICES=")
    nest_python no-sync "${GPU_ARGS[@]}" --env "NEST_LOG_LEVEL=$LOG_LEVEL" -- \
        -m nest.worker --merge-ranks "/workspace/jobs/$JOB_PATH" "$NEST_WORLD_SIZE"
fi

# Both the result and its outcome record must exist for the job to complete.
test -s "$BASE/jobs/$JOB_PATH/output.pkl"
test -s "$BASE/jobs/$JOB_PATH/outcome.json"

echo "Worker finished successfully"
