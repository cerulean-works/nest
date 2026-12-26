#!/usr/bin/env bash
# What the routed jobs need from the runner image: the commands their steps, smoke
# scripts and tests run (cleanup and failure paths included), and the locales. The
# image build runs it as the job's user, so a missing one fails the build by name.
# Not listed: what a job installs itself (uv, Node and pnpm, Envoy, promtool,
# Chromium). A test that skips when a tool is missing needs that tool listed here.
set -euo pipefail

commands=(
    # shells, and the files and text the scripts handle
    bash sh dash zsh awk basename cat chmod chown cmp comm cp cut date diff dirname env
    find grep gzip head id ln ls mkdir mktemp mv nproc readlink rm sed seq sha256sum
    sleep sort stat tail tar timeout touch tr unzip wc xargs xz zstd
    # processes and locks
    flock kill pgrep pkill ps setpriv setsid sudo
    # network, TLS and SSH
    curl getent hostname ip nc openssl ss ssh ssh-keygen
    # development
    cc docker dockerd gcc git jq locale python python3 shellcheck
    # PostgreSQL 17 client tools, at the path the Tests workflow uses
    /usr/lib/postgresql/17/bin/pg_dump /usr/lib/postgresql/17/bin/pg_restore
    /usr/lib/postgresql/17/bin/psql
    # as tests find them on PATH
    pg_dump psql
)
locales=(C.UTF-8 en_US.UTF-8)

missing=0
report() {
    echo "nest-ci image: missing $*" >&2
    missing=1
}

# type -P: an executable file, not a shell builtin of the same name.
for name in "${commands[@]}"; do
    type -P "$name" > /dev/null || report "command: $name"
done
# `locale -a` writes en_US.utf8 for en_US.UTF-8.
available=$(locale -a 2> /dev/null) || available=
for name in "${locales[@]}"; do
    grep -qix "${name/UTF-8/utf8}" <<< "$available" || report "locale: $name"
done
for plugin in compose buildx; do
    error=$(docker "$plugin" version 2>&1 > /dev/null) || report "Docker plugin: $plugin ($error)"
done
[ "$missing" = 0 ] || exit 1
echo "nest-ci image: every command and locale the routed jobs need is present"
