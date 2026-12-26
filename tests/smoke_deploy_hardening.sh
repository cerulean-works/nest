#!/usr/bin/env bash
# Deploying compose.dokploy.yaml over a running stack (#494), with stand-in containers
# (tests/compose.deploy-hardening-fixture.yaml) and fake values. The stack that runs
# first is a real earlier revision's compose.dokploy.yaml, named by PREVIOUS_COMPOSE.
# Every section starts from its own fresh stack and reports all it measures; a failure
# does not stop the others.
#
#   refusal   public-grpc without NEST_GRPC_ORIGIN_IP_RANGE is refused while Compose
#             loads the file, by Dokploy's default command and the guard-first one, and
#             a range with the gateway's address by the guard-first one. Every container
#             and network stays the same one, and running. The doctor names a range.
#   removed   the documented steps, for every Compose: remove the Controller's and the
#             gateway's containers and grpc-origin, then deploy with a new range or subnet.
#   saved     the same changes by a plain deploy (Compose v2.31 and newer; older ones
#             keep the network): a range added, changed, and with another subnet and
#             gateway address. The same deploy again replaces nothing.
#   rollout   the range and new images in one deploy, then rollbacks to the earlier file.
#   release   the same from RELEASE_COMPOSE, a revision that builds its images on the
#             host: preflight names every setting the jump needs, and nothing is left behind.
#   clash     without a range the Controller takes the gateway's address, and the
#             documented recovery (stop it, start the gateway, start it) works.
#   broken    gateway-runtime fails a gateway without its fixed address and alias, and
#             a network without a range.
#   secrets   after a changed secret and a redeploy, secrets-runtime says yes exactly for
#             the containers that have the new value, and never prints a value.
#   private   without public-grpc no range is needed.
#
# "Works" means: the gateway has its address, the Controller one from the range and its
# alias, and a client on the edge network reaches the Controller through the gateway,
# which the Controller sees under the gateway's fixed address. It is a TCP relay, not
# Envoy or gRPC: tests/smoke_public_grpc_networks.sh runs the real ones. The volumes stay
# the same ones and a file written to PostgreSQL's is still there; so does its container,
# except from RELEASE_COMPOSE and with a Compose that recreates every dependent service.
#
# Needs Docker with Compose (DOCKER_CONFIG may name another Compose plugin) and pulls
# four images. Contacts no real host, registry account, authority or Tailnet.
set -uo pipefail
export LC_ALL=C

cd "$(dirname "$0")/.." || exit 1
. tests/smoke_isolation.sh
: "${PREVIOUS_COMPOSE:?the compose.dokploy.yaml of the revision deployed first}"
: "${RELEASE_COMPOSE:?the compose.dokploy.yaml of the revision that builds on the host}"
fixture=$(mktemp -d)
project=$(smoke_name nest-hardening-smoke)
edge=$project-edge
new=$fixture/new
old=$fixture/old
mkdir "$new" "$old" "$fixture/release"
cp compose.dokploy.yaml "$new/"
cp "$PREVIOUS_COMPOSE" "$old/compose.dokploy.yaml"
cp "$RELEASE_COMPOSE" "$fixture/release/compose.dokploy.yaml"
stand_ins=tests/compose.deploy-hardening-fixture.yaml
cp "$stand_ins" "$new/stand-ins.yaml"
cp "$stand_ins" "$old/stand-ins.yaml"

dc() { # new|old|release args...
    local which=$1
    shift
    docker compose -p "$project" -f "$fixture/$which/compose.dokploy.yaml" \
        -f "$fixture/$which/stand-ins.yaml" --env-file "$fixture/$which/.env" "$@"
}
default_command() { dc "$1" up -d --build --remove-orphans; }
guard_first() { dc "$1" run --rm --no-deps image-guard && dc "$1" up -d --remove-orphans; }
doctor() { python3 scripts/nest-deploy-doctor.py "$@"; }

ours() { docker ps --all --quiet --no-trunc --filter "label=com.docker.compose.project=$project"; }
reset() { # the stack's containers and networks; the volumes stay
    ours | xargs -r docker rm -f >/dev/null 2>&1
    docker network ls --quiet --filter "label=com.docker.compose.project=$project" |
        xargs -r docker network rm >/dev/null 2>&1
}
cleanup() {
    reset
    docker volume ls --quiet --filter "label=com.docker.compose.project=$project" |
        xargs -r docker volume rm >/dev/null 2>&1
    docker network rm "$edge" >/dev/null 2>&1
    rm -rf "$fixture"
}
trap cleanup EXIT

missed=0
miss() { # a failed measurement
    echo "FAIL: $*"
    missed=1
}
stop() { # the rest of this section would mean nothing
    miss "$*"
    exit 1
}
quiet() { # log command...
    local log=$fixture/$1.log
    shift
    "$@" > "$log" 2>&1 || { tail -n 25 "$log"; stop "exit $? from: $*"; }
}
sections=()
section() {
    echo "=== $1"
    if ("section_$1" && exit "$missed"); then
        sections+=("PASS $1")
    else
        sections+=("FAIL $1")
        ours | xargs -r docker inspect --format '{{.Name}} {{.State.Status}} {{.State.ExitCode}}'
    fi
}

image=$(python3 -c '
import re
text = open("compose.dokploy.yaml").read()
print(re.search(r"(?m)^    image: (\S+@sha256:[0-9a-f]{64})$", text).group(1))')
lego=$(sed -n 's/.*NEST_LEGO_IMAGE:-\([^}]*\)}.*/\1/p' compose.build.yaml)
every=local-db,migrate,public-grpc,public-grpc-acme
fake() { python3 -c 'import uuid; print(uuid.uuid4().hex)'; }
declare -A secret
all_secrets=()
new_secrets() {
    local name
    for name in token password authkey cert key smtp; do secret[$name]=$(fake); done
    all_secrets+=("${secret[@]}")
}
new_secrets

built=$image # the image CI builds per revision, and the unchanged upstream one
write_env() { # new|old|release profiles subnet gateway range(empty: no line)
    local name
    {
        printf "COMPOSE_PROFILES='%s'\n" "$2"
        if [ "$built" != host ]; then # the host builds: no image lines
            for name in CONTROLLER POSTGRES_TLS GRPC_GATEWAY GRPC_CERTIFICATES; do
                printf "NEST_%s_IMAGE='%s'\n" "$name" "$built"
            done
            printf "NEST_POSTGRES_IMAGE='%s'\n" "$image"
        fi
        printf "NEST_PUBLIC_PILOT='true'\n"
        printf "NEST_GRPC_EDGE_NETWORK='%s'\n" "$edge"
        printf "NEST_GRPC_ORIGIN_SUBNET='%s'\n" "$3"
        printf "NEST_GRPC_GATEWAY_ADDRESS='%s'\n" "$4"
        [ -z "$5" ] || printf "NEST_GRPC_ORIGIN_IP_RANGE='%s'\n" "$5"
        # As Dokploy writes a value with a backslash, a quote and a dollar sign.
        printf 'NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN="%s\\\\n\\"\\$x"\n' "${secret[token]}"
        printf "NEST_DATABASE_PASSWORD='%s'\n" "${secret[password]}"
        printf "NEST_TAILSCALE_AUTHKEY='%s'\n" "${secret[authkey]}"
        printf "NEST_POSTGRES_TLS_CERT='%s'\n" "${secret[cert]}"
        printf "NEST_POSTGRES_TLS_KEY='%s'\n" "${secret[key]}"
        printf "NEST_SMTP_PASSWORD='%s'\n" "${secret[smtp]}"
    } > "$fixture/$1/.env"
}

# Every container of the stack but the guard's one-shot, and every network: a deploy
# that touched one changes its ID or its start time.
containers() {
    ours | xargs -r docker inspect --format \
        '{{index .Config.Labels "com.docker.compose.service"}} {{.Id}} {{.State.StartedAt}} {{.State.Running}}' |
        grep -v '^image-guard ' | sort
}
networks() {
    docker network ls --no-trunc --filter "label=com.docker.compose.project=$project" \
        --format '{{.Name}} {{.ID}}' | sort
}
snapshot() { containers; networks; }
lasting() { snapshot | grep -v '^migrate '; } # without the one-shot every deploy runs
running() { containers | grep -c ' true$'; }
postgres() { containers | awk '$1 == "postgres" {print $2}'; }
volumes() {
    docker volume ls --quiet --filter "label=com.docker.compose.project=$project" |
        xargs -r docker volume inspect --format '{{.Name}} {{.CreatedAt}}' | sort
}
data=/var/lib/postgresql/data/nest-smoke-marker
remember() { # the database of the running stack
    marker=$(fake)
    docker exec "$project-postgres-1" /bin/sh -c "echo $marker > $data" || miss "cannot write to PostgreSQL's volume"
    kept_postgres=$(postgres)
    kept_volumes=$(volumes)
}
same_data() { # what
    [ -z "$(comm -23 <(printf '%s\n' "$kept_volumes") <(volumes))" ] || { volumes; miss "$1: a volume changed"; }
    [ "$(docker exec "$project-postgres-1" cat "$data" 2>&1)" = "$marker" ] ||
        miss "$1: the data in PostgreSQL's volume is gone"
    [ "$(postgres)" != "$kept_postgres" ] || return 0
    if [ "$replaces" = yes ]; then echo "  $1: PostgreSQL's container was replaced"; else miss "$1: PostgreSQL's container was replaced"; fi
    kept_postgres=$(postgres)
}
origin_of() { # service template
    docker inspect "$project-$1-1" --format "{{with (index .NetworkSettings.Networks \"${project}_grpc-origin\")}}$2{{end}}"
}
in_range() { python3 -c 'import ipaddress, sys; sys.exit(ipaddress.ip_address(sys.argv[1]) not in ipaddress.ip_network(sys.argv[2]))' "$1" "$2" 2>/dev/null; }

# A client on the edge network asks the gateway for the Controller, which answers with
# the peers of its gRPC port.
traffic() {
    docker run --rm --network "$edge" --entrypoint /bin/sh "$image" -c \
        'sleep 2 | timeout 8 nc -w 4 nest-grpc-gateway 8443' 2>&1
}
works() { # what gateway range|-(none configured)
    local address controller answer bridge
    address=$(origin_of grpc-gateway '{{.IPAddress}}')
    controller=$(origin_of controller '{{.IPAddress}}')
    bridge=$(docker network inspect "${project}_grpc-origin" --format '{{json .IPAM.Config}}')
    echo "  $1: gateway ${address:-none}, Controller ${controller:-none}, network $bridge"
    [ "$address" = "$2" ] || miss "$1: the gateway is at '$address', not $2"
    if [ "$3" != - ]; then
        in_range "$controller" "$3" || miss "$1: the Controller is at '$controller', outside $3"
        case $bridge in *"\"IPRange\":\"$3\""*) ;; *) miss "$1: the network has not the range $3" ;; esac
        doctor gateway-runtime --project "$project" > "$fixture/runtime.log" 2>&1
        [ "$(grep -cE '^PASS (origin_address|origin_range|upstream_alias|upstream_dns): ' "$fixture/runtime.log")" -eq 4 ] ||
            { cat "$fixture/runtime.log"; miss "$1: gateway-runtime does not pass the attachment"; }
    fi
    answer=$(traffic)
    printf '%s\n' "$answer" | grep -q "[ :]$2:[0-9]* .*ESTABLISHED" ||
        miss "$1: no traffic from $2 through the gateway to the Controller: $answer"
    # Every container and network is one the file defines, and only two hold an address.
    [ "$(running)" -eq "$(wc -w <<< "$services")" ] && [ "$(containers | grep ' true$' | cut -d' ' -f1 | xargs)" = "$services" ] ||
        { containers; miss "$1: other services run than $services"; }
    [ -z "$(containers | grep ' false$' | grep -v '^migrate ')" ] || { containers; miss "$1: a container is left behind"; }
    [ "$(networks | cut -d' ' -f1 | sed "s/^${project}_//" | xargs)" = "acme grpc-origin tailnet" ] ||
        { networks; miss "$1: other networks than the file's"; }
    [ "$(docker network inspect "${project}_grpc-origin" --format '{{len .Containers}}')" = 2 ] ||
        miss "$1: another container than the two holds an address on grpc-origin"
    [ -z "$(ours | xargs docker inspect --format '{{range $port, $host := .HostConfig.PortBindings}}{{$port}} {{end}}' | tr -d ' \n')" ] ||
        miss "$1: a container publishes a port"
    same_data "$1"
}
all_services="controller grpc-certificate-publisher grpc-certificates grpc-gateway postgres postgres-tls tailscale"
services=$all_services
start_old() { # gateway range: a running deployment of the earlier revision
    built=$image
    write_env old "$every" "$subnet" "$1" "$2"
    cp "$old/.env" "$new/.env"
    quiet old dc old up -d --wait
    remember
    works "earlier revision" "$1" "${2:--}"
}
unchanged() { # what
    snapshot > "$fixture/after"
    diff "$fixture/before" "$fixture/after" || miss "$1 changed the running stack"
}
suggested() { # the range the doctor names for the settings in new/.env
    doctor preflight --project "$project" --env-file "$new/.env" --allow-unpinned-images \
        --traefik-container none > "$fixture/preflight.log" 2>&1
    sed -n 's/^FAIL gateway_reserved: .*NEST_GRPC_ORIGIN_IP_RANGE=\([0-9./]*\) works.*/\1/p' "$fixture/preflight.log"
}
set_origin() { # subnet gateway: with the range the doctor names, in $range
    write_env new "$every" "$1" "$2" ""
    range=$(suggested)
    [ -n "$range" ] || { cat "$fixture/preflight.log"; stop "the doctor names no range for $1 and $2"; }
    write_env new "$every" "$1" "$2" "$range"
}
remove_origin() {
    docker stop --time 1 "$project-grpc-gateway-1" "$project-controller-1" &&
        docker rm "$project-grpc-gateway-1" "$project-controller-1" &&
        docker network rm "${project}_grpc-origin"
}

subnet=10.253.248.0/28
small=10.253.248.0/29

section_refusal() {
    local command name range
    start_old 10.253.248.3 ""
    name=NEST_GRPC_ORIGIN_IP_RANGE-is-required-with-public-grpc.for-the-default-subnet-use-172.31.250.8-slash-29.for-another-run-nest-deploy-doctor-preflight
    snapshot > "$fixture/before"
    for command in default_command guard_first; do
        if "$command" new > "$fixture/$command.log" 2>&1; then miss "$command deployed without a range"; fi
        grep -q "refers to undefined config $name" "$fixture/$command.log" ||
            { cat "$fixture/$command.log"; miss "$command did not say what is missing"; }
        unchanged "$command without a range"
    done
    range=$(suggested)
    [ "$range" = 10.253.248.8/29 ] || { cat "$fixture/preflight.log"; miss "the doctor named '$range'"; }
    grep -q '^PASS compose_config' "$fixture/preflight.log" ||
        { cat "$fixture/preflight.log"; miss "the missing range hid the image checks"; }
    write_env new "$every" "$subnet" 10.253.248.3 "$small"
    if guard_first new > "$fixture/wrong.log" 2>&1; then miss "the guard accepted a range with the gateway"; fi
    grep -q 'NEST_GRPC_ORIGIN_IP_RANGE contains NEST_GRPC_GATEWAY_ADDRESS' "$fixture/wrong.log" ||
        { cat "$fixture/wrong.log"; miss "the guard did not name the problem"; }
    unchanged "a refused range"
}

origin_changes() { # step before each deploy
    set_origin "$subnet" 10.253.248.3
    "$1"
    quiet added default_command new
    works "range added, images unchanged" 10.253.248.3 "$range"
    lasting > "$fixture/before"
    quiet again default_command new
    quiet wait dc new up -d --wait
    lasting > "$fixture/after"
    diff "$fixture/before" "$fixture/after" || miss "a deploy without a change replaced something"
    works "the same deploy again" 10.253.248.3 "$range"
    write_env new "$every" "$subnet" 10.253.248.3 10.253.248.12/30
    "$1"
    quiet changed default_command new
    works "another range" 10.253.248.3 10.253.248.12/30
    set_origin "$subnet" 10.253.248.14
    "$1"
    quiet upper guard_first new
    works "gateway in the upper half" 10.253.248.14 "$range"
    set_origin "$small" 10.253.248.2
    "$1"
    quiet smaller guard_first new
    works "another subnet, gateway and range" 10.253.248.2 "$range"
    set_origin "$small" 10.253.248.6
    "$1"
    quiet smaller-upper default_command new
    works "a /29 with the gateway in its upper half" 10.253.248.6 "$range"
}
documented_steps() { quiet remove remove_origin; }
section_removed() {
    start_old 10.253.248.3 ""
    origin_changes documented_steps
}
section_saved() {
    start_old 10.253.248.3 ""
    origin_changes true
}

section_rollout() {
    local command
    for command in guard_first default_command; do
        reset
        start_old 10.253.248.3 ""
        built=$other
        set_origin "$subnet" 10.253.248.3
        [ "$recreates" = yes ] || documented_steps
        quiet rollout "$command" new
        works "range and new images, $command" 10.253.248.3 "$range"
        [ "$(docker inspect "$project-controller-1" --format '{{.Config.Image}}')" = "$other" ] ||
            miss "the Controller does not run the new image"
    done
    built=$image
    write_env old "$every" "$subnet" 10.253.248.3 "$range"
    quiet back "$command" old
    works "rolled back, range kept" 10.253.248.3 "$range"
    built=$other
    write_env new "$every" "$subnet" 10.253.248.3 "$range"
    quiet forward "$command" new
    works "forward again" 10.253.248.3 "$range"
    built=$image
    write_env old "$every" "$subnet" 10.253.248.3 ""
    [ "$recreates" = yes ] || documented_steps
    quiet back-unset "$command" old
    works "rolled back, range removed" 10.253.248.3 -
}

# Release's own file, with stand-ins for the images it builds on the host.
release_stand_ins() {
    sed '/^  postgres-tls:$/,+1d' "$stand_ins"
    local name
    printf '  %s:\n    image: %s\n' postgres "$image" tailscale "$image" > "$fixture/images"
    for name in controller migrate grpc-gateway grpc-certificate-publisher grpc-certificates; do
        printf '  %s:\n    image: %s\n    build: !reset null\n    pull_policy: missing\n' "$name" "$image"
    done >> "$fixture/images"
}
section_release() {
    local command name release=$fixture/release
    release_stand_ins > "$release/stand-ins.yaml"
    { echo 'services:'; cat "$fixture/images"; } > "$release/images.yaml"
    release_dc() { dc release -f "$release/images.yaml" "$@"; }
    replaces=yes # its new definition: a digest, the postgres-tls volume
    for command in guard_first default_command; do
        reset
        built=host
        write_env release "$every" "$subnet" 10.253.248.3 ""
        quiet release release_dc up -d --wait --remove-orphans
        services=${all_services/ postgres-tls/}
        remember
        works "release" 10.253.248.3 -
        # Its environment as it is: nothing is touched, and preflight names what to add.
        cp "$release/.env" "$new/.env"
        snapshot > "$fixture/before"
        if "$command" new > "$fixture/refused.log" 2>&1; then miss "$command deployed Release's environment"; fi
        grep -q 'refers to undefined config NEST_GRPC_ORIGIN_IP_RANGE-is-required' "$fixture/refused.log" ||
            { cat "$fixture/refused.log"; miss "$command did not name the range"; }
        unchanged "$command with Release's environment"
        range=$(suggested)
        [ -n "$range" ] || miss "preflight names no range"
        for name in CONTROLLER POSTGRES_TLS GRPC_GATEWAY GRPC_CERTIFICATES; do
            grep image_pinning "$fixture/preflight.log" | grep -q "NEST_${name}_IMAGE" ||
                { cat "$fixture/preflight.log"; miss "preflight does not name NEST_${name}_IMAGE"; }
        done
        # Only the range added: the guard names the images, and nothing is touched.
        write_env new "$every" "$subnet" 10.253.248.3 "$range"
        if guard_first new > "$fixture/unpinned.log" 2>&1; then miss "the guard accepted unset images"; fi
        grep 'refusing to deploy' "$fixture/unpinned.log" || { cat "$fixture/unpinned.log"; miss "the guard is silent"; }
        unchanged "the guard without images"
        built=$other
        write_env new "$every" "$subnet" 10.253.248.3 "$range"
        [ "$recreates" = yes ] || documented_steps
        quiet jump "$command" new
        services=$all_services
        works "from release, $command" 10.253.248.3 "$range"
        # Back: Release's file has no guard, so only the default command deploys it.
        built=host
        write_env release "$every" "$subnet" 10.253.248.3 "$range"
        lasting > "$fixture/before"
        if release_dc run --rm --no-deps image-guard > "$fixture/no-guard.log" 2>&1; then miss "Release has a guard"; fi
        tail -n 1 "$fixture/no-guard.log"
        lasting > "$fixture/after"
        diff "$fixture/before" "$fixture/after" || miss "the refused rollback changed the stack"
        quiet back-release release_dc up -d --build --remove-orphans
        services=${all_services/ postgres-tls/}
        works "back to release, range kept" 10.253.248.3 "$range"
    done
}

section_clash() {
    local runtime=$fixture/clash.log
    built=$image
    write_env old "$every" "$subnet" 10.253.248.2 "" # the Controller's usual address
    if dc old up -d > "$fixture/clash-up.log" 2>&1; then stop "the gateway got its address: nothing to recover"; fi
    grep -i 'address already in use' "$fixture/clash-up.log" || miss "another failure than the taken address"
    [ "$(docker inspect "$project-grpc-gateway-1" --format '{{.State.Status}}')" = created ] ||
        miss "the gateway is not in created"
    if doctor gateway-runtime --project "$project" > "$runtime" 2>&1; then miss "gateway-runtime passed"; fi
    grep '^FAIL origin_gateway_free' "$runtime" || { cat "$runtime"; miss "the holder is not named"; }
    remember
    quiet clash-stop docker stop "$project-controller-1"
    quiet clash-gateway docker start "$project-grpc-gateway-1"
    quiet clash-controller docker start "$project-controller-1"
    works "recovered" 10.253.248.2 -
}

section_broken() {
    local runtime=$fixture/broken.log
    start_old 10.253.248.3 ""
    if doctor gateway-runtime --project "$project" > "$runtime" 2>&1; then miss "gateway-runtime passed"; fi
    grep -q '^FAIL origin_range: .* has no address range' "$runtime" ||
        { cat "$runtime"; miss "a network without a range is not named"; }
    set_origin "$subnet" 10.253.248.3
    documented_steps
    quiet fixed default_command new
    works "before" 10.253.248.3 "$range"
    # What Compose v5.4 and newer does to a container it keeps.
    docker network disconnect "${project}_grpc-origin" "$project-grpc-gateway-1"
    docker network disconnect "${project}_grpc-origin" "$project-controller-1"
    docker network connect "${project}_grpc-origin" "$project-controller-1"
    docker network connect "${project}_grpc-origin" "$project-grpc-gateway-1"
    doctor gateway-runtime --project "$project" > "$runtime" 2>&1
    grep '^FAIL \(origin\|upstream\)' "$runtime"
    grep -q '^FAIL origin_address: the gateway has no fixed address' "$runtime" || miss "the lost address is not named"
    grep -q '^FAIL upstream_alias' "$runtime" || miss "the lost alias is not named"
    if traffic | grep -q ESTABLISHED; then miss "traffic flows without the alias: this section proves nothing"; fi
    documented_steps
    quiet repaired default_command new
    works "after the documented steps" 10.253.248.3 "$range"
}

check_secrets() { doctor secrets-runtime --project "$project" --env-file "$new/.env"; }
section_secrets() {
    local pair service want did stale=0 rotated value
    write_env new "$every" "$subnet" 10.253.248.3 10.253.248.8/29
    quiet base guard_first new
    quiet secrets-current check_secrets
    new_secrets
    write_env new "$every" "$subnet" 10.253.248.3 10.253.248.8/29
    containers > "$fixture/before"
    quiet rotate guard_first new
    containers > "$fixture/after"
    check_secrets > "$fixture/secrets-rotated.log" 2>&1
    rotated=$?
    for pair in grpc-certificates:NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN tailscale:NEST_TAILSCALE_AUTHKEY \
        postgres:NEST_DATABASE_PASSWORD controller:NEST_SMTP_PASSWORD controller:NEST_DATABASE_PASSWORD; do
        service=${pair%%:*}
        if [ "$(grep "^$service " "$fixture/before")" = "$(grep "^$service " "$fixture/after")" ]; then
            want=no did=kept stale=1
        else
            want=yes did=recreated
        fi
        echo "  after changing ${pair##*:}, a redeploy $did $service"
        grep -q "$service has the configured ${pair##*:}: $want" "$fixture/secrets-rotated.log" ||
            { cat "$fixture/secrets-rotated.log"; miss "$service was $did, but the doctor does not say $want"; }
    done
    [ "$rotated" -eq "$stale" ] || miss "secrets-runtime exited $rotated"
    quiet recreate dc new up -d --no-deps --force-recreate grpc-certificates tailscale postgres
    quiet secrets-recreated check_secrets
    dc new stop tailscale >/dev/null 2>&1
    if check_secrets > "$fixture/secrets-stopped.log" 2>&1; then miss "a stopped service passed"; fi
    grep -q 'tailscale: not checked, it is not running' "$fixture/secrets-stopped.log" ||
        { cat "$fixture/secrets-stopped.log"; miss "stopped: no message"; }
    grep -q 'the configured NEST_TAILSCALE_AUTHKEY: yes' "$fixture/secrets-recreated.log" || miss "the new key is not a yes"
    secret[authkey]=
    write_env new "$every" "$subnet" 10.253.248.3 10.253.248.8/29
    quiet unset dc new up -d --no-deps --force-recreate tailscale
    quiet secrets-unset check_secrets
    grep -q '^SKIP secret_current: tailscale .*NEST_TAILSCALE_AUTHKEY: not set' "$fixture/secrets-unset.log" ||
        { cat "$fixture/secrets-unset.log"; miss "an empty key is not reported as not set"; }
    for value in "${all_secrets[@]}"; do
        if grep -q "${value:0:8}" "$fixture"/secrets-*.log; then miss "secrets-runtime printed a value"; fi
    done
    # The images that hold a mounted secret in a real deployment can run `cat`.
    for value in "$(sed -n 's/^    image: ${NEST_POSTGRES_IMAGE:-\(.*\)}$/\1/p' compose.dokploy.yaml)" "$lego" "$image"; do
        docker run --rm --network none --entrypoint cat "$value" /etc/hostname >/dev/null || miss "$value has no cat"
    done
}

section_private() {
    built=$image
    write_env old local-db,migrate "$subnet" 10.253.248.3 ""
    quiet off-old dc old up -d --wait
    remember
    cp "$old/.env" "$new/.env"
    lasting > "$fixture/before"
    quiet off-new default_command new
    lasting > "$fixture/after"
    same_data "without public-grpc"
    # Its new label recreates the Controller, once; nothing else changes. An old Compose
    # also recreates everything that depends on the changed guard.
    [ "$replaces" = yes ] || [ "$(diff "$fixture/before" "$fixture/after" | awk '/^[<>]/ {print $2}' | sort -u)" = controller ] ||
        { diff "$fixture/before" "$fixture/after"; miss "a deployment without public-grpc changed more than its Controller"; }
    quiet off-guard guard_first new
    lasting > "$fixture/before"
    diff "$fixture/after" "$fixture/before" || miss "a second deploy without public-grpc replaced something"
}

version=$(docker compose version --short | sed 's/^v//')
echo "docker $(docker version --format '{{.Server.Version}}'), Compose $version"
# Older ones keep a network whose subnet or range changed.
recreates=$(python3 -c 'import sys; print("yes" if tuple(map(int, sys.argv[1].split(".")[:2])) >= (2, 31) else "no")' "$version")
# They also recreate PostgreSQL's container when the guard it depends on changed.
replaces=no
[ "$recreates" = yes ] || replaces=yes
docker network create "$edge" >/dev/null && docker pull -q "$image" >/dev/null && docker pull -q "$lego" >/dev/null || exit 1
other=$(docker image inspect "$lego" --format '{{index .RepoDigests 0}}')
for name in refusal removed saved rollout release clash broken secrets private; do
    if [ "$name $recreates" = "saved no" ]; then
        sections+=("SKIP saved: Compose $version keeps the old network, see removed")
        continue
    fi
    reset
    section "$name"
done
printf '%s\n' "=== Compose $version" "${sections[@]}"
case "${sections[*]}" in *"FAIL "*) exit 1 ;; esac
