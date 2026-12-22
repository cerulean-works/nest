#!/usr/bin/env bash
# ExecStart of nest-ci-runner@N.service, as root: runs one job in a new runner
# container, which is removed when its runner exits after that job, and kills it at
# once if the job check refuses the job.
set -euo pipefail
# shellcheck source=lib.sh
. /opt/nest-ci-runner/bin/lib.sh

n=${1:-}
load_config
check_instance "$n"
run_runner "$n"
