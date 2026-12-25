#!/usr/bin/env bash
# ExecStopPost of nest-ci-runner@N.service, as root: removes runner N's container,
# with the Docker daemon inside it and everything it stored, and the registration
# if GitHub still lists it.
set -euo pipefail
# shellcheck source=lib.sh
. /opt/nest-ci-runner/bin/lib.sh

n=${1:-}
load_config
# Also for a runner no longer configured: its container still goes.
valid_instance "$n"
stop_runner "$n"
