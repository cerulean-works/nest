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

if [[ "$BASE" != /* ]]; then
    echo "Nest work directory must be an absolute path: $BASE"
    exit 1
fi

if [[ ! -r "$IMAGE" ]]; then
    echo "Image not found: $IMAGE"
    exit 1
fi

echo "=== Image ==="
echo "Path: $IMAGE"
echo "SHA-256: $(sha256sum "$IMAGE" | cut -d' ' -f1)"

echo "=== Host ==="
hostname
python3 --version

echo "=== Apptainer ==="
apptainer exec --cleanenv "$IMAGE" python --version
apptainer exec --cleanenv "$IMAGE" uv --version
# Git, the CA bundle and the SSH client are required for uv Git dependencies.
apptainer exec --cleanenv "$IMAGE" git --version
apptainer exec --cleanenv "$IMAGE" ssh -V
apptainer exec --cleanenv "$IMAGE" test -s /etc/ssl/certs/ca-certificates.crt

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
apptainer exec --cleanenv "$IMAGE" cc --version
apptainer exec --cleanenv "$IMAGE" sh -c "$cc_check"

echo "=== Container Python ==="
apptainer exec --cleanenv "$IMAGE" \
    python -c 'import sys; print(sys.executable)'

echo "=== Done ==="