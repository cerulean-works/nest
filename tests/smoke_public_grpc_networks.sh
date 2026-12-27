#!/usr/bin/env bash
# Public gRPC gateway on a Dokploy-like multi-network host (#109, H08).
#
# On the staging host the Controller and Envoy both joined the external edge
# network (dokploy-network) as well as the internal grpc-origin network, and the
# gateway dialled the generic `controller` name. Docker resolved it to the
# Controller's edge address, so the Controller saw the gateway's edge address and
# refused every call (PERMISSION_DENIED, origin_not_allowed). This test rebuilds
# that topology with compose.dokploy.yaml plus tests/compose.dokploy-edge-fixture.yaml
# (the Controller also on the edge network, a stand-in for Traefik's PROXY v2
# passthrough, an outside client network) and runs real gRPC through the real
# Envoy, origin guard, Controller and PostgreSQL:
#
#   1. old configuration (upstream controller:50051, no resolution check): the
#      runtime doctor fails, with socket evidence of the edge path;
#   2. old upstream with the new entrypoint: the gateway refuses to start;
#   3. current configuration: the doctor passes, and from outside the verifier gets
#      UNAUTHENTICATED with `nest login` guidance, verified TLS/h2, wrong name and
#      HTTP/1.1 refused, the health path refused, and raw origin ports unreachable.
#      The Controller attributes the call to the outside client's address. Direct
#      and spoofed x-forwarded-for calls from the edge network are refused, and the
#      private Tailnet-bridge path still works. All of this holds again after a
#      restart and after the Controller and the gateway are recreated. The pair is
#      served through the layout grpc-certificate-publisher adopts (#126).
#   4. the edge proxy is recreated on another address (Dokploy's Traefik on
#      2026-12-06): the gateway, which follows it by name (NEST_GRPC_EDGE_PROXY
#      unset), admits the new address and refuses the old one without a restart,
#      and the checks of 3 pass again; a gateway pinned to the old /32 fails
#      gateway-runtime with the mismatch.
#
# Needs Docker, openssl and the image in NEST_CONTROLLER_IMAGE. Contacts no real
# host, DNS name, certificate authority or Tailnet.
set -euo pipefail

cd "$(dirname "$0")/.."
fixture=${NEST_SMOKE_FIXTURE:-$(mktemp -d)}
. tests/smoke_isolation.sh
export COMPOSE_PROJECT_NAME=$(smoke_name nest-grpc-smoke)
export NEST_CONTROLLER_IMAGE=${NEST_CONTROLLER_IMAGE:-nest-controller:test}
project=$COMPOSE_PROJECT_NAME
edge_network=$(smoke_name nest-grpc-smoke-edge)
edge_subnet=10.231.0.0/24
edge_proxy=10.231.0.7
origin_subnet=10.253.250.0/28
gateway_origin=10.253.250.3
origin_range=10.253.250.8/29
base=(docker compose -f compose.dokploy.yaml -f compose.build.yaml -f tests/compose.dokploy-edge-fixture.yaml
    --env-file "$fixture/.env" --profile local-db --profile migrate --profile public-grpc)
compose=("${base[@]}")
doctor=(python3 scripts/nest-deploy-doctor.py)

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# The job's own limit ends a stalled run with no trace (#490): no log, no cleanup. So
# this script runs its body as a child under `timeout`, in a process group of its own:
# past the limit (a run takes about 3 minutes) TERM, then KILL 15 s later, reach every
# process in the group, a re-parented one included. Then, whatever the result, the
# outer part names the command that was running, prints the services' state and logs
# and cleans up, every Docker call bounded: Docker itself may be what stalled.

# Whether $1 can be the group `timeout` made: a number above 1 that is neither this
# script's own group nor its session. If ps can't tell those, it is not.
other_group() {
    local own_group='' own_session=''
    [[ $1 =~ ^[1-9][0-9]{0,9}$ ]] && [ "$1" -gt 1 ] || return 1
    read -r own_group own_session < <(ps -o pgid=,sid= -p $$) || return 1
    [ -n "$own_session" ] && [ "$1" != "$own_group" ] && [ "$1" != "$own_session" ]
}

if [ -z "${NEST_SMOKE_FIXTURE:-}" ]; then
    limit=${NEST_SMOKE_LIMIT_SECONDS:-600}
    status=0
    NEST_SMOKE_FIXTURE=$fixture timeout --signal=TERM --kill-after=15 "$limit" bash "tests/${0##*/}" &
    group=$! # timeout leads the group of its own it creates
    wait "$group" || status=$?
    refused=
    if other_group "$group"; then
        kill -KILL -- "-$group" 2>/dev/null || true # whatever outlived the body
    else
        refused=yes # fails below, once everything is cleaned up
    fi
    if [ "$status" = 124 ] || { [ "$status" = 137 ] && [ "$SECONDS" -ge "$limit" ]; }; then
        echo "FAIL: stopped after $limit s in: $(cat "$fixture/step" 2>/dev/null)" >&2
        status=124
    fi
    bounded=(timeout -k 10 60)
    if [ "$status" -ne 0 ]; then
        "${bounded[@]}" "${compose[@]}" ps --all || true
        "${bounded[@]}" "${compose[@]}" logs --no-color --tail 80 controller grpc-gateway edge-proxy || true
    fi
    "${bounded[@]}" docker ps --all --quiet --filter "label=nest-smoke=$project" \
        | xargs -r "${bounded[@]}" docker rm -f >/dev/null 2>&1 || true
    "${bounded[@]}" "${compose[@]}" down --timeout 10 --volumes --remove-orphans >/dev/null 2>&1 || true
    "${bounded[@]}" docker network rm "$edge_network" >/dev/null 2>&1 || true
    rm -rf "$fixture"
    [ -z "$refused" ] || fail "refused to kill process group '$group'"
    exit "$status"
fi
# The body records each command before it runs, for the outer part to name a stall.
set -o functrace
trap 'printf "%s\n" "$BASH_COMMAND" > "$fixture/step"' DEBUG

# --- Fixture: an external edge network, a staging CA, the Dokploy .env -----------
docker network create --subnet "$edge_subnet" "$edge_network" >/dev/null

openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=nest-smoke-ca \
    -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign \
    -keyout "$fixture/ca.key" -out "$fixture/ca.pem" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj /CN=grpc.smoke.test \
    -keyout "$fixture/privkey.pem" -out "$fixture/leaf.csr" 2>/dev/null
printf 'subjectAltName=DNS:grpc.smoke.test\nextendedKeyUsage=serverAuth\n' > "$fixture/leaf.ext"
openssl x509 -req -in "$fixture/leaf.csr" -CA "$fixture/ca.pem" -CAkey "$fixture/ca.key" \
    -CAcreateserial -days 2 -extfile "$fixture/leaf.ext" -out "$fixture/fullchain.pem" 2>/dev/null
ssh-keygen -q -t ed25519 -N '' -C '' -f "$fixture/id_ed25519"

write_env() {
    {
        printf "NEST_DATABASE_URL='postgresql://nest@postgres:5432/nest'\n"
        printf "NEST_DATABASE_PASSWORD='%s'\n" "smoke-$(openssl rand -hex 8)"
        printf "NEST_DATABASE_REQUIRED='true'\n"
        printf "NEST_TAILSCALE_AUTHKEY=''\n"
        printf "NEST_EXECUTOR='slurm'\n"
        printf "NEST_SSH_CONFIG='%s'\n" 'Host fixture-hpc\n    HostName fixture.example\n    User svc-nest\n    IdentityFile ~/.ssh/id_nest\n    IdentitiesOnly yes\n    BatchMode yes\n    StrictHostKeyChecking yes'
        printf "NEST_SSH_PRIVATE_KEY='%s'\n" "$(awk '{printf "%s\\n", $0}' "$fixture/id_ed25519")"
        printf "NEST_SSH_KNOWN_HOSTS_DATA='fixture.example %s'\n" "$(cat "$fixture/id_ed25519.pub")"
        printf "NEST_PLATFORMS_ENV='%s'\n" 'NEST_PLATFORMS=lab\nNEST_PLATFORM_LAB_NAME=Lab cluster\nNEST_PLATFORM_LAB_OPERATOR=example-university\nNEST_PLATFORM_LAB_LOGIN_NODES=fixture-hpc\nNEST_PLATFORM_LAB_SSH_USER=svc-nest\nNEST_PLATFORM_LAB_ACCOUNT=lab\nNEST_PLATFORM_LAB_WORKDIR=/home/svc-nest/nest'
        # The bounded pilot, exactly as docs/source/public-grpc-gateway.md asks.
        printf "NEST_PUBLIC_PILOT='true'\n"
        printf "NEST_CONTROLLER_AUTH='session'\n"
        printf "NEST_EXECUTION_REGISTRY='required'\n"
        printf "NEST_LIMIT_BATCH_SCRIPTS='refuse'\n"
        printf "NEST_CONTROLLER_ALLOW_PLAINTEXT='true'\n"
        printf "NEST_ENVIRONMENT_TIMEOUT='540'\n"
        printf "NEST_GRPC_ORIGIN_SUBNET='%s'\n" "$origin_subnet"
        printf "NEST_GRPC_ORIGIN_IP_RANGE='%s'\n" "$origin_range"
        printf "NEST_GRPC_GATEWAY_ADDRESS='%s'\n" "$gateway_origin"
        printf "NEST_GRPC_TRUSTED_PROXIES='%s/32'\n" "$gateway_origin"
        printf "NEST_GRPC_ALLOWED_PEERS='%s'\n" "$1"
        printf "NEST_GRPC_EDGE_NETWORK='%s'\n" "$edge_network"
        # NEST_GRPC_EDGE_PROXY unset: the gateway follows the stand-in by its name on
        # the edge network, as it follows dokploy-traefik on the Dokploy host.
        printf "NEST_GRPC_EDGE_PROXY_NAME='edge-proxy'\n"
        printf "NEST_SMOKE_EDGE_PROXY_ADDRESS='%s'\n" "$edge_proxy"
        printf "NEST_GRPC_PUBLIC_HOST='grpc.smoke.test'\n"
    } > "$fixture/.env"
    chmod 600 "$fixture/.env"
}

# Networks first, so the Tailnet bridge's subnet can go into the allowlist.
write_env "$gateway_origin/32"
# #246: the gRPC services run images with their scripts baked in, built here once.
"${compose[@]}" build --quiet grpc-gateway grpc-certificate-publisher postgres-tls
"${compose[@]}" up --no-start --no-build --pull missing --no-deps image-guard postgres controller grpc-gateway edge-proxy >/dev/null 2>&1
tailnet_subnet=$(docker network inspect --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}' "${project}_tailnet")
[ -n "$tailnet_subnet" ] || fail "no Tailnet bridge subnet"
outside_subnet=$(docker network inspect --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}' "${project}_outside")
# Exactly the gateway and the Tailnet bridge: never the edge network.
write_env "$gateway_origin/32,$tailnet_subnet"

# The gateway's certificate, as the ACME client installs it (group 101, 0640 key).
docker run --rm --user 0 --entrypoint sh -v "${project}_grpc-certificates:/certs" \
    -v "$fixture:/src:ro" envoyproxy/envoy:v1.36.2 -euc '
        cp /src/fullchain.pem /src/privkey.pem /certs/
        chown 0:101 /certs/fullchain.pem /certs/privkey.pem
        chmod 0644 /certs/fullchain.pem
        chmod 0640 /certs/privkey.pem'

# #126: the real publisher service adopts that pair as a generation, unchanged, and
# the gateway's user (101) reads it through the stable names; every TLS check below
# then runs on the published layout.
"${compose[@]}" run --rm --no-deps --pull never grpc-certificate-publisher --once
# The fixture directory is private to the runner, so the bytes are compared by hash.
docker run --rm --user 101:101 --entrypoint sh -v "${project}_grpc-certificates:/certs:ro" \
    -e "CHAIN_SHA=$(sha256sum < "$fixture/fullchain.pem" | cut -d' ' -f1)" \
    -e "KEY_SHA=$(sha256sum < "$fixture/privkey.pem" | cut -d' ' -f1)" \
    envoyproxy/envoy:v1.36.2 -euc '
        [ "$(readlink /certs/fullchain.pem)" = current/fullchain.pem ]
        [ "$(readlink /certs/privkey.pem)" = current/privkey.pem ]
        [ "$(sha256sum < /certs/fullchain.pem | cut -d" " -f1)" = "$CHAIN_SHA" ]
        [ "$(sha256sum < /certs/privkey.pem | cut -d" " -f1)" = "$KEY_SHA" ]
        ! ls /certs/inbox >/dev/null 2>&1' \
    || fail "the publisher did not adopt the pair readably for the gateway"
echo "PASS: the publisher adopted the existing pair; the gateway user reads it through current/"

# The operator --publish path of docs/source/public-grpc-gateway.md, run exactly as
# documented against the running service (read-only root, tmpfs /tmp): a renewed
# pair for the same name, which every TLS check below then serves.
mkdir "$fixture/pair"
openssl req -newkey rsa:2048 -nodes -subj /CN=grpc.smoke.test \
    -keyout "$fixture/pair/privkey.pem" -out "$fixture/pair.csr" 2>/dev/null
openssl x509 -req -in "$fixture/pair.csr" -CA "$fixture/ca.pem" -CAkey "$fixture/ca.key" \
    -CAcreateserial -days 3 -extfile "$fixture/leaf.ext" -out "$fixture/pair/fullchain.pem" 2>/dev/null
"${compose[@]}" up -d --no-build --pull never --no-deps grpc-certificate-publisher
dc() { "${compose[@]}" "$@"; }
tar -C "$fixture/pair" -cf - fullchain.pem privkey.pem \
  | dc exec -T grpc-certificate-publisher sh -euc '
      umask 077; d=$(mktemp -d); trap "rm -rf \"$d\"" EXIT
      tar --no-same-owner --no-same-permissions -C "$d" -xf -
      /bin/sh /opt/nest-grpc/publish-certificate.sh --publish "$d"' 2> "$fixture/publish.txt" \
    || { cat "$fixture/publish.txt"; fail "the documented --publish command failed"; }
cat "$fixture/publish.txt"
grep -q '^nest-grpc-publisher: published generation 000002-' "$fixture/publish.txt" \
    || fail "the documented --publish command did not publish a new generation"
docker run --rm --user 101:101 --entrypoint sh -v "${project}_grpc-certificates:/certs:ro" \
    -e "CHAIN_SHA=$(sha256sum < "$fixture/pair/fullchain.pem" | cut -d' ' -f1)" \
    -e "KEY_SHA=$(sha256sum < "$fixture/pair/privkey.pem" | cut -d' ' -f1)" \
    envoyproxy/envoy:v1.36.2 -euc '
        [ "$(sha256sum < /certs/fullchain.pem | cut -d" " -f1)" = "$CHAIN_SHA" ]
        [ "$(sha256sum < /certs/privkey.pem | cut -d" " -f1)" = "$KEY_SHA" ]' \
    || fail "the published pair is not the one the gateway user reads"
if dc exec -T grpc-certificate-publisher sh -c 'ls -A /tmp | grep -q .'; then
    fail "the streamed pair was left in the publisher's /tmp"
fi
echo "PASS: the documented operator --publish command published a renewed pair"

"${compose[@]}" up -d --no-build --pull never --wait --wait-timeout 120 postgres
"${compose[@]}" run --rm --no-deps --pull never migrate >/dev/null

start_controller() {
    "${compose[@]}" up -d --no-build --pull never --no-deps --wait --wait-timeout 90 "$@" controller
}

# The external client: on the outside network only, as from the Internet.
outside() {
    docker run --rm --network "${project}_outside" \
        -v "$PWD/scripts:/scripts:ro" -v "$fixture/ca.pem:/fixture/ca.pem:ro" \
        --entrypoint python "$NEST_CONTROLLER_IMAGE" "$@"
}

# One credential-free call straight to the Controller from a container on `network`.
probe() {
    local network=$1
    shift
    docker run --rm --network "$network" -v "$PWD/tests:/tests:ro" \
        --entrypoint python "$NEST_CONTROLLER_IMAGE" /tests/grpc_origin_probe.py "$@"
}

container_ip() { # service network
    docker inspect --format "{{(index .NetworkSettings.Networks \"$2\").IPAddress}}" \
        "$("${compose[@]}" ps --quiet "$1")"
}

# --- 1. The old configuration reproduces the staging failure ----------------------
cat > "$fixture/old-upstream.yaml" <<'EOF'
services:
  grpc-gateway:
    environment:
      NEST_GRPC_UPSTREAM: controller:50051
      NEST_GRPC_ORIGIN_SUBNET: ""
EOF
compose=("${base[@]}" -f "$fixture/old-upstream.yaml")
start_controller
# The edge proxy first: the gateway resolves it by name at start and refuses to start
# while the name does not resolve.
"${compose[@]}" up -d --no-build --pull never --no-deps edge-proxy
"${compose[@]}" up -d --no-build --pull never --no-deps grpc-gateway
sleep 3
controller_edge=$(container_ip controller "$edge_network")
if "${doctor[@]}" gateway-runtime --project "$project" > "$fixture/old-doctor.txt"; then
    cat "$fixture/old-doctor.txt"
    fail "the doctor passed the old upstream configuration"
fi
cat "$fixture/old-doctor.txt"
grep -q '^FAIL upstream_setting: ' "$fixture/old-doctor.txt" || fail "old upstream not flagged"
grep -q '^FAIL upstream_alias: controller is a Controller name on ' "$fixture/old-doctor.txt" \
    || fail "the generic name on the edge network was not flagged"
if grep -q "^FAIL upstream_dns: .*$controller_edge" "$fixture/old-doctor.txt"; then
    # The staging failure, reproduced: Docker resolved `controller` to the edge address.
    outside /scripts/verify-public-grpc.py grpc.smoke.test:443 --ca-file /fixture/ca.pem \
        > "$fixture/old-verify.txt" && fail "the old configuration passed external verification"
    grep -q 'expected UNAUTHENTICATED, got PERMISSION_DENIED' "$fixture/old-verify.txt" \
        || { cat "$fixture/old-verify.txt"; fail "expected the staging PERMISSION_DENIED"; }
    grep -q "^FAIL private_path: the probe connected [0-9.]* -> $controller_edge:50051" "$fixture/old-doctor.txt" \
        || fail "no socket evidence of the edge path"
    echo "PASS: old configuration reproduces #109 (edge address, PERMISSION_DENIED)"
else
    echo "PASS: old configuration flagged by the doctor (this Docker resolved the generic name to grpc-origin)"
fi

# --- 2. The old upstream with the new entrypoint never starts ---------------------
cat > "$fixture/old-upstream.yaml" <<'EOF'
services:
  grpc-gateway:
    environment:
      NEST_GRPC_UPSTREAM: controller:50051
EOF
"${compose[@]}" up -d --no-build --pull never --no-deps --force-recreate grpc-gateway
gateway=$("${compose[@]}" ps --all --quiet grpc-gateway)
for _ in $(seq 30); do
    [ "$(docker inspect --format '{{.RestartCount}}' "$gateway")" -ge 1 ] && break
    sleep 1
done
# The whole log first: `docker logs | grep -q` fails under pipefail when grep exits
# at the match and docker logs, still writing, gets SIGPIPE.
gateway_log=$(docker logs "$gateway" 2>&1)
grep -q "resolves to .*outside grpc-origin ($origin_subnet)\|resolves to $controller_edge" <<<"$gateway_log" \
    || { tail -5 <<<"$gateway_log"; fail "the gateway did not refuse a non-origin upstream"; }
echo "PASS: an upstream resolving outside grpc-origin stops the gateway before Envoy starts"

# --- 3. The current configuration ---------------------------------------------------
compose=("${base[@]}")
"${compose[@]}" up -d --no-build --pull never --no-deps --force-recreate grpc-gateway

check_current() {
    local label=$1 report since
    # Nanoseconds: the previous phase's Tailnet probe can end in the same second.
    since=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)
    report="$fixture/doctor-$label.txt"
    for _ in $(seq 20); do
        "${doctor[@]}" gateway-runtime --project "$project" > "$report" && break
        sleep 1
    done
    cat "$report"
    grep -q '^FAIL' "$report" && fail "[$label] the runtime doctor failed"
    grep -q "^PASS private_path: probe $gateway_origin:[0-9]* -> [0-9.]*:50051 seen from both ends" "$report" \
        || fail "[$label] no socket evidence of the private path"

    local controller_edge controller_origin gateway_edge
    controller_edge=$(container_ip controller "$edge_network")
    controller_origin=$(container_ip controller "${project}_grpc-origin")
    gateway_edge=$(container_ip grpc-gateway "$edge_network")
    outside /scripts/verify-public-grpc.py grpc.smoke.test:443 --ca-file /fixture/ca.pem \
        --origin "$controller_edge:50051" --origin "$controller_origin:50051" \
        --origin "$gateway_edge:8443" --timeout 5 > "$fixture/verify-$label.txt" \
        || { cat "$fixture/verify-$label.txt"; fail "[$label] external verification failed"; }
    cat "$fixture/verify-$label.txt"
    python3 - "$fixture/verify-$label.txt" "$controller_edge" "$controller_origin" "$gateway_edge" <<'PY'
import json, sys
path, controller_edge, controller_origin, gateway_edge = sys.argv[1:]
results = {}
for line in open(path):
    record = json.loads(line)
    if "check" in record:
        results[record["check"]] = record["passed"]
expected = {
    "tls", "tls_wrong_name_refused", "tls_http1_only_not_h2", "unauthenticated_refused",
    "non_nest_path_refused", f"origin_unreachable_{controller_edge}:50051",
    f"origin_unreachable_{controller_origin}:50051", f"origin_unreachable_{gateway_edge}:8443",
}
missing = expected - {name for name, passed in results.items() if passed}
assert not missing, f"checks not passed: {sorted(missing)}"
PY

    # The Controller attributed the call to the outside client (the address Traefik's
    # PROXY header named, forwarded by Envoy), not to the gateway or the edge proxy.
    "${compose[@]}" logs --no-color --since "$since" controller > "$fixture/controller-$label.log"
    python3 - "$fixture/controller-$label.log" "$outside_subnet" <<'PY'
import ipaddress, re, sys
log, subnet = open(sys.argv[1]).read(), ipaddress.ip_network(sys.argv[2])
clients = re.findall(r"RPC started method=ListEligibleProjects client=(\S+)", log)
assert clients, "no ListEligibleProjects call reached the Controller"
for client in clients:
    assert ipaddress.ip_address(client) in subnet, f"call attributed to {client}, not {subnet}"
print(f"PASS: calls attributed to the outside client: {sorted(set(clients))}")
PY

    # Direct calls from the edge network, with and without a forged x-forwarded-for.
    local direct spoofed tailnet
    direct=$(probe "$edge_network" "controller:50051")
    spoofed=$(probe "$edge_network" "controller:50051" --forwarded-for "$gateway_origin")
    for answer in "$direct" "$spoofed"; do
        [ "$answer" = '{"code": "PERMISSION_DENIED", "kind": "origin_not_allowed", "login_guidance": false}' ] \
            || fail "[$label] a direct edge-network call was not refused: $answer"
    done
    # The private Tailnet-bridge path (Tailscale Serve's `controller:50051`) still works.
    tailnet=$(probe "${project}_tailnet" "controller:50051")
    [ "$tailnet" = '{"code": "UNAUTHENTICATED", "kind": "", "login_guidance": true}' ] \
        || fail "[$label] the Tailnet bridge path changed: $tailnet"
    echo "PASS: [$label] gateway path, refusals and Tailnet path"
}

check_current deploy
grep -q "RPC refused: connection from outside NEST_GRPC_ALLOWED_PEERS" \
    <<<"$("${compose[@]}" logs --no-color controller)" \
    || fail "the direct edge-network calls left no refusal in the Controller log"

"${compose[@]}" restart controller >/dev/null
start_controller
check_current restart
# A recreated Controller with a different grpc-origin address: nothing pins it, and
# Envoy follows the alias (STRICT_DNS) without a restart.
previous=$(container_ip controller "${project}_grpc-origin")
"${compose[@]}" stop --timeout 10 controller >/dev/null
placeholder=$(docker run -d --label "nest-smoke=$project" --network "${project}_grpc-origin" --ip "$previous" \
    --entrypoint sleep envoyproxy/envoy:v1.36.2 600)
start_controller --force-recreate
current=$(container_ip controller "${project}_grpc-origin")
[ "$current" != "$previous" ] || fail "the recreated Controller kept $previous"
echo "PASS: recreated Controller moved from $previous to $current on grpc-origin"
check_current recreate-controller
docker rm -f "$placeholder" >/dev/null

# --- 4. The edge proxy is recreated on another address (2026-12-06) ----------------
# Dokploy recreated Traefik and its address on dokploy-network moved; a gateway
# pinned to the old /32 refused every connection. Following the name, the running
# gateway re-resolves it, rewrites its RBAC peer and Envoy reloads it, with no
# restart; the old address is no longer admitted.
gateway_state() {
    "${compose[@]}" exec -T grpc-gateway cat /tmp/nest-grpc/edge-proxy.state 2>/dev/null || true
}
gateway_started=$(docker inspect --format '{{.State.StartedAt}}' "$("${compose[@]}" ps --quiet grpc-gateway)")
gateway_state | grep -qx "peer=$edge_proxy/32" || { gateway_state; fail "the gateway does not enforce $edge_proxy/32"; }
old_edge_proxy=$edge_proxy
edge_proxy=10.231.0.219 # far above the addresses Docker hands out on this network
# Only this line changes (write_env would also draw a new database password).
sed -i "s|^NEST_SMOKE_EDGE_PROXY_ADDRESS=.*|NEST_SMOKE_EDGE_PROXY_ADDRESS='$edge_proxy'|" "$fixture/.env"
"${compose[@]}" up -d --no-build --pull never --no-deps --force-recreate edge-proxy
[ "$(container_ip edge-proxy "$edge_network")" = "$edge_proxy" ] || fail "the edge proxy did not move"
for _ in $(seq 60); do
    state=$(gateway_state)
    grep -qx "status=ok" <<<"$state" && grep -qx "peer=$edge_proxy/32" <<<"$state" && break
    sleep 1
done
grep -qx "status=ok" <<<"$state" && grep -qx "peer=$edge_proxy/32" <<<"$state" \
    || { echo "$state"; "${compose[@]}" logs --no-color --tail 20 grpc-gateway; fail "the gateway did not follow the edge proxy"; }
[ "$(docker inspect --format '{{.State.StartedAt}}' "$("${compose[@]}" ps --quiet grpc-gateway)")" = "$gateway_started" ] \
    || fail "the gateway restarted to follow the edge proxy"
# Captured whole, as above: the move is followed by more gateway log lines.
gateway_log=$("${compose[@]}" logs --no-color grpc-gateway)
grep -q "moved from $old_edge_proxy/32 to $edge_proxy/32" <<<"$gateway_log" || fail "no log of the edge proxy move"
"${compose[@]}" exec -T grpc-gateway /bin/sh /opt/nest-grpc/gateway-entrypoint.sh --health \
    || fail "the gateway's health check failed after following the edge proxy"
echo "PASS: the running gateway followed the edge proxy from $old_edge_proxy to $edge_proxy"

# #246: nothing the gRPC services run comes from the checkout, so a redeploy that
# re-clones it cannot empty /opt/nest-grpc under a container it does not recreate.
for service in grpc-gateway grpc-certificate-publisher; do
    container=$("${compose[@]}" ps --quiet "$service")
    binds=$(docker inspect --format '{{range .Mounts}}{{if eq .Type "bind"}}{{.Source}} {{end}}{{end}}' "$container")
    [ -z "$binds" ] || fail "$service bind-mounts $binds"
    files=$(docker exec "$container" ls /opt/nest-grpc | sort | tr '\n' ' ')
    [ "$files" = "envoy.yaml.template gateway-entrypoint.sh publish-certificate.sh renew-certificate.sh " ] \
        || fail "$service has /opt/nest-grpc: $files"
done
"${compose[@]}" exec -T grpc-certificate-publisher /bin/sh /opt/nest-grpc/publish-certificate.sh --status \
    > "$fixture/status.txt" || { cat "$fixture/status.txt"; fail "publish-certificate.sh --status failed"; }
echo "PASS: the gateway and publisher run their scripts from the image, not a bind of the checkout"
# A container on the old address is refused at the gateway's RBAC, before TLS.
stray=$(docker run -d --label "nest-smoke=$project" --network "$edge_network" --ip "$old_edge_proxy" \
    --entrypoint sleep "$NEST_CONTROLLER_IMAGE" 600)
if docker exec "$stray" python -c "
import socket, ssl
ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
with socket.create_connection(('nest-grpc-gateway', 8443), timeout=10) as raw:
    raw.sendall(b'\r\n\r\n\x00\r\nQUIT\n\x21\x11\x00\x0c' + bytes(12))
    ctx.wrap_socket(raw, server_hostname='grpc.smoke.test')
" 2>/dev/null; then
    fail "the gateway still admits the edge proxy's old address $old_edge_proxy"
fi
docker rm -f "$stray" >/dev/null
echo "PASS: the old edge proxy address $old_edge_proxy is refused"
check_current edge-moved

# The same move with the address pinned, as before this change: gateway-runtime
# names the mismatch.
cat > "$fixture/pinned-edge.yaml" <<EOF
services:
  grpc-gateway:
    environment:
      NEST_GRPC_EDGE_PROXY: $old_edge_proxy/32
EOF
compose=("${base[@]}" -f "$fixture/pinned-edge.yaml")
"${compose[@]}" up -d --no-build --pull never --no-deps --force-recreate grpc-gateway
stale="FAIL edge_proxy_runtime: pinned by NEST_GRPC_EDGE_PROXY=$old_edge_proxy/32: Envoy admits $old_edge_proxy/32 but $project-edge-proxy-1 is $edge_proxy/32"
for _ in $(seq 20); do
    if "${doctor[@]}" gateway-runtime --project "$project" > "$fixture/pinned-doctor.txt"; then
        cat "$fixture/pinned-doctor.txt"
        fail "the doctor passed a gateway pinned to the edge proxy's old address"
    fi
    grep -qF "$stale" "$fixture/pinned-doctor.txt" && break # once Envoy's admin port answers
    sleep 1
done
grep -qF "$stale" "$fixture/pinned-doctor.txt" \
    || { cat "$fixture/pinned-doctor.txt"; fail "the stale pinned peer was not reported"; }
echo "PASS: gateway-runtime reports a gateway pinned to the edge proxy's old address"
compose=("${base[@]}")

# A recreated gateway resolves the edge proxy's current address at start.
"${compose[@]}" up -d --no-build --pull never --no-deps --force-recreate grpc-gateway
check_current recreate-gateway
gateway_state | grep -qx "peer=$edge_proxy/32" || fail "the recreated gateway does not enforce $edge_proxy/32"

echo "PASS: public gRPC gateway on a Dokploy-like multi-network host"
