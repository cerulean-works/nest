#!/bin/bash
# Runs the real environment build and worker scripts inside the HPC runtime image.
#
# tests/smoke_hpc_runtime.sh runs this in a fresh container of the image, so the uv
# and Git caches start empty. A small `apptainer exec` emulator stands in for
# Apptainer: the container already is the image, `--bind SRC:/workspace` becomes a
# symlink, `--home DIR` sets HOME (an exec without it fails, as it would mount the
# host home), `--pwd` the working directory, and `--cleanenv` keeps only PATH, HOME
# and the names listed in RUNTIME_KEEP_ENV. An `ssh` emulator runs the Controller's
# remote commands locally, so its real code stages the worker bundle under
# releases/: there is no Nest checkout in the work directory. Needs network access
# to PyPI and github.com. This is container validation only; it does not exercise
# Slurm or a real Apptainer.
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

# `ssh [-o OPTION]... [-p PORT] [-l USER] HOST COMMAND`, run locally as the login node
# would, with the standard input passed on (the bundle upload).
cat > "$work/bin/ssh" <<'SHIM'
#!/bin/bash
while [[ "$1" == -* ]]; do shift 2; done
shift
exec bash -c "$1"
SHIM
# `squeue --noheader --user=U --format=%o`: no job is queued.
printf '#!/bin/sh\nexit 0\n' > "$work/bin/squeue"
chmod +x "$work/bin/ssh" "$work/bin/squeue"
export PATH="$work/bin:$PATH"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

build() {
    # Usage: build ENV_ID LOG; returns the script's exit status.
    local status=0
    bash "$repo/scripts/environment-smoke.sbatch" "$1" "$base" > "$2" 2>&1 || status=$?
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

echo "=== The Controller stages its worker bundle ==="
# The Controller's own environment: Nest's dependencies, and Nest from the checkout.
controller() {
    (cd "$repo" && UV_PROJECT_ENVIRONMENT="$work/controller" \
        uv sync --frozen --no-dev --no-install-project --quiet)
    PYTHONPATH="$repo/src" NEST_WORKER_BUNDLE_SOURCE="$repo" "$work/controller/bin/python" "$@"
}
controller - "$base" > "$work/bundle-id" <<'PY'
import sys

from nest.backends.slurm import SlurmBackend, SlurmConfig

backend = SlurmBackend(SlurmConfig(ssh_host="login", account="acct", worker_workdir=sys.argv[1]))
assert backend.ensure_worker_bundle() == "staged"
assert backend.ensure_worker_bundle(force=True) == "present"
assert backend.check_worker_bundle() == "present"
print(backend.worker_bundle.bundle_id)
PY
bundle=$(cat "$work/bundle-id")
[[ "$bundle" =~ ^[0-9a-f]{64}$ ]] || fail "no bundle ID: $bundle"
[[ -f "$base/releases/$bundle/MANIFEST.sha256" ]] || fail "the bundle was not staged"
[[ -z "$(find "$base/releases" -name '.staging-*')" ]] || fail "a staging directory was left"
[[ -z "$(find "$base/releases/$bundle" -perm /222)" ]] || fail "the bundle is writable"
[[ ! -e "$base/project" ]] || fail "a Nest checkout exists"

worker() {
    # Usage: worker EXECUTION_ID ENV_ID; the remaining arguments empty, then the bundle.
    bash "$base/releases/$bundle/scripts/worker.sbatch" "$1" "$2" "$base" "" INFO \
        "" "" "" "" "" "" "$bundle"
}

echo "=== Nest runtime: user environment and no-project calls ==="
with_env_job=$(printf 'a%.0s' {1..32})
no_env_job=$(printf 'b%.0s' {1..32})
tampered_job=$(printf 'c%.0s' {1..32})
mkdir "$base/jobs/$with_env_job" "$base/jobs/$no_env_job" "$base/jobs/$tampered_job"
(
    controller - "$base/jobs" "$with_env_job" "$no_env_job" "$tampered_job" <<'PY'
import sys

import cloudpickle

jobs, with_env, no_env, tampered = sys.argv[1:]


def probe():
    import sys

    import iniconfig
    import six

    return six.__version__, iniconfig.__name__, sys.prefix


def double(x):
    return x * 2


for job, call in (
    (with_env, (probe, (), {})),
    (no_env, (double, (21,), {})),
    (tampered, (double, (1,), {})),
):
    with open(f"{jobs}/{job}/input.pkl", "wb") as f:
        cloudpickle.dump(call, f)
PY
)

worker "$with_env_job" "$env_id" > "$work/with-env.log" 2>&1 ||
    { cat "$work/with-env.log"; fail "worker with the user environment failed"; }
grep -q "Worker bundle: \[$bundle\]" "$work/with-env.log" || fail "the worker did not check its bundle"
worker "$no_env_job" "" || fail "worker without a project failed"
[[ -x "$base/worker-envs/$bundle-$(uname -m)/bin/python" ]] || fail "no worker environment"
[[ -z "$(find "$base/releases/$bundle" -name __pycache__)" ]] || fail "the bundle was written to"
(
    controller - "$base/jobs" "$with_env_job" "$no_env_job" "$env_id" <<'PY'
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

echo "=== A changed bundle is refused before the function runs ==="
chmod u+w "$base/releases/$bundle/src/nest/worker.py"
echo "# changed" >> "$base/releases/$bundle/src/nest/worker.py"
status=0
worker "$tampered_job" "" > "$work/tampered.log" 2>&1 || status=$?
(( status != 0 )) || fail "a changed bundle ran"
grep -q "does not match its manifest" "$work/tampered.log" || fail "missing bundle diagnostic"
[[ ! -e "$base/jobs/$tampered_job/output.pkl" ]] || fail "the function ran"
status=0
controller - "$base" <<'PY' || status=$?
import sys

from nest.backends.slurm import SlurmBackend, SlurmConfig
from nest.errors import WorkerBundleError

backend = SlurmBackend(SlurmConfig(ssh_host="login", account="acct", worker_workdir=sys.argv[1]))
try:
    backend.ensure_worker_bundle()
except WorkerBundleError as exc:
    assert "does not match its manifest" in str(exc), exc
else:
    raise SystemExit("the Controller used a changed bundle")
PY
(( status == 0 )) || fail "the Controller did not refuse the changed bundle"

echo "=== Cache hit ==="
build "$env_id" "$work/hit.log" || fail "cached build failed"
grep -q "Environment cache hit" "$work/hit.log" || fail "expected a cache hit"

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

echo "PASS: HPC runtime image builds and runs Git-based uv environments"
