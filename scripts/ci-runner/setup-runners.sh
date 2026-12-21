#!/usr/bin/env bash
# Installs or updates the Nest CI runners of this host, as root, from a checkout of
# the Nest repository, after provision-host.sh (docs/source/ci-self-hosted-runner.md):
#
#   setup-runners.sh                     install or update everything in runner.conf
#   setup-runners.sh --credential [FILE] store or rotate the registration token
#   setup-runners.sh --upgrade           rebuild the runner image (new RUNNER_VERSION,
#                                        base image or Playwright); jobs that start
#                                        afterwards use it
#
# The token is read from FILE (root-owned, mode 0600 or 0400) or, without one, from
# the terminal with echo off. It is stored only in /etc/nest-ci-runner/credential,
# root-only, and never printed, logged, put on a command line or in the repository.
#
# Writes only root-owned paths (/etc/nest-ci-runner, /opt/nest-ci-runner, the unit)
# and Docker objects of its own: the runner image and one network per runner. Safe
# to run again.
set -euo pipefail

src=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=lib.sh
. "$src/lib.sh"
[ "$(id -u)" = 0 ] || die "run as root"

usage() {
    sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
}

# read_secret NAME [FILE]: a secret into the variable NAME, from a root-only FILE or
# the terminal.
read_secret() {
    local file=${2:-} value
    if [ -n "$file" ]; then
        [ -f "$file" ] && [ ! -L "$file" ] && [ "$(stat -c %u "$file")" = 0 ] \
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
    root_dir "$CONF_DIR"
    old=$(mktemp "$CONF_DIR/.credential.XXXXXX")
    [ ! -f "$credential_path" ] || cp -p "$credential_path" "$old"
    printf 'header = "Authorization: Bearer %s"\n' "$pat" | root_file "$credential_path"
    unset pat
    if ! github_api GET "$(runners_api)/actions/runners?per_page=1" >/dev/null; then
        if [ -s "$old" ]; then mv "$old" "$credential_path"; else rm -f "$credential_path"; fi
        die "the token cannot list the runners of $(runners_api); kept the previous credential"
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
        "$INSTALL_DIR/container/"
    # The only repository the job-started check accepts, read-only to every job.
    printf '%s\n' "$REPOSITORY" > "$INSTALL_DIR/container/repository.new"
    chmod 0644 "$INSTALL_DIR/container/repository.new"
    mv -f "$INSTALL_DIR/container/repository.new" "$INSTALL_DIR/container/repository"
    install -o root -g root -m 0644 "$src/nest-ci-runner@.service" /etc/systemd/system/
}

check_capacity() {
    local total_gb need_gb
    total_gb=$(($(awk '/^MemTotal:/ {print $2}' /proc/meminfo) / 1024 / 1024))
    need_gb=$((RUNNER_COUNT * MEMORY_GB_PER_RUNNER + HOST_RESERVE_GB))
    [ "$need_gb" -le "$total_gb" ] \
        || die "RUNNER_COUNT x MEMORY_GB_PER_RUNNER + HOST_RESERVE_GB = ${need_gb}G exceeds this host's ${total_gb}G"
    [ "$((RUNNER_COUNT * CPUS_PER_RUNNER))" -le "$(nproc --all)" ] \
        || die "RUNNER_COUNT x CPUS_PER_RUNNER exceeds this host's $(nproc --all) CPUs"
}

# A network of its own per runner: no runner container reaches another.
create_network() {
    local name
    name=$(network_name "$1")
    docker network inspect "$name" >/dev/null 2>&1 \
        || docker network create --driver bridge \
            --label "org.cerulean-works.nest-ci.runner=$1" "$name" >/dev/null
}

action=${1:-install}
load_config
case $action in
--credential)
    store_credential "${2:-}"
    exit 0
    ;;
--upgrade)
    install_files
    systemctl daemon-reload
    build_image
    exit 0
    ;;
install) ;;
*) usage ;;
esac

docker info --format '{{json .Runtimes}}' | jq -e 'has("sysbox-runc")' >/dev/null \
    || die "Docker has no sysbox-runc runtime: run provision-host.sh first"
check_capacity
root_dir "$CONF_DIR"
install_files
build_image
units=()
for n in $(seq "$RUNNER_COUNT"); do
    create_network "$n"
    units+=("nest-ci-runner@$n.service")
done
systemctl daemon-reload
[ -f "$credential_path" ] || store_credential ""
systemctl enable --now "${units[@]}"
info "started $RUNNER_COUNT runner(s); check them with: systemctl status 'nest-ci-runner@*'"
