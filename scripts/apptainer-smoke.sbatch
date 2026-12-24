#!/bin/bash
#SBATCH --job-name=nest-apptainer
#SBATCH --partition=8gpus
#SBATCH --gpus-per-node=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=1G
#SBATCH --time=00:02:00
#SBATCH --output=apptainer-%j.out

set -euo pipefail

BASE="${1:?Missing Nest work directory}"
# Optional candidate image, so a new SIF can be checked before it replaces the
# deployed one. Defaults to the deployed image.
IMAGE="${2:-$BASE/images/uv-python314.sif}"
# Optional container program: the Platform's CONTAINER_EXECUTABLE (apptainer, the
# default, singularity, or an absolute path to either).
CONTAINER="${3:-apptainer}"

# The rule worker.sbatch applies (config.container_executable), in the C locale for the
# same reason.
if ! (
    LC_ALL=C
    [[ "$CONTAINER" =~ ^(apptainer|singularity|(/[A-Za-z0-9_.+-]{1,255}){0,63}/(apptainer|singularity))$ &&
        "/$CONTAINER/" != *"/./"* && "/$CONTAINER/" != *"/../"* && ${#CONTAINER} -le 1024 ]]
); then
    printf 'Invalid container executable: %q\n' "$CONTAINER"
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

if [[ ! -r "$IMAGE" ]]; then
    echo "Image not found: $IMAGE"
    exit 1
fi

# Every probe runs through container_exec, as Nest's jobs do: a clean environment,
# the work directory at /workspace, and none of the host home directory. HOME, the
# uv cache and the XDG cache are this deployment's own, under its work directory.
# Neither Apptainer nor SingularityCE lets --env set HOME, so --home names it; --pwd
# starts the container in /workspace. SingularityCE runs with --no-oci, as in
# worker.sbatch.
if ! CONTAINER_PATH=$(command -v -- "$CONTAINER"); then
    echo "error: ${CONTAINER##*/} not found on $(hostname) (looked for '$CONTAINER')." >&2
    exit 127
fi
[[ "$CONTAINER" == apptainer ]] && CONTAINER_PATH=apptainer
CONTAINER_RUN=("$CONTAINER_PATH" exec)
if [[ "${CONTAINER##*/}" == singularity ]]; then
    CONTAINER_VERSION=$("$CONTAINER_PATH" --version 2>/dev/null) || CONTAINER_VERSION=""
    if [[ "$CONTAINER_VERSION" =~ ^singularity-ce\ version\ ([4-9]|[1-9][0-9]+)\. ]]; then
        # As in worker.sbatch: no APPTAINER variable, which SingularityCE would ignore.
        APPTAINER_VARIABLES=()
        for NAME in $(compgen -e); do
            [[ "$NAME" == APPTAINER* ]] && APPTAINER_VARIABLES+=("$NAME")
        done
        if ((${#APPTAINER_VARIABLES[@]} > 0)); then
            echo "error: $CONTAINER would ignore the APPTAINER variables set here: ${APPTAINER_VARIABLES[*]:0:20}." >&2
            exit 1
        fi
        CONTAINER_RUN=("$CONTAINER_PATH" exec --no-oci)
    elif [[ ! "$CONTAINER_VERSION" =~ ^apptainer\ version\  ]]; then
        echo "error: $CONTAINER is neither Apptainer nor SingularityCE 4 or later (it reports '${CONTAINER_VERSION:0:80}')." >&2
        exit 1
    fi
fi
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

echo "=== Image ==="
echo "Path: $IMAGE"
echo "SHA-256: $(sha256sum "$IMAGE" | cut -d' ' -f1)"

echo "=== Host ==="
hostname
python3 --version

echo "=== Container ==="
echo "Program: $CONTAINER ($("$CONTAINER_PATH" --version))"
container_exec "$IMAGE" python --version
container_exec "$IMAGE" uv --version
# Git, the CA bundle and the SSH client are required for uv Git dependencies.
container_exec "$IMAGE" git --version
container_exec "$IMAGE" ssh -V
container_exec "$IMAGE" test -s /etc/ssl/certs/ca-certificates.crt

# Triton builds a small CPython extension with the image's C compiler at run time
# (torch.compile, FlashAttention kernels); build and import one the same way.
cc_check='
set -eu
dir=$(mktemp -d)
trap "rm -rf \"\$dir\"" EXIT
printf "%s\n" "#include <Python.h>" \
    "static struct PyModuleDef m = {PyModuleDef_HEAD_INIT, \"nest_cc_check\", NULL, -1, NULL};" \
    "PyMODINIT_FUNC PyInit_nest_cc_check(void) { return PyModule_Create(&m); }" > "$dir/m.c"
include=$(python -c "import sysconfig; print(sysconfig.get_paths()[\"include\"])")
suffix=$(python -c "import sysconfig; print(sysconfig.get_config_var(\"EXT_SUFFIX\"))")
cc -O1 -shared -fPIC -I"$include" "$dir/m.c" -o "$dir/nest_cc_check$suffix"
cd "$dir" && python -c "import nest_cc_check" && echo "C compiler: builds and loads a CPython extension"
'
container_exec "$IMAGE" cc --version
container_exec "$IMAGE" sh -c "$cc_check"

echo "=== Container Python ==="
container_exec "$IMAGE" \
    python -c 'import sys; print(sys.executable)'

echo "=== Done ==="