#!/usr/bin/env bash
# The operator override of verified TLS for the local-db PostgreSQL of
# compose.dokploy.yaml (#127, #432, docs/source/database-tls.md), with the real
# postgres image, migrate and Controller. The internal CA, the default, and its
# rotation are tests/smoke_compose_postgres_internal_ca.sh.
#
#   1. a deployment on the internal CA with records and no TLS setting, whose
#      postgres container gets no host directory (the unset TLS configs are
#      placeholder files, never a bind mount of the project and its .env);
#   2. the operator's certificate, key and CA (today's Main and Release) on that same
#      volume: the server requires TLS for TCP, migrate and
#      the Controller connect with verify-full and NEST_DATABASE_TLS_REQUIRED=true,
#      pg_stat_ssl shows every Controller connection encrypted, `nest-db tls-status`
#      passes, and the records, the data volume's own pg_hba.conf and
#      postgresql.conf are untouched; plaintext TCP, a wrong CA (another
#      deployment's), a host name the certificate does not give and a half-set
#      server key pair are each refused;
#   2b. renewal: a new certificate and key, deployed with a plain `up -d` as Dokploy
#      does, recreate the server, which then serves the new certificate;
#   3. the switch back to the internal CA: with the operator's CA still set the
#      clients refuse the server (fail closed); with all three removed the deployment
#      is back on the internal CA with its records;
#   4. a fresh deployment started with TLS from the first boot.
#
# Needs Docker, openssl and the image in NEST_CONTROLLER_IMAGE. Contacts no real
# host; every certificate, key and password is a throwaway fixture.
set -euo pipefail

cd "$(dirname "$0")/.."
fixture=$(mktemp -d)
. tests/smoke_isolation.sh
export COMPOSE_PROJECT_NAME=$(smoke_name nest-postgres-tls-smoke)
export NEST_CONTROLLER_IMAGE=${NEST_CONTROLLER_IMAGE:-nest-controller:test}
# Not the default origin network, which smoke_compose_env.sh uses: they can run side by side.
export NEST_GRPC_ORIGIN_SUBNET=10.253.247.0/28 NEST_GRPC_GATEWAY_ADDRESS=10.253.247.2
host=nest-postgres-smoke
compose=(docker compose -f compose.dokploy.yaml -f compose.build.yaml --env-file "$fixture/.env" --profile local-db --profile migrate)

cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        "${compose[@]}" logs --no-color --tail 60 postgres controller migrate 2>/dev/null || true
    fi
    "${compose[@]}" down --timeout 20 --volumes >/dev/null 2>&1 || true
    rm -rf "$fixture"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# --- Fixture: this deployment's CA and server certificate, and another CA ----------
pki() { # dir san
    local dir=$1 san=$2
    mkdir -p "$dir"
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=nest-db-smoke-ca-$(basename "$dir")" \
        -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign \
        -keyout "$dir/ca.key" -out "$dir/ca.crt" 2>/dev/null
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$san" \
        -keyout "$dir/server.key" -out "$dir/server.csr" 2>/dev/null
    printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\n' "$san" > "$dir/server.ext"
    openssl x509 -req -in "$dir/server.csr" -CA "$dir/ca.crt" -CAkey "$dir/ca.key" \
        -CAcreateserial -days 2 -extfile "$dir/server.ext" -out "$dir/server.crt" 2>/dev/null
}
pki "$fixture/main" "$host"
renew() { # dir san: a new key and certificate from the same CA
    local dir=$1 san=$2
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$san" \
        -keyout "$dir/server.key" -out "$dir/server.csr" 2>/dev/null
    openssl x509 -req -in "$dir/server.csr" -CA "$dir/ca.crt" -CAkey "$dir/ca.key" \
        -CAcreateserial -days 2 -extfile "$dir/server.ext" -out "$dir/server.crt" 2>/dev/null
}
pki "$fixture/release" nest-postgres-release
password="smoke-$(openssl rand -hex 12)"
oneline() { awk '{printf "%s\\n", $0}' "$1"; }

write_env() { # internal|tls|tls-client-only
    {
        printf "NEST_DATABASE_PASSWORD='%s'\n" "$password"
        printf "NEST_DATABASE_REQUIRED='true'\n"
        printf "NEST_EXECUTOR='local'\n"
        printf "NEST_CONTROLLER_LOCAL_EXECUTION='true'\n"
        printf "NEST_CONTROLLER_ALLOW_PLAINTEXT='true'\n"
        printf "NEST_TAILSCALE_AUTHKEY=''\n"
        case $1 in
        internal)
            printf "NEST_DATABASE_URL='postgresql://nest@postgres:5432/nest'\n"
            ;;
        tls | tls-client-only)
            printf "NEST_DATABASE_URL='postgresql://nest@%s:5432/nest'\n" "$host"
            printf "NEST_DATABASE_TLS_REQUIRED='true'\n"
            printf "NEST_DATABASE_SSLROOTCERT_DATA='%s'\n" "$(oneline "$fixture/main/ca.crt")"
            printf "NEST_POSTGRES_TLS_HOSTNAME='%s'\n" "$host"
            ;;
        esac
        if [ "$1" = tls ]; then
            # Both forms the Dokploy panel produces: a double-quoted multiline value
            # and a single line with `\n`.
            printf 'NEST_POSTGRES_TLS_CERT="%s"\n' "$(cat "$fixture/main/server.crt")"
            printf "NEST_POSTGRES_TLS_KEY='%s'\n" "$(oneline "$fixture/main/server.key")"
        fi
    } > "$fixture/.env"
    chmod 600 "$fixture/.env"
}

# The whole output first: `cmd | grep -q` fails under pipefail when grep exits
# early and cmd gets SIGPIPE.
log_has() { # service pattern
    local out
    out=$("${compose[@]}" logs --no-color "$1")
    grep -q -- "$2" <<<"$out"
}
psql_local() { # sql: over the container's Unix socket, as the image allows
    "${compose[@]}" exec -T postgres psql -U nest -d nest -tAc "$1"
}
migrate() { "${compose[@]}" run --rm --no-deps --pull never migrate "$@"; }
data_files() {
    "${compose[@]}" exec -T postgres sh -c 'cd "$PGDATA" && sha256sum pg_hba.conf postgresql.conf && ls'
}
controller_up() {
    "${compose[@]}" up -d --no-build --pull never --no-deps --force-recreate --wait --wait-timeout 90 controller
}
# As a Dokploy deploy does: no --force-recreate, so only a changed service
# definition recreates the container.
postgres_up() {
    "${compose[@]}" up -d --pull missing --no-deps --wait --wait-timeout 180 postgres-tls postgres
}
postgres_id() { "${compose[@]}" ps --quiet postgres; }
fingerprint() { openssl x509 -noout -fingerprint -sha256 -in "$1"; }
# The certificate the server actually presents, over its own TCP listener.
served_fingerprint() {
    "${compose[@]}" exec -T postgres sh -c \
        'openssl s_client -starttls postgres -connect 127.0.0.1:5432 </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256'
}

# --- 1. A deployment on the internal CA, with a record -------------------------------
write_env internal
"${compose[@]}" config --quiet
postgres_up
migrate
psql_local "INSERT INTO provider_profiles (id, ssh_mode, login_nodes, account, partition, time_limit)
            VALUES ('tlssmoke', 'A', ARRAY['login1'], 'acct', 'dev', '00:05:00')"
controller_up
log_has controller 'Database connected .* sslmode=verify-full tls=TLSv1\.[23]/.* tls_required=false' \
    || fail "the internal CA baseline did not log a verified connection"
before=$(data_files)
# No host directory in the database container: the unset TLS configs must be
# placeholder files. An empty config content would bind-mount the project
# directory, with its .env, at the target.
mounts=$(docker inspect --format '{{json .Mounts}}' "$(postgres_id)")
python3 - "$mounts" "$PWD" <<'PY' || fail "the postgres container has a host bind mount"
import json, sys
mounts, project = json.loads(sys.argv[1]), sys.argv[2]
binds = [m for m in mounts if m.get("Type") == "bind"]
assert not any(m.get("Source", "").startswith(project) for m in binds), binds
PY
"${compose[@]}" exec -T postgres sh -euc '
    for f in server.crt server.key; do
        test -f "/run/nest-postgres-tls-source/$f"
        test "$(cat "/run/nest-postgres-tls-source/$f")" = none
    done
    test ! -e /run/nest-postgres-tls-source/.env
' || fail "unset TLS configs are not placeholder files"
record() { psql_local "SELECT id, account FROM provider_profiles WHERE id = 'tlssmoke'"; }
test "$(record)" = "tlssmoke|acct" || fail "baseline record missing"
echo "PASS: internal CA baseline with a record (verify-full); no host directory in postgres"

# --- 2. TLS on the existing volume ------------------------------------------------
write_env tls
rendered=$("${compose[@]}" config --format json)
python3 - "$rendered" <<'PY'
import json, sys
config = json.loads(sys.argv[1])
assert not any(s.get("ports") for s in config["services"].values()), "no host ports"
postgres = config["services"]["postgres"]
assert "nest-postgres-smoke" in postgres["networks"]["tailnet"]["aliases"], "TLS host alias"
assert "POSTGRES_TLS" not in json.dumps(postgres.get("environment", {})), "key not in env"
print("PASS: rendered TLS deployment publishes no port; the key is a config file, not env")
PY
postgres_up
log_has postgres 'TLS required for TCP connections (certificate from NEST_POSTGRES_TLS_CERT)' \
    || fail "the server did not use the operator's certificate"
# The override takes the internal CA away from the clients: only the operator's CA.
"${compose[@]}" exec -T postgres-tls test ! -e /var/lib/nest-database-ca/ca.crt \
    || fail "the clients still have the internal CA under an operator override"
"${compose[@]}" exec -T postgres sh -euc '
    test "$(stat -c %a:%U /run/nest-postgres-tls/server.key)" = 600:postgres
    test "$(stat -c %a /run/nest-postgres-tls)" = 700
    for f in server.crt server.key; do
        # 0400 on Compose 5.7.1, 0620 on 5.8.1; never readable by group or other.
        case "$(stat -c %a:%U:%F "/run/nest-postgres-tls-source/$f")" in
            400:root:"regular file" | 620:root:"regular file") ;;
            *) exit 1 ;;
        esac
    done
    test "$(psql -U nest -d nest -tAc "SHOW ssl")" = on
    test "$(psql -U nest -d nest -tAc "SHOW ssl_min_protocol_version")" = TLSv1.2
    case "$(psql -U nest -d nest -tAc "SHOW hba_file")" in /run/nest-postgres-tls/*) ;; *) exit 1 ;; esac
    ! grep -rlF "PRIVATE KEY" "$PGDATA" 2>/dev/null
' || fail "server TLS files, settings or volume contents are wrong"
test "$(data_files)" = "$before" || fail "enabling TLS changed the data volume's configuration files"
echo "PASS: server TLS from Compose configs; key 0600 in tmpfs only; data volume untouched"

test "$(served_fingerprint)" = "$(fingerprint "$fixture/main/server.crt")" \
    || fail "the server does not present the configured certificate"

# Plaintext TCP is refused by the server itself, even with the right password.
if "${compose[@]}" exec -T -e PGPASSWORD="$password" postgres \
    psql "host=127.0.0.1 user=nest dbname=nest sslmode=disable" -tAc 'SELECT 1' 2>"$fixture/plain.err"; then
    fail "the TLS server accepted a plaintext TCP connection"
fi
grep -q 'no encryption' "$fixture/plain.err" || { cat "$fixture/plain.err"; fail "unexpected plaintext refusal"; }
echo "PASS: plaintext TCP refused by pg_hba (hostnossl reject)"

out=$(migrate)
grep -q 'already current' <<<"$out" || fail "migrate over TLS: $out"
status=$(migrate nest-db tls-status) || fail "tls-status did not pass: $status"
for line in 'sslmode: verify-full' 'sslrootcert: inline' 'tls_required: true' 'server_ssl: on' \
    'client_ssl_in_use: true' 'encrypted: true' 'verified: true'; do
    grep -qx "$line" <<<"$status" || fail "tls-status lacks '$line': $status"
done
grep -q '^protocol: TLSv1\.[23]$' <<<"$status" || fail "unexpected protocol: $status"
controller_up
log_has controller 'Database connected .* sslmode=verify-full tls=TLSv1\.[23]/.* tls_required=true' \
    || fail "the Controller did not log a verified TLS connection"
# Server-side evidence: every Controller connection is encrypted.
counts=$(psql_local "SELECT count(*) FILTER (WHERE s.ssl), count(*) FROM pg_stat_activity a
                     JOIN pg_stat_ssl s USING (pid) WHERE a.application_name = 'nest-controller'")
case $counts in 0\|* | *\|0) fail "no Controller connection seen: $counts" ;; esac
test "${counts%|*}" = "${counts#*|}" || fail "unencrypted Controller connections: $counts"
test "$(record)" = "tlssmoke|acct" || fail "the record did not survive enabling TLS"
echo "PASS: migrate, tls-status and Controller over verify-full; pg_stat_ssl $counts encrypted"

# Fail closed on the client side: another deployment's CA, an unnamed host name.
bad_ca=$(migrate env NEST_DATABASE_SSLROOTCERT_DATA="$(oneline "$fixture/release/ca.crt")" \
    nest-db verify 2>&1) && fail "a wrong CA was accepted"
grep -q 'certificate verify failed' <<<"$bad_ca" || fail "wrong CA: $bad_ca"
bad_host=$(migrate env NEST_DATABASE_URL=postgresql://nest@postgres:5432/nest nest-db verify 2>&1) \
    && fail "a host name outside the certificate was accepted"
grep -Eq 'does not match host name|server certificate for' <<<"$bad_host" || fail "wrong host: $bad_host"
weak=$(migrate env NEST_DATABASE_SSLMODE=require nest-db verify 2>&1) && fail "sslmode=require accepted"
grep -q 'requires sslmode=verify-full' <<<"$weak" || fail "weak mode: $weak"
echo "PASS: wrong CA, wrong host name and a weaker sslmode are refused"

# Logs carry no secret.
logs=$("${compose[@]}" logs --no-color postgres controller migrate)
for secret in "$password" "$(sed -n 2p "$fixture/main/server.key")"; do
    grep -qF -- "$secret" <<<"$logs" && fail "a secret appeared in the logs"
done
echo "PASS: no password or key material in the logs"

# A half-configured key pair stops the server instead of serving without TLS.
write_env tls
sed -i '/^NEST_POSTGRES_TLS_KEY=/d' "$fixture/.env"
if "${compose[@]}" run --rm --no-deps -T postgres >"$fixture/half.log" 2>&1; then
    fail "the server started with a certificate and no key"
fi
grep -q 'set both NEST_POSTGRES_TLS_CERT and NEST_POSTGRES_TLS_KEY' "$fixture/half.log" \
    || { cat "$fixture/half.log"; fail "unexpected half-configured failure"; }
echo "PASS: a half-configured server key pair stops the container"

# --- 2b. Renewal: new certificate and key, a plain redeploy -----------------------
write_env tls
old_id=$(postgres_id)
old_fp=$(fingerprint "$fixture/main/server.crt")
renew "$fixture/main" "$host"
new_fp=$(fingerprint "$fixture/main/server.crt")
test "$old_fp" != "$new_fp" || fail "the renewal fixture did not change the certificate"
write_env tls
postgres_up
test "$(postgres_id)" != "$old_id" || fail "a renewed certificate did not recreate postgres"
test "$(served_fingerprint)" = "$new_fp" || fail "the server still presents the old certificate"
out=$(migrate nest-db tls-status) && grep -qx 'verified: true' <<<"$out" || fail "tls-status after renewal"
controller_up
test "$(record)" = "tlssmoke|acct" || fail "the record did not survive the renewal"
echo "PASS: renewal by plain redeploy recreates postgres and serves the new certificate"

# --- 3. Back to the internal CA (docs/source/database-tls.md, "Switch") -----------
# The server's pair removed but the operator's CA still set: the clients verify the
# internal CA's certificate against the operator's CA and refuse it, never weaker.
write_env tls-client-only
"${compose[@]}" stop controller
postgres_up
refused=$(migrate nest-db verify 2>&1) && fail "the operator's CA accepted the internal certificate"
grep -q 'certificate verify failed' <<<"$refused" || fail "unexpected refusal: $refused"
echo "PASS: a half-done switch is refused by the clients (fail closed)"
write_env internal
postgres_up
migrate nest-db verify
controller_up
internal_fp=$("${compose[@]}" exec -T postgres-tls sh -c \
    'openssl x509 -noout -fingerprint -sha256 -in /var/lib/nest-postgres-tls/current/server.crt')
test "$(served_fingerprint)" = "$internal_fp" || fail "not the internal CA's certificate again"
log_has controller 'sslmode=verify-full tls=TLSv1\.[23]/.* tls_required=false' \
    || fail "the switched-back Controller did not connect"
test "$(record)" = "tlssmoke|acct" || fail "the record did not survive the switch"
test "$(data_files)" = "$before" || fail "the switch left the data volume changed"
echo "PASS: back on the internal CA; records and volume intact"

# --- 4. A fresh deployment with TLS from the first boot ---------------------------
"${compose[@]}" down --timeout 20 --volumes
write_env tls
postgres_up
migrate
out=$(migrate nest-db tls-status) && grep -qx 'verified: true' <<<"$out" || fail "fresh tls-status"
controller_up
log_has controller 'tls=TLSv1\.[23]/.* tls_required=true' \
    || fail "the fresh Controller did not connect over TLS"
echo "PASS: fresh deployment with verified TLS from the first boot"

echo "PASS: local-db verified PostgreSQL TLS smoke test"
