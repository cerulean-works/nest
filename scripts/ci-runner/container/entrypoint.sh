#!/usr/bin/env bash
# The runner container's entrypoint (root inside the container, an unprivileged user
# on the host). Mounted read-only from the host's /opt/nest-ci-runner/container.
#
# Starts the container's own Docker daemon, then the runner as the unprivileged
# `runner` user with the job-started check. The runner takes one job and exits; the
# container is removed with everything in it.
set -euo pipefail

[ -n "${ACTIONS_RUNNER_INPUT_JITCONFIG:-}" ] || {
    echo "nest-ci: no runner registration" >&2
    exit 1
}
dockerd --log-level=warn > /var/log/dockerd.log 2>&1 &
for _ in $(seq 60); do
    docker info > /dev/null 2>&1 && break
    sleep 1
done
docker info > /dev/null 2>&1 || {
    echo "nest-ci: the container's Docker daemon did not start" >&2
    tail -n 50 /var/log/dockerd.log >&2
    exit 1
}

export HOME=/home/runner USER=runner LOGNAME=runner
export ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/nest-ci/job-started.sh
# The registration stays in the environment only: run.sh reads it from there.
cd /home/runner/runner
exec setpriv --reuid=runner --regid=runner --init-groups ./run.sh
