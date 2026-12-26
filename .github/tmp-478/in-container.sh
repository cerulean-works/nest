#!/usr/bin/env bash
# TEMPORARY (#478): as the container's root, start its Docker daemon as the pool's
# entrypoint does, then run the job script as the job's user.
set -euo pipefail
# Privileged Docker-in-Docker needs the cgroup controllers delegated; sysbox does this itself.
if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
    mkdir -p /sys/fs/cgroup/init
    xargs -rn1 < /sys/fs/cgroup/cgroup.procs > /sys/fs/cgroup/init/cgroup.procs 2>/dev/null || true
    sed -e 's/ / +/g' -e 's/^/+/' < /sys/fs/cgroup/cgroup.controllers > /sys/fs/cgroup/cgroup.subtree_control
fi
dockerd --log-level=warn > /var/log/dockerd.log 2>&1 &
for _ in $(seq 60); do
    docker info > /dev/null 2>&1 && break
    sleep 1
done
docker info > /dev/null || { tail -n 50 /var/log/dockerd.log; exit 1; }
install -d -o runner -g runner /home/runner/temp
cd /home/runner/work/nest
as_job_user=(setpriv --reuid=runner --regid=runner --init-groups env HOME=/home/runner USER=runner
    LOGNAME=runner "PATH=/tools:$PATH" CI=true GITHUB_ACTIONS=true RUNNER_TEMP=/home/runner/temp
    GITHUB_ENV=/home/runner/temp/github-env GITHUB_WORKSPACE=/home/runner/work/nest UV_PYTHON=3.14
    PYTEST_ADDOPTS=-rs "GITHUB_RUN_ID=$GITHUB_RUN_ID" GITHUB_RUN_ATTEMPT=1)
"${as_job_user[@]}" /usr/local/lib/nest-ci/check-tools.sh
"${as_job_user[@]}" touch /home/runner/temp/github-env
if [ -n "${POSTGRES_IMAGE:-}" ]; then
    # The Tests job's `services: postgres`, which the runner starts on the pool.
    "${as_job_user[@]}" docker run -d --name service-postgres -e POSTGRES_USER=postgres \
        -e POSTGRES_PASSWORD=postgres -e POSTGRES_INITDB_ARGS=--encoding=UTF8 -p 127.0.0.1::5432 "$POSTGRES_IMAGE"
    for _ in $(seq 60); do
        docker exec service-postgres pg_isready -U postgres -h 127.0.0.1 && break
        sleep 1
    done
    PG_PORT=$(docker port service-postgres 5432/tcp | head -n 1)
    as_job_user+=("PG_PORT=${PG_PORT##*:}")
fi
exec "${as_job_user[@]}" bash /tmp/job/job.sh
