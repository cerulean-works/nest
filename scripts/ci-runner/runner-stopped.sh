#!/usr/bin/env bash
# ExecStopPost of nest-ci-runner@N.service, as root. In jit mode, removes this run's
# registration if it is still listed: after a job GitHub has removed it already, but
# a runner stopped before it took a job would otherwise stay listed as offline.
set -euo pipefail
# shellcheck source=lib.sh
. /opt/nest-ci-runner/bin/lib.sh

n=${1:-}
check_instance "$n"
load_config
rm -f "$RUN_DIR/$n/handoff"
[ "$REGISTRATION_MODE" = jit ] && [ -s "$RUN_DIR/$n/runner-id" ] || exit 0
id=$(cat "$RUN_DIR/$n/runner-id")
rm -f "$RUN_DIR/$n/runner-id"
[[ $id =~ ^[0-9]+$ ]] || exit 0
# 404 when GitHub already removed it; nothing to report either way.
github_api DELETE "/orgs/$GITHUB_ORG/actions/runners/$id" >/dev/null 2>&1 || true
