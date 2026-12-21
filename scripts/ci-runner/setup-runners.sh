#!/usr/bin/env bash
# Installs, re-registers or upgrades the Nest CI runners of this host, as root, from
# a checkout of the Nest repository (docs/source/ci-self-hosted-runner.md):
#
#   setup-runners.sh                     install or update everything in runner.conf
#   setup-runners.sh --credential [FILE] store or rotate the jit-mode token
#   setup-runners.sh --register [FILE]   token mode: register every runner again
#   setup-runners.sh --upgrade           wait for idle runners, then move them to
#                                        RUNNER_VERSION
#
# A credential is read from FILE (root-owned, mode 0600 or 0400) or, without one,
# from the terminal with echo off. It is never printed, logged, put on a command line
# or kept in the repository; jit mode stores it in /etc/nest-ci-runner/credential,
# root-only, and token mode does not store it at all.
set -euo pipefail

src=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=lib.sh
. "$src/lib.sh"
[ "$(id -u)" = 0 ] || die "run as root"

usage() {
    sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

# read_secret NAME [FILE]: a secret into the variable NAME, from a root-only FILE or
# the terminal.
read_secret() {
    local file=${2:-} value
    if [ -n "$file" ]; then
        [ -f "$file" ] && [ "$(stat -c %u "$file")" = 0 ] \
            && [[ $(stat -c %a "$file") =~ ^[46]00$ ]] \
            || die "$file must be a root-owned file with mode 0600 or 0400"
        value=$(head -n 1 "$file" | tr -d '\r\n')
    else
        [ -t 0 ] || die "no terminal: give a root-only file instead"
        read -r -s -p "$1 (input hidden): " value
        echo
    fi
    if [[ ! $value =~ ^[A-Za-z0-9_]{20,255}$ ]]; then
        die "that does not look like a GitHub token"
    fi
    printf -v "$1" '%s' "$value"
}

store_credential() {
    local pat old
    read_secret pat "${1:-}"
    install -d -o root -g root -m 0755 "$CONF_DIR"
    old=$(mktemp "$CONF_DIR/.credential.XXXXXX")
    [ ! -f "$credential_path" ] || cp -p "$credential_path" "$old"
    umask 077
    printf 'header = "Authorization: Bearer %s"\n' "$pat" > "$credential_path"
    unset pat
    chmod 0600 "$credential_path"
    if ! github_api GET "/orgs/$GITHUB_ORG/actions/runner-groups?per_page=100" \
        | jq -e --arg name "$RUNNER_GROUP" 'any(.runner_groups[]; .name == $name)' >/dev/null; then
        if [ -s "$old" ]; then mv "$old" "$credential_path"; else rm -f "$credential_path"; fi
        die "the token cannot list $GITHUB_ORG's runner groups, or there is no group $RUNNER_GROUP; kept the previous credential"
    fi
    rm -f "$old"
    info "stored the credential in $credential_path (root-only)"
}

runner_tarball() {
    [[ ${RUNNER_VERSION:-} =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "set RUNNER_VERSION in $CONF"
    [[ ${RUNNER_SHA256:-} =~ ^[0-9a-f]{64}$ ]] || die "set RUNNER_SHA256 in $CONF"
    local dir=$INSTALL_DIR/versions/$RUNNER_VERSION
    if [ ! -x "$dir/run.sh" ]; then
        local archive
        archive=$(mktemp)
        curl -fsSL -o "$archive" \
            "https://github.com/actions/runner/releases/download/v$RUNNER_VERSION/actions-runner-linux-x64-$RUNNER_VERSION.tar.gz"
        echo "$RUNNER_SHA256  $archive" | sha256sum --check --quiet \
            || die "actions-runner $RUNNER_VERSION does not match RUNNER_SHA256"
        install -d -m 0755 "$dir"
        tar -xzf "$archive" -C "$dir"
        rm -f "$archive"
    fi
    printf '%s\n' "$dir"
}

install_files() {
    install -d -m 0755 "$INSTALL_DIR/bin"
    install -m 0755 "$src/lib.sh" "$src/runner-prepare.sh" "$src/runner-exec.sh" \
        "$src/runner-stopped.sh" "$src/job-cleanup.sh" "$src/periodic-cleanup.sh" "$INSTALL_DIR/bin/"
    install -m 0644 "$src/nest-ci-runner@.service" "$src/nest-ci-cleanup.service" \
        "$src/nest-ci-cleanup.timer" /etc/systemd/system/
}

# setup_instance N VERSION_DIR: runner N's user, rootless Docker, runner files and limits.
setup_instance() {
    local n=$1 version_dir=$2 user home uid first last
    user=$(instance_user "$n")
    home=$(instance_home "$n")
    install -d -o root -g root -m 0755 "$STATE_DIR"
    if ! id "$user" >/dev/null 2>&1; then
        # No password, no login shell, no sudo, not in the docker group.
        useradd --system --create-home --home-dir "$home" --shell /usr/sbin/nologin \
            --user-group "$user"
    fi
    uid=$(id -u "$user")
    # Sub-IDs for the user namespace, far above the ranges useradd hands out.
    first=$((1000000000 + n * 65536))
    grep -q "^$user:" /etc/subuid || usermod --add-subuids "$first-$((first + 65535))" "$user"
    grep -q "^$user:" /etc/subgid || usermod --add-subgids "$first-$((first + 65535))" "$user"
    loginctl enable-linger "$user"
    systemctl start "user@$uid.service"
    if [ ! -e "$home/.config/systemd/user/docker.service" ]; then
        as_instance "$n" dockerd-rootless-setuptool.sh install >/dev/null
    fi
    as_instance "$n" systemctl --user enable docker.service >/dev/null

    if [ ! -x "$home/runner/run.sh" ] || ! cmp -s "$version_dir/bin/Runner.Listener" "$home/runner/bin/Runner.Listener"; then
        rm -rf "$home/runner"
        cp -a "$version_dir" "$home/runner"
        chown -R "$user:$user" "$home/runner"
    fi

    # CPUs (N-1)*C .. N*C-1 and the memory limit, for the runner and for its user's
    # Docker daemon and containers (they run in the user's slice).
    first=$(((n - 1) * CPUS_PER_RUNNER))
    last=$((n * CPUS_PER_RUNNER - 1))
    [ "$last" -lt "$(nproc --all)" ] || die "RUNNER_COUNT x CPUS_PER_RUNNER exceeds this host's $(nproc --all) CPUs"
    for unit in "nest-ci-runner@$n.service" "user-$uid.slice"; do
        install -d -m 0755 "/etc/systemd/system/$unit.d"
        printf '[%s]\nAllowedCPUs=%s-%s\nMemoryMax=%s\n' \
            "$([ "${unit%.slice}" = "$unit" ] && echo Service || echo Slice)" \
            "$first" "$last" "$MEMORY_PER_RUNNER" > "/etc/systemd/system/$unit.d/limits.conf"
    done
}

# register_token_mode N: token mode, one persistent registration for runner N.
register_token_mode() {
    local n=$1 user home
    user=$(instance_user "$n")
    home=$(instance_home "$n")
    systemctl stop "nest-ci-runner@$n.service" 2>/dev/null || true
    rm -f "$home/runner/.runner" "$home/runner/.credentials" "$home/runner/.credentials_rsaparams"
    # shellcheck disable=SC2154 # set by read_secret through printf -v
    export ACTIONS_RUNNER_INPUT_TOKEN="$registration_token"
    runuser -u "$user" -- env -C "$home/runner" HOME="$home" ./config.sh --unattended --replace \
        --url "https://github.com/$GITHUB_ORG" --runnergroup "$RUNNER_GROUP" \
        --name "$user" --labels "$LABELS" --no-default-labels --work _work >/dev/null
    unset ACTIONS_RUNNER_INPUT_TOKEN
    info "runner $n: registered as $user"
}

wait_idle() {
    local n=$1 user
    user=$(instance_user "$n")
    while pgrep -u "$user" -f Runner.Worker >/dev/null; do
        info "runner $n: waiting for its job to finish"
        sleep 30
    done
}

start_runners() {
    local units=() n
    for n in $(seq "$RUNNER_COUNT"); do units+=("nest-ci-runner@$n.service"); done
    systemctl enable --now "${units[@]}"
}

action=${1:-install}
load_config
case $action in
--credential)
    store_credential "${2:-}"
    exit 0
    ;;
--register)
    [ "$REGISTRATION_MODE" = token ] || die "--register is for token mode; jit mode registers every job"
    read_secret registration_token "${2:-}"
    for n in $(seq "$RUNNER_COUNT"); do register_token_mode "$n"; done
    unset registration_token
    start_runners
    exit 0
    ;;
--upgrade)
    version_dir=$(runner_tarball)
    install_files
    for n in $(seq "$RUNNER_COUNT"); do
        wait_idle "$n"
        systemctl stop "nest-ci-runner@$n.service"
        setup_instance "$n" "$version_dir"
    done
    systemctl daemon-reload
    if [ "$REGISTRATION_MODE" = jit ]; then
        start_runners
    else
        info "token mode: run --register with a new registration token to start the runners"
    fi
    exit 0
    ;;
install) ;;
*) usage ;;
esac

[ -x /usr/bin/dockerd-rootless-setuptool.sh ] || die "run provision-host.sh first"
install -d -o root -g root -m 0755 "$CONF_DIR"
version_dir=$(runner_tarball)
install_files
for n in $(seq "$RUNNER_COUNT"); do setup_instance "$n" "$version_dir"; done
systemctl daemon-reload
systemctl enable --now nest-ci-cleanup.timer
case $REGISTRATION_MODE in
jit)
    [ -f "$credential_path" ] || store_credential ""
    ;;
token)
    read_secret registration_token ""
    for n in $(seq "$RUNNER_COUNT"); do register_token_mode "$n"; done
    unset registration_token
    ;;
esac
start_runners
info "started $RUNNER_COUNT runner(s); check them with: systemctl status 'nest-ci-runner@*'"
