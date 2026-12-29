#!/usr/bin/env bash
# The local-db PostgreSQL's internal CA (#432, docs/source/database-tls.md), with the
# real postgres image, the postgres-tls service, migrate and the Controller:
#
#   0. upgrade: a cluster that the previous revision's postgres service initialized
#      (same image, volume, target and settings, no TLS) is reused as is by this
#      revision: same data volume, same system identifier, its record intact, and
#      no initdb;
#   1. that deployment, with no TLS setting, comes up with verify-full TLS:
#      NEST_DATABASE_TLS_REQUIRED=true is satisfied by the internal CA alone, the
#      server key is 0600 postgres with no warning, the CA key is in a volume only
#      postgres-tls mounts, and plaintext TCP is refused;
#   2. leaf rotation with a forced short lifetime: the certificate is reissued at two
#      thirds of its lifetime and PostgreSQL reloads it (SIGHUP) without a restart;
#      the Controller's existing connections survive, new verified connections from
#      the Controller's container never fail, and the running Controller reconnects
#      over the new certificate after its connections are cut;
#   3. CA rotation: the new CA signs, the old one stays trusted until retire-ca, and
#      the Controller keeps working throughout;
#   4. the deploy doctor's runtime and preflight checks pass, and nothing in the logs
#      is key material.
#
# Needs Docker, openssl and the image in NEST_CONTROLLER_IMAGE. Contacts no real
# host; the password is a throwaway fixture.
set -euo pipefail

cd "$(dirname "$0")/.."
fixture=$(mktemp -d)
. tests/smoke_isolation.sh
export COMPOSE_PROJECT_NAME=$(smoke_name nest-postgres-internal-ca-smoke)
export NEST_CONTROLLER_IMAGE=${NEST_CONTROLLER_IMAGE:-nest-controller:test}
# Not the default origin network, which smoke_compose_env.sh uses: they can run side by side.
export NEST_GRPC_ORIGIN_SUBNET=10.253.246.0/28 NEST_GRPC_GATEWAY_ADDRESS=10.253.246.2
compose=(docker compose -f compose.dokploy.yaml -f compose.build.yaml --env-file "$fixture/.env" --profile local-db --profile migrate)
lifetime=120 # seconds: reissued after 80, looked at every 10

# Ends the probe of part 2 if it still runs as this shell's own job.
probe=
stop_probe() {
    local pid=$probe
    probe=
    [[ -n $pid && " $(jobs -pr | tr '\n' ' ')" == *" $pid "* ]] && kill "$pid"
}
cleanup() {
    status=$?
    stop_probe || true
    docker rm -f "$COMPOSE_PROJECT_NAME-previous" >/dev/null 2>&1 || true
    if [ "$status" -ne 0 ]; then
        "${compose[@]}" logs --no-color --tail 80 postgres-tls postgres controller migrate 2>/dev/null || true
    fi
    "${compose[@]}" down --timeout 20 --volumes >/dev/null 2>&1 || true
    rm -rf "$fixture"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

password="smoke-$(openssl rand -hex 12)"
{
    printf "COMPOSE_PROFILES='local-db,migrate'\n"
    printf "NEST_DATABASE_PASSWORD='%s'\n" "$password"
    printf "NEST_DATABASE_REQUIRED='true'\n"
    printf "NEST_DATABASE_TLS_REQUIRED='true'\n"
    printf "NEST_DATABASE_URL='postgresql://nest@postgres:5432/nest'\n"
    printf "NEST_EXECUTOR='local'\n"
    printf "NEST_CONTROLLER_LOCAL_EXECUTION='true'\n"
    printf "NEST_CONTROLLER_ALLOW_PLAINTEXT='true'\n"
    printf "NEST_TAILSCALE_AUTHKEY=''\n"
    printf "NEST_POSTGRES_TLS_LEAF_LIFETIME='%ss'\n" "$lifetime"
} >"$fixture/.env"
chmod 600 "$fixture/.env"

log_has() { # service pattern
    local out
    out=$("${compose[@]}" logs --no-color "$1")
    grep -q -- "$2" <<<"$out"
}
psql_local() { "${compose[@]}" exec -T postgres psql -U nest -d nest -tAc "$1"; }
migrate() { "${compose[@]}" run --rm --no-deps --pull never migrate "$@"; }
served_fingerprint() {
    "${compose[@]}" exec -T postgres sh -c \
        'openssl s_client -starttls postgres -connect 127.0.0.1:5432 </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256'
}
current_fingerprint() {
    "${compose[@]}" exec -T postgres-tls sh -c \
        'openssl x509 -noout -fingerprint -sha256 -in /var/lib/nest-postgres-tls/current/server.crt'
}
# One RPC with a session token no one issued: the Controller looks it up in the
# database, so UNAUTHENTICATED means its pool reached the server and UNAVAILABLE
# that it did not.
controller_reaches_database() {
    "${compose[@]}" exec -T controller python - <<'PY'
import sys

import grpc

from nest.proto import execution_pb2, execution_pb2_grpc

stub = execution_pb2_grpc.ExecutionServiceStub(grpc.insecure_channel("127.0.0.1:50051"))
try:
    stub.ListEligibleProjects(
        execution_pb2.ListEligibleProjectsRequest(),
        metadata=[("authorization", "Bearer internal-ca-smoke-probe")],
        timeout=15,
    )
except grpc.RpcError as error:
    print(error.code().name)
    sys.exit(0 if error.code() == grpc.StatusCode.UNAUTHENTICATED else 1)
sys.exit(1)
PY
}
controller_backends() {
    psql_local "SELECT string_agg(a.pid::text || ':' || s.ssl::text, ',' ORDER BY a.pid)
                FROM pg_stat_activity a JOIN pg_stat_ssl s USING (pid)
                WHERE a.application_name = 'nest-controller'"
}
postgres_state() {
    docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' \
        "$("${compose[@]}" ps --quiet postgres)"
}

# --- 0. An existing cluster from the previous revision -------------------------------
# The previous revision's postgres service: the same image, settings and volume (with
# Compose's labels, as Compose created it), its own entrypoint and no TLS.
"${compose[@]}" config --quiet
image=$("${compose[@]}" config --format json | python3 -c 'import json, sys; print(json.load(sys.stdin)["services"]["postgres"]["image"])')
volume=${COMPOSE_PROJECT_NAME}_postgres-data
docker volume create --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" \
    --label com.docker.compose.volume=postgres-data "$volume" >/dev/null
printf '%s' "$password" >"$fixture/pgpass"
chmod 644 "$fixture/pgpass"
docker run -d --name "$COMPOSE_PROJECT_NAME-previous" -v "$volume:/var/lib/postgresql/data" \
    -v "$fixture/pgpass:/run/secrets/nest_database_password:ro" \
    -e POSTGRES_DB=nest -e POSTGRES_USER=nest \
    -e POSTGRES_PASSWORD_FILE=/run/secrets/nest_database_password \
    -e POSTGRES_INITDB_ARGS='--encoding=UTF8 --locale=C.UTF-8 --auth-host=scram-sha-256' \
    "$image" >/dev/null
previous_sql() { docker exec "$COMPOSE_PROJECT_NAME-previous" psql -U nest -d nest -tAc "$1"; }
for _ in $(seq 60); do
    previous_sql 'SELECT 1' >/dev/null 2>&1 && docker logs "$COMPOSE_PROJECT_NAME-previous" 2>&1 \
        | grep -q 'PostgreSQL init process complete' && break
    sleep 1
done
previous_sql "CREATE TABLE upgrade_marker (id text PRIMARY KEY); INSERT INTO upgrade_marker VALUES ('kept')" >/dev/null
system_id=$(previous_sql 'SELECT system_identifier FROM pg_control_system()')
volume_created=$(docker volume inspect --format '{{.CreatedAt}}' "$volume")
docker stop --time 30 "$COMPOSE_PROJECT_NAME-previous" >/dev/null
docker rm "$COMPOSE_PROJECT_NAME-previous" >/dev/null

# --- 1. This revision on that cluster, no TLS setting --------------------------------
"${compose[@]}" up -d --pull missing --no-deps --wait --wait-timeout 180 postgres-tls postgres
test "$(psql_local 'SELECT system_identifier FROM pg_control_system()')" = "$system_id" \
    || fail "the upgrade re-initialized the cluster"
test "$(psql_local "SELECT id FROM upgrade_marker")" = kept || fail "the upgrade lost the existing record"
log_has postgres 'PostgreSQL init process complete' && fail "initdb ran on an existing cluster"
log_has postgres 'Skipping initialization' || fail "the image did not reuse the existing data directory"
test "$(docker volume inspect --format '{{.CreatedAt}}' "$volume")" = "$volume_created" \
    || fail "the data volume was replaced"
test "$(docker volume ls --quiet --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" | grep -c data)" = 1 \
    || fail "a second data volume appeared: $(docker volume ls --quiet --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")"
echo "PASS: upgrade reuses the existing cluster: same volume and system identifier, no initdb"
migrate
"${compose[@]}" up -d --no-build --pull never --no-deps --wait --wait-timeout 90 controller

log_has postgres 'TLS required for TCP connections (certificate from the internal CA' \
    || fail "the server did not start with the internal CA's certificate"
log_has postgres 'nest-postgres: warning' && fail "the server logged a warning about its key"
log_has postgres-tls "created this deployment's database CA" || fail "no CA was created"
"${compose[@]}" exec -T postgres sh -euc '
    tls=/var/lib/nest-postgres-tls
    test "$(stat -c %a:%U:%G "$tls")" = 750:root:postgres
    test "$(stat -c %a:%U "$tls/current/server.key")" = 600:postgres
    test ! -e /var/lib/nest-postgres-tls-ca
    test "$(psql -U nest -d nest -tAc "SHOW ssl")" = on
    test "$(psql -U nest -d nest -tAc "SHOW ssl_cert_file")" = "$tls/current/server.crt"
' || fail "server key mode, CA isolation or server settings are wrong"
"${compose[@]}" exec -T postgres-tls sh -euc '
    test "$(stat -c %a:%U /var/lib/nest-postgres-tls-ca)" = 700:root
    test "$(stat -c %a:%U /var/lib/nest-postgres-tls-ca/active/ca.key)" = 600:root
    test "$(stat -c %a:%U /var/lib/nest-database-ca/ca.crt)" = 644:root
    openssl x509 -noout -text -in /var/lib/nest-postgres-tls/current/server.crt | grep -q "DNS:postgres"
    openssl x509 -noout -text -in /var/lib/nest-postgres-tls-ca/active/ca.crt | grep -q prime256v1
' || fail "CA volume modes or certificate contents are wrong"
test "$("${compose[@]}" exec -T controller ls /var/lib/nest-database-ca)" = ca.crt \
    || fail "the Controller sees more than the CA certificate"
echo "PASS: internal CA created; server key 0600 postgres, CA key only in postgres-tls"

status=$(migrate nest-db tls-status) || fail "tls-status did not pass: $status"
for line in 'sslmode: verify-full' 'sslrootcert: /var/lib/nest-database-ca/ca.crt' \
    'tls_required: true' 'server_ssl: on' 'encrypted: true' 'verified: true'; do
    grep -qx "$line" <<<"$status" || fail "tls-status lacks '$line': $status"
done
log_has controller 'Database connected .* sslmode=verify-full tls=TLSv1\.[23]/.* tls_required=true' \
    || fail "the Controller did not log a verified TLS connection"
controller_reaches_database >/dev/null || fail "the Controller cannot reach its database"
if "${compose[@]}" exec -T -e PGPASSWORD="$password" postgres \
    psql "host=127.0.0.1 user=nest dbname=nest sslmode=disable" -tAc 'SELECT 1' 2>"$fixture/plain.err"; then
    fail "the server accepted a plaintext TCP connection"
fi
grep -q 'no encryption' "$fixture/plain.err" || fail "unexpected plaintext refusal: $(cat "$fixture/plain.err")"
echo "PASS: fresh deployment with verify-full and NEST_DATABASE_TLS_REQUIRED, no TLS settings"

python3 scripts/nest-deploy-doctor.py database-tls-runtime --project "$COMPOSE_PROJECT_NAME" \
    >"$fixture/doctor.out" || { cat "$fixture/doctor.out"; fail "database-tls-runtime"; }
grep -q '^PASS internal_ca_served' "$fixture/doctor.out" || fail "doctor: $(cat "$fixture/doctor.out")"
preflight=$(python3 scripts/nest-deploy-doctor.py preflight --project "$COMPOSE_PROJECT_NAME" \
    --env-file "$fixture/.env" 2>&1 || true)
grep -q '^PASS database_tls: verify-full to the local-db server postgres, with its internal CA' \
    <<<"$preflight" || fail "preflight database_tls: $preflight"
echo "PASS: deploy doctor runtime and preflight checks"

# --- 2. Leaf rotation without a restart ---------------------------------------------
before_state=$(postgres_state)
before_start=$(psql_local "SELECT pg_postmaster_start_time()")
before_backends=$(controller_backends)
old_fp=$(served_fingerprint)
test "$old_fp" = "$(current_fingerprint)" || fail "the server does not present the current certificate"
# New verified connections from the Controller's container, every second, across the
# rotation: any failure is downtime.
(
    while :; do
        if "${compose[@]}" exec -T controller nest-db verify >/dev/null 2>&1; then
            echo ok
        else
            echo fail
        fi
        sleep 1
    done
) >"$fixture/probe.log" &
probe=$!
deadline=$((SECONDS + lifetime + 60))
while [ "$(served_fingerprint)" = "$old_fp" ]; do
    [ "$SECONDS" -lt "$deadline" ] || fail "the server still presents the first certificate"
    sleep 3
done
sleep 5
stop_probe || fail "the probe ended early"
new_fp=$(served_fingerprint)
test "$new_fp" = "$(current_fingerprint)" || fail "the server presents a stale certificate"
log_has postgres-tls 'two thirds of its lifetime passed' || fail "no rotation was logged"
log_has postgres 'received SIGHUP, reloading configuration files' || fail "the server did not reload"
test "$(postgres_state)" = "$before_state" || fail "postgres was restarted or recreated"
test "$(psql_local "SELECT pg_postmaster_start_time()")" = "$before_start" || fail "the postmaster restarted"
grep -q fail "$fixture/probe.log" && fail "new connections failed during the rotation: $(sort "$fixture/probe.log" | uniq -c)"
test "$(grep -c ok "$fixture/probe.log")" -ge 5 || fail "too few probes: $(cat "$fixture/probe.log")"
# The Controller's connections made before the rotation are still open, encrypted.
now_backends=",$(controller_backends),"
for backend in ${before_backends//,/ }; do
    case $now_backends in *",$backend,"*) ;; *) fail "Controller connection $backend was dropped" ;; esac
done
echo "PASS: leaf reissued and reloaded without a restart; $(grep -c ok "$fixture/probe.log") verified connections, none failed"

# The running Controller reconnects over the new certificate once its connections go.
psql_local "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
            WHERE application_name = 'nest-controller'" >/dev/null
controller_reaches_database >/dev/null || fail "the Controller did not reconnect after the rotation"
after=$(controller_backends)
[ -n "$after" ] || fail "the Controller has no connection"
case ",$after," in *:false,*) fail "an unencrypted Controller connection: $after" ;; esac
for backend in ${before_backends//,/ }; do
    case ",$after," in *",${backend%%:*}:"*) fail "connection $backend was not replaced" ;; esac
done
echo "PASS: the running Controller reconnected with verify-full over the new certificate"

# --- 3. CA rotation with an overlap ---------------------------------------------------
"${compose[@]}" exec -T postgres-tls nest-postgres-tls rotate-ca
test "$("${compose[@]}" exec -T postgres-tls grep -c 'BEGIN CERTIFICATE' /var/lib/nest-database-ca/ca.crt)" = 2 \
    || fail "the previous CA is not trusted during the overlap"
deadline=$((SECONDS + 30))
until [ "$(served_fingerprint)" = "$(current_fingerprint)" ]; do
    [ "$SECONDS" -lt "$deadline" ] || fail "the server did not reload the new CA's certificate"
    sleep 2
done
controller_reaches_database >/dev/null || fail "the Controller lost its database during the overlap"
migrate nest-db verify >/dev/null || fail "migrate cannot connect during the overlap"
"${compose[@]}" exec -T postgres-tls nest-postgres-tls retire-ca
test "$("${compose[@]}" exec -T postgres-tls grep -c 'BEGIN CERTIFICATE' /var/lib/nest-database-ca/ca.crt)" = 1 \
    || fail "the previous CA is still trusted after retire-ca"
psql_local "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
            WHERE application_name = 'nest-controller'" >/dev/null
controller_reaches_database >/dev/null || fail "the Controller did not reconnect after the CA rotation"
migrate nest-db verify >/dev/null || fail "migrate cannot connect with the new CA alone"
test "$(postgres_state)" = "$before_state" || fail "postgres was restarted by the CA rotation"
echo "PASS: CA rotation with the previous CA trusted until retire-ca; no restart"

# --- 4. No key material in any log ----------------------------------------------------
# The CA key is readable only in postgres-tls, the server key only as postgres.
keys=$("${compose[@]}" exec -T postgres-tls sed -n 2p /var/lib/nest-postgres-tls-ca/active/ca.key || true)
keys+=$'\n'$("${compose[@]}" exec -T postgres sed -n 2p /var/lib/nest-postgres-tls/current/server.key || true)
[ "$(grep -c . <<<"$keys")" = 2 ] || fail "could not read the fixture keys to look for them"
logs=$("${compose[@]}" logs --no-color postgres-tls postgres controller migrate)
grep -q 'PRIVATE KEY' <<<"$logs" && fail "a private key appeared in the logs"
while IFS= read -r line; do
    grep -qF -- "$line" <<<"$logs" && fail "key material appeared in the logs"
done <<<"$keys"
grep -qF -- "$password" <<<"$logs" && fail "the password appeared in the logs"
echo "PASS: no key material or password in the logs"

echo "PASS: local-db internal CA smoke test"
