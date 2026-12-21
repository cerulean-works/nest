#!/usr/bin/env bash
# ExecStart of nest-ci-runner@N.service, as runner N's user: runs GitHub's runner
# against this user's rootless Docker daemon. In jit mode it takes the single-use
# registration runner-prepare.sh left, through the environment rather than the
# command line, and exits after one job; systemd then starts a fresh one.
set -euo pipefail
# shellcheck source=lib.sh
. /opt/nest-ci-runner/bin/lib.sh

n=${1:-}
check_instance "$n"
load_config
[ "$(id -un)" = "$(instance_user "$n")" ] || die "runner $n runs as $(instance_user "$n")"
home=$(instance_home "$n")
uid=$(id -u)

export HOME=$home
export XDG_RUNTIME_DIR=/run/user/$uid
export DOCKER_HOST=unix:///run/user/$uid/docker.sock
export TMPDIR=$home/tmp
export DISK_PRUNE_PERCENT
export ACTIONS_RUNNER_HOOK_JOB_COMPLETED=/opt/nest-ci-runner/bin/job-cleanup.sh
cd "$home/runner"

if [ "$REGISTRATION_MODE" = jit ]; then
    handoff_path=$RUN_DIR/$n/handoff
    [ -s "$handoff_path" ] || die "runner $n: no registration from runner-prepare.sh"
    ACTIONS_RUNNER_INPUT_JITCONFIG=$(cat "$handoff_path")
    export ACTIONS_RUNNER_INPUT_JITCONFIG
    exec ./run.sh
fi
# token mode: registered once by setup-runners.sh, and kept between jobs, so each
# job also starts with the previous one's leftovers removed.
export ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/nest-ci-runner/bin/job-cleanup.sh
exec ./run.sh
