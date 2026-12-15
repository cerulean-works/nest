#!/bin/bash
# Builds the worker bundle a Controller delivers to its Platforms.
#
# Usage: scripts/build-worker-bundle.sh OUTPUT_DIR
#
# Installs this checkout's `nest` and its locked runtime dependencies (uv.lock,
# without the dev group) into OUTPUT_DIR/site for the compute nodes' platform,
# copies the batch scripts the Controller submits into OUTPUT_DIR/scripts, and
# seals the directory (`python -m nest.worker_bundle seal`). Prints the bundle ID.
# The Controller image runs it at build time; see docs/source/deploy.md.
#
# Environment:
#   NEST_WORKER_MACHINE   Compute nodes' `uname -m` (default: x86_64).
#   NEST_WORKER_PLATFORM  uv target platform (default: <machine>-manylinux_2_28).
#   NEST_WORKER_PYTHON    Runtime image's Python version (default: 3.14).
#   PYTHON                Python that runs `nest.worker_bundle seal`
#                         (default: `uv run --frozen --no-dev python`). It
#                         precompiles site/ into .pyc files, so it must be the
#                         runtime image's Python version (sealing fails otherwise).

set -euo pipefail

out="${1:?Usage: $0 OUTPUT_DIR}"
machine="${NEST_WORKER_MACHINE:-x86_64}"
platform="${NEST_WORKER_PLATFORM:-$machine-manylinux_2_28}"
python_version="${NEST_WORKER_PYTHON:-3.14}"
cache_tag="cpython-${python_version//./}"

cd "$(dirname "$0")/.."

if [[ -e "$out" ]]; then
    echo "error: $out already exists" >&2
    exit 1
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

uv export --frozen --no-dev --no-emit-project --format requirements.txt \
    --output-file "$work/requirements.txt" >/dev/null
uv build --wheel --out-dir "$work/dist" . >/dev/null

install=(
    uv pip install --quiet --no-deps --no-compile --target "$out/site"
    --python-platform "$platform" --python-version "$python_version"
)
"${install[@]}" --require-hashes --requirement "$work/requirements.txt"
"${install[@]}" "$work"/dist/cerulean_nest-*.whl

# Console scripts carry the build host's interpreter path, and uv's install lock
# and per-install records (the temporary wheel path, cache timestamps) differ
# between builds; jobs need none of them. Without them, the same commit and
# platform always give the same bundle ID.
rm -rf "$out/site/bin" "$out/site/.lock"
find "$out/site" -path '*.dist-info/*' \( -name direct_url.json -o -name uv_cache.json \) -delete
# RECORD also hashes the removed console scripts, whose shebang names the build
# interpreter: drop those lines too, so the interpreter does not change the ID.
find "$out/site" -path '*.dist-info/RECORD' \
    -exec sed -i -E -e '/\.dist-info\/(direct_url|uv_cache)\.json,/d' -e '/^\.\.\/\.\.\/bin\/|^bin\//d' {} +

mkdir -p "$out/scripts"
cp scripts/worker.sbatch scripts/environment-smoke.sbatch "$out/scripts/"

${PYTHON:-uv run --frozen --no-dev python} -m nest.worker_bundle seal "$out" \
    --machine "$machine" --python "$cache_tag" --compile
