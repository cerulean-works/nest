#!/usr/bin/env bash
# ExecStartPre of nest-ci-runner@N.service, as root: ends every process of runner N's
# user (its systemd user instance, rootless Docker daemon and containers included),
# starts its Docker daemon again, removes everything the previous job left
# (containers, networks, volumes, the work directory and temporary files), and in jit
# mode mints the single-use registration this run of the runner takes one job with.
# Never prints the credential or the registration.
set -euo pipefail
# shellcheck source=lib.sh
. /opt/nest-ci-runner/bin/lib.sh

n=${1:-}
check_instance "$n"
load_config
user=$(instance_user "$n")
uid=$(id -u "$user")
home=$(instance_home "$n")

# Nothing a job started, a user service or a container included, outlives it.
systemctl stop "user@$uid.service"
pkill -KILL -u "$user" || true
# The user's systemd instance (lingering) runs its rootless dockerd.
systemctl start "user@$uid.service"
as_instance "$n" systemctl --user start docker.service
for _ in $(seq 60); do
    as_instance "$n" docker info >/dev/null 2>&1 && break
    sleep 1
done
as_instance "$n" docker info >/dev/null 2>&1 || die "runner $n: its rootless Docker did not start"

as_instance "$n" env DISK_PRUNE_PERCENT="$DISK_PRUNE_PERCENT" /opt/nest-ci-runner/bin/job-cleanup.sh full
# As root: files a container wrote through a bind mount can belong to a sub-UID. The
# user owns $home, so a job could have left a symbolic link where the runner was.
[ -d "$home/runner" ] && [ ! -L "$home/runner" ] || die "runner $n: $home/runner is not a directory"
rm -rf "$home/runner/_work" "$home/tmp"
install -d -o "$user" -g "$user" -m 0700 "$home/tmp" "$home/runner/_work"

# Root's: the user can read its registration here but never plant or replace a file.
install -d -o root -g root -m 0755 "$RUN_DIR" "$RUN_DIR/$n"
rm -f "$RUN_DIR/$n/handoff" "$RUN_DIR/$n/runner-id"
[ "$REGISTRATION_MODE" = jit ] || exit 0

# The runner group limited to the Nest repository.
group_id=$(github_api GET "/orgs/$GITHUB_ORG/actions/runner-groups?per_page=100" \
    | jq -r --arg name "$RUNNER_GROUP" '.runner_groups[] | select(.name == $name) | .id')
[[ $group_id =~ ^[0-9]+$ ]] || die "no runner group named $RUNNER_GROUP in $GITHUB_ORG"
name="$user-$(date +%s)-$RANDOM"
request=$(jq -cn --arg name "$name" --argjson group "$group_id" --arg labels "$LABELS" \
    '{name: $name, runner_group_id: $group, labels: ($labels | split(",")), work_folder: "_work"}')
umask 077
response=$(mktemp "$RUN_DIR/$n/.response.XXXXXX")
trap 'rm -f "$response"' EXIT
github_api POST "/orgs/$GITHUB_ORG/actions/runners/generate-jitconfig" "$request" > "$response" \
    || die "runner $n: GitHub refused the registration (see the token's permissions and expiry)"
jq -r '.runner.id' "$response" > "$RUN_DIR/$n/runner-id"
# Readable by the runner's user only; root removes it when the runner stops.
jq -r '.encoded_jit_config' "$response" > "$RUN_DIR/$n/handoff"
chown "$user:$user" "$RUN_DIR/$n/handoff"
chmod 0400 "$RUN_DIR/$n/handoff"
info "runner $n: registered as $name"
