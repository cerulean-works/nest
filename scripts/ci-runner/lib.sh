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
# (container/: its entrypoint and the job-started check).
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

# remove_container N (root): runner N's container, if any, with the Docker daemon
# inside it and everything that daemon stored.
remove_container() {
    docker rm --force --volumes "$(container_name "$1")" >/dev/null 2>&1 || true
}

# prepare_runner N (root): what runner N's next container needs: no leftover
# container, and a new single-use registration for one job.
prepare_runner() {
    local n=$1 dir group name request response
    dir=$RUN_DIR/$n
    check_capacity
    remove_container "$n"
    root_dir "$RUN_DIR" 0700
    root_dir "$dir" 0700
    rm -f -- "$dir/env" "$dir/runner-id" "$dir/verdict"
    # The job check's signal to root (run_runner): the one host file a container
    # gets to write. Root-owned, writable but not readable by others; nobody else on
    # the host can reach it through the root-only directory, and a write only gets
    # the writer's own container killed.
    mkfifo -m 0602 "$dir/verdict"
    docker network inspect "$(network_name "$n")" >/dev/null 2>&1 \
        || die "runner $n: no Docker network $(network_name "$n") (setup-runners.sh)"
    runner_image >/dev/null

    group=$(runner_group_id) || exit 1
    name="nest-ci-$n-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
    request=$(jq -cn --arg name "$name" --argjson group "$group" --arg labels "$LABELS" \
        '{name: $name, runner_group_id: $group, labels: ($labels | split(",")), work_folder: "_work"}')
    response=$(mktemp "$dir/.response.XXXXXX")
    if ! github_api POST "$(runners_api)/actions/runners/generate-jitconfig" "$request" \
        | root_file "$response"; then
        rm -f -- "$response"
        # Wait before systemd starts the runner again, instead of asking GitHub
        # every few seconds with a token it refuses.
        sleep "${REFUSED_RETRY_SECONDS:-60}"
        die "runner $n: GitHub refused the registration (see the token's permissions and expiry)"
    fi
    jq -r '.runner.id' "$response" | root_file "$dir/runner-id"
    # Read by docker run (--env-file), never put on a command line.
    jq -r '"ACTIONS_RUNNER_INPUT_JITCONFIG=" + .encoded_jit_config' "$response" | root_file "$dir/env"
    rm -f -- "$response"
    info "runner $n: registered as $name"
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

# run_runner N (root): runs runner N's container for one job and kills it the
# moment its job check refuses the job. The check writes to the container's FIFO;
# root holds the FIFO open for reading and writing, so a writer that closes it
# without writing is no end of file, and any byte, or the reader failing, kills the
# container. Returns the container's status, non-zero after a kill.
run_runner() {
    local n=$1 name fifo pid watcher finished status stopping=
    name=$(container_name "$n")
    fifo=$RUN_DIR/$n/verdict
    [ -p "$fifo" ] && [ ! -L "$fifo" ] || die "runner $n: $fifo is not a FIFO"
    container_args "$n"
    # Stopping the unit (SIGINT, the runner's graceful stop, which docker run passes
    # to the container) is not a lost signal.
    trap 'stopping=yes' INT TERM
    exec 3<> "$fifo"
    docker run "${args[@]}" 3<&- &
    pid=$!
    (
        trap 'exit 0' INT TERM
        if read -r -n 1 -u 3 _; then
            info "runner $n: the job check refused its job; killing the container"
        else
            info "runner $n: lost the job check's signal; killing the container"
        fi
        docker kill --signal KILL "$name" >/dev/null 2>&1 || true
    ) &
    watcher=$!
    exec 3<&-
    while :; do
        finished='' status=0
        wait -n -p finished "$pid" "$watcher" || status=$?
        # Without a PID, a stop signal interrupted the wait.
        [ -z "${finished:-}" ] || break
    done
    if [ "$finished" = "$pid" ]; then
        kill "$watcher" 2>/dev/null || true
        wait "$watcher" 2>/dev/null || true
        return "$status"
    fi
    # The watcher ended first: it killed a refused job's container, or the signal is
    # lost, which kills it here too, unless the unit is stopping.
    [ -n "$stopping" ] || docker kill --signal KILL "$name" >/dev/null 2>&1 || true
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
    remove_container "$n"
    rm -f -- "$dir/env" "$dir/verdict"
    [ ! -f "$dir/runner-id" ] || id=$(cat "$dir/runner-id")
    rm -f -- "$dir/runner-id"
    [[ $id =~ ^[0-9]+$ ]] || return 0
    # 404 when GitHub already removed it; nothing to report either way.
    github_api DELETE "$(runners_api)/actions/runners/$id" >/dev/null 2>&1 || true
}

# github_api METHOD PATH [JSON]: the GitHub REST API, authenticated by the root-only
# curl config, so the token is never on a command line or in the environment.
github_api() {
    local method=$1 path=$2 body=${3:-}
    [ "$(id -u)" = 0 ] || die "only root reads the credential"
    [ -f "$credential_path" ] || die "missing $credential_path (setup-runners.sh --credential)"
    local args=(--config "$credential_path" --silent --show-error --fail-with-body
        --max-time 30 --retry 3 --retry-all-errors
        -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28"
        -X "$method")
    if [ -n "$body" ]; then
        args+=(-H "Content-Type: application/json" --data-binary "$body")
    fi
    curl "${args[@]}" "https://api.github.com$path"
}
