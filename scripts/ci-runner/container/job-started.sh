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
# workflow cannot override them, and its env: does not reach this hook.
#
# A non-zero exit of a hook does not stop a job's `if: always()` steps, so a refusal
# kills instead:
#   1. it signals root on the host through the FIFO mounted next to this directory
#      (/opt/nest-ci-verdict), and root kills and removes this container;
#   2. it kills the runner's whole session (NEST_CI_SESSION, set by the
#      entrypoint), itself included, so no later step starts in the meantime.
set -euo pipefail
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
here=$(cd "$(dirname "$0")" && pwd)

refuse() {
    echo "::error::The nest-ci runner pool refuses this job: $*. It runs only pushes to dev, main or release, pull requests from branches of ${allowed:-its repository}, and manual runs."
    # shellcheck disable=SC2016 # expanded by the inner shell
    timeout 5 sh -c 'printf x > "$1"' sh "$here-verdict" 2>/dev/null || true
    if [[ ${NEST_CI_SESSION:-} =~ ^[1-9][0-9]*$ ]] \
        && [ "$(ps -o sid= -p $$ | tr -d ' ')" = "$NEST_CI_SESSION" ]; then
        pkill -KILL -s "$NEST_CI_SESSION" || true
    fi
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
echo "nest-ci runner pool: accepted $event on $ref"
