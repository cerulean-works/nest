#!/usr/bin/env bash
# The runner container's entrypoint (root inside the container, an unprivileged user
# on the host). Mounted read-only from the host's /opt/nest-ci-runner/container.
#
# Starts the container's own Docker daemon, pulling Docker Hub images through
# NEST_CI_REGISTRY_MIRROR when set, then the runner as the unprivileged `runner` user
# with the job-started hook. The runner takes one job and exits; the container is
# removed with everything in it.
set -euo pipefail

[ -n "${ACTIONS_RUNNER_INPUT_JITCONFIG:-}" ] || {
    echo "nest-ci: no runner registration" >&2
    exit 1
}
# This container's ACCEPT token for root on the host (run_runner), first thing:
# readable only by this container's root, which runs the job gate, and in no
# process's environment from here on. The job's user cannot read it, so it cannot
# accept a job.
token=${NEST_CI_ACCEPT_TOKEN:-}
unset NEST_CI_ACCEPT_TOKEN
[[ $token =~ ^[0-9a-f]{32}$ ]] || {
    echo "nest-ci: no ACCEPT token" >&2
    exit 1
}
gate_dir=${NEST_CI_GATE_DIR:-/run/nest-ci-gate}
install -d -m 0700 "$gate_dir"
(
    umask 077
    printf '%s\n' "$token" > "$gate_dir/token"
)
unset token
dockerd_args=(--log-level=warn)
if [ -n "${NEST_CI_REGISTRY_MIRROR:-}" ]; then
    dockerd_args+=(--registry-mirror "$NEST_CI_REGISTRY_MIRROR")
fi
unset NEST_CI_REGISTRY_MIRROR
log=${NEST_CI_DOCKERD_LOG:-/var/log/dockerd.log}
dockerd "${dockerd_args[@]}" > "$log" 2>&1 &
for _ in $(seq 60); do
    docker info > /dev/null 2>&1 && break
    sleep 1
done
docker info > /dev/null 2>&1 || {
    echo "nest-ci: the container's Docker daemon did not start" >&2
    tail -n 50 "$log" >&2
    exit 1
}

export HOME=/home/runner USER=runner LOGNAME=runner
export ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/nest-ci/job-started.sh
# The registration stays in the environment only: run.sh reads it from there.
cd /home/runner/runner
# The runner as the job's user. On a refused job the gate kills every process here.
exec setpriv --reuid=runner --regid=runner --init-groups setsid --wait ./run.sh
