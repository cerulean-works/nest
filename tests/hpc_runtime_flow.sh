#!/bin/bash
# Runs the real environment build and worker scripts inside the HPC runtime image.
#
# tests/smoke_hpc_runtime.sh runs this in a fresh container of the image, so the uv
# and Git caches start empty. A small `apptainer exec` emulator stands in for
# Apptainer: the container already is the image, `--bind SRC:/workspace` becomes a
# symlink, `--home DIR` sets HOME (an exec without it fails, as it would mount the
# host home), `--pwd` the working directory, and `--cleanenv` keeps only PATH, HOME
# and the names listed in RUNTIME_KEEP_ENV. Needs network access to PyPI and
# github.com. This is container validation only; it does not exercise Slurm or a
# real Apptainer.
#
# Usage: bash tests/hpc_runtime_flow.sh [REPOSITORY]
#   EXPECT=ready (default): Git dependency installs, imports in the user runtime,
#     caches hit, image changes miss, failures are sanitized.
#   EXPECT=no-git: the image lacks Git; the build must fail with a diagnostic and
#     leave the runtime unready.

set -euo pipefail

repo=$(cd "${1:-$(dirname "$0")/..}" && pwd)
expect="${EXPECT:-ready}"
fixture="$repo/tests/fixtures/git-dependency"

work=$(mktemp -d)
base="$work/nest"
export HOME="$work/home"
mkdir -p "$HOME" "$work/bin" "$base"/{images,environments,jobs}

if [[ -e /workspace ]]; then
    echo "/workspace already exists; run this in a disposable container" >&2
    exit 2
fi
trap 'rm -f /workspace; rm -rf "$work"' EXIT

cat > "$work/bin/apptainer" <<'SHIM'
#!/bin/bash
set -euo pipefail
[[ "$1" == exec ]] || { echo "emulator supports only exec" >&2; exit 2; }
shift
clean=0
extra=()
home=""
pwd=""
while [[ "$1" == --* ]]; do
    case "$1" in
        --cleanenv) clean=1; shift ;;
        --home) home=$2; shift 2 ;;
        --pwd) pwd=$2; shift 2 ;;
        --env) extra+=("$2"); shift 2 ;;
        --bind)
            source=${2%%:*} target=${2#*:}
            [[ -e "$target" ]] || ln -s "$source" "$target"
            [[ "$(readlink -f "$target")" == "$(readlink -f "$source")" ]]
            shift 2 ;;
        *) echo "unsupported flag $1" >&2; exit 2 ;;
    esac
done
shift  # The image: this container.
[[ -d "$home" ]] || { echo "refusing to mount the host home directory" >&2; exit 2; }
HOME=$home
[[ -z "$pwd" ]] || cd "$pwd"
if (( clean )); then
    keep=("PATH=$PATH" "HOME=$HOME")
    for name in ${RUNTIME_KEEP_ENV:-}; do
        [[ -n "${!name:-}" ]] && keep+=("$name=${!name}")
    done
    exec env -i "${keep[@]}" "${extra[@]}" "$@"
fi
exec env "${extra[@]}" "$@"
SHIM
chmod +x "$work/bin/apptainer"
export PATH="$work/bin:$PATH"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

build() {
    # Usage: build ENV_ID LOG; returns the script's exit status.
    local status=0
    bash "$repo/scripts/environment-smoke.sbatch" "$1" "$base" hardlink > "$2" 2>&1 || status=$?
    cat "$2"
    return "$status"
}

runtime_id() {
    printf '%s:%s' "$(sha256sum "$base/images/uv-python314.sif" | cut -d' ' -f1)" "$(uname -m)" |
        sha256sum | cut -d' ' -f1
}

stage() {
    # Usage: stage NAME LOCKFILE; prints the environment ID.
    local id
    id=$(printf '%s' "$1" | sha256sum | cut -d' ' -f1)
    mkdir -p "$base/environments/$id"
    cp "$fixture/pyproject.toml" "$base/environments/$id/pyproject.toml"
    cp "$2" "$base/environments/$id/uv.lock"
    echo "$id"
}

echo "=== Runtime ==="
python --version
uv --version
git --version || echo "git: not installed"

printf 'image-a' > "$base/images/uv-python314.sif"
env_id=$(stage fixture "$fixture/uv.lock")

if [[ "$expect" == no-git ]]; then
    echo "=== Build without Git fails with a diagnostic ==="
    status=0
    build "$env_id" "$work/no-git.log" || status=$?
    (( status == 3 )) || fail "expected exit status 3, got $status"
    grep -q "pins Git dependencies, but .* has no git executable" "$work/no-git.log" ||
        fail "missing Git diagnostic"
    grep -q "hpc-runtime target" "$work/no-git.log" || fail "missing rebuild hint"
    [[ ! -e "$base/environments/$env_id/runtimes/$(runtime_id)/.ready" ]] ||
        fail "failed build marked the runtime ready"
    echo "PASS: missing Git is diagnosed and the runtime stays unready"
    exit 0
fi

# Hostile operator configuration in the real home directory. If the build read
# it, Git would rewrite github.com to an unreachable host and the build would fail.
cat > "$HOME/.gitconfig" <<'EOF'
[url "https://nest-operator-config.invalid/"]
    insteadOf = https://github.com/
EOF
printf 'machine github.com login operator password operator-secret\n' > "$HOME/.netrc"

echo "=== Cold build: PyPI and Git dependencies from empty caches ==="
[[ ! -e "$HOME/.cache/uv" && ! -e "$base/cache/uv" ]] || fail "uv cache is not empty"
build "$env_id" "$work/cold.log" || fail "cold build failed"
grep -q "Environment cache miss" "$work/cold.log" || fail "expected a cache miss"
grep -q "Environment ready" "$work/cold.log" || fail "expected a ready runtime"
first_runtime=$(runtime_id)
runtime="$base/environments/$env_id/runtimes/$first_runtime"
[[ -f "$runtime/.ready" ]] || fail "runtime not marked ready"
[[ ! -e "$runtime/.build-home" ]] || fail "per-build home was not removed"
"$runtime/.venv/bin/python" -c 'import iniconfig, six; assert six.__version__ == "1.17.0"' ||
    fail "dependencies are not importable"
[[ -n "$(ls -A "$base/cache/uv")" ]] || fail "uv did not use the deployment's cache"
[[ ! -e "$HOME/.cache/uv" ]] || fail "uv used the host home's cache"
# Hardlink mode shares installed files with the cache, without write permission.
six_file=$(find "$runtime/.venv/lib" -name six.py)
(( $(stat -c %h "$six_file") > 1 )) || fail "installed files are not hardlinked to the cache"
[[ $(( 8#$(stat -c %a "$six_file") & 8#222 )) == 0 ]] || fail "a shared file is writable"
grep -q "Environment size: venv .* MiB of it hardlinked" "$work/cold.log" || fail "no size line"

echo "=== Nest runtime from a worker bundle: user environment and no-project calls ==="
# The bundle a Controller image carries, staged as the Controller stages it: no Nest
# checkout on the cluster, and no PyPI or GitHub access for Nest's own code.
NEST_WORKER_MACHINE=$(uname -m) \
    PYTHON="env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=$work/bundle/site python" \
    bash "$repo/scripts/build-worker-bundle.sh" "$work/bundle" > "$work/bundle.id"
bundle_id=$(head -n 1 "$work/bundle.id")
[[ "$bundle_id" =~ ^[0-9a-f]{64}$ ]] || fail "the bundle build printed no ID"
mkdir -p "$base/releases"
cp -r "$work/bundle" "$base/releases/$bundle_id"
find "$base/releases/$bundle_id" -type f -exec chmod a-w {} +
[[ ! -e "$base/project" ]] || fail "a project/ checkout exists"
bundle_python() {
    env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$base/releases/$bundle_id/site" python "$@"
}
worker() {
    # Usage: worker EXECUTION_ID ENV_ID; the Controller's positional arguments.
    bash "$base/releases/$bundle_id/scripts/worker.sbatch" "$1" "$2" "$base" "" INFO \
        "" "" "" "" "" "" "$bundle_id"
}

with_env_job=$(printf 'a%.0s' {1..32})
no_env_job=$(printf 'b%.0s' {1..32})
mkdir "$base/jobs/$with_env_job" "$base/jobs/$no_env_job"
(
    bundle_python - "$base/jobs" "$with_env_job" "$no_env_job" <<'PY'
import sys

import cloudpickle

jobs, with_env, no_env = sys.argv[1:]


def probe():
    import sys

    import iniconfig
    import six

    return six.__version__, iniconfig.__name__, sys.prefix


def double(x):
    return x * 2


for job, call in ((with_env, (probe, (), {})), (no_env, (double, (21,), {}))):
    with open(f"{jobs}/{job}/input.pkl", "wb") as f:
        cloudpickle.dump(call, f)
PY
)

worker "$with_env_job" "$env_id" > "$work/with-env.log" 2>&1 ||
    { cat "$work/with-env.log"; fail "worker with the user environment failed"; }
worker "$no_env_job" "" > "$work/no-env.log" 2>&1 ||
    { cat "$work/no-env.log"; fail "worker without a project failed"; }
grep -q "Worker bundle: \[$bundle_id\]" "$work/no-env.log" || fail "the worker ran no bundle"
(
    bundle_python - "$base/jobs" "$with_env_job" "$no_env_job" "$env_id" <<'PY'
import sys

import cloudpickle

jobs, with_env, no_env, env_id = sys.argv[1:]
with open(f"{jobs}/{with_env}/output.pkl", "rb") as f:
    version, module, prefix = cloudpickle.load(f)
assert (version, module) == ("1.17.0", "iniconfig"), (version, module)
assert f"/environments/{env_id}/runtimes/" in prefix, prefix
with open(f"{jobs}/{no_env}/output.pkl", "rb") as f:
    assert cloudpickle.load(f) == 42
print("User runtime imported six", version, "from", prefix)
PY
) || fail "remote results are wrong"
bundle_python -m nest.worker_bundle verify "$base/releases/$bundle_id" > /dev/null ||
    fail "the jobs changed the staged bundle"

echo "=== Cache hit ==="
build "$env_id" "$work/hit.log" || fail "cached build failed"
grep -q "Environment cache hit" "$work/hit.log" || fail "expected a cache hit"

echo "=== Read-only shared files do not stop Python writing beside them ==="
pycache=$(dirname "$six_file")/__pycache__
rm -rf "$pycache"
"$runtime/.venv/bin/python" -c 'import six' || fail "import failed"
[[ -n "$(find "$pycache" -name 'six.*.pyc')" ]] || fail "no bytecode was written"
: > "$(dirname "$six_file")/written-at-run-time" || fail "cannot create a file beside it"

echo "=== Copy mode unshares a built environment; a later copy build is writable ==="
shared_id=$(stage switch "$fixture/uv.lock")
build "$shared_id" "$work/shared.log" || fail "build before the switch failed"
shared_runtime="$base/environments/$shared_id/runtimes/$(runtime_id)"
shared_file=$(find "$shared_runtime/.venv/lib" -name six.py)
(( $(stat -c %h "$shared_file") > 1 )) || fail "expected a hardlink before the switch"
bash "$repo/scripts/environment-smoke.sbatch" "$shared_id" "$base" copy > "$work/switch.log" 2>&1 ||
    { cat "$work/switch.log"; fail "switching to copy mode failed"; }
grep -q "Environment cache hit" "$work/switch.log" || fail "the switch rebuilt the environment"
(( $(stat -c %h "$shared_file") == 1 )) || fail "the file is still shared"
[[ -w "$shared_file" ]] || fail "the unshared file is read-only"
! grep -q "nest-venv-files" "$shared_runtime/.ready" || fail ".ready still says shared"
"$shared_runtime/.venv/bin/python" -c 'import iniconfig, six' || fail "the switch broke the venv"
later_id=$(stage later-copy "$fixture/uv.lock")
bash "$repo/scripts/environment-smoke.sbatch" "$later_id" "$base" copy > "$work/later.log" 2>&1 ||
    { cat "$work/later.log"; fail "copy build from a read-only cache failed"; }
later_file=$(find "$base/environments/$later_id/runtimes/$(runtime_id)/.venv/lib" -name six.py)
[[ -w "$later_file" ]] || fail "a copy build inherited read-only files from the cache"

echo "=== Clearing the uv cache leaves the environment complete ==="
UV_CACHE_DIR="$base/cache/uv" uv cache prune || fail "uv cache prune failed"
UV_CACHE_DIR="$base/cache/uv" uv cache clean || fail "uv cache clean failed"
(( $(stat -c %h "$six_file") == 1 )) || fail "the cache still holds the file"
"$runtime/.venv/bin/python" -c 'import iniconfig, six' || fail "the cache clean broke the venv"
build "$env_id" "$work/after-clean.log" || fail "cached build after a cache clean failed"
grep -q "Environment cache hit" "$work/after-clean.log" || fail "expected a cache hit"

echo "=== The default, copy mode, gives the environment its own files ==="
copy_id=$(stage copy "$fixture/uv.lock")
bash "$repo/scripts/environment-smoke.sbatch" "$copy_id" "$base" > "$work/copy.log" 2>&1 ||
    { cat "$work/copy.log"; fail "copy-mode build failed"; }
copy_file=$(find "$base/environments/$copy_id/runtimes/$(runtime_id)/.venv/lib" -name six.py)
(( $(stat -c %h "$copy_file") == 1 )) || fail "copy mode hardlinked a file"
[[ -w "$copy_file" ]] || fail "copy mode made a file read-only"

echo "=== A changed image invalidates the runtime cache ==="
printf 'image-b' > "$base/images/uv-python314.sif"
[[ "$(runtime_id)" != "$first_runtime" ]] || fail "runtime ID did not change"
build "$env_id" "$work/changed.log" || fail "rebuild after the image change failed"
grep -q "Environment cache miss" "$work/changed.log" || fail "expected a cache miss"
[[ -f "$base/environments/$env_id/runtimes/$(runtime_id)/.ready" ]] || fail "new runtime not ready"
[[ -f "$runtime/.ready" ]] || fail "the old runtime was disturbed"

echo "=== An unreachable Git source fails without leaking credentials ==="
sed -e 's#https://github.com/benjaminp/six#https://nest-user:not-a-real-secret@nest-unreachable.invalid/six#g' \
    "$fixture/uv.lock" > "$work/unreachable.lock"
bad_id=$(stage unreachable "$work/unreachable.lock")
status=0
build "$bad_id" "$work/unreachable.log" || status=$?
(( status != 0 )) || fail "the unreachable build succeeded"
! grep -q "not-a-real-secret\|operator-secret" "$work/unreachable.log" || fail "a credential leaked"
grep -q "uv sync failed with exit status" "$work/unreachable.log" || fail "missing failure line"
grep -q "Compute nodes must reach each Git host" "$work/unreachable.log" || fail "missing hint"
[[ ! -e "$base/environments/$bad_id/runtimes/$(runtime_id)/.ready" ]] ||
    fail "failed build marked the runtime ready"
[[ ! -e "$base/environments/$bad_id/runtimes/$(runtime_id)/.venv" ]] ||
    fail "failed build left a partial environment"

echo "=== A cache on another filesystem makes uv copy ==="
other=$(mktemp -d -p /dev/shm)
trap 'rm -rf /workspace "$work" "$other"' EXIT
[[ "$(stat -c %d "$other")" != "$(stat -c %d "$base")" ]] || fail "/dev/shm is not another filesystem"
rm -rf "$base/cache/uv"
ln -s "$other" "$base/cache/uv"
cross_id=$(stage cross-filesystem "$fixture/uv.lock")
build "$cross_id" "$work/cross.log" || fail "the build without hardlinks failed"
grep -q "Failed to hardlink files" "$work/cross.log" || fail "uv did not report the fallback"
grep -q "Environment size: venv .* 0.0 MiB of it hardlinked" "$work/cross.log" ||
    fail "the size line should show nothing hardlinked"
cross_file=$(find "$base/environments/$cross_id/runtimes/$(runtime_id)/.venv/lib" -name six.py)
(( $(stat -c %h "$cross_file") == 1 )) || fail "expected a copy"
[[ -w "$cross_file" ]] || fail "a copied file was made read-only"

echo "PASS: HPC runtime image builds and runs Git-based uv environments"
