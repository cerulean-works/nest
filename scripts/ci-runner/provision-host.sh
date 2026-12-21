#!/usr/bin/env bash
# Installs what the Nest CI jobs expect on a dedicated Ubuntu 24.04 (or later) x64 CI
# host, as root, from a checkout of the Nest repository:
#
#   sudo bash scripts/ci-runner/provision-host.sh
#
# Docker Engine with its rootless extras (each runner gets a rootless daemon of its
# own; the root daemon is stopped and disabled), the tools the workflows and smoke
# tests call, the PostgreSQL 17 client tools, and the system libraries of Playwright's
# Chromium at the version uv.lock pins. GitHub-hosted runners install the last two with
# sudo in the job; the pool's jobs have no sudo. Safe to run again, e.g. after a
# Playwright upgrade. See docs/source/ci-self-hosted-runner.md.
set -euo pipefail

cd "$(dirname "$0")/../.."
[ "$(id -u)" = 0 ] || {
    echo "run as root" >&2
    exit 1
}
. /etc/os-release
[ "$ID" = ubuntu ] || {
    echo "expects Ubuntu, found $ID" >&2
    exit 1
}
[ "$(uname -m)" = x86_64 ] || {
    echo "expects x86_64" >&2
    exit 1
}

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl git jq openssl python3 python3-venv shellcheck \
    tar unzip uidmap dbus-user-session slirp4netns passt systemd-container

# Docker's own apt repository, for docker-ce-rootless-extras and the Compose and
# Buildx plugins the smoke tests use.
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
    > /etc/apt/sources.list.d/docker.list
# The PostgreSQL project's repository, for postgresql-client-17 (the backup and
# restore tests), as the hosted job adds it.
apt-get install -y postgresql-common
/usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-ce-rootless-extras \
    docker-buildx-plugin docker-compose-plugin postgresql-client-17

# No root daemon: a job that reached it would be root on the host. Each runner user
# runs a rootless one (setup-runners.sh).
systemctl disable --now docker.service docker.socket containerd.service || true

# Ubuntu 24.04 confines unprivileged user namespaces with AppArmor; rootlesskit needs
# a profile that allows them (Docker's rootless documentation).
if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then
    cat > /etc/apparmor.d/nest-ci-rootlesskit <<'EOF'
abi <abi/4.0>,
include <tunables/global>

/usr/bin/rootlesskit flags=(unconfined) {
  userns,

  include if exists <local/nest-ci-rootlesskit>
}
EOF
    systemctl restart apparmor.service
fi

# Chromium's system libraries, from the Playwright version the lockfile pins.
playwright=$(python3 - <<'PY'
import tomllib
with open("uv.lock", "rb") as f:
    lock = tomllib.load(f)
print(next(p["version"] for p in lock["package"] if p["name"] == "playwright"))
PY
)
venv=$(mktemp -d)
trap 'rm -rf "$venv"' EXIT
python3 -m venv "$venv"
"$venv/bin/pip" install --quiet "playwright==$playwright"
"$venv/bin/playwright" install-deps chromium

echo "Provisioned: Docker $(docker --version | cut -d' ' -f3 | tr -d ,), Playwright $playwright system libraries."
echo "Next: install /etc/nest-ci-runner/runner.conf and run scripts/ci-runner/setup-runners.sh."
