#!/bin/bash
#SBATCH --job-name=nest-env-test
#SBATCH --partition=h200_256gpu
#SBATCH --nodes=1
#SBATCH --cpus-per-task=4
#SBATCH --mem=2G
#SBATCH --time=00:10:00
#SBATCH --output=env-%j.out
#
# No GPU directive: `uv sync` needs none. The Controller passes the Platform's
# NEST_*_ENV_BUILD_CPUS as --cpus-per-task, and --gpus-per-node and --partition
# only when the operator sets ENV_BUILD_GPUS or ENV_BUILD_PARTITION.

set -euo pipefail

# Exit status 9: this node can't run builds, whoever's environment it is (#435). The
# Controller reads this line for operators: one of a few fixed reasons and the node, never
# a path or a program's output.
nest_own_exit=0
node_failed() {
    echo "error: this node can't run builds: $1 on $(hostname)." >&2
    echo "Environment build failed; the runtime was not marked ready." >&2
    nest_own_exit=9
    exit 9
}

ENV_ID="${1:?Missing environment ID}"
BASE="${2:?Missing Nest work directory}"
# The Controller's ENV_LINK_MODE for this Platform.
LINK_MODE="${3:-copy}"
# The container program builds run on this Platform: its ENV_BUILD_APPTAINER, or
# without one its CONTAINER_EXECUTABLE. An absolute path, or a command name looked up
# on this node's PATH.
APPTAINER="${4:-apptainer}"
# The Controller's COMPUTE_NETWORK for this Platform: full, or none when compute nodes
# have no network. On none, uv sync runs offline, from the deployment's uv cache only,
# so a build that needs downloads fails at once (exit 5) instead of hanging (#435).
NETWORK="${5:-full}"
# The Platform's wheel store and the SHA-256 of this run's list in it, or neither. With
# them the build installs exactly the listed wheels from the store and nothing else.
STORE="${6:-}"
LIST_ID="${7:-}"

if [[ "$LINK_MODE" != hardlink && "$LINK_MODE" != copy ]]; then
    echo "Link mode must be hardlink or copy: $LINK_MODE"
    exit 1
fi

if [[ "$NETWORK" != full && "$NETWORK" != none ]]; then
    echo "Compute network must be full or none: $NETWORK"
    exit 1
fi

if [[ -n "$STORE$LIST_ID" ]] && ! (
    LC_ALL=C
    [[ "$STORE" =~ ^(/[A-Za-z0-9_+-][A-Za-z0-9._+-]*)+$ && "$LIST_ID" =~ ^[0-9a-f]{64}$ ]]
); then
    echo "Invalid wheel store or list"
    exit 1
fi

# The Controller's own rule for ENV_BUILD_APPTAINER (config._APPTAINER_COMMAND):
# characters no shell interprets, and no '..' component. The check runs in the C
# locale: under another locale a bracket range such as A-Z can match letters that are
# not ASCII.
if ! (
    LC_ALL=C
    [[ "$APPTAINER" =~ ^(/[A-Za-z0-9._+/-]+|[A-Za-z0-9_][A-Za-z0-9._+-]*)$ && "/$APPTAINER/" != *"/../"* ]]
); then
    printf 'Invalid container executable: %q\n' "$APPTAINER"
    exit 1
fi

if [[ ! "$ENV_ID" =~ ^[0-9a-f]{64}$ ]]; then
    echo "Invalid environment ID"
    exit 1
fi

if [[ "$BASE" != /* ]]; then
    echo "Nest work directory must be an absolute path: $BASE"
    exit 1
fi

if [[ ! -d "$BASE" ]]; then
    node_failed "the work directory is missing"
fi

# A batch job gets no login shell, so a PATH entry or module that puts apptainer on
# the login node's PATH may be missing here. Fail before anything else runs (#376).
# The line names `singularity` when that is the program looked for, `apptainer` otherwise.
if ! APPTAINER_PATH=$(command -v -- "$APPTAINER"); then
    if [[ "${APPTAINER##*/}" == singularity ]]; then PROGRAM=singularity; else PROGRAM=apptainer; fi
    echo "error: $PROGRAM not found on $(hostname) (looked for '$APPTAINER')." >&2
    echo "hint: set the Platform's ENV_BUILD_APPTAINER (NEST_SLURM_ENV_BUILD_APPTAINER or" >&2
    echo "hint: NEST_PLATFORM_<ID>_ENV_BUILD_APPTAINER) to its absolute path on the compute" >&2
    echo "hint: nodes, or ENV_BUILD_PARTITION to a partition whose nodes have it, or" >&2
    echo "hint: ENV_BUILD_EXCLUDE to keep builds off nodes that lack it. Without" >&2
    echo "hint: ENV_BUILD_APPTAINER, builds run the Platform's CONTAINER_EXECUTABLE" >&2
    echo "hint: (NEST_SLURM_CONTAINER_EXECUTABLE or NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE)." >&2
    echo "Environment build failed; the runtime was not marked ready." >&2
    exit 4
fi

# Every container starts with CONTAINER_RUN: Apptainer exactly as before, SingularityCE
# with --no-oci, so its native runtime runs whatever the host sets (SINGULARITY_OCI or
# `oci mode` in singularity.conf) and the options below mean what they mean for
# Apptainer (see scripts/worker.sbatch). Only a program named `singularity` is asked
# its version: Apptainer installs a `singularity` link to itself.
CONTAINER_RUN=("$APPTAINER_PATH" exec)
if [[ "${APPTAINER##*/}" == singularity ]]; then
    CONTAINER_VERSION=$("$APPTAINER_PATH" --version 2>/dev/null) || CONTAINER_VERSION=""
    if [[ "$CONTAINER_VERSION" =~ ^singularity-ce\ version\ ([4-9]|[1-9][0-9]+)\. ]]; then
        CONTAINER_RUN=("$APPTAINER_PATH" exec --no-oci)
    elif [[ ! "$CONTAINER_VERSION" =~ ^apptainer\ version\  ]]; then
        node_failed "the container program is neither Apptainer nor SingularityCE 4 or later"
    fi
fi

# Exit status 4 means only the check above: the Controller attributes it to the operator
# (#427). From here on the build runs code from the caller's lockfile, so any exit with 4
# (a dependency, uv, or the verify step's Python) leaves with 1 instead. Exit status 5
# means only that `uv sync` failed with the network disabled, and 6 to 8 only what
# store_failed says about the wheel store (#435): nest_own_exit is set just before
# those exits, so the same status from anywhere else (a dependency's .pth in the verify
# step's Python, a cache-hit check) also leaves with 1. So does 9 from anywhere but
# node_failed.
#
# The steps up to the cache check are the script's own and run nothing of the caller's:
# while nest_node_steps is 1, any failure is this node's.
nest_node_steps=1
JOB_WHEELS=""
nest_leave() {
    local status=$?
    # This job's links to the wheels. A job killed hard leaves them (#435).
    if [[ -n "$JOB_WHEELS" ]]; then rm -rf -- "$JOB_WHEELS" 2>/dev/null || true; fi
    if (( nest_node_steps && status != 0 && status != nest_own_exit )); then
        node_failed "a step before the build failed"
    fi
    if (( status >= 4 && status <= 9 && status != nest_own_exit )); then exit 1; fi
}
trap nest_leave EXIT

IMAGE="$BASE/images/uv-python314.sif"
ENV_DIR="$BASE/environments/$ENV_ID"

# Every container runs through container_exec: a clean environment, the work directory
# at /workspace, and none of the host home directory. HOME, the uv cache and the XDG
# cache are this deployment's own, under its work directory. Neither Apptainer nor
# SingularityCE lets --env set HOME, so --home names it; the job's host working
# directory is not in the container, so --pwd starts it in /workspace.
mkdir -p "$BASE/home" "$BASE/cache/uv"
# CONTAINER_LIMIT is empty but for try_container.
CONTAINER_LIMIT=()
container_exec() {
    ${CONTAINER_LIMIT[@]+"${CONTAINER_LIMIT[@]}"} "${CONTAINER_RUN[@]}" \
        --cleanenv \
        --home "$BASE/home" \
        --pwd /workspace \
        --env "UV_CACHE_DIR=/workspace/cache/uv" \
        --env "XDG_CACHE_HOME=/workspace/cache" \
        --bind "$BASE:/workspace" \
        "$@"
}

# Masks credentials that uv, Git or SSH may echo back from a URL, such as
# https://user:token@host/... or a GitHub token, before they reach the job log.
redact() {
    sed -E \
        -e 's#([A-Za-z][A-Za-z0-9+.-]*://)[^/@[:space:]]+@#\1***@#g' \
        -e 's#(gh[opsur]_|github_pat_)[A-Za-z0-9_]+#\1***#g'
}

# The worker supplies `nest` to every call from its own bundle, first on sys.path,
# so the build never installs the Nest distribution a uv.lock pins (the Main
# quickstart pins it from Git) and needs no git for it. Its dependencies are still
# installed. Both of its distribution names: `nest`, and `cerulean-nest` on PyPI.
SUPPLIED_PACKAGES=(nest cerulean-nest)

# The uv.lock packages other than ${SUPPLIED_PACKAGES[*]} that come from Git, one per line.
git_packages() {
    awk -v supplied=" ${SUPPLIED_PACKAGES[*]} " '
        /^\[\[package\]\]$/ { name = "" }
        /^name = "/ { name = $3; gsub(/"/, "", name) }
        /^source = \{ git = / && index(supplied, " " name " ") == 0 { print name }
    ' "$ENV_DIR/uv.lock"
}

# uv clones Git dependencies with the image's git executable.
uses_git() {
    [[ -n "$(git_packages)" ]]
}

# Identify container runtime
IMAGE_HASH=$(sha256sum "$IMAGE" | cut -d' ' -f1)
ARCH=$(uname -m)

RUNTIME_ID=$(
    printf '%s:%s' "$IMAGE_HASH" "$ARCH" |
    sha256sum | cut -d' ' -f1
)

RUNTIME_DIR="$ENV_DIR/runtimes/$RUNTIME_ID"
READY="$RUNTIME_DIR/.ready"
# The content of .ready says the runtime was built with the deployment's own home
# (container_exec). The Controller rebuilds a runtime whose .ready lacks it.
READY_MARK="nest-runtime-home: workdir"
# A second line in .ready: the venv holds files hardlinked with the uv cache. The
# Controller submits a build for such a runtime when ENV_LINK_MODE is copy.
SHARED_MARK="nest-venv-files: shared"

# The wheel store (#435). Its checks find accidents and earlier changes. Another job of
# the same user can still change a file between a check and its use.
#
# 6: the list or a wheel is missing or damaged. 7: this node or job can't use the store.
# 8: no space for copies. Never a fallback to another directory or the shared uv cache.
store_failed() {
    echo "error: $2." >&4
    echo "Environment build failed; the runtime was not marked ready." >&4
    nest_own_exit=$1
    exit "$1"
}

# Fails unless the path is a file or directory (f or d) of this user, not a symlink.
store_entry() {
    [[ "$(find "$1" -maxdepth 0 -printf '%y %U' 2>/dev/null)" == "$2 $EUID" ]]
}

# Reads the list once, checks what was read, and sets WHEELS to its file names and
# JOB_WHEELS to a directory of this job with those files, each checked there.
collect_wheels() {
    local list line name source part
    local copying=0 needed free work
    local -A listed=()
    for part in "" /wheels /lists /builds; do
        [[ "$(find "$STORE$part" -maxdepth 0 -printf '%y %U %m')" =~ ^"d $EUID "2?700$ ]] ||
            store_failed 7 "the wheel store is missing or unsafe on $(hostname)"
    done
    [[ "$(realpath -e -- "$STORE")" == "$STORE" ]] ||
        store_failed 7 "the wheel store's path has a symbolic link on $(hostname)"
    # Every function's container mounts the work directory.
    work=$(realpath -e -- "$BASE") || work=""
    if [[ "$work" != /* || "$STORE/" == "${work%/}/"* || "${work%/}/" == "$STORE/"* ]]; then
        store_failed 7 "the wheel store is not separate from the work directory"
    fi
    store_entry "$STORE/lists/$LIST_ID" f || store_failed 6 "the list of wheels is missing"
    list=$(cat -- "$STORE/lists/$LIST_ID") || store_failed 6 "the list of wheels is unreadable"
    # An empty list is an empty file; any other ends with one newline.
    if [[ -n "$list" ]]; then list+=$'\n'; fi
    [[ "$(printf '%s' "$list" | sha256sum | cut -d' ' -f1)" == "$LIST_ID" ]] ||
        store_failed 6 "the list of wheels was changed"

    # The names come from the user's uv.lock and become file names and arguments here.
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        name=${line:66}
        if ! (LC_ALL=C; [[ "$line" =~ ^[0-9a-f]{64}\ \ [A-Za-z0-9][A-Za-z0-9._+!-]{0,250}\.whl$ ]]) ||
            [[ -n "${listed[$name]:-}" ]]; then
            store_failed 6 "the list of wheels has an invalid name"
        fi
        listed[$name]=${line:0:64}
        WHEELS+=("$name")
    done <<< "$list"

    [[ "${SLURM_JOB_ID:-}" =~ ^[0-9]+$ ]] || store_failed 7 "the Slurm job ID is missing"
    part="$STORE/builds/$SLURM_JOB_ID"
    # A requeued job has the same ID and may have been killed before it cleaned up.
    if store_entry "$part" d; then rm -rf -- "$part" || true; fi
    mkdir -m 700 -- "$part" ||
        store_failed 7 "this job can't write to the wheel store on $(hostname)"
    JOB_WHEELS=$part

    for name in ${WHEELS[@]+"${WHEELS[@]}"}; do
        source="$STORE/wheels/${listed[$name]}"
        store_entry "$source" f || store_failed 6 "a wheel is missing from the store: $name"
        if (( ! copying )); then
            if ln -T -- "$source" "$JOB_WHEELS/$name"; then continue; fi
            # The filesystem has no hard links here: every wheel is copied.
            copying=1
            needed=0
            for part in ${WHEELS[@]+"${WHEELS[@]}"}; do
                [[ ! -e "$JOB_WHEELS/$part" ]] || continue
                line=$(find "$STORE/wheels/${listed[$part]}" -maxdepth 0 -type f -printf '%s') ||
                    line=""
                [[ -n "$line" ]] || store_failed 6 "a wheel is missing from the store: $part"
                needed=$((needed + line))
            done
            free=$(df -B1 --output=avail -- "$JOB_WHEELS" | tail -n 1 | tr -d ' ') || free=""
            if [[ "$free" =~ ^[0-9]+$ ]] && (( free < needed )); then
                store_failed 8 "the wheel store has no space for copies of the wheels"
            fi
        fi
        if ! cp -T -- "$source" "$JOB_WHEELS/$name"; then
            store_entry "$source" f || store_failed 6 "a wheel is missing from the store: $name"
            store_failed 8 "a wheel could not be copied; the store may be full"
        fi
    done

    if (( ${#WHEELS[@]} )); then
        printf '%s' "$list" |
            (cd "$JOB_WHEELS" && sha256sum --check --strict --status) ||
            store_failed 6 "a wheel in the store is damaged"
    fi
    echo "Wheels checked: ${#WHEELS[@]}"
# The user reads this log, and any program's error can name the store's path: only what
# store_failed writes to 4 is shown.
} 4>&2 2>/dev/null

# Ends what is left of the trial's process group $1, after up to $2 tenths of a second in
# which it may end by itself.
end_trial() {
    local group=$1 tries=$2 own
    # Never every process, nor this script's own group.
    own=$(< "/proc/$$/stat") || return 0
    read -r _ _ own _ <<< "${own##*) }"
    [[ "$group" =~ ^[1-9][0-9]*$ && "$own" =~ ^[0-9]+$ ]] || return 0
    (( group != 1 && group != own && group != $$ )) || return 0
    while (( tries-- > 0 )); do
        kill -0 -- "-$group" || return 0
        sleep 0.1
    done
    kill -KILL -- "-$group" || true
}

# Starts the container once as install_from_store does, with a command that needs nothing
# from the caller. So a node that can't start it isn't taken for a wheel that can't be
# installed, which would fail every run that waits for this build. It doesn't keep the
# runtime's lock.
#
# A start that takes 60 seconds gets TERM, and KILL 10 seconds later. timeout only waits
# for the process it started, so what that leaves is killed here: at once after a failure,
# and after 2 seconds if the container started. A process that made its own session or
# group isn't found, and is ended by Slurm, if at all.
try_container() {
    # exec makes timeout the background process itself. It leads its own process group, so
    # $! is also the group's ID.
    local CONTAINER_LIMIT=(exec timeout --kill-after=10 60) group status=0
    container_exec --bind "$JOB_WHEELS:/wheels:ro" "$IMAGE" true \
        < /dev/null > /dev/null 2>&1 9>&- &
    group=$!
    # An empty group is normal, and nobody needs bash's words about it or a killed process.
    {
        wait "$group" || status=$?
        end_trial "$group" "$(( status ? 0 : 20 ))"
    } 2> /dev/null
    (( status == 0 )) || node_failed "the container doesn't start"
}

install_from_store() {
    local status=0
    # Offline, without builds, dependencies, configuration or the shared uv cache,
    # which every job can write to. uv unpacks into its own temporary cache in
    # BUILD_HOME, on the venv's filesystem, so the files are linked and not copied;
    # they are the venv's alone once BUILD_HOME is gone.
    # The container program's own errors can name the store, such as a failed mount, so
    # its path is replaced.
    container_exec \
        --bind "$JOB_WHEELS:/wheels:ro" \
        "$IMAGE" \
        sh -c '
            set -eu
            runtime="/workspace/environments/$1/runtimes/$2"
            export HOME="$runtime/.build-home"
            export TMPDIR="$HOME"
            unset UV_CACHE_DIR XDG_CACHE_HOME
            export UV_NO_CACHE=1 UV_OFFLINE=1 UV_NO_CONFIG=1
            export UV_PYTHON_PREFERENCE=only-system UV_PYTHON_DOWNLOADS=never
            export UV_COLOR=always FORCE_COLOR=1
            shift 2
            uv venv "$runtime/.venv"
            for wheel; do set -- "$@" "/wheels/$wheel"; shift; done
            if [ "$#" -gt 0 ]; then
                uv pip install --python "$runtime/.venv/bin/python" --link-mode hardlink \
                    --no-index --no-deps --no-build "$@"
            fi
        ' sh "$ENV_ID" "$RUNTIME_ID" ${WHEELS[@]+"${WHEELS[@]}"} 2>&1 |
        redact | sed "s#${STORE//./\\.}#WHEEL_STORE#g" || status=$?
    rm -rf "$BUILD_HOME" 2>/dev/null
    if (( status != 0 )); then
        rm -rf "$RUNTIME_DIR/.venv"
        echo "error: installing the wheels failed with exit status $status." >&2
        echo "Environment build failed; the runtime was not marked ready." >&2
        exit 1
    fi
}

mkdir -p "$RUNTIME_DIR"

# Prevent concurrent environment builds
exec 9>"$RUNTIME_DIR/.build.lock"
flock -x 9

# A runtime built before container_exec, while containers still saw the host home,
# may link a uv-managed Python there, which containers no longer see. Keep it only if
# its Python still runs; otherwise rebuild it.
runtime_usable() {
    grep -qxF "$READY_MARK" "$READY" && return
    if container_exec "$IMAGE" \
        "/workspace/environments/$ENV_ID/runtimes/$RUNTIME_ID/.venv/bin/python" -c "" \
        >/dev/null 2>&1; then
        printf '%s\n' "$READY_MARK" > "$READY"
        return
    fi
    echo "Runtime Python does not run without the host home directory; rebuilding"
    return 1
}

# A copy keeps the read-only mode of a cache file that was ever hardlinked.
make_private_writable() {
    find "$RUNTIME_DIR/.venv" -type f -links 1 ! -perm -u+w -exec chmod u+w {} +
}

# Gives the venv its own copy of every shared file, without rebuilding it. Each file
# is replaced by an atomic rename, so jobs using the environment keep running, and
# the cache and other environments keep theirs. The copy is made under a new name
# from mktemp, never over a file that is already there.
unshare_files() {
    find "$RUNTIME_DIR/.venv" -type f -links +1 -exec sh -c '
        set -e
        copy=
        trap "rm -f -- \"\$copy\"" EXIT
        trap "exit 1" HUP INT TERM
        for file; do
            copy=$(mktemp "${file%/*}/.nest-unshare.XXXXXXXX")
            cp -p -- "$file" "$copy"
            chmod u+w "$copy"
            mv -f -- "$copy" "$file"
        done' sh {} +
    make_private_writable
}

# From here on the caller's code can run.
nest_node_steps=0
if [[ -f "$READY" && -d "$RUNTIME_DIR/.venv/lib" ]] && runtime_usable; then
    echo "Environment cache hit"
    if [[ "$LINK_MODE" == copy ]] && grep -qxF "$SHARED_MARK" "$READY"; then
        unshare_files
        printf '%s\n' "$READY_MARK" > "$READY"
        echo "Environment files are no longer shared with the uv cache"
    fi
else
    echo "Environment cache miss"

    rm -f "$READY"
    rm -rf "$RUNTIME_DIR/.venv"

    # Before anything is installed.
    WHEELS=()
    if [[ -n "$STORE" ]]; then
        collect_wheels
        try_container
    fi

    if [[ -z "$STORE" ]] && uses_git && ! container_exec "$IMAGE" git --version >/dev/null 2>&1; then
        echo "error: uv.lock pins Git dependencies, but $IMAGE has no git executable." >&2
        echo "hint: Git dependencies: $(git_packages | paste -sd, - | sed 's/,/, /g')." >&2
        echo "hint: rebuild the image from the Dockerfile's hpc-runtime target; see the" >&2
        echo "hint: Nest documentation, 'Build and roll out the HPC runtime image'." >&2
        echo "Environment build failed; the runtime was not marked ready." >&2
        exit 3
    fi

    # The build sees no operator credentials: HOME is an empty per-build directory
    # (no ~/.netrc, ~/.gitconfig, ~/.git-credentials or uv credential store), Git
    # ignores user and system configuration and never prompts, and SSH reads no
    # ssh_config, offers no keys, agent or Kerberos ticket, and keeps strict
    # host-key checking. TLS verification stays on. uv keeps its cache and Python
    # installations in the deployment's own directories (see container_exec).
    #
    # The venv uses the image's own Python, never one uv downloads or a managed
    # Python an earlier build installed: Nest unpickles each call with the Python
    # minor version of the client that pickled it, and the image carries that
    # version. A requires-python that excludes the image's Python fails here, not
    # at the first call (the client refuses one that excludes its own Python
    # before sending anything).
    BUILD_HOME="$RUNTIME_DIR/.build-home"
    rm -rf "$BUILD_HOME"
    mkdir -m 700 "$BUILD_HOME"

    status=0
    if [[ -n "$STORE" ]]; then install_from_store; fi
    [[ -n "$STORE" ]] || container_exec \
        "$IMAGE" \
        sh -c '
            set -eu

            cd "/workspace/environments/$1"

            export UV_PROJECT_ENVIRONMENT="/workspace/environments/$1/runtimes/$2/.venv"
            # uv copies instead, and says so, where it cannot hardlink.
            export UV_LINK_MODE="$3"
            export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"
            export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$HOME/.local/share/uv/python}"
            export UV_PYTHON_PREFERENCE=only-system
            export UV_PYTHON_DOWNLOADS=never
            # Colour for the Console build log (#381): this build only, never a user function.
            export UV_COLOR=always FORCE_COLOR=1

            export HOME="/workspace/environments/$1/runtimes/$2/.build-home"
            export GIT_CONFIG_NOSYSTEM=1
            export GIT_CONFIG_GLOBAL=/dev/null
            export GIT_TERMINAL_PROMPT=0
            export GIT_SSH_COMMAND="ssh -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentityAgent=none -o PubkeyAuthentication=no -o HostbasedAuthentication=no -o GSSAPIAuthentication=no"
            unset SSH_AUTH_SOCK GIT_ASKPASS SSH_ASKPASS

            # No network on the compute nodes: never try to reach an index or a Git host.
            if [ "$4" = none ]; then export UV_OFFLINE=1; fi

            # The rest of the arguments: the packages the worker supplies.
            shift 4
            for package; do set -- "$@" --no-install-package "$package"; shift; done
            uv sync --frozen --no-dev --no-install-project "$@"
        ' sh "$ENV_ID" "$RUNTIME_ID" "$LINK_MODE" "$NETWORK" "${SUPPLIED_PACKAGES[@]}" 2>&1 | redact || status=$?

    rm -rf "$BUILD_HOME"

    if (( status != 0 )) && [[ "$NETWORK" == none ]]; then
        rm -rf "$RUNTIME_DIR/.venv"
        echo "error: uv sync failed with exit status $status, with the network disabled." >&2
        echo "hint: this Platform's compute nodes have no network, so the build installs" >&2
        echo "hint: only packages already in this deployment's uv cache. A package missing" >&2
        echo "hint: from it is a common cause, not the only one: uv's error above says why." >&2
        echo "hint: See the Nest guide 'Run where compute nodes have no network'." >&2
        echo "Environment build failed; the runtime was not marked ready." >&2
        # The Controller reads this exit status from Slurm accounting, never this log.
        nest_own_exit=5
        exit 5
    fi

    if (( status != 0 )); then
        rm -rf "$RUNTIME_DIR/.venv"
        echo "error: uv sync failed with exit status $status." >&2
        echo "hint: if uv reports no interpreter satisfying requires-python: the" >&2
        echo "hint: environment is built only with the runtime image's Python." >&2

        if uses_git; then
            echo "hint: uv.lock pins Git dependencies. Compute nodes must reach each Git host" >&2
            echo "hint: (HTTPS, or SSH for ssh:// URLs); some clusters block outbound access" >&2
            echo "hint: from compute nodes. Builds use no operator credentials, so private" >&2
            echo "hint: repositories need separately approved access and are not supported yet." >&2
        fi

        echo "Environment build failed; the runtime was not marked ready." >&2
        exit "$status"
    fi

    # A hardlinked file is one file shared with the uv cache and with every other
    # environment that installed it: writing into it in place would change them all.
    # Without write permission such a write fails. Replacing or deleting the file
    # (uv, `uv cache clean`, rm) still works and leaves the other links as they are.
    find "$RUNTIME_DIR/.venv" -type f -links +1 -exec chmod a-w {} +
    make_private_writable

    # For operators; a failure to measure does not fail the build.
    find "$RUNTIME_DIR/.venv" -type f -printf '%n %b\n' |
        awk '{ kib = $2 / 2; total += kib; if ($1 > 1) shared += kib }
            END { printf "Environment size: venv %.1f MiB, %.1f MiB of it hardlinked\n",
                  total / 1024, shared / 1024 }' || true

    # Only mark ready after successful installation
    {
        printf '%s\n' "$READY_MARK"
        if [[ -n "$(find "$RUNTIME_DIR/.venv" -type f -links +1 -print -quit)" ]]; then
            printf '%s\n' "$SHARED_MARK"
        fi
    } > "$READY"
    echo "Environment ready"
fi

# Release lock
flock -u 9

# Verify environment
container_exec \
    "$IMAGE" \
    sh -c '
        PYTHON="/workspace/environments/$1/runtimes/$2/.venv/bin/python"

        "$PYTHON" -I -c "
import sys
assert sys.prefix != sys.base_prefix
print(\"Environment Python:\", sys.version.split()[0])
"
    ' sh "$ENV_ID" "$RUNTIME_ID"
