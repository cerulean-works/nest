#!/usr/bin/env bash
# The gate between a job and its steps, run as the runner container's root by the
# job-started hook (job-started.sh, through the one sudo rule of the runner image).
# Root-owned on the host in /opt/nest-ci-runner/container and mounted read-only into
# every runner container.
#
# The runner starts its job-started hook before any step or service container, and a
# hook that fails, or dies, still lets the runner go on to `if: always()` steps. So
# the gate does not rely on returning a failure:
#   1. it stops the runner's worker (SIGSTOP), the one process that starts the job's
#      steps, before anything else. A stopped worker starts nothing, whatever then
#      happens to the hook, the gate or this check, and nothing resumes it: no code
#      of the job has run, and the gate runs as root;
#   2. it refuses unless it runs for the first time in this container, started by
#      the worker, while the job's user runs nothing but the runner itself: a step
#      calling the gate after the hook did meets none of these;
#   3. it runs check-job.sh as the job's user, bounded in time;
#   4. only if that accepts the job, it sends root on the host ACCEPT with this
#      container's token (written by the entrypoint where only this container's root
#      reads it), resumes the worker and returns;
#   5. on anything else, it tells root on the host to kill the container, kills every
#      other process in the container, and blocks.
# Root on the host does not depend on any of this: it destroys the container unless
# the token's ACCEPT arrives within ACCEPT_SECONDS of the worker starting (run_runner).
set -euo pipefail
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
here=$(cd "$(dirname "$0")" && pwd)
verdict=refused

refuse_job() {
    trap '' INT TERM HUP
    # The kill of every other process in this container (the worker, the runner, the
    # container's dockerd) is armed first, so a slow FIFO cannot delay it.
    (
        sleep 2
        kill -KILL -1
    ) &
    (printf 'refuse\n' > "$here-verdict") 2>/dev/null &
    while :; do sleep 3600; done
}
trap '[ "$verdict" = accepted ] || refuse_job' EXIT
trap 'exit 1' INT TERM HUP

# Nothing in this container outranks the gate for the kernel's OOM killer, and
# neither does the hook's sudo that waits for it.
echo -1000 > /proc/self/oom_score_adj 2>/dev/null || true
echo -1000 > "/proc/$PPID/oom_score_adj" 2>/dev/null || true

job_user=$(head -n 1 "$here/job-user")
[ "${SUDO_USER:-}" = "$job_user" ] || {
    echo "::error::nest-ci gate: not started by the job's user" >&2
    exit 1
}
# The hook's shell replaced itself with sudo, so the worker is the first ancestor
# that is not sudo (which may run the gate from a process of its own).
worker=$PPID
for _ in 1 2 3; do
    [ "$(ps -o comm= -p "$worker")" = sudo ] || break
    worker=$(ps -o ppid= -p "$worker" | tr -d ' ')
done
if ! [[ $worker =~ ^[1-9][0-9]*$ ]] \
    || [ "$(ps -o comm= -p "$worker")" != Runner.Worker ] \
    || [ "$(ps -o user= -p "$worker")" != "$job_user" ]; then
    echo "::error::nest-ci gate: not started by the runner's worker" >&2
    exit 1
fi
kill -STOP "$worker"

# Once per container: the hook runs once per job, so a second start is a step's.
mkdir /run/nest-ci-gate/started 2>/dev/null || {
    echo "::error::nest-ci gate: already started once in this container" >&2
    exit 1
}
# No step has run: the job's user runs only the runner itself (and sudo's
# processes, which run as root).
while read -r comm; do
    case $comm in
    setsid | run.sh | run-helper.sh | Runner.Listener | Runner.Worker) ;;
    *)
        echo "::error::nest-ci gate: the job's user already runs $comm" >&2
        exit 1
        ;;
    esac
done < <(ps -u "$job_user" -o comm=)

token=$(< /run/nest-ci-gate/token)
[[ $token =~ ^[0-9a-f]{32}$ ]] || {
    echo "::error::nest-ci gate: this container has no token" >&2
    exit 1
}

timeout --kill-after=2 20 \
    setpriv --reuid="$job_user" --regid="$job_user" --init-groups \
    env -i PATH="$PATH" \
    GITHUB_EVENT_NAME="${GITHUB_EVENT_NAME:-}" GITHUB_EVENT_PATH="${GITHUB_EVENT_PATH:-}" \
    GITHUB_REF="${GITHUB_REF:-}" GITHUB_REPOSITORY="${GITHUB_REPOSITORY:-}" \
    GITHUB_REPOSITORY_ID="${GITHUB_REPOSITORY_ID:-}" \
    bash "$here/check-job.sh"

# A builtin write, so the token is on no command line.
printf 'accept %s\n' "$token" > "$here-verdict"
verdict=accepted
kill -CONT "$worker"
