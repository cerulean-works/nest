#!/usr/bin/env bash
# nest-ci-cleanup.service, every hour, as root: for each idle runner, removes what
# a crashed or killed job may have left in its rootless Docker daemon and prunes
# images and build cache above DISK_PRUNE_PERCENT; a busy runner is left alone and
# cleaned before its next job anyway. Also warns when the host's own disk fills.
set -euo pipefail
# shellcheck source=lib.sh
. /opt/nest-ci-runner/bin/lib.sh
load_config

for n in $(seq "$RUNNER_COUNT"); do
    user=$(instance_user "$n")
    id "$user" >/dev/null 2>&1 || continue
    if pgrep -u "$user" -f Runner.Worker >/dev/null; then
        info "runner $n: busy, skipped"
        continue
    fi
    as_instance "$n" docker info >/dev/null 2>&1 || {
        info "runner $n: its Docker is not running, skipped"
        continue
    }
    # Idle: the runner's own service containers are gone, so after-job removes all.
    as_instance "$n" env DISK_PRUNE_PERCENT="$DISK_PRUNE_PERCENT" \
        /opt/nest-ci-runner/bin/job-cleanup.sh after-job || info "runner $n: cleanup failed"
done

used=$(df --output=pcent "$STATE_DIR" | tail -n 1 | tr -dc 0-9)
if [ "$used" -gt 90 ]; then
    echo "nest-ci-runner: WARNING $STATE_DIR is ${used}% full; see 'Disk full' in docs/source/ci-self-hosted-runner.md" >&2
fi
