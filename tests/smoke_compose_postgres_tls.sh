#!/usr/bin/env bash
# Verified PostgreSQL TLS for the bundled local-db profile of compose.dokploy.yaml
# (#127), with a real PostgreSQL and the real Controller image:
#
#   1. an existing plaintext deployment (NEST_POSTGRES_TLS=off, today's default) with
#      data in its volume;
#   2. upgrade in place: NEST_POSTGRES_TLS=required on the server and
#      NEST_DATABASE_TLS_REQUIRED=true with the deployment's own CA on the clients.
#      migrate and the Controller connect with verify-full; pg_stat_ssl shows every
#      TCP session of the role encrypted; the data survived; a plaintext client is
#      refused by the server; no host port; no secret in any log;
#   3. fail closed: another deployment's CA, a certificate for the wrong host name,
#      an expired certificate, the server without TLS, and the server asked for TLS
#      without its certificate, which then does not start at all;
#   4. rollback: both settings back to off; the same volume and data serve plaintext
#      again, as before step 2.
#
# Needs Docker, openssl and the image in NEST_CONTROLLER_IMAGE. Every certificate,
# key and password is a throwaway fixture made here; nothing real is contacted.
set -euo pipefail

cd "$(dirname "$0")/.."
fixture=$(mktemp -d)
export COMPOSE_PROJECT_NAME=nest-db-tls-smoke
export NEST_CONTROLLER_IMAGE=${NEST_CONTROLLER_IMAGE:-nest-controller:test}
compose=(docker compose -f compose.dokploy.yaml --env-file "$fixture/.env" --profile local-db --profile migrate)
password="smoke-db-$(openssl rand -hex 12)"

cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        "${compose[@]}" logs --no-color --tail 60 postgres migrate controller 2>/dev/null || true
    fi
    "${compose[@]}" down --timeout 20 --volumes >/dev/null 2>&1 || true
    rm -rf "$fixture"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# --- Throwaway PKI: this deployment's CA, another deployment's CA, and server
# certificates for the right name, the wrong name, and one already expired.
pki=$fixture/pki
mkdir -p "$pki"
ca() { # name
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=$1 smoke CA" \
        -keyout "$pki/$1-ca.key" -out "$pki/$1-ca.crt" 2>/dev/null
}
ca main
ca release
# The Controller's own gRPC listener certificate (unrelated to the database).
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
    -addext subjectAltName=DNS:localhost -keyout "$pki/grpc.key" -out "$pki/grpc.crt" 2>/dev/null
mkdir -p "$pki/db"
: > "$pki/db/index.txt"
printf '1000\n' > "$pki/db/serial"
cat > "$pki/ca.cnf" <<EOF
[ca]
default_ca = smoke
[smoke]
dir = $pki/db
database = \$dir/index.txt
serial = \$dir/serial
new_certs_dir = \$dir
default_md = sha256
policy = anything
copy_extensions = none
unique_subject = no
[anything]
commonName = supplied
[server]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:\${ENV::SAN}
EOF
server_cert() { # out san startdate enddate
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$2" -keyout "$pki/$1.key" -out "$pki/$1.csr" 2>/dev/null
    SAN=$2 openssl ca -batch -config "$pki/ca.cnf" -extensions server -notext \
        -cert "$pki/main-ca.crt" -keyfile "$pki/main-ca.key" \
        -startdate "$3" -enddate "$4" -in "$pki/$1.csr" -out "$pki/$1.crt" 2>/dev/null
}
now=$(date -u +%Y%m%d%H%M%SZ)
server_cert good postgres "$now" "$(date -u -d '+2 days' +%Y%m%d%H%M%SZ)"
server_cert wronghost db.wrong.test "$now" "$(date -u -d '+2 days' +%Y%m%d%H%M%SZ)"
server_cert expired postgres "$(date -u -d '-3 days' +%Y%m%d%H%M%SZ)" "$(date -u -d '-1 day' +%Y%m%d%H%M%SZ)"
openssl verify -CAfile "$pki/main-ca.crt" "$pki/good.crt" >/dev/null
if openssl verify -CAfile "$pki/main-ca.crt" "$pki/expired.crt" >/dev/null 2>&1; then
    fail "the expired fixture verifies"
fi

oneline() { awk '{printf "%s\\n", $0}' "$1"; }

# Writes the Dokploy-style .env. Arguments: server TLS mode, server pair name (or
# "none"), client TLS required (true/""), client CA name (or "none").
write_env() {
    {
        printf "NEST_DATABASE_URL='postgresql://nest@postgres:5432/nest'\n"
        printf "NEST_DATABASE_PASSWORD='%s'\n" "$password"
        printf "NEST_DATABASE_REQUIRED='true'\n"
        printf "NEST_DATABASE_CONNECT_TIMEOUT='5'\n"
        printf "NEST_EXECUTOR='local'\n"
        printf 'NEST_TLS_CERT="%s"\n' "$(cat "$pki/grpc.crt")"
        printf "NEST_TLS_KEY='%s'\n" "$(oneline "$pki/grpc.key")"
        printf "NEST_TAILSCALE_AUTHKEY=''\n"
        printf "NEST_POSTGRES_TLS='%s'\n" "$1"
        if [ "$2" != none ]; then
            # The certificate as a double-quoted multiline value, the key with literal
            # \n: the two forms an operator may paste into Dokploy.
            printf 'NEST_POSTGRES_TLS_CERT="%s"\n' "$(cat "$pki/$2.crt")"
            printf "NEST_POSTGRES_TLS_KEY='%s'\n" "$(oneline "$pki/$2.key")"
        fi
        printf "NEST_DATABASE_TLS_REQUIRED='%s'\n" "$3"
        if [ "$4" != none ]; then
            printf "NEST_DATABASE_SSLROOTCERT_DATA='%s'\n" "$(oneline "$pki/$4-ca.crt")"
        fi
    } > "$fixture/.env"
    chmod 600 "$fixture/.env"
}

psql() {
    "${compose[@]}" exec -T postgres psql -U nest -d nest -v ON_ERROR_STOP=1 -tAc "$1"
}

recreate_postgres() {
    "${compose[@]}" up -d --no-build --pull missing --force-recreate --wait --wait-timeout 120 postgres
}

migrate() { # expected-status [command...]
    local expected=$1 status=0
    shift
    output=$("${compose[@]}" run --rm --no-deps --pull never migrate "$@" 2>&1) || status=$?
    if [ "$status" != "$expected" ]; then
        echo "$output"
        fail "migrate $* exited $status, expected $expected"
    fi
}

# --- 1. Existing plaintext deployment with data.
write_env off none "" none
"${compose[@]}" config --quiet
recreate_postgres
migrate 0
psql "CREATE TABLE smoke_marker (value text); INSERT INTO smoke_marker VALUES ('kept')"
test "$(psql "SHOW ssl")" = off
echo "PASS: plaintext deployment (NEST_POSTGRES_TLS=off) migrated, with data"

# --- 2. Upgrade in place to verified TLS.
write_env required good true main
rendered=$("${compose[@]}" config --format json)
python3 - "$rendered" <<'PY'
import json, sys
config = json.loads(sys.argv[1])
services = config["services"]
assert not any(s.get("ports") for s in services.values()), "no host ports"
def database_env(name):
    env = services[name]["environment"]
    return {k: v for k, v in env.items() if k.startswith("NEST_DATABASE_") and k not in (
        "NEST_DATABASE_REQUIRED", "NEST_DATABASE_POOL_MIN_SIZE", "NEST_DATABASE_POOL_MAX_SIZE",
        "NEST_DATABASE_POOL_TIMEOUT")}
assert database_env("controller") == database_env("migrate"), "Controller and migrate differ"
postgres = services["postgres"]
assert postgres["environment"]["NEST_POSTGRES_TLS"] == "required"
assert not postgres.get("ports"), "PostgreSQL publishes a port"
print("PASS: rendered TLS deployment: no host ports, same database settings for Controller and migrate")
PY
recreate_postgres
test "$(psql "SHOW ssl")" = on
test "$(psql "SHOW ssl_min_protocol_version")" = TLSv1.2
container=$("${compose[@]}" ps --quiet postgres)
docker inspect --format '{{json .HostConfig.PortBindings}}' "$container" | grep -qv '"5432/tcp"' \
    || fail "PostgreSQL publishes a port"
# The pair is removed from the environment before PostgreSQL starts.
"${compose[@]}" exec -T postgres sh -euc '
    ! tr "\0" "\n" < /proc/1/environ | grep -q "^NEST_POSTGRES_TLS_\(CERT\|KEY\)="
    test "$(stat -c %a:%U /run/nest-postgres-tls/server.key)" = 600:postgres
    test "$(stat -c %a /run/nest-postgres-tls)" = 700
    grep -q "^tmpfs /run/nest-postgres-tls " /proc/mounts
'
migrate 0
migrate 0 nest-db verify
test "$(psql "SELECT value FROM smoke_marker")" = kept
"${compose[@]}" up -d --no-build --pull never --no-deps --wait --wait-timeout 90 controller
logs=$("${compose[@]}" logs --no-color controller)
grep -q 'Database connected .*sslmode=verify-full tls_required=True encrypted=True tls_version=TLSv1\.[23]' <<<"$logs" \
    || fail "the Controller did not report a verified, encrypted connection"
# The Controller's own pool, and nest-db run with the Controller's environment.
evidence=$("${compose[@]}" exec -T controller nest-db tls-status)
echo "$evidence"
grep -qx 'server_encrypted: true' <<<"$evidence" || fail "tls-status is not encrypted"
grep -q '^  nest-controller	true	' <<<"$evidence" || fail "no encrypted Controller sessions"
test "$(psql "SELECT count(*) FROM pg_stat_ssl s JOIN pg_stat_activity a USING (pid)
    WHERE a.usename = 'nest' AND a.client_addr IS NOT NULL AND NOT s.ssl")" = 0 \
    || fail "an unencrypted TCP session exists"
test "$(psql "SELECT count(*) FROM pg_stat_ssl s JOIN pg_stat_activity a USING (pid)
    WHERE a.usename = 'nest' AND a.application_name = 'nest-controller' AND s.ssl")" -ge 1
# The server refuses plaintext even from a client that would accept it.
migrate 3 env NEST_DATABASE_TLS_REQUIRED= NEST_DATABASE_SSLROOTCERT_DATA= NEST_DATABASE_SSLMODE=disable nest-db verify
grep -q 'no encryption' <<<"$output" || fail "plaintext was not refused by pg_hba.conf"
all_logs=$("${compose[@]}" logs --no-color postgres migrate controller)
for secret in "$password" "$(sed -n 2p "$pki/good.key")"; do
    grep -qF -- "$secret" <<<"$all_logs" && fail "a secret appeared in the logs"
done
echo "PASS: upgrade in place to verify-full; data kept; pg_stat_ssl evidence; plaintext refused; no secret logged"

# --- 3. Fail closed.
# Another deployment's CA (Release's) must not verify this deployment's server.
write_env required good true release
migrate 3 nest-db verify
grep -q 'certificate verify failed' <<<"$output" || fail "another CA was accepted"
# A certificate for another host name.
write_env required wronghost true main
recreate_postgres
migrate 3 nest-db verify
grep -q 'does not match host name' <<<"$output" || fail "a wrong host name was accepted"
# An expired certificate.
write_env required expired true main
recreate_postgres
migrate 3 nest-db verify
grep -qi 'certificate verify failed' <<<"$output" || fail "an expired certificate was accepted"
# The server without TLS, the client still requiring it.
write_env off none true main
recreate_postgres
migrate 3 nest-db verify
grep -q 'does not support SSL' <<<"$output" || fail "a server without TLS was accepted"
# The server asked for TLS without its pair: it must not start (no plaintext).
write_env required none true main
"${compose[@]}" up -d --no-build --pull missing --force-recreate postgres >/dev/null 2>&1 || true
for _ in $(seq 30); do
    state=$(docker inspect --format '{{.State.Status}} {{.State.ExitCode}}' "$("${compose[@]}" ps --all --quiet postgres)")
    case "$state" in exited*|restarting*) break ;; esac
    sleep 1
done
"${compose[@]}" logs --no-color postgres | grep -q 'NEST_POSTGRES_TLS=required needs NEST_POSTGRES_TLS_CERT' \
    || fail "the server started without its certificate"
"${compose[@]}" logs --no-color postgres | grep -q 'database system is ready' && \
    [ "$(docker inspect --format '{{.State.Running}}' "$("${compose[@]}" ps --all --quiet postgres)")" = true ] \
    && fail "PostgreSQL is serving without TLS material"
# A malformed key is refused the same way.
printf 'not a key\n' > "$pki/bad.key"
cp "$pki/good.crt" "$pki/bad.crt"
write_env required bad true main
"${compose[@]}" up -d --no-build --pull missing --force-recreate postgres >/dev/null 2>&1 || true
sleep 3
"${compose[@]}" logs --no-color postgres | grep -q 'an unencrypted PEM private key' \
    || fail "a malformed key was not refused"
echo "PASS: other CA, wrong host name, expired certificate, TLS-less server and missing/malformed server pair all fail closed"

# --- 4. Rollback to plaintext with the same volume.
"${compose[@]}" stop controller >/dev/null 2>&1 || true
write_env off none "" none
recreate_postgres
test "$(psql "SHOW ssl")" = off
migrate 0 nest-db verify
test "$(psql "SELECT value FROM smoke_marker")" = kept
echo "PASS: rollback to NEST_POSTGRES_TLS=off keeps the volume and its data"
