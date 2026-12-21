#!/usr/bin/env bash
# The runner's job-started hook (ACTIONS_RUNNER_HOOK_JOB_STARTED). Root-owned on the
# host in /opt/nest-ci-runner/container and mounted read-only into every runner
# container. It runs before any step or service container and fails
# the job unless its event is one the pool may run. This, not the route job, is the
# boundary: a pull request runs the workflow files of its own merge commit, so a
# fork could edit them to ask for the pool's labels directly.
#
# Accepted, for the repository named in the file `repository` next to this script
# (written by setup-runners.sh, read-only to the job) only:
#   - push to refs/heads/dev, main or release;
#   - pull_request whose head repository is that repository and not a fork;
#   - workflow_dispatch (needs write access to the repository) or schedule (runs
#     the default branch's workflows).
# The event name, ref, repository and payload come from the runner, which sets them
# from GitHub's job message; a workflow cannot override GITHUB_* variables.
set -euo pipefail

refuse() {
    echo "::error::The nest-ci runner pool refuses this job: $*. It runs only pushes to dev, main or release, pull requests from branches of ${allowed:-its repository}, manual and scheduled runs."
    exit 1
}

allowed=$(head -n 1 "$(dirname "$0")/repository" 2>/dev/null) || allowed=
[[ $allowed =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || refuse "the runner has no repository setting"
[ "${GITHUB_REPOSITORY:-}" = "$allowed" ] || refuse "repository ${GITHUB_REPOSITORY:-unknown}"
event=${GITHUB_EVENT_NAME:-}
case $event in
push)
    case ${GITHUB_REF:-} in
    refs/heads/dev | refs/heads/main | refs/heads/release) ;;
    *) refuse "push to ${GITHUB_REF:-an unknown ref}" ;;
    esac
    ;;
pull_request)
    payload=${GITHUB_EVENT_PATH:-}
    [ -f "$payload" ] || refuse "no event payload"
    # jq exits non-zero on a payload it cannot read; `fork` is "false" only when the
    # payload says false.
    head=$(jq -r '.pull_request.head.repo.full_name // ""' "$payload" 2>/dev/null) \
        || refuse "unreadable event payload"
    fork=$(jq -r 'if .pull_request.head.repo.fork == false then "false" else "true" end' \
        "$payload" 2>/dev/null) || refuse "unreadable event payload"
    if [ "$head" != "$allowed" ] || [ "$fork" != false ]; then
        refuse "pull request from ${head:-a deleted repository}"
    fi
    ;;
workflow_dispatch | schedule) ;;
*) refuse "event ${event:-unknown}" ;;
esac
echo "nest-ci runner pool: accepted $event on ${GITHUB_REF:-?}"
