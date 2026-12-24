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

if [[ "$LINK_MODE" != hardlink && "$LINK_MODE" != copy ]]; then
    echo "Link mode must be hardlink or copy: $LINK_MODE"
    exit 1
fi

if [[ "$NETWORK" != full && "$NETWORK" != none ]]; then
    echo "Compute network must be full or none: $NETWORK"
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
    echo "Nest work directory does not exist: $BASE"
    exit 1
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
    # SingularityCE reads no APPTAINER variable, where Apptainer reads them first, before
    # the SINGULARITY ones it also honors. So with any APPTAINER variable set, SingularityCE
    # could run with a different bind, home or container variable, or without a
    # restriction such as APPTAINER_CONTAINALL: it is refused. With none set, both read the
    # same SINGULARITY variables, with the same values.
        APPTAINER_VARIABLES=()
        for NAME in $(compgen -e); do
            [[ "$NAME" == APPTAINER* ]] && APPTAINER_VARIABLES+=("$NAME")
        done
        if ((${#APPTAINER_VARIABLES[@]} > 0)); then
            echo "error: $APPTAINER on $(hostname) would ignore the APPTAINER variables set for this job: ${APPTAINER_VARIABLES[*]:0:20}." >&2
            echo "Environment build failed; the runtime was not marked ready." >&2
            exit 1
        fi
        CONTAINER_RUN=("$APPTAINER_PATH" exec --no-oci)
    elif [[ ! "$CONTAINER_VERSION" =~ ^apptainer\ version\  ]]; then
        echo "error: $APPTAINER on $(hostname) is neither Apptainer nor SingularityCE 4 or later (it reports '${CONTAINER_VERSION:0:80}')." >&2
        echo "Environment build failed; the runtime was not marked ready." >&2
        exit 1
    fi
fi

# Exit status 4 means only the check above: the Controller attributes it to the operator
# (#427). From here on the build runs code from the caller's lockfile, so any exit with 4
# (a dependency, uv, or the verify step's Python) leaves with 1 instead. Exit status 5
# means only that `uv sync` failed with the network disabled (#435): set just before
# that exit, so a 5 from anywhere else (a dependency's .pth in the verify step's
# Python, a cache-hit check) also leaves with 1.
nest_offline_sync_failed=0
trap 'nest_exit=$?; if (( nest_exit == 4 || (nest_exit == 5 && nest_offline_sync_failed == 0) )); then exit 1; fi' EXIT

IMAGE="$BASE/images/uv-python314.sif"
ENV_DIR="$BASE/environments/$ENV_ID"

# Every container runs through container_exec: a clean environment, the work directory
# at /workspace, and none of the host home directory. HOME, the uv cache and the XDG
# cache are this deployment's own, under its work directory. Neither Apptainer nor
# SingularityCE lets --env set HOME, so --home names it; the job's host working
# directory is not in the container, so --pwd starts it in /workspace.
mkdir -p "$BASE/home" "$BASE/cache/uv"
container_exec() {
    "${CONTAINER_RUN[@]}" \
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

    if uses_git && ! container_exec "$IMAGE" git --version >/dev/null 2>&1; then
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
    container_exec \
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
        nest_offline_sync_failed=1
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
