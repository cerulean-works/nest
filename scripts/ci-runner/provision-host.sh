#!/usr/bin/env bash
# Prepares a dedicated Ubuntu 24.04 (or later) x64 CI host for the Nest runners, as
# root, from a checkout of the Nest repository, after runner.conf is in place:
#
#   sudo bash scripts/ci-runner/provision-host.sh
#
# Installs Docker Engine if it is missing (an existing one, its data root, logging
# and prune timers are left as they are), and the sysbox-ce release pinned in
# runner.conf, from its upstream .deb after checking its SHA-256. Never touches the
# host's firewall. Safe to run again. See docs/source/ci-self-hosted-runner.md.
set -euo pipefail

src=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=lib.sh
. "$src/lib.sh"
[ "$(id -u)" = 0 ] || die "run as root"
. /etc/os-release
[ "$ID" = ubuntu ] || die "expects Ubuntu, found $ID"
[ "$(uname -m)" = x86_64 ] || die "expects x86_64"
load_config
[[ ${SYSBOX_VERSION:-} =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "set SYSBOX_VERSION in $CONF"
[[ ${SYSBOX_SHA256:-} =~ ^[0-9a-f]{64}$ ]] || die "set SYSBOX_SHA256 in $CONF"

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl jq python3

if ! command -v dockerd >/dev/null; then
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
        > /etc/apt/sources.list.d/docker.list
    apt-get update
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin
fi
systemctl enable --now docker.service

runner_containers() {
    docker ps --quiet --filter label=org.cerulean-works.nest-ci.runner
}

# The package's version is <version>.linux.
# shellcheck disable=SC2016 # dpkg-query's own format
installed=$(dpkg-query -W -f '${Version}' sysbox-ce 2>/dev/null || true)
if [ "${installed%.linux}" != "$SYSBOX_VERSION" ]; then
    [ -z "$(runner_containers)" ] \
        || die "runner containers are running; stop them first: systemctl stop 'nest-ci-runner@*'"
    download=$(mktemp -d)
    trap 'rm -rf "$download"' EXIT
    deb=$download/sysbox-ce_$SYSBOX_VERSION.linux_amd64.deb
    curl -fsSL -o "$deb" \
        "https://github.com/nestybox/sysbox/releases/download/v$SYSBOX_VERSION/sysbox-ce_$SYSBOX_VERSION.linux_amd64.deb"
    echo "$SYSBOX_SHA256  $deb" | sha256sum --check --quiet \
        || die "sysbox-ce $SYSBOX_VERSION does not match SYSBOX_SHA256"
    # Its installer adds the sysbox-runc runtime to /etc/docker/daemon.json, and a
    # "bip" and "default-address-pools" when those are not set; it restarts Docker
    # only when no container exists.
    apt-get install -y "$deb"
fi

dropin=/etc/systemd/system/sysbox-mgr.service.d/nest-ci.conf
if [ -n "${SYSBOX_DATA_ROOT:-}" ]; then
    [[ $SYSBOX_DATA_ROOT =~ ^/[A-Za-z0-9._/-]+$ ]] || die "SYSBOX_DATA_ROOT must be an absolute path"
    root_dir "$SYSBOX_DATA_ROOT" 0700
    want=$(printf '[Service]\nExecStart=\nExecStart=/usr/bin/sysbox-mgr --data-root %s\n' "$SYSBOX_DATA_ROOT")
else
    want=
fi
if [ "$want" != "$(cat "$dropin" 2>/dev/null || true)" ]; then
    [ -z "$(runner_containers)" ] \
        || die "runner containers are running; stop them first: systemctl stop 'nest-ci-runner@*'"
    if [ -n "$want" ]; then
        install -d -m 0755 "$(dirname "$dropin")"
        printf '%s\n' "$want" > "$dropin"
    else
        rm -f "$dropin"
    fi
    systemctl daemon-reload
    systemctl restart sysbox.service
fi
systemctl enable --now sysbox.service

docker info --format '{{json .Runtimes}}' | jq -e 'has("sysbox-runc")' >/dev/null \
    || die "Docker does not list the sysbox-runc runtime; restart Docker once no container runs"
info "provisioned: Docker $(docker version --format '{{.Server.Version}}'), sysbox $SYSBOX_VERSION"
info "next: scripts/ci-runner/setup-runners.sh"
