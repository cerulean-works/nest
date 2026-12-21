#!/usr/bin/env bash
# Removes what a CI job left in its runner's own rootless Docker daemon and files.
# Runs as the runner's user (never root), in one of two modes:
#
#   job-cleanup.sh after-job   the runner's job-completed hook (and job-started hook
#                              in token mode): every container except the runner's
#                              own service containers, which it removes next; the
#                              unused networks and volumes; the job's checkout and
#                              temporary files.
#   job-cleanup.sh full        between jobs, when nothing runs: every container,
#                              network and volume of this daemon.
#
# Both then prune images and build cache when the Docker data's file system is
# fuller than DISK_PRUNE_PERCENT. The daemon belongs to this runner alone, so
# removing everything in it can never touch another runner's job.
set -euo pipefail

mode=${1:-after-job}
threshold=${DISK_PRUNE_PERCENT:-70}
[ "$(id -u)" != 0 ] || {
    echo "job-cleanup.sh runs as a runner user, not root" >&2
    exit 1
}
docker info >/dev/null 2>&1 || {
    echo "job-cleanup.sh: no Docker daemon at ${DOCKER_HOST:-the default socket}" >&2
    exit 1
}

case $mode in
full)
    docker ps --all --quiet | xargs -r docker rm --force --volumes >/dev/null
    ;;
after-job)
    # The runner names its service containers' network github_network_<id>.
    # shellcheck disable=SC2016 # a Go template, not a shell expansion
    keep=$(docker network ls --quiet --filter name=github_network_ \
        | xargs -r docker network inspect --format '{{range $id, $c := .Containers}}{{$id}} {{end}}')
    for container in $(docker ps --all --quiet --no-trunc); do
        case " $keep " in *" $container "*) continue ;; esac
        docker rm --force --volumes "$container" >/dev/null 2>&1 || true
    done
    if [ -n "${GITHUB_WORKSPACE:-}" ] && [ -d "$GITHUB_WORKSPACE" ]; then
        find "$GITHUB_WORKSPACE" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
    fi
    ;;
*)
    echo "usage: job-cleanup.sh after-job|full" >&2
    exit 2
    ;;
esac
docker network prune --force >/dev/null
docker volume prune --all --force >/dev/null
if [ -n "${TMPDIR:-}" ] && [ -d "$TMPDIR" ]; then
    find "$TMPDIR" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
fi

data=$(docker info --format '{{.DockerRootDir}}')
used=$(df --output=pcent "$data" | tail -n 1 | tr -dc 0-9)
if [ "$used" -gt "$threshold" ]; then
    echo "job-cleanup.sh: Docker data at ${used}% (over ${threshold}%), pruning images and build cache"
    docker image prune --all --force >/dev/null
    docker builder prune --all --force >/dev/null
fi
