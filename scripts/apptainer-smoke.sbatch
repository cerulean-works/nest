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
# Apptainer does not let --env set HOME, so --home names it; --pwd starts the
# container in /workspace.
mkdir -p "$BASE/home" "$BASE/cache/uv"
container_exec() {
    apptainer exec \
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

echo "=== Apptainer ==="
container_exec "$IMAGE" python --version
container_exec "$IMAGE" uv --version
# Git, the CA bundle and the SSH client are required for uv Git dependencies.
container_exec "$IMAGE" git --version
container_exec "$IMAGE" ssh -V
container_exec "$IMAGE" test -s /etc/ssl/certs/ca-certificates.crt

echo "=== Container Python ==="
container_exec "$IMAGE" \
    python -c 'import sys; print(sys.executable)'

echo "=== Done ==="