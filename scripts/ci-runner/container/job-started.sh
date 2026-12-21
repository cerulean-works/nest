#!/usr/bin/env bash
# The runner's job-started hook (ACTIONS_RUNNER_HOOK_JOB_STARTED). Root-owned on the
# host in /opt/nest-ci-runner/container and mounted read-only into every runner
# container. The runner runs it before any step or service container of the job.
# This, not the route job, is the pool's check: a pull request runs the workflow
# files of its own merge commit, so a fork could edit them to ask for the pool's
# labels directly.
#
# Accepted, for the repository in the file `repository` next to this script (name
# and numeric ID, written by setup-runners.sh) only:
#   - push to refs/heads/dev, main or release;
#   - pull_request whose head and base repository are that repository, by ID and
#     name, and whose head is not a fork;
#   - workflow_dispatch (needs write access to the repository).
# Everything else is refused, including schedule: the route never sends scheduled
# runs to the pool. So is an event whose payload is missing, unreadable or does not
# match the event's name, repository and ref.
#
# The event comes from the runner, which sets GITHUB_* from GitHub's job message; a
# workflow cannot override them, and the runner does not apply a workflow's env: to
# hooks. Nothing below depends on any other environment variable.
#
# A hook that returns, even with a failure, lets the runner go on to the job's
# `if: always()` steps. So on any exit other than an acceptance (kill_job, from the
# EXIT trap) this check never returns:
#   1. it asks root on the host to kill the job, through the FIFO mounted next to
#      this directory (/opt/nest-ci-verdict); root kills and removes this container,
#      then deregisters and replaces the runner;
#   2. it blocks meanwhile. The runner waits for its hook, so no step starts;
#   3. if root has not killed it within a moment (2 s), it kills every process
#      of the job's user in this container (the runner's listener and worker, and
#      itself), then blocks for good should it survive even that.
# The job's user is named in the root-written file `job-user` next to this script;
# the kill of all its processes runs only from the runner container's own mount,
# /opt/nest-ci. Root's kill covers the container's processes of other users, such
# as its dockerd.
set -euo pipefail
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
here=$(cd "$(dirname "$0")" && pwd)
verdict=refused

# kill_own_processes: every process of the job's user here, the check included.
kill_own_processes() {
    local job_user session
    job_user=$(head -n 1 "$here/job-user" 2>/dev/null) || job_user=
    [ -n "$job_user" ] && [ "$(id -un)" = "$job_user" ] || return 0
    if [ "$here" = /opt/nest-ci ]; then
        # In the container's PID namespace: every process this user can signal.
        kill -KILL -1 || true
    fi
    session=$(ps -o sid= -p $$ | tr -d ' ')
    if [[ $session =~ ^[1-9][0-9]*$ ]] && [ "$session" != 1 ]; then
        pkill -KILL -s "$session" || true
    fi
}

kill_job() {
    trap '' INT TERM HUP
    # shellcheck disable=SC2016 # expanded by the inner shell
    timeout 5 sh -c 'printf x > "$1"' sh "$here-verdict" 2>/dev/null || true
    local wait_seconds
    wait_seconds=$(head -n 1 "$here/kill-wait-seconds" 2>/dev/null) || wait_seconds=
    [[ $wait_seconds =~ ^[0-9]+$ ]] || wait_seconds=2
    sleep "$wait_seconds"
    kill_own_processes
    while :; do sleep 3600; done
}
trap '[ "$verdict" = accepted ] || kill_job' EXIT
trap 'exit 1' INT TERM HUP

refuse() {
    echo "::error::The nest-ci runner pool refuses this job: $*. It runs only pushes to dev, main or release, pull requests from branches of ${allowed:-its repository}, and manual runs."
    exit 1
}

{ read -r allowed && read -r allowed_id; } < "$here/repository" 2>/dev/null || allowed=
[[ $allowed =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] && [[ ${allowed_id:-} =~ ^[1-9][0-9]*$ ]] \
    || refuse "the runner has no repository setting"
[ "${GITHUB_REPOSITORY:-}" = "$allowed" ] || refuse "repository ${GITHUB_REPOSITORY:-unknown}"
[ "${GITHUB_REPOSITORY_ID:-}" = "$allowed_id" ] || refuse "repository ID ${GITHUB_REPOSITORY_ID:-unknown}"
payload=${GITHUB_EVENT_PATH:-}
[ -f "$payload" ] || refuse "no event payload"

# field FILTER: one scalar value of the payload, or <unreadable>, which matches
# nothing, when the payload or the value cannot be read.
field() {
    jq -r "$1 | if type == \"string\" or type == \"number\" or type == \"boolean\" then tostring else error end" \
        "$payload" 2>/dev/null || echo "<unreadable>"
}

[ "$(field '.repository.id')" = "$allowed_id" ] && [ "$(field '.repository.full_name')" = "$allowed" ] \
    || refuse "an unreadable event payload, or one of another repository"
event=${GITHUB_EVENT_NAME:-}
ref=${GITHUB_REF:-}
case $event in
push)
    case $ref in
    refs/heads/dev | refs/heads/main | refs/heads/release) ;;
    *) refuse "push to ${ref:-an unknown ref}" ;;
    esac
    [ "$(field '.ref')" = "$ref" ] || refuse "a push payload for another ref"
    ;;
pull_request)
    if [ "$(field '.pull_request.head.repo.id // 0')" != "$allowed_id" ] \
        || [ "$(field '.pull_request.head.repo.full_name // ""')" != "$allowed" ] \
        || [ "$(field '.pull_request.head.repo.fork == false')" != true ] \
        || [ "$(field '.pull_request.base.repo.id // 0')" != "$allowed_id" ] \
        || [ "$(field '.pull_request.base.repo.full_name // ""')" != "$allowed" ]; then
        refuse "pull request from $(field '.pull_request.head.repo.full_name // "a deleted repository"'), or an unreadable payload"
    fi
    ;;
workflow_dispatch)
    [ "$(field '.ref')" = "$ref" ] || refuse "a manual run payload for another ref"
    ;;
schedule) refuse "scheduled runs" ;;
*) refuse "event ${event:-unknown}" ;;
esac
verdict=accepted
echo "nest-ci runner pool: accepted $event on $ref"
