#!/usr/bin/env bash
# Installs or updates the Nest CI runners of this host, as root, from a checkout of
# the Nest repository, after provision-host.sh (docs/source/ci-self-hosted-runner.md):
#
#   setup-runners.sh                     install or update everything in runner.conf;
#                                        reports runners still on the old code
#   setup-runners.sh --credential [FILE] store or rotate the registration token
#   setup-runners.sh --upgrade           rebuild the runner image (new RUNNER_VERSION,
#                                        base image or Playwright); jobs that start
#                                        afterwards use it
#   setup-runners.sh --preflight         re-run the checks below without changes
#
# The token is read from FILE (root-owned, mode 0600 or 0400) or, without one, from
# the terminal with echo off. It is stored only in /etc/nest-ci-runner/credential,
# root-only, and never printed, logged, put on a command line or in the repository.
#
# Writes only root-owned paths (/etc/nest-ci-runner, /opt/nest-ci-runner, the unit)
# and Docker objects of its own: the runner image and one network per runner. Safe
# to run again. Before any runner starts, it checks that the runner group is limited
# to REPOSITORY, that a container's refusal signal reaches root, and that a
# container cannot open connections to the host or other private addresses; it
# starts no runner if any check fails.
set -euo pipefail

src=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=lib.sh
. "$src/lib.sh"
[ "$(id -u)" = 0 ] || die "run as root"

usage() {
    sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

# read_secret NAME [FILE]: a secret into the variable NAME, from a root-only FILE or
# the terminal.
read_secret() {
    local file=${2:-} value
    if [ -n "$file" ]; then
        if [ ! -f "$file" ] || [ -L "$file" ] || [ "$(stat -c %u "$file")" != 0 ] \
            || ! [[ $(stat -c %a "$file") =~ ^[46]00$ ]]; then
            die "$file must be a root-owned file with mode 0600 or 0400"
        fi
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
    root_dir "$CONF_DIR"
    old=$(mktemp "$CONF_DIR/.credential.XXXXXX")
    [ ! -f "$credential_path" ] || cp -p "$credential_path" "$old"
    printf 'header = "Authorization: Bearer %s"\n' "$pat" | root_file "$credential_path"
    unset pat
    chmod 0400 "$credential_path"
    if ! github_api GET "$(runners_api)/actions/runners?per_page=1" >/dev/null; then
        if [ -s "$old" ]; then mv "$old" "$credential_path"; else rm -f "$credential_path"; fi
        die "the token cannot list the organization's runners; kept the previous credential"
    fi
    rm -f "$old"
    info "stored the credential in $credential_path (root-only)"
}

playwright_version() {
    python3 - "$src/../../uv.lock" <<'PY'
import sys
import tomllib

with open(sys.argv[1], "rb") as f:
    lock = tomllib.load(f)
print(next(p["version"] for p in lock["package"] if p["name"] == "playwright"))
PY
}

# build_image: the runner image, and its ID in $image_path for the next containers.
# Running containers keep the image they started from.
build_image() {
    [[ ${RUNNER_SHA256:-} =~ ^[0-9a-f]{64}$ ]] || die "set RUNNER_SHA256 in $CONF"
    local tag=$IMAGE_REPOSITORY:$RUNNER_VERSION id
    docker build --pull --quiet \
        --build-arg "RUNNER_VERSION=$RUNNER_VERSION" \
        --build-arg "RUNNER_SHA256=$RUNNER_SHA256" \
        --build-arg "PLAYWRIGHT_VERSION=$(playwright_version)" \
        --tag "$tag" "$src/image" >/dev/null
    id=$(docker image inspect --format '{{.Id}}' "$tag")
    printf '%s\n' "$id" | root_file "$image_path.new"
    chmod 0644 "$image_path.new"
    mv -f "$image_path.new" "$image_path"
    info "runner image $tag is $id"
}

install_files() {
    root_dir "$INSTALL_DIR"
    root_dir "$INSTALL_DIR/bin"
    root_dir "$INSTALL_DIR/container"
    install -o root -g root -m 0755 "$src/lib.sh" "$src/runner-prepare.sh" "$src/runner-run.sh" \
        "$src/runner-stopped.sh" "$INSTALL_DIR/bin/"
    install -o root -g root -m 0755 "$src/container/entrypoint.sh" "$src/container/job-started.sh" \
        "$src/container/job-gate.sh" "$src/container/check-job.sh" \
        "$src/container/egress-probe.sh" "$INSTALL_DIR/container/"
    # The only repository the job-started check accepts, read-only to every job.
    printf '%s\n%s\n' "$REPOSITORY" "$REPOSITORY_ID" > "$INSTALL_DIR/container/repository.new"
    chmod 0644 "$INSTALL_DIR/container/repository.new"
    mv -f "$INSTALL_DIR/container/repository.new" "$INSTALL_DIR/container/repository"
    # The job's user in the runner image: the only one the job gate serves.
    printf 'runner\n' > "$INSTALL_DIR/container/job-user"
    chmod 0644 "$INSTALL_DIR/container/job-user"
    install -o root -g root -m 0644 "$src/nest-ci-runner@.service" /etc/systemd/system/
}

# A network of its own per runner: no runner container reaches another.
create_network() {
    local name
    name=$(network_name "$1")
    docker network inspect "$name" >/dev/null 2>&1 \
        || docker network create --driver bridge \
            --label "org.cerulean-works.nest-ci.runner=$1" "$name" >/dev/null
}

# retire_surplus: stops and disables runners above RUNNER_COUNT, left over from a
# larger pool, before the configured ones start with the new sizes.
retire_surplus() {
    local n
    for n in $(seq "$((RUNNER_COUNT + 1))" 9); do
        if systemctl -q is-enabled "nest-ci-runner@$n.service" 2>/dev/null \
            || systemctl -q is-active "nest-ci-runner@$n.service" 2>/dev/null; then
            info "runner $n: not configured any more; stopping and disabling it"
            systemctl disable --now "nest-ci-runner@$n.service"
        fi
        remove_container "$n"
        docker network rm "$(network_name "$n")" >/dev/null 2>&1 || true
    done
}

# check_group: RUNNER_GROUP exists, is limited to selected repositories, allows
# this public repository, and its selection is REPOSITORY alone.
check_group() {
    local id group repositories
    id=$(runner_group_id) || exit 1
    group=$(github_api GET "$(runners_api)/actions/runner-groups/$id")
    jq -e '.allows_public_repositories == true' <<< "$group" >/dev/null \
        || die "runner group $RUNNER_GROUP must allow public repositories"
    repositories=$(github_api GET "$(runners_api)/actions/runner-groups/$id/repositories?per_page=100" \
        | jq -c '[.repositories[] | {id, full_name}]')
    [ "$repositories" = "$(jq -cn --argjson id "$REPOSITORY_ID" --arg name "$REPOSITORY" '[{id: $id, full_name: $name}]')" ] \
        || die "runner group $RUNNER_GROUP must be limited to $REPOSITORY alone"
    info "runner group $RUNNER_GROUP: limited to $REPOSITORY"
}

# probe_container ARGS...: a short-lived container from the runner image on runner
# 1's network, as its unprivileged user, like a job.
probe_container() {
    docker run --rm -i --runtime sysbox-runc --network "$(network_name 1)" --user runner \
        --mount "type=bind,source=$INSTALL_DIR/container,target=/opt/nest-ci,readonly" \
        --entrypoint /bin/bash "$@"
}

# check_signal: a write by a container's runner user to its FIFO reaches root, as a
# refused job's does.
check_signal() {
    local dir=$RUN_DIR/probe
    root_dir "$RUN_DIR" 0700
    root_dir "$dir" 0700
    rm -f -- "$dir/verdict"
    mkfifo -m 0602 "$dir/verdict"
    exec 4<> "$dir/verdict"
    probe_container --mount "type=bind,source=$dir/verdict,target=/opt/nest-ci-verdict" \
        "$(runner_image)" -c 'printf x > /opt/nest-ci-verdict' </dev/null >/dev/null 2>&1 || true
    if read -r -t 30 -n 1 -u 4 _; then
        info "preflight: a container's refusal signal reaches root: PASS"
    else
        exec 4<&-
        rm -f -- "$dir/verdict"
        die "preflight: a container's refusal signal does not reach root: FAIL"
    fi
    exec 4<&-
    rm -f -- "$dir/verdict"
}

# check_gate: in a container, the runner user may start the job gate through sudo,
# and nothing else as root.
check_gate() {
    # shellcheck disable=SC2016 # run by the container's shell
    if probe_container "$(runner_image)" -c '
        sudo -n -l /opt/nest-ci/job-gate.sh >/dev/null 2>&1 || exit 1
        ! sudo -n -l /bin/sh >/dev/null 2>&1 || exit 1
        ! sudo -n -l /opt/nest-ci/job-gate.sh x >/dev/null 2>&1' </dev/null >/dev/null 2>&1; then
        info "preflight: a container's runner user can start the job gate and nothing else as root: PASS"
    else
        die "preflight: the runner image's sudo rule is not the job gate alone: FAIL"
    fi
}

# is_private ADDRESS: RFC 1918, CGNAT, IPv6 unique local.
is_private() {
    case $1 in
    10.* | 192.168.* | 172.1[6-9].* | 172.2[0-9].* | 172.3[01].*) return 0 ;;
    100.6[4-9].* | 100.[7-9][0-9].* | 100.1[01][0-9].* | 100.12[0-7].*) return 0 ;;
    f[cd]*:*) return 0 ;;
    esac
    return 1
}

# egress_targets: "CATEGORY HOST PORT" lines for the egress probe, found now on this
# host: the runner network's gateway and the host's private addresses on the TCP
# ports the host listens on, the cloud metadata address, and a public control.
# Never printed.
egress_targets() {
    local ports gateways address port
    ports=$(ss -Hltn | awk '{print $4}' | grep -Ev '^(127\.|\[::1\]|\[::ffff:127\.)' \
        | sed 's/.*://' | sort -un | head -n 8)
    [ -n "$ports" ] || ports=22
    gateways=$(docker network inspect --format '{{range .IPAM.Config}}{{.Gateway}} {{end}}' \
        "$(network_name 1)")
    for port in $ports; do
        for address in $gateways; do echo "gateway $address $port"; done
        for address in $(ip -o addr show scope global | awk '{print $4}' | cut -d/ -f1); do
            if is_private "$address"; then echo "host $address $port"; fi
        done
    done
    echo "metadata 169.254.169.254 80"
    echo "public api.github.com 443"
}

# check_egress: from a container, nothing private on or around the host accepts a
# connection, and GitHub does. Reports each category, never an address.
check_egress() {
    local results category failed=
    results=$(egress_targets | probe_container "$(runner_image)" /opt/nest-ci/egress-probe.sh) \
        || die "preflight: the egress probe did not run"
    for category in gateway host metadata; do
        if grep -qx "$category open" <<< "$results"; then
            info "preflight: no connection from a container to the $category: FAIL"
            failed=yes
        elif grep -qx "$category closed" <<< "$results"; then
            info "preflight: no connection from a container to the $category: PASS"
        else
            info "preflight: no connection from a container to the $category: nothing to probe"
        fi
    done
    if grep -qx "public open" <<< "$results"; then
        info "preflight: a container reaches GitHub: PASS"
    else
        info "preflight: a container reaches GitHub: FAIL"
        failed=yes
    fi
    [ -z "$failed" ] || die "preflight failed: fix the host's egress rules before starting runners"
}

preflight() {
    check_group
    check_signal
    check_gate
    check_egress
}

# kit_digest: one digest of everything a runner's start reads from this host's
# install: the scripts, the unit and the image ID.
kit_digest() {
    { find "$INSTALL_DIR/bin" "$INSTALL_DIR/container" /etc/systemd/system/nest-ci-runner@.service \
        "$image_path" -type f -exec sha256sum {} + 2>/dev/null || true; } | sort | sha256sum | cut -c1-64
}

# now_monotonic: CLOCK_MONOTONIC in microseconds, as systemd records a unit's start.
now_monotonic() {
    python3 -c 'import time; print(int(time.monotonic() * 1000000))'
}

# report_update BEFORE SINCE: after an update, which running runners still use the
# code from before it (report_runner_code), if anything changed. Never changes them.
report_update() {
    if [ "$1" = "$(kit_digest)" ]; then
        info "the runners' code and image did not change"
        return 0
    fi
    # shellcheck disable=SC2046 # runner numbers
    report_runner_code "$2" $(seq "$RUNNER_COUNT") || true
}

action=${1:-install}
load_config
case $action in
--credential)
    store_credential "${2:-}"
    exit 0
    ;;
--upgrade)
    check_capacity
    retire_surplus
    before=$(kit_digest)
    install_files
    systemctl daemon-reload
    build_image
    since=$(now_monotonic) || since=''
    preflight
    report_update "$before" "$since"
    exit 0
    ;;
--preflight)
    preflight
    exit 0
    ;;
install) ;;
*) usage ;;
esac

docker info --format '{{json .Runtimes}}' | jq -e 'has("sysbox-runc")' >/dev/null \
    || die "Docker has no sysbox-runc runtime: run provision-host.sh first"
check_capacity
retire_surplus
root_dir "$CONF_DIR"
before=$(kit_digest)
install_files
build_image
since=$(now_monotonic) || since=''
units=()
for n in $(seq "$RUNNER_COUNT"); do
    create_network "$n"
    units+=("nest-ci-runner@$n.service")
done
systemctl daemon-reload
[ -f "$credential_path" ] || store_credential ""
preflight
systemctl enable --now "${units[@]}"
info "started $RUNNER_COUNT runner(s); check them with: systemctl status 'nest-ci-runner@*'"
report_update "$before" "$since"
