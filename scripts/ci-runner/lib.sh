# Shared by the Nest self-hosted CI runner scripts; sourced, never run.
# Never enable tracing (set -x) in these scripts: some of them handle a credential.
# shellcheck shell=bash
# shellcheck disable=SC2034 # the settings below are for the scripts that source this

CONF_DIR=/etc/nest-ci-runner
CONF=$CONF_DIR/runner.conf
# Root-only. In jit mode, a curl config holding the fine-grained token's header.
credential_path=$CONF_DIR/credential
INSTALL_DIR=/opt/nest-ci-runner
STATE_DIR=/var/lib/nest-ci
RUN_DIR=/run/nest-ci-runner
LABELS=self-hosted,linux,x64,nest-ci

die() {
    echo "nest-ci-runner: $*" >&2
    exit 1
}

info() {
    echo "nest-ci-runner: $*"
}

load_config() {
    [ -r "$CONF" ] || die "missing $CONF (copy scripts/ci-runner/runner.conf.example)"
    # shellcheck source=runner.conf.example
    . "$CONF"
    [[ ${GITHUB_ORG:-} =~ ^[A-Za-z0-9-]+$ ]] || die "GITHUB_ORG is not set"
    [[ ${RUNNER_GROUP:-} =~ ^[A-Za-z0-9._-]+$ ]] || die "RUNNER_GROUP is not set"
    [[ ${RUNNER_COUNT:-} =~ ^[1-9]$ ]] || die "RUNNER_COUNT must be 1-9"
    [[ ${CPUS_PER_RUNNER:-} =~ ^[1-9][0-9]*$ ]] || die "CPUS_PER_RUNNER must be a positive number"
    [[ ${MEMORY_PER_RUNNER:-} =~ ^[1-9][0-9]*[KMGT]$ ]] || die "MEMORY_PER_RUNNER must look like 14G"
    [[ ${DISK_PRUNE_PERCENT:-} =~ ^[1-9][0-9]$ ]] || die "DISK_PRUNE_PERCENT must be 10-99"
    case ${REGISTRATION_MODE:-} in
    jit | token) ;;
    *) die "REGISTRATION_MODE must be jit or token" ;;
    esac
}

# instance_user N: the unprivileged user that owns runner N and its rootless Docker.
instance_user() {
    printf 'nest-ci-%s\n' "$1"
}

instance_home() {
    printf '%s/%s\n' "$STATE_DIR" "$1"
}

check_instance() {
    [[ ${1:-} =~ ^[1-9]$ ]] || die "runner number must be 1-9, got '${1:-}'"
}

# as_instance N CMD...: run CMD as runner N's user, with its rootless Docker daemon.
as_instance() {
    local n=$1 user uid
    shift
    user=$(instance_user "$n")
    uid=$(id -u "$user")
    runuser -u "$user" -- env -i \
        PATH=/usr/local/bin:/usr/bin:/bin \
        HOME="$(instance_home "$n")" \
        XDG_RUNTIME_DIR="/run/user/$uid" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
        DOCKER_HOST="unix:///run/user/$uid/docker.sock" \
        "$@"
}

# github_api METHOD PATH [JSON]: the GitHub REST API, authenticated by the root-only
# curl config, so the token is never on a command line or in the environment.
github_api() {
    local method=$1 path=$2 body=${3:-}
    [ "$(id -u)" = 0 ] || die "only root reads the credential"
    [ -f "$credential_path" ] || die "missing $credential_path (setup-runners.sh --credential)"
    local args=(--config "$credential_path" --silent --show-error --fail-with-body
        --max-time 30 --retry 3 --retry-all-errors
        -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28"
        -X "$method")
    if [ -n "$body" ]; then
        args+=(-H "Content-Type: application/json" --data-binary "$body")
    fi
    curl "${args[@]}" "https://api.github.com$path"
}
