#!/usr/bin/env bash
# ExecStartPre of nest-ci-runner@N.service, as root: removes any container runner N
# left behind and mints the single-use registration of its next container.
set -euo pipefail
# shellcheck source=lib.sh
. /opt/nest-ci-runner/bin/lib.sh

n=${1:-}
load_config
check_instance "$n"
prepare_runner "$n"
