#!/usr/bin/env bash
# Deploying compose.dokploy.yaml over a running stack (#494), with stand-in containers
# (tests/compose.deploy-hardening-fixture.yaml) and fake values:
#
#   1. public-grpc without NEST_GRPC_ORIGIN_IP_RANGE is refused while Compose loads the
#      file, with Dokploy's default command and the guard-first one: every container
#      and network of the running stack stays the same one, and running. The doctor
#      still runs, fails gateway_reserved and names a range;
#   2. a range that holds the gateway's address is refused by the guard-first command,
#      and again nothing is touched;
#   3. the range the doctor names works, for a gateway in the lower and in the upper
#      half of a /28 and of a /29: `up -d` and `up -d --wait` succeed, the gateway has its address, the
#      Controller one from the range, and grpc-origin-range has no container;
#   4. without the public-grpc profile no range is needed, and nothing but the guard's
#      one-shot is recreated;
#   5. after a changed secret and a plain redeploy, `secrets-runtime` says `yes` exactly
#      for the containers that have the new value, and for all of them after the
#      documented recreate. It never prints a value.
#
# Needs Docker with Compose (DOCKER_CONFIG may name another Compose plugin) and pulls
# one image. Contacts no real host, registry account, authority or Tailnet.
set -euo pipefail

cd "$(dirname "$0")/.."
. tests/smoke_isolation.sh
fixture=$(mktemp -d)
project=$(smoke_name nest-hardening-smoke)
edge=$project-edge
new=$fixture/new
old=$fixture/old
mkdir "$new" "$old"
cp compose.dokploy.yaml "$new/"
# The previous revision: the same file without the requirement, in Compose and in the
# guard. (Only these two services differ from the revision before #494.)
python3 - "$old/compose.dokploy.yaml" <<'EOF'
import re
import sys

text = open("compose.dokploy.yaml").read()
text, found = re.subn(r"(?ms)^  grpc-origin-range:\n.*?(?=^  \S)", "", text)
assert found == 1
assert text.count("problem=$$(range_problem)") == 1
text = text.replace("problem=$$(range_problem)", 'problem=""')
open(sys.argv[1], "w").write(text)
EOF

files() { # new|old
    echo "-p $project -f $fixture/$1/compose.dokploy.yaml -f tests/compose.deploy-hardening-fixture.yaml --env-file $fixture/$1/.env"
}
dc() { # new|old args...
    local which=$1
    shift
    # shellcheck disable=SC2046
    docker compose $(files "$which") "$@"
}
default_command() { dc "$1" up -d --build --remove-orphans; }
guard_first() { dc "$1" run --rm --no-deps image-guard && dc "$1" up -d --remove-orphans; }
doctor() { python3 scripts/nest-deploy-doctor.py "$@"; }

cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        docker ps --all --filter "label=com.docker.compose.project=$project" || true
        tail -n 30 "$fixture"/*.log 2>/dev/null || true
    fi
    docker ps --all --quiet --filter "label=com.docker.compose.project=$project" |
        xargs -r docker rm -f >/dev/null 2>&1 || true
    docker network ls --quiet --filter "label=com.docker.compose.project=$project" |
        xargs -r docker network rm >/dev/null 2>&1 || true
    docker volume ls --quiet --filter "label=com.docker.compose.project=$project" |
        xargs -r docker volume rm >/dev/null 2>&1 || true
    docker network rm "$edge" >/dev/null 2>&1 || true
    rm -rf "$fixture"
}
trap cleanup EXIT

missed=0
miss() { # a failed measurement that does not stop the others
    echo "FAIL: $*" >&2
    missed=1
}
fail() {
    echo "FAIL: $*" >&2
    exit 1
}

image=$(python3 -c '
import re
text = open("compose.dokploy.yaml").read()
print(re.search(r"(?m)^    image: (\S+@sha256:[0-9a-f]{64})$", text).group(1))')
every=local-db,migrate,public-grpc,public-grpc-acme
fake() { python3 -c 'import uuid; print(uuid.uuid4().hex)'; }
declare -A secret
new_secrets() {
    secret[token]=$(fake)
    secret[password]=$(fake)
    secret[authkey]=$(fake)
    secret[cert]=$(fake)
    secret[key]=$(fake)
    secret[smtp]=$(fake)
    all_secrets+=("${secret[@]}")
}
all_secrets=()
new_secrets

write_env() { # new|old profiles subnet gateway range(empty: no line)
    {
        printf "COMPOSE_PROFILES='%s'\n" "$2"
        for name in CONTROLLER POSTGRES POSTGRES_TLS GRPC_GATEWAY GRPC_CERTIFICATES; do
            printf "NEST_%s_IMAGE='%s'\n" "$name" "$image"
        done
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
    docker ps --all --quiet --no-trunc --filter "label=com.docker.compose.project=$project" |
        xargs -r docker inspect --format \
            '{{index .Config.Labels "com.docker.compose.service"}} {{.Id}} {{.State.StartedAt}} {{.State.Running}}' |
        grep -v '^image-guard ' | sort
}
networks() {
    docker network ls --no-trunc --filter "label=com.docker.compose.project=$project" \
        --format '{{.Name}} {{.ID}}' | sort
}
snapshot() { containers; networks; }
id_of() { containers | awk -v service="$1" '$1 == service {print $2}'; }
address_of() {
    docker inspect "$(id_of "$1")" --format \
        "{{(index .NetworkSettings.Networks \"${project}_grpc-origin\").IPAddress}}"
}
unchanged() { # what
    snapshot > "$fixture/after"
    diff "$fixture/before" "$fixture/after" || fail "$1 changed the running stack"
}
quiet() { # log command...
    local log=$fixture/$1.log
    shift
    "$@" > "$log" 2>&1 || { cat "$log"; fail "$*"; }
}

echo "docker $(docker version --format '{{.Server.Version}}'), $(docker compose version)"
docker network create "$edge" >/dev/null
docker pull -q "$image" >/dev/null
subnet=10.253.248.0/28

# 1. A running deployment of the previous revision, without a range (its gateway on
# the third host, clear of the Controller), is redeployed with this revision.
write_env old "$every" "$subnet" 10.253.248.3 ""
quiet old dc old up -d --wait
cp "$old/.env" "$new/.env"
snapshot > "$fixture/before"
test "$(containers | grep -c ' true$')" -eq 7 || { containers; fail "seven services should run"; }
name=NEST_GRPC_ORIGIN_IP_RANGE-is-required-with-public-grpc.for-the-default-subnet-use-172.31.250.8-slash-29.for-another-run-nest-deploy-doctor-preflight
for command in default_command guard_first; do
    if "$command" new > "$fixture/$command.log" 2>&1; then
        fail "$command deployed public-grpc without a range"
    fi
    grep -q "refers to undefined config $name" "$fixture/$command.log" ||
        { cat "$fixture/$command.log"; fail "$command did not say what is missing"; }
    unchanged "$command without a range"
done
preflight() {
    doctor preflight --project "$project" --env-file "$new/.env" --allow-unpinned-images \
        --traefik-container none > "$fixture/preflight.log" 2>&1 || true
}
suggested() { # the range the doctor names for the settings in new/.env
    preflight
    sed -n 's/^FAIL gateway_reserved: .*NEST_GRPC_ORIGIN_IP_RANGE=\([0-9./]*\) works.*/\1/p' "$fixture/preflight.log"
}
range=$(suggested)
test "$range" = 10.253.248.8/29 || { cat "$fixture/preflight.log"; fail "the doctor named '$range'"; }
grep -q '^PASS compose_config' "$fixture/preflight.log" ||
    { cat "$fixture/preflight.log"; fail "the missing range hid the image checks"; }
echo "PASS: without a range, both deploy commands refuse and touch nothing; the doctor names $range"

# 2. A range that holds the gateway's address.
write_env new "$every" "$subnet" 10.253.248.3 10.253.248.0/29
if guard_first new > "$fixture/wrong.log" 2>&1; then
    fail "the guard-first command deployed a range with the gateway's address"
fi
grep -q 'NEST_GRPC_ORIGIN_IP_RANGE contains NEST_GRPC_GATEWAY_ADDRESS' "$fixture/wrong.log" ||
    { cat "$fixture/wrong.log"; fail "the guard did not name the problem"; }
unchanged "a refused range"
echo "PASS: the guard-first command refuses a range with the gateway's address and touches nothing"

# 3. The range the doctor names, over the running stack.
in_range() { python3 -c 'import ipaddress, sys; sys.exit(ipaddress.ip_address(sys.argv[1]) not in ipaddress.ip_network(sys.argv[2]))' "$1" "$2"; }
for case in "$subnet 10.253.248.3" "$subnet 10.253.248.14" \
    "10.253.248.0/29 10.253.248.2" "10.253.248.0/29 10.253.248.6"; do
    read -r net gateway <<< "$case"
    write_env new "$every" "$net" "$gateway" ""
    range=$(suggested)
    test -n "$range" || { cat "$fixture/preflight.log"; fail "no range named for $net $gateway"; }
    write_env new "$every" "$net" "$gateway" "$range"
    quiet up guard_first new
    quiet wait dc new up -d --wait
    test "$(address_of grpc-gateway)" = "$gateway" || miss "the gateway is not at $gateway"
    controller=$(address_of controller)
    bridge=$(docker network inspect "${project}_grpc-origin" --format '{{json .IPAM.Config}}')
    in_range "$controller" "$range" ||
        { cat "$fixture/up.log"; miss "the Controller is at $controller, outside $range; network $bridge"; }
    test -z "$(id_of grpc-origin-range)" || fail "grpc-origin-range has a container"
    test "$(containers | grep -c ' true$')" -eq 7 || { containers; fail "not every service runs"; }
    # Again with nothing changed: no container is replaced.
    snapshot > "$fixture/before"
    quiet again default_command new
    unchanged "a redeploy without a change"
    echo "PASS: $net with the gateway at $gateway and range $range: Controller $controller, network $bridge"
done

# 5. Secrets, on the running stack.
check_secrets() { doctor secrets-runtime --project "$project" --env-file "$new/.env"; }
no_leak() {
    local value
    for value in "${all_secrets[@]}"; do
        if grep -q "${value:0:8}" "$fixture"/secrets-*.log; then fail "secrets-runtime printed a value"; fi
    done
}
quiet secrets-current check_secrets
read -r net gateway <<< "$subnet 10.253.248.3"
write_env new "$every" "$net" "$gateway" 10.253.248.8/29
quiet base guard_first new
new_secrets
write_env new "$every" "$net" "$gateway" 10.253.248.8/29
containers > "$fixture/before"
quiet rotate guard_first new
containers > "$fixture/after"
if check_secrets > "$fixture/secrets-rotated.log" 2>&1; then rotated=0; else rotated=$?; fi
stale=0
for pair in grpc-certificates:NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN tailscale:NEST_TAILSCALE_AUTHKEY \
    postgres:NEST_DATABASE_PASSWORD controller:NEST_SMTP_PASSWORD controller:NEST_DATABASE_PASSWORD; do
    service=${pair%%:*}
    if [ "$(grep "^$service " "$fixture/before")" = "$(grep "^$service " "$fixture/after")" ]; then
        want=no kept=kept
        stale=1
    else
        want=yes kept=recreated
    fi
    grep -q "$service has the configured ${pair##*:}: $want" "$fixture/secrets-rotated.log" ||
        { cat "$fixture/secrets-rotated.log"; fail "$service was $kept, but the doctor does not say $want"; }
    echo "INFO: after changing ${pair##*:}, a redeploy $kept $service"
done
test "$rotated" -eq "$stale" || fail "secrets-runtime exited $rotated"
grep -q '^controller ' "$fixture/before" && [ "$(grep '^controller ' "$fixture/before")" != "$(grep '^controller ' "$fixture/after")" ] ||
    fail "a changed Controller secret did not recreate the Controller"
quiet recreate dc new up -d --no-deps --force-recreate grpc-certificates tailscale postgres
quiet secrets-recreated check_secrets
# Not running, and an unset authentication key.
dc new stop tailscale >/dev/null 2>&1
if check_secrets > "$fixture/secrets-stopped.log" 2>&1; then fail "a stopped service passed"; fi
grep -q 'tailscale: not checked, it is not running' "$fixture/secrets-stopped.log" || fail "stopped: no message"
secret[authkey]=
write_env new "$every" "$net" "$gateway" 10.253.248.8/29
quiet unset dc new up -d --no-deps --force-recreate tailscale
quiet secrets-unset check_secrets
no_leak
echo "PASS: secrets-runtime says yes only for the containers that have the configured value"

# The images that hold a mounted secret in a real deployment can run \`cat\`.
postgres=$(sed -n 's/^    image: ${NEST_POSTGRES_IMAGE:-\(.*\)}$/\1/p' compose.dokploy.yaml)
lego=$(sed -n 's/.*NEST_LEGO_IMAGE:-\([^}]*\)}.*/\1/p' compose.build.yaml)
for real in "$postgres" "$lego" "$image"; do
    docker run --rm --network none --entrypoint cat "$real" /etc/hostname >/dev/null || fail "$real has no cat"
done
echo "PASS: the postgres, tailscale and ACME client images can run cat"

# 4. The profile off: this revision needs no range and replaces nothing but the guard.
dc new down --timeout 1 >/dev/null 2>&1
write_env old local-db,migrate "$subnet" 10.253.248.3 ""
quiet off-old dc old up -d --wait
cp "$old/.env" "$new/.env"
containers | grep -v '^migrate ' > "$fixture/before"
networks >> "$fixture/before"
quiet off-new default_command new
quiet off-guard guard_first new
{ containers | grep -v '^migrate '; networks; } > "$fixture/after"
diff "$fixture/before" "$fixture/after" || fail "this revision changed a deployment without public-grpc"
echo "PASS: without public-grpc no range is needed and no container is replaced"
exit "$missed"
