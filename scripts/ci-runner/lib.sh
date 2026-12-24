# Shared by the Nest self-hosted CI runner scripts; sourced, never run.
# Never enable tracing (set -x) in these scripts: some of them handle a credential.
#
# Every job runs in a new runner container on the sysbox-runc runtime, started by
# root's nest-ci-runner@N.service and removed after the job. The container has its
# own Docker daemon inside; it gets no host socket and is not --privileged. Root on
# the host writes only root-owned paths (CONF_DIR, INSTALL_DIR, RUN_DIR); nothing a
# job can write is on the host.
# shellcheck shell=bash
# shellcheck disable=SC2034 # the settings below are for the scripts that source this

CONF_DIR=/etc/nest-ci-runner
CONF=$CONF_DIR/runner.conf
# Root-only. A curl config holding the fine-grained token's header.
credential_path=$CONF_DIR/credential
# Root-owned. The runner image every job's container starts from, by image ID.
image_path=$CONF_DIR/image
# Root-owned: the kit's scripts (bin/), and what each container mounts read-only
# (container/: its entrypoint, the job-started hook, the job gate and check).
INSTALL_DIR=/opt/nest-ci-runner
# Root-only: each runner's single-use registration and runner ID.
RUN_DIR=/run/nest-ci-runner
LABELS=self-hosted,linux,x64,nest-ci
IMAGE_REPOSITORY=nest-ci-runner

die() {
    echo "nest-ci-runner: $*" >&2
    exit 1
}

info() {
    echo "nest-ci-runner: $*"
}

load_config() {
    [ -r "$CONF" ] || die "missing $CONF (copy scripts/ci-runner/runner.conf.example)"
    # shellcheck source=runner.conf.example
    . "$CONF"
    [[ ${REPOSITORY:-} =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || die "REPOSITORY must be owner/name"
    [[ ${REPOSITORY_ID:-} =~ ^[1-9][0-9]*$ ]] || die "REPOSITORY_ID must be the repository's numeric ID"
    [[ ${RUNNER_GROUP:-} =~ ^[A-Za-z0-9._-]+$ ]] || die "set RUNNER_GROUP in $CONF"
    [[ ${RUNNER_COUNT:-} =~ ^[1-9]$ ]] || die "RUNNER_COUNT must be 1-9"
    [[ ${CPUS_PER_RUNNER:-} =~ ^[1-9][0-9]*$ ]] || die "CPUS_PER_RUNNER must be a positive number"
    [[ ${MEMORY_GB_PER_RUNNER:-} =~ ^[1-9][0-9]*$ ]] || die "MEMORY_GB_PER_RUNNER must be a positive number"
    [[ ${HOST_RESERVE_GB:-} =~ ^[1-9][0-9]*$ ]] || die "HOST_RESERVE_GB must be a positive number"
    [[ ${PIDS_PER_RUNNER:-} =~ ^[1-9][0-9]*$ ]] || die "PIDS_PER_RUNNER must be a positive number"
    [[ ${RUNNER_VERSION:-} =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "set RUNNER_VERSION in $CONF"
    [[ ${REGISTRY_MIRROR-} =~ ^(https://[A-Za-z0-9.-]+(:[0-9]+)?/?)?$ ]] \
        || die "REGISTRY_MIRROR must be empty or an https:// URL"
    ACCEPT_SECONDS=${ACCEPT_SECONDS:-60}
    [[ $ACCEPT_SECONDS =~ ^[1-9][0-9]{0,2}$ ]] || die "ACCEPT_SECONDS must be 1-999"
    # The runner's listener gives up on a worker that hasn't read its job within 30 s
    # (see run_runner): the hold ends well before that.
    HOLD_SECONDS=${HOLD_SECONDS:-20}
    # At most 23: a hung call can end a second past the bound (timeout --kill-after),
    # so the hold stays at about 24 s, below 25 s and the listener's 30 s.
    [[ $HOLD_SECONDS =~ ^([1-9]|1[0-9]|2[0-3])$ ]] || die "HOLD_SECONDS must be 1-23"
}

# check_capacity: the configured runners fit the host's CPUs and memory with
# HOST_RESERVE_GB to spare. Runners above RUNNER_COUNT never start (check_instance).
check_capacity() {
    local total_gb need_gb
    total_gb=$(($(awk '/^MemTotal:/ {print $2}' "${MEMINFO:-/proc/meminfo}") / 1024 / 1024))
    need_gb=$((RUNNER_COUNT * MEMORY_GB_PER_RUNNER + HOST_RESERVE_GB))
    [ "$need_gb" -le "$total_gb" ] \
        || die "RUNNER_COUNT x MEMORY_GB_PER_RUNNER + HOST_RESERVE_GB = ${need_gb}G exceeds this host's ${total_gb}G"
    [ "$((RUNNER_COUNT * CPUS_PER_RUNNER))" -le "$(nproc --all)" ] \
        || die "RUNNER_COUNT x CPUS_PER_RUNNER exceeds this host's $(nproc --all) CPUs"
}

valid_instance() {
    [[ ${1:-} =~ ^[1-9]$ ]] || die "runner number must be 1-9, got '${1:-}'"
}

# check_instance N: N is one of the configured runners, 1..RUNNER_COUNT. A unit left
# over from a larger pool refuses to start.
check_instance() {
    valid_instance "${1:-}"
    [ "$1" -le "$RUNNER_COUNT" ] || die "runner $1 is not configured (RUNNER_COUNT=$RUNNER_COUNT)"
}

# The names of runner N's container and of its Docker network.
container_name() {
    printf 'nest-ci-runner-%s\n' "$1"
}

network_name() {
    printf 'nest-ci-%s\n' "$1"
}

# runners_api: the organization the runners register in.
runners_api() {
    printf '/orgs/%s\n' "${REPOSITORY%%/*}"
}

# runner_group_id (root): the ID of RUNNER_GROUP, after checking that it is still
# limited to selected repositories. setup-runners.sh checks that the selection is
# REPOSITORY alone.
runner_group_id() {
    local group
    group=$(github_api GET "$(runners_api)/actions/runner-groups?per_page=100" \
        | jq -c --arg name "$RUNNER_GROUP" '[.runner_groups[] | select(.name == $name)] | first // empty') \
        || die "cannot read the organization's runner groups"
    [ -n "$group" ] || die "no runner group named $RUNNER_GROUP"
    jq -e '.visibility == "selected"' <<< "$group" >/dev/null \
        || die "runner group $RUNNER_GROUP must be limited to selected repositories"
    jq -r '.id' <<< "$group"
}

# root_dir DIR: DIR exists as a directory (not a link) owned by root that only root
# can write, or is created so.
root_dir() {
    local dir=$1 mode=${2:-0755}
    [ -L "$dir" ] && die "$dir is a symbolic link"
    if [ ! -d "$dir" ]; then
        install -d -o root -g root -m "$mode" "$dir"
    fi
    [ "$(stat -c %u "$dir")" = 0 ] || die "$dir is not owned by root"
    [ $((8#$(stat -c %a "$dir") & 8#022)) = 0 ] || die "$dir is writable by others than root"
}

# root_file PATH: a new root-only PATH, never an existing file or link that something
# else left there. Reads what to write from stdin.
root_file() {
    rm -f -- "$1"
    (
        umask 077
        set -o noclobber
        cat > "$1"
    )
}

# runner_image (root): the image ID every job's container starts from.
runner_image() {
    local image
    [ -f "$image_path" ] || die "no runner image yet (setup-runners.sh)"
    image=$(cat "$image_path")
    [[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || die "$image_path holds no image ID"
    printf '%s\n' "$image"
}

# bounded SECONDS COMMAND [ARG...]: COMMAND, in a process group of its own, killed
# with every process in it after SECONDS. Returns its status, or 124 when it took too
# long. Every Docker and pgrep call on a job's path goes through this, with
# COMMAND_SECONDS (10): a hung check is a failed check. Once the watchdog has marked
# the limit as passed, a command that ends with 137 in that same moment also returns
# 124: the limit has passed, and callers retry or fail closed.
bounded() (
    local limit=$1 pid watchdog status=0 fired
    shift
    # The watchdog writes to this pipe before it kills, so a timeout is known from that
    # mark alone, never from how the watchdog ended (#478): stopping it while it is
    # still exiting after its kill must not turn a timeout into the command's 137.
    # The pipe belongs to this call alone and leaves nothing on disk.
    exec {fired}<> <(:)
    # The shell's own job notices go nowhere; the command keeps its stderr.
    exec 3>&2 2>/dev/null
    set -m
    "$@" 2>&3 3>&- {fired}>&- &
    pid=$!
    { sleep "$limit"; echo fired >&"$fired"; kill -KILL -- "-$pid"; } >/dev/null 3>&- &
    watchdog=$!
    wait "$pid" || status=$?
    # The watchdog may have fired and exited already: under set -e that is no failure.
    kill -KILL -- "-$watchdog" || :
    wait "$watchdog" || :
    # A command that ended on its own before the limit keeps its status, 137 included.
    read -r -t 0 -u "$fired" || exit "$status"
    # Past the limit. The watchdog may have been stopped between its mark and its kill,
    # so kill the command's group here too: nothing in it outlives the limit, whatever
    # status the command ended with. An empty group is no error.
    kill -KILL -- "-$pid" || :
    [ "$status" != 137 ] || exit 124
    exit "$status"
)

# retire_runner N REASON (root): takes runner N out of service when Docker no longer
# answers for its container: marks it unusable, so it never registers again until an
# operator removes the mark, and deletes its registration.
retire_runner() {
    local n=$1 id=
    : >"$RUN_DIR/$n/unusable"
    info "runner $n: $2; marked unusable until $RUN_DIR/$n/unusable is removed"
    [ ! -f "$RUN_DIR/$n/runner-id" ] || id=$(cat "$RUN_DIR/$n/runner-id")
    [[ $id =~ ^[0-9]+$ ]] || return 0
    delete_registration "$n" "$id" || true
}

# How often, at most, a runner's start tries again to delete a registration of its
# own that GitHub did not delete (delete_registration), and how long it waits between
# two tries.
STALE_ATTEMPTS=5
STALE_RETRY_SECONDS=60

# delete_registration N ID (root): deletes runner registration ID, one that runner N
# made itself (prepare_runner wrote it to its runner-id). Returns 0 once GitHub no
# longer has it: deleted (204) or removed already (404). Otherwise logs GitHub's HTTP
# status and keeps ID in RUN_DIR/N/stale, so that a later start of the runner tries
# again (retry_stale_registrations), and returns 1.
delete_registration() {
    local n=$1 id=$2 code
    [[ $id =~ ^[1-9][0-9]*$ ]] || return 1
    code=$(github_status DELETE "$(runners_api)/actions/runners/$id")
    case $code in
    204 | 404) return 0 ;;
    rate-limited) info "runner $n: GitHub rate-limits the credential; deleting its registration $id later" ;;
    *) info "runner $n: GitHub did not delete its registration $id (HTTP status $code); trying again later" ;;
    esac
    [ -d "$RUN_DIR/$n/stale" ] || mkdir -m 0700 -- "$RUN_DIR/$n/stale" || true
    if [ ! -e "$RUN_DIR/$n/stale/$id" ] && ! printf '1\n' >"$RUN_DIR/$n/stale/$id"; then
        info "runner $n: could not keep registration $id to try again"
    fi
    return 1
}

# retry_stale_registrations N (root): tries again to delete runner N's registrations
# that GitHub did not delete (delete_registration), at most every STALE_RETRY_SECONDS
# and STALE_ATTEMPTS times in all; then gives up on one and says so. It only ever
# deletes the IDs runner N recorded there: never a runner this host didn't register.
retry_stale_registrations() {
    local n=$1 file id attempts code tried
    [ -d "$RUN_DIR/$n/stale" ] || return 0
    for file in "$RUN_DIR/$n/stale"/*; do
        [ -f "$file" ] || continue
        id=${file##*/}
        attempts=$(cat "$file" 2>/dev/null) || attempts=
        if ! [[ $id =~ ^[1-9][0-9]*$ && $attempts =~ ^[1-9][0-9]*$ ]]; then
            rm -f -- "$file"
            continue
        fi
        # Not again within STALE_RETRY_SECONDS of the last try.
        tried=$(stat -c %Y -- "$file") || continue
        [ $(($(date +%s) - tried)) -ge "$STALE_RETRY_SECONDS" ] || continue
        # No try while GitHub rate-limits the credential, and none counted.
        rate_limited_until >/dev/null && return 0
        code=$(github_status DELETE "$(runners_api)/actions/runners/$id")
        [ "$code" != rate-limited ] || return 0
        attempts=$((attempts + 1))
        case $code in
        204 | 404)
            info "runner $n: GitHub no longer has its registration $id (HTTP status $code)"
            rm -f -- "$file"
            ;;
        *)
            if [ "$attempts" -gt "$STALE_ATTEMPTS" ]; then
                info "runner $n: GitHub did not delete its registration $id (HTTP status $code) after $STALE_ATTEMPTS tries; giving up, remove it in the organization's runner settings"
                rm -f -- "$file"
            else
                info "runner $n: GitHub did not delete its registration $id (HTTP status $code); trying again later"
                printf '%s\n' "$attempts" >"$file" || rm -f -- "$file"
            fi
            ;;
        esac
    done
}

# kill_outside_docker N (root): kills runner N's container without asking dockerd:
# through its cgroup v2 (cgroup.kill), found from the container ID docker run wrote
# to its cidfile or as record_init recorded it, or else with SIGKILL to the container's init process recorded at
# its start, if that process is still in the container's cgroup. Returns 0 when it
# killed it, 1 when it could not, and 2 when it found neither to kill it with.
kill_outside_docker() {
    local n=$1 id='' pid='' cgroup found='' recorded='' cgroups
    [ ! -f "$RUN_DIR/$n/cid" ] || id=$(cat "$RUN_DIR/$n/cid")
    [[ $id =~ ^[0-9a-f]{64}$ ]] || return 2
    cgroups=("${CGROUP_ROOT:-/sys/fs/cgroup}/system.slice/docker-$id.scope"
        "${CGROUP_ROOT:-/sys/fs/cgroup}/docker/$id")
    # And the cgroup its init process was in (record_init), wherever that is.
    [ ! -f "$RUN_DIR/$n/init-cgroup" ] || recorded=$(cat "$RUN_DIR/$n/init-cgroup")
    if [[ $recorded =~ ^/[A-Za-z0-9._@:/-]+$ && $recorded != *..* ]]; then
        cgroups+=("${CGROUP_ROOT:-/sys/fs/cgroup}$recorded")
    fi
    for cgroup in "${cgroups[@]}"; do
        [ -e "$cgroup/cgroup.kill" ] || continue
        found=yes
        { echo 1 >"$cgroup/cgroup.kill"; } 2>/dev/null && return 0
    done
    [ ! -f "$RUN_DIR/$n/init-pid" ] || pid=$(cat "$RUN_DIR/$n/init-pid")
    if [[ $pid =~ ^[1-9][0-9]*$ ]] && grep -qF "$id" "/proc/$pid/cgroup" 2>/dev/null; then
        kill -KILL "$pid" 2>/dev/null && return 0
        return 1
    fi
    [ -n "$found" ] || return 2
    return 1
}

# cgroup_root_mounted (root): the cgroup v2 hierarchy at CGROUP_ROOT, which
# record_init's cgroup path is relative to, is mounted and readable.
cgroup_root_mounted() {
    local root=${CGROUP_ROOT:-/sys/fs/cgroup}
    [ "$(stat -f -c %T "$root" 2>/dev/null)" = cgroup2fs ] && [ -r "$root/cgroup.controllers" ]
}

# process_start PID: when process PID started (field 22 of /proc/PID/stat, in clock
# ticks since boot), which tells it from a later process given the same PID.
process_start() {
    local stat fields
    stat=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
    # The fields after the command name, which may hold spaces and parentheses.
    read -r -a fields <<<"${stat##*) }"
    [[ ${fields[19]:-} =~ ^[0-9]+$ ]] || return 1
    printf '%s\n' "${fields[19]}"
}

# init_cgroup PID: process PID's cgroup v2 path, when /proc gives exactly one (a
# single line, 0::PATH, below the root).
init_cgroup() {
    local cgroup
    cgroup=$(cat "/proc/$1/cgroup" 2>/dev/null) || return 1
    [[ $cgroup =~ ^0::(/[A-Za-z0-9._@:/-]+)$ ]] || return 1
    [[ ${BASH_REMATCH[1]} != *..* ]] || return 1
    printf '%s\n' "${BASH_REMATCH[1]}"
}

# record_file N NAME VALUE (root): VALUE in runner N's file NAME, written whole or
# not at all.
record_file() {
    printf '%s\n' "$3" >"$RUN_DIR/$1/$2.new" && mv -f -- "$RUN_DIR/$1/$2.new" "$RUN_DIR/$1/$2"
}

# init_recorded N: what record_init records for runner N, all of it, and valid.
init_recorded() {
    local pid='' start='' cgroup=''
    [ ! -f "$RUN_DIR/$1/init-pid" ] || pid=$(cat "$RUN_DIR/$1/init-pid" 2>/dev/null) || pid=
    [ ! -f "$RUN_DIR/$1/init-start" ] || start=$(cat "$RUN_DIR/$1/init-start" 2>/dev/null) || start=
    [ ! -f "$RUN_DIR/$1/init-cgroup" ] || cgroup=$(cat "$RUN_DIR/$1/init-cgroup" 2>/dev/null) \
        || cgroup=
    [[ $pid =~ ^[1-9][0-9]*$ && $start =~ ^[0-9]+$ ]] || return 1
    [[ $cgroup =~ ^/[A-Za-z0-9._@:/-]+$ && $cgroup != *..* ]]
}

# record_init N PID (root): records runner N's container's init process PID as the
# host sees it while the container runs, before root releases any job: its PID
# (init-pid), start time (init-start) and cgroup v2 path (init-cgroup), each written
# whole. Called again, it completes or corrects what an earlier call couldn't read or
# write; a record of another PID is replaced. Returns 0 once all three are recorded
# and valid (init_recorded), and 1 otherwise: root releases no job until then.
record_init() {
    local n=$1 pid=$2 recorded='' value
    [[ $pid =~ ^[1-9][0-9]*$ ]] || return 1
    [ ! -f "$RUN_DIR/$n/init-pid" ] || recorded=$(cat "$RUN_DIR/$n/init-pid" 2>/dev/null) \
        || recorded=
    if [ "$recorded" != "$pid" ]; then
        rm -f -- "$RUN_DIR/$n/init-start" "$RUN_DIR/$n/init-cgroup"
        record_file "$n" init-pid "$pid" || return 1
    fi
    recorded=
    [ ! -f "$RUN_DIR/$n/init-start" ] || recorded=$(cat "$RUN_DIR/$n/init-start" 2>/dev/null) \
        || recorded=
    if value=$(process_start "$pid") && [ "$value" != "$recorded" ]; then
        record_file "$n" init-start "$value" || return 1
    fi
    recorded=
    [ ! -f "$RUN_DIR/$n/init-cgroup" ] || recorded=$(cat "$RUN_DIR/$n/init-cgroup" 2>/dev/null) \
        || recorded=
    if value=$(init_cgroup "$pid") && [ "$value" != "$recorded" ]; then
        record_file "$n" init-cgroup "$value" || return 1
    fi
    init_recorded "$n"
}

# container_gone N (root): whether runner N's container is gone, decided from the
# host's evidence alone, as record_init recorded it while the container ran; never
# from what the Docker CLI says. Returns 0 when it is: the cgroup v2 hierarchy is
# still mounted and readable, the recorded cgroup is gone or holds no process (in it
# or below it), and the recorded init process is gone (no process with its PID, or
# one that started at another time). Returns 1 while the evidence shows it still
# there, and 2 when the evidence is missing or unreadable: unknown.
container_gone() {
    local pid='' start='' cgroup='' dir events now
    init_recorded "$1" || return 2
    pid=$(cat "$RUN_DIR/$1/init-pid") && start=$(cat "$RUN_DIR/$1/init-start") \
        && cgroup=$(cat "$RUN_DIR/$1/init-cgroup") || return 2
    cgroup_root_mounted || return 2
    dir=${CGROUP_ROOT:-/sys/fs/cgroup}$cgroup
    if [ -e "$dir" ]; then
        # "populated 0": no process in the cgroup or any cgroup below it.
        events=$(cat "$dir/cgroup.events" 2>/dev/null) || return 2
        grep -qx 'populated [01]' <<<"$events" || return 2
        grep -qx 'populated 0' <<<"$events" || return 1
    fi
    if [ -e "/proc/$pid" ]; then
        now=$(process_start "$pid") || {
            # Ended between the two reads, or unreadable.
            [ -e "/proc/$pid" ] || return 0
            return 2
        }
        [ "$now" != "$start" ] || return 1
    fi
}

# confirm_gone N (root): container_gone, asked again every 0.2 s while it answers
# "still there", for CONFIRM_SECONDS (10) at most. Returns as container_gone.
confirm_gone() {
    local until=$((SECONDS + ${CONFIRM_SECONDS:-10})) status
    while :; do
        status=0
        container_gone "$1" || status=$?
        if [ "$status" != 1 ] || [ "$SECONDS" -ge "$until" ]; then
            return "$status"
        fi
        sleep 0.2
    done
}

# settle_container N VERB STATUS OUTPUT (root): after docker VERB (kill or rm) of
# runner N's container, whatever Docker returned (STATUS, OUTPUT: logged, for
# diagnosis only), whether the container is gone. A container that was never
# started (no container ID recorded since the last stop_runner) needs no evidence.
# Otherwise the host's evidence decides (confirm_gone); if it doesn't confirm it,
# root kills the container outside Docker (kill_outside_docker) and checks again.
# Confirmed: returns 0, and the runner stays in service (a Docker record left with
# no process in it is removed by a later docker rm). Not confirmed, or evidence
# missing or unreadable: raises an ALERT, retires the runner and returns 1.
settle_container() {
    local n=$1 verb=$2 status=$3 output=$4 gone=0
    output=${output//[$'\n\r\t']/ }
    if [ "$status" != 0 ] || [ -n "$output" ]; then
        info "runner $n: docker $verb returned status $status: ${output:0:400}"
    fi
    [ -e "$RUN_DIR/$n/cid" ] || return 0
    confirm_gone "$n" || gone=$?
    [ "$gone" != 0 ] || return 0
    if [ "$gone" = 1 ]; then
        info "runner $n: its container still runs after docker $verb; killing it outside Docker"
    else
        info "runner $n: no readable evidence that its container is gone; killing it outside Docker"
    fi
    kill_outside_docker "$n" || true
    if [ "$gone" = 1 ]; then
        gone=0
        confirm_gone "$n" || gone=$?
        if [ "$gone" = 0 ]; then
            info "runner $n: root killed its container outside Docker; the host confirms it gone"
            return 0
        fi
    fi
    echo "nest-ci-runner: ALERT: runner $n: the host does not confirm its container gone" \
        "after docker $verb and a kill outside Docker; it may still run" >&2
    retire_runner "$n" "its container is not confirmed gone"
    return 1
}

# destroy_container N (root): kills runner N's container. A Docker that doesn't
# answer in time is asked once more; settle_container then decides from the host's
# evidence. Returns 1 when it retired the runner.
destroy_container() {
    local n=$1 status output
    for _ in 1 2; do
        status=0
        output=$(bounded "${COMMAND_SECONDS:-10}" docker kill --signal KILL "$(container_name "$n")" \
            2>&1 >/dev/null) || status=$?
        [ "$status" = 124 ] || break
    done
    settle_container "$n" kill "$status" "$output"
}

# How long restart_idle_runner waits for the kernel to report a container frozen.
FREEZE_SECONDS=5

# restart_idle_runner N (root): after an update (setup-runners.sh), runner N's
# container still runs root's code from before it. Ends that container if it has no
# job, so the unit starts the runner again on the new code; never one with a job,
# which takes the new code at its next start. A job can come at any moment, so root
# freezes the whole container first (its cgroup's cgroup.freeze) and waits until the
# kernel reports it frozen (cgroup.events), FREEZE_SECONDS at most: then no process
# in it runs, not the listener, nor a child it forked for a job that hasn't become
# Runner.Worker yet. Only then does root look, and it ends the container only if
# it is still the same container (its init process's PID and start time), with no
# worker, exactly one listener, and no child of that listener. Anything else, or
# no confirmation, thaws the container and leaves the runner running, as the output
# says.
restart_idle_runner() {
    local n=$1 name container_pid='' worker='' status=0 start cgroup listener children
    local left="left running on the previous code" waited=0
    name=$(container_name "$n")
    if [ -e "$RUN_DIR/$n/held" ] || [ -e "$RUN_DIR/$n/accepted" ]; then
        info "runner $n: has a job; left running, on the new code from its next start"
        return 0
    fi
    find_worker "$name" || status=$?
    if [ "$status" = 0 ]; then
        info "runner $n: has a job; left running, on the new code from its next start"
        return 0
    elif [ "$status" = 1 ] && [ -z "$container_pid" ]; then
        info "runner $n: no container yet; it starts on the new code"
        return 0
    fi
    start=$(process_start "$container_pid" 2>/dev/null) || start=''
    cgroup=$(init_cgroup "$container_pid" 2>/dev/null) || cgroup=''
    cgroup=${CGROUP_ROOT:-/sys/fs/cgroup}$cgroup
    if [ "$status" != 1 ] || [ -z "$start" ] || [ "$cgroup" = "${CGROUP_ROOT:-/sys/fs/cgroup}" ] \
        || [ ! -f "$cgroup/cgroup.freeze" ] || [ ! -f "$cgroup/cgroup.events" ]; then
        info "runner $n: cannot tell whether it has a job; $left"
        return 0
    fi
    if ! { echo 1 >"$cgroup/cgroup.freeze"; } 2>/dev/null; then
        info "runner $n: cannot tell whether it has a job (it could not be frozen); $left"
        return 0
    fi
    until grep -qx 'frozen 1' "$cgroup/cgroup.events" 2>/dev/null; do
        if [ "$waited" -ge $((FREEZE_SECONDS * 10)) ]; then
            { echo 0 >"$cgroup/cgroup.freeze"; } 2>/dev/null || true
            info "runner $n: cannot tell whether it has a job (not frozen within $FREEZE_SECONDS s); $left"
            return 0
        fi
        sleep 0.1
        waited=$((waited + 1))
    done
    # Frozen: what root sees now can't change until it thaws or ends the container.
    status=0
    find_worker "$name" || status=$?
    listener=$(bounded "${COMMAND_SECONDS:-10}" \
        pgrep --ns "$container_pid" --nslist pid -x Runner.Listener 2>/dev/null) || listener=''
    # A child of the listener: a job's worker on its way. Only a clean no-match (1,
    # with no output at all) is none; anything else counts as one.
    children=x
    if [[ $listener =~ ^[1-9][0-9]*$ ]]; then
        local found='' code=0
        found=$(bounded "${COMMAND_SECONDS:-10}" \
            pgrep --ns "$container_pid" --nslist pid -P "$listener" 2>&1) || code=$?
        [ "$code" != 1 ] || [ -n "$found" ] || children=''
    fi
    # And still the same container: its init process, not a later one with its PID.
    [ "$(process_start "$container_pid" 2>/dev/null)" = "$start" ] || status=2
    if [ "$status" = 1 ] && [ -z "$children" ] && destroy_container "$n"; then
        info "runner $n: had no job; ended its container, so it starts again on the new code"
        return 0
    fi
    { echo 0 >"$cgroup/cgroup.freeze"; } 2>/dev/null || true
    if [ "$status" = 0 ]; then
        info "runner $n: has a job; left running, on the new code from its next start"
    elif [ "$status" = 1 ] && [ -z "$children" ]; then
        info "runner $n: had no job, but its container did not end; $left"
    else
        info "runner $n: cannot tell whether it has a job; $left"
    fi
}

# remove_container N (root): runner N's container, if any, with the Docker daemon
# inside it and everything that daemon stored. A Docker that doesn't answer in time
# is asked once more; settle_container then decides from the host's evidence, so
# a container started since the last stop_runner counts as removed only once the
# host shows it gone. With none started, a Docker that never answers still retires
# the runner. Returns 1 when it retired it.
remove_container() {
    local n=$1 status output
    for _ in 1 2; do
        status=0
        output=$(bounded "${COMMAND_SECONDS:-10}" docker rm --force --volumes "$(container_name "$n")" \
            2>&1 >/dev/null) || status=$?
        [ "$status" = 124 ] || break
    done
    if [ ! -e "$RUN_DIR/$n/cid" ] && [ "$status" = 124 ]; then
        retire_runner "$n" "Docker did not remove its container"
        return 1
    fi
    settle_container "$n" rm "$status" "$output"
}

# prepare_runner N (root): what runner N's next container needs: no leftover
# container, and a new single-use registration for one job.
prepare_runner() {
    local n=$1 dir group name request response
    dir=$RUN_DIR/$n
    check_capacity
    root_dir "$RUN_DIR" 0700
    root_dir "$dir" 0700
    # GitHub's answers the lookups keep for its ETags (github_call), for an hour; in
    # the root-only RUN_DIR, which nothing else can plant a link in.
    [ -d "$RUN_DIR/api-cache" ] || mkdir -m 0700 -- "$RUN_DIR/api-cache" || true
    find "$RUN_DIR/api-cache" -maxdepth 1 -type f -mmin +60 -delete 2>/dev/null || true
    retry_stale_registrations "$n"
    [ ! -e "$dir/unusable" ] \
        || die "runner $n: marked unusable (see its journal); remove $dir/unusable to use it again"
    remove_container "$n" || die "runner $n: Docker did not remove its last container"
    rm -f -- "$dir/env" "$dir/runner-id" "$dir/runner-name" "$dir/verdict" "$dir/accepted" "$dir/held" \
        "$dir/cid" "$dir"/init-pid* "$dir"/init-start* "$dir"/init-cgroup*
    # The job check's signal to root (run_runner): the one host file a container
    # gets to write. Root-owned, writable but not readable by others; nobody else on
    # the host can reach it through the root-only directory, and a write only gets
    # the writer's own container killed.
    mkfifo -m 0602 "$dir/verdict"
    docker network inspect "$(network_name "$n")" >/dev/null 2>&1 \
        || die "runner $n: no Docker network $(network_name "$n") (setup-runners.sh)"
    runner_image >/dev/null

    wait_for_rate_limit "$n"
    group=$(runner_group_id) || {
        wait_for_rate_limit "$n"
        exit 1
    }
    name="nest-ci-$n-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
    request=$(jq -cn --arg name "$name" --argjson group "$group" --arg labels "$LABELS" \
        '{name: $name, runner_group_id: $group, labels: ($labels | split(",")), work_folder: "_work"}')
    response=$(mktemp "$dir/.response.XXXXXX")
    if ! github_api POST "$(runners_api)/actions/runners/generate-jitconfig" "$request" \
        | root_file "$response"; then
        rm -f -- "$response"
        wait_for_rate_limit "$n"
        # Wait before systemd starts the runner again, instead of asking GitHub
        # every few seconds with a token it refuses.
        sleep "${REFUSED_RETRY_SECONDS:-60}"
        die "runner $n: GitHub refused the registration (see the token's permissions and expiry)"
    fi
    jq -r '.runner.id' "$response" | root_file "$dir/runner-id"
    printf '%s\n' "$name" | root_file "$dir/runner-name"
    # Read by docker run (--env-file), never put on a command line. The ACCEPT token
    # is new for every job: only this container's root learns it (entrypoint.sh), and
    # run_runner takes no ACCEPT without it.
    {
        jq -r '"ACTIONS_RUNNER_INPUT_JITCONFIG=" + .encoded_jit_config' "$response"
        printf 'NEST_CI_ACCEPT_TOKEN=%s\n' "$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
    } | root_file "$dir/env"
    rm -f -- "$response"
    info "runner $n: registered as $name"
}

# wait_for_rate_limit N (root): while GitHub rate-limits the host's credential
# (rate_limited_until), runner N doesn't register: it waits, RATE_LIMIT_WAIT_SECONDS
# (60) at most, within systemd's start timeout, and stops, to be started again; no
# call to GitHub until the limit ends. Returns at once when there is no limit.
wait_for_rate_limit() {
    local until left
    until=$(rate_limited_until) || return 0
    left=$((until - $(date +%s)))
    [ "$left" -le "${RATE_LIMIT_WAIT_SECONDS:-60}" ] || left=${RATE_LIMIT_WAIT_SECONDS:-60}
    [ "$left" -le 0 ] || sleep "$left"
    die "runner $1: GitHub rate-limits the credential until $(date -u -d "@$until" +%H:%M:%SZ); registering after that"
}

# container_args N (root): into the array `args`, the docker run arguments of runner
# N's container. sysbox-runc gives it its own user namespace, so its root is an
# unprivileged user on the host, and lets it run a Docker daemon without
# --privileged or the host's socket.
container_args() {
    local n=$1 first last
    first=$(((n - 1) * CPUS_PER_RUNNER))
    last=$((n * CPUS_PER_RUNNER - 1))
    args=(
        --rm --init
        --name "$(container_name "$n")"
        --cidfile "$RUN_DIR/$n/cid"
        --hostname "$(container_name "$n")"
        --runtime sysbox-runc
        --network "$(network_name "$n")"
        --cpuset-cpus "$first-$last"
        --memory "${MEMORY_GB_PER_RUNNER}g" --memory-swap "${MEMORY_GB_PER_RUNNER}g"
        --pids-limit "$PIDS_PER_RUNNER"
        --label "org.cerulean-works.nest-ci.runner=$n"
        --mount "type=bind,source=$INSTALL_DIR/container,target=/opt/nest-ci,readonly"
        --mount "type=bind,source=$RUN_DIR/$n/verdict,target=/opt/nest-ci-verdict"
        --env-file "$RUN_DIR/$n/env"
        --env "NEST_CI_REGISTRY_MIRROR=${REGISTRY_MIRROR-}"
        --stop-signal SIGINT --stop-timeout 30
        --entrypoint /opt/nest-ci/entrypoint.sh
        "$(runner_image)"
    )
}

# find_worker NAME (root): the host PIDs of the Runner.Worker process, which the
# runner starts for a job, in container NAME, into `worker`. Found by root from the
# host's view of the container's processes, not from anything the job says. Returns
# 0 when found, 1 while there is none (Docker lists no container NAME yet, or reports
# it not running yet), and 2 when root cannot tell (any failed or unparsable lookup),
# which run_runner treats as a reason to kill. The container's
# first process is looked up once (container_pid), then only its PID namespace is
# searched.
find_worker() {
    local status=0
    worker=
    if ! [[ ${container_pid:-} =~ ^[1-9][0-9]*$ ]]; then
        container_pid=$(bounded "${COMMAND_SECONDS:-10}" \
            docker container ls --all --quiet --filter "name=^$1\$") || return 2
        [ -n "$container_pid" ] || return 1
        container_pid=$(bounded "${COMMAND_SECONDS:-10}" \
            docker inspect --format '{{.State.Pid}}' "$1") || return 2
        [[ $container_pid =~ ^[0-9]+$ ]] || return 2
        if [ "$container_pid" = 0 ]; then
            container_pid=
            return 1
        fi
    fi
    # pgrep finds nothing, rather than failing, in a namespace that is gone. (A
    # procfs link: the kernel answers it, nothing that can hang.)
    readlink "/proc/$container_pid/ns/pid" >/dev/null 2>&1 || return 2
    # With its diagnostics: only a clean no-match (1, with no output at all) is none.
    worker=$(bounded "${COMMAND_SECONDS:-10}" \
        pgrep --ns "$container_pid" --nslist pid -x Runner.Worker 2>&1) || status=$?
    [ "$status" -le 1 ] || return 2
    if [ "$status" = 1 ]; then
        [ -z "$worker" ] || return 2
        return 1
    fi
    worker=${worker//$'\n'/ }
    [[ $worker =~ ^[1-9][0-9]*(\ [1-9][0-9]*)*$ ]] || return 2
}

# How many of one lookup's calls to GitHub run at once (github_job).
LOOKUP_CONCURRENCY=8
# Seconds between one lookup's start and the next while root holds a job's worker:
# the first, the second, ..., then the last again (run_runner): at 0, 2, 6 and 14 s,
# so at most 4 lookups for a job held HOLD_SECONDS (20).
ASK_DELAYS="2 4 8"
# A page of GitHub's lists, and how many pages of one list a lookup reads at most.
LOOKUP_PER_PAGE=100
LOOKUP_PAGES=5
# The page of the newest runs (github_job_in): it only covers runs that have just
# moved between statuses, and a page of 100 is about 1.5 MB, the slowest call of a
# lookup (#478). It is read alone, so a full page is no reason to read on.
NEWEST_PER_PAGE=30
# Every status GitHub lists a run under before it completes. While any job of a run
# is still queued, GitHub lists the whole run as queued, even with other jobs in
# progress (#478).
RUN_STATUSES="in_progress queued waiting pending requested"

# The checks of one entry of GitHub's lists, in jq: each names the first check an
# entry fails, or is null for an entry in the form expected. Each field the decision
# reads is there, of its type; null only where GitHub documents it (head_branch, as
# for a detached head; head_repository, for a fork since deleted; a job's runner_id
# and runner_name, before a runner takes it), and a run without its head repository
# is never trusted. A job in progress has its runner, ID and name: one without, or
# with only one of them, may be the runner's own job, so the lookup is no answer yet.
LOOKUP_CHECKS='
def repo: type == "object" and (.id | type) == "number"
    and (.full_name | type) == "string" and (.fork | type) == "boolean";
def run_problem:
    if type != "object" then "a run that is not an object"
    elif (.id | type) != "number" then "a run without a numeric id"
    elif (.status | type) != "string" then "a run without a status"
    elif (.event | type) != "string" then "a run without an event"
    elif (.head_sha | type) != "string" then "a run without a head_sha"
    elif (has("head_branch") and ((.head_branch | type) | IN("string", "null"))) | not
        then "a run without a head_branch"
    elif (.repository | repo) | not then "a run without its repository"
    elif (has("head_repository") and (.head_repository == null or (.head_repository | repo)))
        | not then "a run without its head_repository"
    else null end;
def job_problem:
    if type != "object" then "a job that is not an object"
    elif (.id | type) != "number" then "a job without a numeric id"
    elif (.run_id | type) != "number" then "a job without a numeric run_id"
    elif (.status | type) != "string" then "a job without a status"
    elif (has("runner_id") and ((.runner_id | type) | IN("number", "null"))) | not
        then "a job without a runner_id"
    elif (has("runner_name") and ((.runner_name | type) | IN("string", "null"))) | not
        then "a job without a runner_name"
    elif .status == "in_progress" and ((.runner_id | type) != "number" or .runner_id <= 0
            or (.runner_name | type) != "string" or .runner_name == "")
        then "a job in progress without its runner"
    else null end;
'

# github_list DIR NAME PATH KEY KIND LABEL [PAGES [PER_PAGE]] (root): every entry of
# GitHub's list at PATH (KEY: its array; KIND: run or job, whose checks each entry
# passes; LABEL: the list's name in the log; PAGES: 1 to read the first page alone, as
# a list that need not be whole; PER_PAGE: its page size, LOOKUP_PER_PAGE by
# default), read page by
# page, into DIR/NAME as one array, with DIR/NAME.ok beside it once complete. A page
# with fewer entries than LOOKUP_PER_PAGE ends the list, whatever its total_count
# says: GitHub's count can lag behind its list (#478). A full page needs the next
# one, up to LOOKUP_PAGES of them. Otherwise DIR/NAME.why holds the status for
# github_job (3 for a failed call, 4 for an answer not in the form expected or not
# complete, 5 for a rate-limited one) and which list and check it was, never the
# data. DIR/NAME.calls gets each call's outcomes (github_call's api_log), a line a
# page.
github_list() {
    local dir=$1 name=$2 path=$3 key=$4 kind=$5 label=$6 pages=${7:-$LOOKUP_PAGES} page=1
    local per=${8:-$LOOKUP_PER_PAGE} answer check status
    : >"$dir/$name.pages"
    : >"$dir/$name.calls"
    while :; do
        status=0
        answer=$(api_log=$dir/$name.calls github_api GET "$path&per_page=$per&page=$page") \
            || status=$?
        echo >>"$dir/$name.calls"
        if [ "$status" = 75 ]; then
            echo "5 $label, page $page: GitHub rate-limits the credential" >"$dir/$name.why"
            return
        elif [ "$status" = 28 ]; then
            echo "3 $label, page $page: no answer in time" >"$dir/$name.why"
            return
        elif [ "$status" != 0 ]; then
            echo "3 $label, page $page: the call failed" >"$dir/$name.why"
            return
        fi
        check=$(jq -r --arg key "$key" --argjson per "$per" --arg kind "$kind" \
            "$LOOKUP_CHECKS"'
            if type != "object" then "not an object"
            elif (.[$key] | type) != "array" then "no list of \($key)"
            elif (.total_count | type) != "number" then "no total_count"
            elif (.[$key] | length) > $per then "more entries than a page holds"
            else (first(.[$key][] | if $kind == "run" then run_problem else job_problem end
                        | select(. != null)) // null) as $problem
                | if $problem != null then $problem
                  elif (.[$key] | length) == $per then "full"
                  else "short" end
            end' <<<"$answer" 2>/dev/null) || check="not JSON"
        case $check in
        full | short) ;;
        *)
            echo "4 $label, page $page: ${check//$'\n'/ }" >"$dir/$name.why"
            return
            ;;
        esac
        jq -c --arg key "$key" '.[$key]' <<<"$answer" >>"$dir/$name.pages" || {
            echo "3 $label, page $page: could not keep the page" >"$dir/$name.why"
            return
        }
        [ "$check" = full ] && [ "$pages" != 1 ] || break
        if [ "$page" -ge "$pages" ]; then
            echo "4 $label: more than $LOOKUP_PAGES full pages" >"$dir/$name.why"
            return
        fi
        page=$((page + 1))
    done
    # A list that moved on between two pages may give an entry twice: once, if both
    # copies are the same. (Runs are merged across lists in github_job_in.)
    if ! jq -cs --arg kind "$kind" '(length > 1) as $pages | add
        | if $kind == "job" and $pages then group_by(.id)
            | if all(.[]; . as $copies | all($copies[]; . == $copies[0])) then map(.[0])
              else "twice" end
          else . end' "$dir/$name.pages" >"$dir/$name"; then
        echo "3 $label: could not join its pages" >"$dir/$name.why"
    elif [ "$(cat "$dir/$name")" = '"twice"' ]; then
        echo "4 $label: a job listed twice, unlike itself" >"$dir/$name.why"
    else
        : >"$dir/$name.ok"
    fi
}

# lookup_failed DIR NAME: the status and reason github_list left for list NAME into
# lookup_why, and returns that status (3 when it left none).
lookup_failed() {
    local why=''
    [ ! -f "$1/$2.why" ] || why=$(cat "$1/$2.why")
    [[ $why =~ ^[345]\  ]] || why="3 $2: no answer"
    lookup_why=${why#? }
    [ "${why%% *}" != 5 ] || rate_limit_why
    return "${why%% *}"
}

# rate_limit_why: into lookup_until, when GitHub's rate limit on the host ends (0 if
# unknown), and that time into lookup_why.
rate_limit_why() {
    lookup_until=$(rate_limited_until) || lookup_until=0
    if [ "$lookup_until" != 0 ]; then
        lookup_why="${lookup_why:-GitHub rate-limits the credential}, until $(date -u -d "@$lookup_until" +%H:%M:%SZ)"
    fi
}

# github_job RUNNER_ID RUNNER_NAME (root): root's own decision on the job the runner
# runs, from GitHub's record alone, independent of anything in the container. It
# finds the one in-progress job, of all REPOSITORY's runs not yet completed, that runs
# on this runner (by ID and name), and accepts it only if its run is all of:
#   - not completed (any of RUN_STATUSES: a run is listed as queued while any of its
#     jobs waits for a runner, even with the runner's job in progress);
#   - in REPOSITORY, by ID and name;
#   - from REPOSITORY itself, by ID and name, and not from a fork. A fork's run
#     (or one waiting for an approval) is never accepted;
#   - a push to dev, main or release, a pull request or a manual run. With the head
#     in REPOSITORY, the pull request's branch and the push or run come from someone
#     with write access to it;
#   - for a push, of a commit on that branch: the run's record names a push to a tag
#     the same way as one to the branch, so the run's head must be the branch's tip
#     at GitHub, or behind it (the compare API).
# The runs of every status are listed at once, with the newest runs of any status
# (GitHub's lists by status can leave out a run that is moving between statuses),
# and merged by run ID, since a run can change status between the calls; then the
# runs' jobs are read concurrently,
# LOOKUP_CONCURRENCY at a time. So a lookup takes a few round trips however many runs
# are active. Nothing is kept from one lookup to the next: GitHub may list a run's
# new job after its other jobs. Returns 0 for a trusted job, 1 for any other, 2 while
# GitHub lists no job on the runner, 3 when the lookup failed or is ambiguous (more
# than one job on the runner), and 4 when one of GitHub's lists came back malformed
# or not complete (github_list): inconclusive, so the caller asks again within its
# deadline, as for 2; and 5 while GitHub rate-limits the host's credential, without
# a call (rate_limited_until), lookup_until saying until when. For 3, 4 and 5,
# lookup_why says which list and which check, never the data. Every call ends by
# api_deadline, if set (see github_api). lookup_calls says, for each list, how each of
# its calls went (lookup_calls_in).
github_job() {
    local dir status=0
    lookup_why='' lookup_until=0 lookup_calls=''
    if rate_limited_until >/dev/null; then
        lookup_why="GitHub rate-limits the credential"
        rate_limit_why
        return 5
    fi
    dir=$(mktemp -d) || {
        lookup_why="no temporary directory"
        return 3
    }
    github_job_in "$dir" "$@" || status=$?
    lookup_calls=$(lookup_calls_in "$dir") || lookup_calls=''
    rm -rf -- "$dir"
    return "$status"
}

# lookup_calls_in DIR: one line for the log, for each list a lookup asked for in DIR,
# its tries: the HTTP status (200, or 304 for an answer GitHub says is unchanged),
# "timeout" or "dropped", joined by "+" when it was asked again, and "/" between its
# pages. The run IDs and the data stay out.
lookup_calls_in() {
    local dir=$1 state file line='' jobs=''
    tries() { sed -e 's/ *$//' -e 's/ /+/g' -e 's/^$/none/' "$1" | paste -sd/ -; }
    for state in $RUN_STATUSES newest; do
        file=$dir/$state-runs.calls
        [ -s "$file" ] && line+="${line:+, }$state $(tries "$file")"
    done
    for file in "$dir"/jobs-*.calls; do
        [ -s "$file" ] && jobs+=" $(tries "$file")"
    done
    [ -z "$jobs" ] || line+="${line:+, }jobs$jobs"
    [ ! -s "$dir/branch.calls" ] || line+="${line:+, }branch $(tries "$dir/branch.calls")"
    printf '%s\n' "${line:-no call}"
}

# github_job_in DIR RUNNER_ID RUNNER_NAME: github_job, with GitHub's lists read into
# DIR.
github_job_in() {
    local dir=$1 id=$2 name=$3 runs list run count found='' push='' pids=() pid state
    for state in $RUN_STATUSES; do
        github_list "$dir" "$state-runs" "/repos/$REPOSITORY/actions/runs?status=$state" \
            workflow_runs run "the $state runs" </dev/null &
        pids+=("$!")
    done
    # And the newest runs of any status, one page of NEWEST_PER_PAGE: GitHub's lists
    # by status leave a run out for seconds while it moves between queued and in
    # progress (up to 17 s seen live, #478), and this one kept it. Not a whole list;
    # the lists by status are, for older runs.
    github_list "$dir" newest-runs "/repos/$REPOSITORY/actions/runs?exclude_pull_requests=true" \
        workflow_runs run "the newest runs" 1 "$NEWEST_PER_PAGE" </dev/null &
    pids+=("$!")
    for pid in "${pids[@]}"; do
        wait "$pid" || true
    done
    # A rate-limited list first: it says the most about what to do next.
    for state in $RUN_STATUSES newest; do
        grep -qs '^5 ' "$dir/$state-runs.why" && { lookup_failed "$dir" "$state-runs" || return; }
    done
    for state in $RUN_STATUSES newest; do
        [ -e "$dir/$state-runs.ok" ] || lookup_failed "$dir" "$state-runs" || return
    done
    # One entry a run not completed. The same run listed twice, as it moved on, must
    # be the same run in all the decision reads, in every copy, completed ones
    # included (a completed copy unlike the others keeps the run, so the check
    # below fails); every status it was listed with, completed aside, must be one of
    # RUN_STATUSES.
    # shellcheck disable=SC2046,SC2086 # one file a list
    runs=$(cd "$dir" && jq -cs --arg statuses "$RUN_STATUSES" '
        def repo: if . == null then null else {id, full_name, fork} end;
        def identity: {event, head_branch, head_sha, repository: (.repository | repo),
            head_repository: (.head_repository | repo)};
        ($statuses | split(" ")) as $active
        | add | group_by(.id)
        | map(. as $all | ($all | map(select(.status != "completed"))) as $copies
            | all($all[]; identity == ($all[0] | identity)) as $agrees
            | select(($copies | length) > 0 or ($agrees | not))
            | ($copies[0] // $all[0])
            | .nest_agrees = $agrees
            | .nest_active = all($copies[]; .status | IN($active[])))' \
        $(printf '%s-runs ' $RUN_STATUSES newest)) || {
        lookup_why="the runs: could not merge the lists"
        return 3
    }
    if ! jq -e 'all(.[]; .nest_agrees)' <<<"$runs" >/dev/null 2>&1; then
        lookup_why="the runs: a run listed twice, unlike itself"
        return 4
    fi
    list=$(jq -r '.[].id' <<<"$runs") || return 3
    for run in $list; do
        [[ $run =~ ^[0-9]+$ ]] || {
            lookup_why="the runs: a run ID that is not a number"
            return 3
        }
    done
    pids=()
    for run in $list; do
        if [ "${#pids[@]}" -ge "$LOOKUP_CONCURRENCY" ]; then
            wait "${pids[${#pids[@]} - LOOKUP_CONCURRENCY]}" || true
        fi
        github_list "$dir" "jobs-$run" "/repos/$REPOSITORY/actions/runs/$run/jobs?filter=latest" \
            jobs job "run $run's jobs" </dev/null &
        pids+=("$!")
    done
    for pid in "${pids[@]}"; do
        wait "$pid" || true
    done
    # Every run's whole job list, in the form expected: anything else is no answer,
    # never "no job in this run".
    for run in $list; do
        grep -qs '^5 ' "$dir/jobs-$run.why" && { lookup_failed "$dir" "jobs-$run" || return; }
    done
    for run in $list; do
        [ -e "$dir/jobs-$run.ok" ] || lookup_failed "$dir" "jobs-$run" || return
    done
    for run in $list; do
        count=$(jq --argjson id "$id" '[.[] | select(.runner_id == $id)] | length' \
            "$dir/jobs-$run" 2>/dev/null) || return 3
        [ "$count" = 0 ] && continue
        if [ "$count" != 1 ] || [ -n "$found" ]; then
            lookup_why="more than one job on the runner"
            return 3
        fi
        found=$run
        jq -e --argjson id "$id" --arg name "$name" --argjson run "$run" '
            .[] | select(.runner_id == $id)
            | .runner_name == $name and .run_id == $run and .status == "in_progress"' \
            "$dir/jobs-$run" >/dev/null 2>&1 || return 1
        jq -e --argjson repo "$REPOSITORY_ID" --arg full "$REPOSITORY" --argjson run "$run" '
            .[] | select(.id == $run)
            | .nest_active
              and .repository.id == $repo and .repository.full_name == $full
              and .head_repository.id == $repo and .head_repository.full_name == $full
              and .head_repository.fork == false
              and ((.event == "push" and (.head_branch | IN("dev", "main", "release")))
                   or .event == "pull_request" or .event == "workflow_dispatch")' \
            <<<"$runs" >/dev/null 2>&1 || return 1
        push=$(jq -r --argjson run "$run" '.[] | select(.id == $run)
            | if .event == "push" then .head_branch + " " + .head_sha else "" end' <<<"$runs") \
            || return 3
    done
    [ -n "$found" ] || return 2
    # shellcheck disable=SC2086 # the branch and the commit
    [ -z "$push" ] || api_log=$dir/branch.calls github_on_branch $push || {
        local status=$?
        if [ "$status" = 3 ] && rate_limited_until >/dev/null; then
            lookup_why="the push's branch: GitHub rate-limits the credential"
            rate_limit_why
            return 5
        fi
        [ "$status" != 3 ] || lookup_why="the push's branch: the call failed"
        return "$status"
    }
}

# github_on_branch BRANCH SHA (root): whether the commit SHA is BRANCH's tip at GitHub
# or behind it. Returns 0 if so, 1 if not, 3 when the lookup failed.
github_on_branch() {
    local branch=$1 sha=$2 tip status
    [[ $branch =~ ^(dev|main|release)$ ]] && [[ $sha =~ ^[0-9a-f]{40}$ ]] || return 1
    tip=$(github_api GET "/repos/$REPOSITORY/branches/$branch" | jq -er '.commit.sha') \
        || return 3
    [ -z "${api_log:-}" ] || echo >>"$api_log"
    [[ $tip =~ ^[0-9a-f]{40}$ ]] || return 3
    status=$(github_api GET "/repos/$REPOSITORY/compare/$tip...$sha" | jq -er '.status') \
        || return 3
    [ -z "${api_log:-}" ] || echo >>"$api_log"
    case $status in
    identical | behind) return 0 ;;
    ahead | diverged) return 1 ;;
    *) return 3 ;;
    esac
}

# run_runner N (root): runs runner N's container for one job, and destroys it unless
# the job is accepted. Root decides on its own, from the job's start, which it sees
# itself (find_worker):
#   1. It holds the runner's worker (SIGSTOP) the moment it sees it, while the
#      runner is still setting up the job: before the job-started hook, so before
#      any step.
#   2. It releases the worker (SIGCONT) only on its own complete decision from
#      GitHub's record of the job (github_job), within HOLD_SECONDS (20). A job
#      GitHub doesn't record as trusted, or a lookup that fails or is ambiguous, kills
#      the container at once, whatever the container says. So no job root hasn't
#      vetted runs a step, even if its hook dies after the release. The bound stays
#      below 30 s: the runner's listener (actions/runner, JobDispatcher) waits that
#      long by default (GITHUB_ACTIONS_RUNNER_CHANNEL_TIMEOUT) for the worker to read
#      its job; a worker held before it read it is then killed, the job left in
#      progress at GitHub with no runner, and the listener exits (#478).
#   3. The worker then runs the job-started hook, whose gate (job-gate.sh) stops it
#      again and sends ACCEPT with this job's token. Root resumes the worker, so the
#      job's steps start, only for that ACCEPT as the first message from the
#      container, within ACCEPT_SECONDS of the release. Anything else, before or
#      after it (a refusal, a wrong or replayed token, a second message), kills the
#      container; without it the container is killed at the bound.
# Not seeing the worker is no reason to wait for ever: when root cannot tell, or
# cannot see the container's processes at all, it kills the container. Messages come
# through the container's FIFO; root holds it open for reading and writing, so a
# writer that closes it without writing is no end of file, and the reader failing
# kills the container too. When an accepted job's worker ends, the container is
# destroyed within JOB_END_SECONDS (10) if the runner hasn't left by then. Returns the
# container's status, 0 for that, and non-zero after any other kill.
run_runner() {
    local n=$1 name fifo token runner_id runner_name pid watcher finished status stopping=
    name=$(container_name "$n")
    fifo=$RUN_DIR/$n/verdict
    if [ ! -p "$fifo" ] || [ -L "$fifo" ]; then die "runner $n: $fifo is not a FIFO"; fi
    token=$(sed -n 's/^NEST_CI_ACCEPT_TOKEN=//p' "$RUN_DIR/$n/env")
    [[ $token =~ ^[0-9a-f]{32}$ ]] || die "runner $n: no ACCEPT token"
    runner_id=$(cat "$RUN_DIR/$n/runner-id")
    [[ $runner_id =~ ^[0-9]+$ ]] || die "runner $n: no runner ID"
    runner_name=$(cat "$RUN_DIR/$n/runner-name")
    [[ $runner_name =~ ^nest-ci-[0-9]+-[0-9a-f]{8}$ ]] || die "runner $n: no runner name"
    container_args "$n"
    # Stopping the unit (SIGINT, the runner's graceful stop, which docker run passes
    # to the container) is not a lost signal.
    trap 'stopping=yes' INT TERM
    exec 3<> "$fifo"
    docker run "${args[@]}" 3<&- &
    pid=$!
    (
        trap 'exit 2' INT TERM
        local started='' trusted='' accepted='' released=0 asked=-9 since=$SECONDS
        local next_ask=0 asks=0 delays held_at took result
        local worker='' container_pid='' message reason bound=${HOLD_SECONDS:-20}
        local ended='' code=1 unrecorded='' partial=''
        while :; do
            # A timeout can fall inside a line: read has then taken its first bytes
            # from the FIFO and saved them in message; they start the next read.
            if read -r -t 0.1 -u 3 message; then
                message=$partial$message partial=''
                # The gate stopped the worker again before it sent this; root alone
                # resumes it, once, for the first ACCEPT of this job's token.
                if [ -n "$trusted" ] && [ -z "$accepted" ] && [ "$message" = "accept $token" ]; then
                    # shellcheck disable=SC2086 # one or more PIDs
                    if ! kill -CONT $worker; then
                        reason="could not resume the runner's worker"
                        break
                    fi
                    accepted=yes
                    : >"$RUN_DIR/$n/accepted"
                    info "runner $n: the job gate accepted the job; its steps start"
                    continue
                fi
                case $message in
                refuse) reason="the job gate refused the job" ;;
                *) reason="an unexpected message from the container" ;;
                esac
                break
            elif [ $? -le 128 ]; then
                reason="lost the job gate's channel"
                break
            else
                partial+=$message
            fi
            if [ -z "$started" ]; then
                status=0
                find_worker "$name" || status=$?
                # docker run read the registration when it created the container;
                # it stays in no file once the container exists.
                [ -z "$container_pid" ] || rm -f -- "$RUN_DIR/$n/env"
                # Its init process, for a kill without Docker (kill_outside_docker)
                # and to confirm one Docker failed (container_gone).
                # Recorded again before the release if anything is missing.
                [ -z "$container_pid" ] || record_init "$n" "$container_pid" || true
                if [ "$status" = 1 ]; then
                    if [ -n "$container_pid" ] || [ $((SECONDS - since)) -lt 120 ]; then
                        continue
                    fi
                    reason="cannot see the container's processes"
                    break
                elif [ "$status" != 0 ]; then
                    reason="cannot tell whether the job started"
                    break
                fi
                # shellcheck disable=SC2086 # one or more PIDs
                if ! kill -STOP $worker; then
                    reason="could not hold the runner's worker"
                    break
                fi
                started=$SECONDS
                held_at=$(date +%s)
                next_ask=$SECONDS
                # So the orchestrator can tell a container that ended during the hold.
                : >"$RUN_DIR/$n/held" || true
                info "runner $n: the job started; holding its worker until GitHub's record"
            fi
            if [ -z "$trusted" ]; then
                if [ "$SECONDS" -ge "$next_ask" ]; then
                    asked=$SECONDS
                    # Quickly at first, then less often (ASK_DELAYS), within the bound.
                    read -r -a delays <<<"$ASK_DELAYS"
                    next_ask=$((SECONDS + ${delays[asks]:-${delays[-1]}}))
                    asks=$((asks + 1))
                    status=0
                    took=$(date +%s%N)
                    api_cache=$RUN_DIR/api-cache api_deadline=$((started + bound)) \
                        github_job "$runner_id" "$runner_name" || status=$?
                    took=$((($(date +%s%N) - took) / 100000000))
                    # Every lookup in one line: its result, how long it took, and how
                    # each list's calls went (lookup_calls), never the data.
                    case $status in
                    0) result="a trusted event" ;;
                    1) result="a job the pool does not run" ;;
                    2) result="no job on the runner yet" ;;
                    4) result="GitHub's runs or jobs came back malformed or incomplete ($lookup_why)" ;;
                    5) result=$lookup_why ;;
                    *) result="GitHub's record could not be read, or is ambiguous ($lookup_why)" ;;
                    esac
                    info "runner $n: lookup $asks, $((took / 10)).$((took % 10)) s: $result; calls: ${lookup_calls:-none}"
                    # A record that came after the deadline releases nothing.
                    if [ $((SECONDS - started)) -ge "$bound" ]; then
                        reason="GitHub records no trusted event for the job within $bound s"
                        [ -z "$unrecorded" ] \
                            || reason="the host's record of its container is still incomplete after $bound s"
                        break
                    elif [ "$status" = 0 ] && ! record_init "$n" "$container_pid"; then
                        # Without it, root could not tell the container's end: no
                        # release, and GitHub is asked again within the deadline.
                        unrecorded=yes
                        info "runner $n: GitHub records a trusted event, but the host's record of its container is incomplete; holding the worker"
                    elif [ "$status" = 0 ] && [ $((SECONDS - started)) -ge "$bound" ]; then
                        # Recording took it past the deadline: right before the
                        # release, a late job is refused all the same.
                        reason="the host's record of its container was complete only after $bound s"
                        break
                    elif [ "$status" = 0 ]; then
                        # shellcheck disable=SC2086 # one or more PIDs
                        if ! kill -CONT $worker; then
                            reason="could not release the runner's worker"
                            break
                        fi
                        trusted=yes
                        released=$SECONDS
                        # The gate's bound from here on.
                        bound=${ACCEPT_SECONDS:-60}
                        rm -f -- "$RUN_DIR/$n/held"
                        info "runner $n: GitHub records a trusted event; releasing the worker"
                        continue
                    elif [ "$status" = 1 ]; then
                        reason="GitHub records a job the pool does not run"
                        break
                    elif [ "$status" = 4 ]; then
                        :
                    elif [ "$status" = 5 ]; then
                        # No call until the limit ends; past the bound, refused now.
                        if [ "$lookup_until" -le 0 ] \
                            || [ "$lookup_until" -ge $((held_at + bound)) ]; then
                            reason="$lookup_why, past the hold's $bound s"
                            break
                        fi
                        next_ask=$((SECONDS + lookup_until - $(date +%s)))
                    elif [ "$status" != 2 ]; then
                        reason="GitHub's record of the job could not be read, or is ambiguous ($lookup_why)"
                        break
                    fi
                fi
                [ $((SECONDS - started)) -ge "$bound" ] || continue
                reason="GitHub records no trusted event for the job within $bound s"
                [ -z "$unrecorded" ] \
                    || reason="the host's record of its container is still incomplete after $bound s"
                break
            fi
            if [ -n "$accepted" ]; then
                # The job ends with its worker. The runner then has only to leave,
                # which it gets JOB_END_SECONDS for, success or failure.
                if [ -z "$ended" ] && [ $((SECONDS - asked)) -ge 1 ]; then
                    asked=$SECONDS
                    status=0
                    find_worker "$name" || status=$?
                    # A namespace that is gone: the container's processes ended.
                    if [ "$status" = 0 ]; then
                        :
                    elif [ "$status" = 1 ] \
                        || ! readlink "/proc/$container_pid/ns/pid" >/dev/null 2>&1; then
                        ended=$SECONDS
                    else
                        reason="cannot tell whether the job still runs"
                        break
                    fi
                fi
                if [ -z "$ended" ] || [ $((SECONDS - ended)) -lt "${JOB_END_SECONDS:-10}" ]; then
                    continue
                fi
                reason="the job ended" code=0
                break
            fi
            [ $((SECONDS - released)) -ge "$bound" ] || continue
            reason="no ACCEPT within $bound s of releasing the worker"
            break
        done
        info "runner $n: $reason; killing the container"
        # For the job's end, the orchestrator kills it, so it knows why.
        [ "$code" = 0 ] || destroy_container "$n" || code=3
        exit "$code"
    ) &
    watcher=$!
    exec 3<&-
    while :; do
        finished='' status=0
        wait -n -p finished "$pid" "$watcher" || status=$?
        # Without a PID, a stop signal interrupted the wait.
        [ -z "${finished:-}" ] || break
    done
    # Docker kept the container of a job root killed: stop waiting on the client.
    if [ "$finished" = "$watcher" ] && [ "$status" = 3 ]; then
        kill -KILL "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
        return 1
    fi
    if [ "$finished" = "$pid" ]; then
        kill "$watcher" 2>/dev/null || true
        wait "$watcher" 2>/dev/null || true
        if [ -z "$stopping" ] && [ -e "$RUN_DIR/$n/held" ]; then
            info "runner $n: the container ended (docker run returned $status) while root held its worker; the job was not released"
        elif [ -z "$stopping" ] && [ ! -e "$RUN_DIR/$n/accepted" ]; then
            info "runner $n: the container ended (docker run returned $status) before root accepted a job"
        fi
        # A container that ended before root accepted its job is no success.
        [ -n "$stopping" ] || [ -e "$RUN_DIR/$n/accepted" ] || [ "$status" != 0 ] || status=1
        return "$status"
    fi
    # The job ended and the runner did not leave in time.
    if [ "$status" = 0 ] && [ -z "$stopping" ]; then
        if ! destroy_container "$n"; then
            kill -KILL "$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
            return 1
        fi
        wait "$pid" 2>/dev/null || true
        return 0
    fi
    # The watcher ended first: it killed the container of a job it did not accept, or
    # its channel is lost, which kills it here too, unless the unit is stopping.
    if [ -z "$stopping" ] && ! destroy_container "$n"; then
        kill -KILL "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
        return 1
    fi
    status=0
    wait "$pid" 2>/dev/null || status=$?
    if [ -n "$stopping" ]; then return "$status"; fi
    return 1
}

# stop_runner N (root): removes runner N's container and this run's registration,
# if GitHub still lists it, which it does when the runner stopped before taking a
# job.
stop_runner() {
    local n=$1 dir id=
    dir=$RUN_DIR/$n
    # A Docker that doesn't answer retires the runner, which deletes its registration.
    remove_container "$n" || true
    rm -f -- "$dir/env" "$dir/verdict" "$dir/accepted" "$dir/held" "$dir/cid" "$dir"/init-pid* \
        "$dir"/init-start* "$dir"/init-cgroup*
    [ ! -f "$dir/runner-id" ] || id=$(cat "$dir/runner-id")
    rm -f -- "$dir/runner-id" "$dir/runner-name"
    [[ $id =~ ^[0-9]+$ ]] || return 0
    delete_registration "$n" "$id" || true
}

# github_api METHOD PATH [JSON]: the GitHub REST API, authenticated by the root-only
# curl config, so the token is never on a command line or in the environment. Prints
# GitHub's answer and returns 0 for a 2xx status; returns 22 for any other status, 75
# while GitHub rate-limits the host (rate_limited_until), and 28 when there was no
# answer by the deadline. With api_deadline set (a value of $SECONDS), the call,
# retries included, ends by then, and fails if it is already past.
github_api() {
    local answer code status=0
    answer=$(mktemp) || return 28
    code=$(github_call "$1" "$2" "${3:-}" "$answer") || status=$?
    [ "$status" != 0 ] || [[ $code == 2?? ]] || status=22
    [ "$status" != 0 ] || cat -- "$answer"
    rm -f -- "$answer"
    return "$status"
}

# github_status METHOD PATH: github_api's call, but prints only GitHub's HTTP status:
# 000 when there was no answer, and "rate-limited" while GitHub rate-limits the host.
github_status() {
    local code status=0
    code=$(github_call "$1" "$2" "" /dev/null) || status=$?
    if [ "$status" = 75 ]; then
        code=rate-limited
    elif [ "$status" != 0 ] || ! [[ $code =~ ^[0-9]{3}$ ]]; then
        code=000
    fi
    printf '%s\n' "$code"
}

# The most tries of one call to GitHub when it doesn't answer, or answers 408 or 5xx
# (github_call), all within the call's deadline. During a hold (api_deadline set),
# such a call is asked again until the deadline instead, each try on a new
# connection (a new curl) and limited to HOLD_CALL_SECONDS: one stalled call must not
# use up the hold (#478). Enough for the slowest list seen live (3.5 s).
API_ATTEMPTS=3
HOLD_CALL_SECONDS=4

# rate_limited_until (root): the time (epoch seconds) until which GitHub rate-limits
# this host's credential, as github_call recorded it for every runner, in the
# root-only RUN_DIR; fails once that is past, or when none is recorded. A record that
# isn't a time, or is more than an hour ahead (record_rate_limit never writes one),
# counts as none and is removed: it never stops the pool for good.
rate_limited_until() {
    local until now
    until=$(cat "$RUN_DIR/rate-limited-until" 2>/dev/null) || return 1
    now=$(date +%s)
    if ! [[ $until =~ ^[0-9]{1,12}$ ]] || [ "$until" -gt $((now + 3600)) ]; then
        rm -f -- "$RUN_DIR/rate-limited-until"
        return 1
    fi
    [ "$until" -gt "$now" ] || return 1
    printf '%s\n' "$until"
}

# record_rate_limit HEADERS BODY (root): records, from a rate-limited answer, when
# the limit ends: Retry-After (a secondary limit), else X-RateLimit-Reset when
# X-RateLimit-Remaining is 0 (the primary limit), else a minute (a secondary limit
# without either), an hour at most. Never shortens one already recorded.
record_rate_limit() {
    local now until value recorded
    now=$(date +%s)
    until=$((now + 60))
    value=$(sed -n 's/^[Rr][Ee][Tt][Rr][Yy]-[Aa][Ff][Tt][Ee][Rr]: *\([0-9]\{1,6\}\).*/\1/p' "$1" | tail -n 1)
    if [ -n "$value" ]; then
        until=$((now + value))
    elif grep -qi '^x-ratelimit-remaining: *0[[:space:]]*$' "$1"; then
        value=$(sed -n 's/^[Xx]-[Rr][Aa][Tt][Ee][Ll][Ii][Mm][Ii][Tt]-[Rr][Ee][Ss][Ee][Tt]: *\([0-9]\{1,12\}\).*/\1/p' "$1" \
            | tail -n 1)
        [ -z "$value" ] || until=$value
    fi
    [ "$until" -le $((now + 3600)) ] || until=$((now + 3600))
    [ "$until" -gt "$now" ] || until=$((now + 1))
    recorded=$(rate_limited_until) || recorded=0
    [ "$until" -gt "$recorded" ] || return 0
    printf '%s\n' "$until" >"$RUN_DIR/rate-limited-until.new" \
        && mv -f -- "$RUN_DIR/rate-limited-until.new" "$RUN_DIR/rate-limited-until"
}

# rate_limited HEADERS BODY: whether GitHub's answer says the credential is
# rate-limited: 429, or 403 with X-RateLimit-Remaining 0, a Retry-After, or a message
# saying so. (A 403 for a missing permission is none of these.)
rate_limited() {
    local code
    code=$(sed -n 's/^HTTP\/[0-9.]* \([0-9]\{3\}\).*/\1/p' "$1" | tail -n 1)
    [ "$code" = 429 ] && return 0
    [ "$code" = 403 ] || return 1
    grep -qiE '^(x-ratelimit-remaining: *0[[:space:]]*|retry-after:)' "$1" \
        || grep -qi 'rate limit' "$2" 2>/dev/null
}

# keep_answer FILE HEADERS ANSWER (root): GitHub's answer and its ETag, if it has
# one, into FILE (the ETag on the first line), whole or not at all.
keep_answer() {
    local etag new
    etag=$(sed -n 's/^[Ee][Tt][Aa][Gg]: *\(.*[^[:space:]]\)[[:space:]]*$/\1/p' "$2" | tail -n 1)
    [[ $etag =~ ^(W/)?\"[!#-~]{1,200}\"$ ]] || return 0
    # Only an answer that is JSON at all: anything else is fetched afresh next time.
    jq -e . "$3" >/dev/null 2>&1 || return 0
    new=$(mktemp "$1.XXXXXX") || return 0
    if { printf '%s\n' "$etag" && cat -- "$3"; } >"$new"; then
        mv -f -- "$new" "$1"
    else
        rm -f -- "$new"
    fi
}

# github_call METHOD PATH JSON OUT (root): one call to GitHub, its answer in OUT and
# its HTTP status printed. A GET asks with the ETag of GitHub's last answer to it,
# kept for the host's runners in api_cache (if set); GitHub answers 304 if that is
# still its answer, which doesn't count against the credential's hourly limit, and
# the kept answer is used: only GitHub's own answers are kept, and only reused on its
# say-so. Asks again, up to API_ATTEMPTS times in all (during a hold, each try
# HOLD_CALL_SECONDS at most, as often as the deadline allows), a second
# apart and within the deadline, when there was no answer or a 408 or 5xx; never for
# a rate-limited answer, which it records for the host's every runner (rate_limited_
# until) and returns 75 for, as it does at once, without calling, while one is
# recorded. Returns 28 when there was no answer by the deadline, 0 otherwise. With
# api_log set, appends each try's outcome to that file (the HTTP status, "timeout"
# or "dropped"), never the data.
github_call() {
    local method=$1 path=$2 body=$3 out=$4 time attempt=0 code status headers
    local cached='' etag=''
    rate_limited_until >/dev/null && return 75
    if [ "$method" = GET ] && [ -n "${api_cache:-}" ] && [ -d "$api_cache" ]; then
        cached=$api_cache/$(printf '%s' "$path" | sha256sum | cut -c1-64)
    fi
    [ "$(id -u)" = 0 ] || die "only root reads the credential"
    [ -f "$credential_path" ] || die "missing $credential_path (setup-runners.sh --credential)"
    headers=$(mktemp) || return 28
    while :; do
        attempt=$((attempt + 1))
        time=30
        if [ -n "${api_deadline:-}" ]; then
            time=$((api_deadline - SECONDS))
            [ "$time" -le "$HOLD_CALL_SECONDS" ] || time=$HOLD_CALL_SECONDS
        fi
        if [ "$time" -le 0 ]; then
            rm -f -- "$headers"
            return 28
        fi
        local args=(--config "$credential_path" --silent --show-error
            --max-time "$time" --dump-header "$headers" --output "$out" --write-out '%{http_code}'
            -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28"
            -X "$method")
        etag=''
        [ -z "$cached" ] || etag=$(head -n 1 -- "$cached" 2>/dev/null) || etag=''
        [[ $etag =~ ^(W/)?\"[!#-~]{1,200}\"$ ]] || etag=''
        [ -z "$etag" ] || args+=(-H "If-None-Match: $etag")
        if [ -n "$body" ]; then
            args+=(-H "Content-Type: application/json" --data-binary "$body")
        fi
        status=0
        : >"$headers"
        code=$(timeout --kill-after=1 "$time" curl "${args[@]}" "https://api.github.com$path") \
            || status=$?
        if [ -n "${api_log:-}" ]; then
            case $status in
            0) printf '%s ' "$code" ;;
            28 | 124 | 137) printf 'timeout ' ;;
            *) printf 'dropped ' ;;
            esac >>"$api_log"
        fi
        if [ "$status" = 0 ] && rate_limited "$headers" "$out"; then
            record_rate_limit "$headers" "$out" || true
            rm -f -- "$headers"
            return 75
        fi
        if [ "$status" = 0 ] && [ "$code" = 304 ] && [ -n "$etag" ]; then
            # GitHub's answer is still the one kept, which the caller checks as it
            # would a fresh one. A kept answer that is gone, changed or not JSON is
            # dropped and asked for afresh, without an ETag.
            if tail -n +2 -- "$cached" >"$out" 2>/dev/null \
                && [ "$(head -n 1 -- "$cached" 2>/dev/null)" = "$etag" ] \
                && jq -e . "$out" >/dev/null 2>&1; then
                rm -f -- "$headers"
                printf '200\n'
                return 0
            fi
            rm -f -- "$cached"
            [ "$attempt" -lt "$API_ATTEMPTS" ] || [ -n "${api_deadline:-}" ] && continue
        fi
        if [ "$status" = 0 ] && [[ $code =~ ^[0-9]{3}$ ]] && [[ $code != 408 && $code != 5?? ]]; then
            [ "$code" != 200 ] || [ -z "$cached" ] || keep_answer "$cached" "$headers" "$out"
            rm -f -- "$headers"
            printf '%s\n' "$code"
            return 0
        fi
        if [ "$attempt" -ge "$API_ATTEMPTS" ] && [ -z "${api_deadline:-}" ]; then
            rm -f -- "$headers"
            [ "$status" = 0 ] || return 28
            printf '%s\n' "$code"
            return 0
        fi
        # A try that ran out of time has waited already; a quick failure waits a
        # second, within the deadline (checked at the top).
        case $status in 28 | 124 | 137) ;; *) sleep 1 ;; esac
    done
}
