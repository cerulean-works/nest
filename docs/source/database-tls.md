# Verify PostgreSQL TLS for hosted deployments

Hosted Nest (Main and Release on one Dokploy host) keeps its records in the bundled
`local-db` PostgreSQL of [`compose.dokploy.yaml`](dokploy). Until this page's settings
are applied, the Controller and `migrate` reach that server over the Compose network
in plaintext (`sslmode=prefer` against a server without TLS, which the Controller's
startup warning reports). The public gRPC path being TLS says nothing about this
hop. This page is the operator runbook to make the database connection **encrypted
and verified** for each deployment, and to roll it back.

> **Status.** The repository supports and tests this path. Applying it to the live
> Main and Release deployments is an operator action with its own evidence
> ([checklist](#live-evidence-checklist)); it has not been done by this change, and
> live acceptance remains open (#127). Nothing here changes the hosted defaults: a
> deployment that does not set these variables behaves exactly as before.

## The two settings

| Setting | Where | Values | Effect |
| --- | --- | --- | --- |
| `NEST_POSTGRES_TLS` | the bundled `postgres` service (`local-db` profile) | `off` (default), `required` | `required` serves TLS 1.2+ with `NEST_POSTGRES_TLS_CERT` / `NEST_POSTGRES_TLS_KEY`, and its `pg_hba.conf` refuses every TCP connection without TLS (`hostnossl … reject`). Without a valid pair the container exits instead of serving plaintext. |
| `NEST_DATABASE_TLS_REQUIRED` | Controller and `migrate` (and any `nest-db`) | `false` (default), `true` | Requires `sslmode=verify-full` and an explicit CA (`NEST_DATABASE_SSLROOTCERT_DATA` or `NEST_DATABASE_SSLROOTCERT`); refuses Unix sockets and TLS settings in the URL query; after connecting, refuses any session that libpq or `pg_stat_ssl` reports unencrypted, including every new pooled connection. |

Hosted policy: **both** are set on Main and on Release. `off`/`false` stay for local
development and for operators who have not rolled out yet; there is no automatic
fallback from one to the other. The external-PostgreSQL contract
([Store Controller records in PostgreSQL](database#tls)) is unchanged; with an
operator-managed server, set only `NEST_DATABASE_TLS_REQUIRED=true` and its CA.

| Server \ clients | `TLS_REQUIRED` unset | `TLS_REQUIRED=true` |
| --- | --- | --- |
| `NEST_POSTGRES_TLS=off` | plaintext (today) | **refused**: `server does not support SSL` |
| `NEST_POSTGRES_TLS=required` | encrypted, *not verified* (`prefer`), or refused with `sslmode=disable` | **encrypted and verified** (hosted) |

## Separate identities for Main and Release

Each deployment has its **own** CA, server certificate, server key and database
password. Never reuse one deployment's CA or key for the other. The Controller joins
Dokploy's shared edge network, where a short name such as `postgres` could in
principle answer from another project (the doctor's `database_host` check); with a
per-deployment CA, Release's Controller cannot complete a handshake with Main's
server, or the reverse, even if a name resolved to the wrong container.

The server certificate names the host the clients dial: `DNS:postgres` for
`NEST_DATABASE_URL='postgresql://nest@postgres:5432/nest'`. With `verify-full` a
different name fails (`does not match host name`).

## 1. Create the certificate material (operator only)

Do this on an administrator's workstation, once per deployment, and store the CA key
offline. Repository tooling never generates or holds production key material. The
commands below are an example; any CA process that yields the same properties works.

```bash
deployment=main   # then repeat with: deployment=release
umask 077
mkdir -p "nest-db-tls-$deployment" && cd "nest-db-tls-$deployment"

# The deployment's own CA (keep ca.key offline; ca.crt is public).
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 1825 \
  -subj "/CN=Nest $deployment database CA" -keyout ca.key -out ca.crt \
  -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign

# The server key and certificate: SAN DNS:postgres, server auth, at most 397 days.
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -subj "/CN=postgres" -keyout server.key -out server.csr
printf '%s\n' 'basicConstraints=critical,CA:FALSE' \
  'keyUsage=critical,digitalSignature' 'extendedKeyUsage=serverAuth' \
  'subjectAltName=DNS:postgres' > server.ext
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days 397 -extfile server.ext -out server.crt

openssl verify -CAfile ca.crt server.crt
openssl x509 -in server.crt -noout -subject -enddate -ext subjectAltName
```

The key must be an **unencrypted** PEM private key (PostgreSQL cannot prompt for a
passphrase); the container refuses an encrypted one.

## 2. Configure the deployment

In that application's Dokploy **Environment** (never in the repository), add:

```ini
# Server: the bundled local-db PostgreSQL serves TLS only.
NEST_POSTGRES_TLS='required'
NEST_POSTGRES_TLS_CERT="-----BEGIN CERTIFICATE-----
...server.crt...
-----END CERTIFICATE-----"
NEST_POSTGRES_TLS_KEY="-----BEGIN PRIVATE KEY-----
...server.key...
-----END PRIVATE KEY-----"

# Clients (Controller and migrate read the same variables): verify-full against
# this deployment's CA. Leave NEST_DATABASE_SSLMODE unset or set it to verify-full.
NEST_DATABASE_TLS_REQUIRED='true'
NEST_DATABASE_SSLROOTCERT_DATA="-----BEGIN CERTIFICATE-----
...ca.crt...
-----END CERTIFICATE-----"
```

Multiline values may also be written on one line in single quotes with each line
break as the two characters `\n`, as for the other inline PEM settings. Keep
`sslmode`, `sslrootcert` and `host=` out of `NEST_DATABASE_URL`: with
`NEST_DATABASE_TLS_REQUIRED=true` they are refused so that one setting applies to
every client.

**Where the values live.** The server pair reaches the `postgres` container through
its environment and is written to a private tmpfs (`/run/nest-postgres-tls`, mode
`0700`, key `0600` owned by `postgres`); the wrapper unsets both variables before
PostgreSQL starts, and nothing is written to the data volume. Like the Controller's
`NEST_TLS_KEY` and `NEST_DATABASE_PASSWORD`, the values are readable by anyone who can
read the Dokploy environment or run `docker inspect` on the host. (They are not
Compose secrets because Compose refuses to start a service whose environment-sourced
secret variable is unset, which would break every deployment that never sets them.)
No database port is published.

Check the result before deploying:

```bash
python3 scripts/nest-deploy-doctor.py preflight --project <compose project> --env-file .env
```

`database_tls` must be `PASS`. It reads the file only and prints modes, never values;
`WARN` means `NEST_DATABASE_TLS_REQUIRED` is not set.

## 3. Roll out

Do Main (staging) first, collect its evidence, then Release. For each:

1. **Back up** the database, as in [Back up and restore the Docker-managed
   database](database#back-up-and-restore-the-docker-managed-database). The backup
   runs over the container's local socket and is unaffected by TLS. Keep the dump
   until the rollout is accepted.
2. Run the preflight above.
3. **Redeploy** the application. Changing the `postgres` environment recreates the
   PostgreSQL container: expect a short interruption (the data volume is reused).
   `migrate` then connects with `verify-full` and the Controller starts only after
   it succeeded.
4. Collect the [evidence](#live-evidence-checklist). If any item fails, [roll
   back](#roll-back).

The upgrade path, the failure modes below, and the rollback are exercised end to end
by `tests/smoke_compose_postgres_tls.sh` against a real PostgreSQL and the real
Controller image, with throwaway certificates only.

## Live evidence checklist

Run on the host, in each application's Compose project. Record the time (UTC), the
deployment's exact Git SHA and the commands' output. The output contains no
password, key or certificate content; still, do not paste the environment.

- [ ] **Server serves TLS only.**
  `docker compose exec postgres psql -U nest -d nest -tAc "SHOW ssl; SHOW ssl_min_protocol_version"`
  prints `on` and `TLSv1.2` (or later).
- [ ] **Controller verified and encrypted.** The Controller's startup log has
  `Database connected … sslmode=verify-full tls_required=True encrypted=True tls_version=TLSv1.3`
  (or `TLSv1.2`), and no `may be unencrypted or unverified` warning.
- [ ] **pg_stat_ssl, from the Controller's own settings.**
  `docker compose exec controller nest-db tls-status` exits `0` and shows
  `sslmode: verify-full`, `sslrootcert: inline`, `tls_required: true`,
  `server_encrypted: true`, and only `true` rows under *role sessions*
  (`nest-controller`, `nest-db`).
- [ ] **No plaintext session at all.**
  `docker compose exec postgres psql -U nest -d nest -tAc "SELECT count(*) FROM pg_stat_ssl s JOIN pg_stat_activity a USING (pid) WHERE a.client_addr IS NOT NULL AND NOT s.ssl"`
  prints `0`.
- [ ] **App/migrate parity.** The last `migrate` container exited `0` with
  `Schema is at version N` (`docker compose logs migrate`), and both services render
  the same `NEST_DATABASE_*` connection settings:
  `docker compose config --format json | python3 -c 'import json,sys; s=json.load(sys.stdin)["services"]; k=lambda n: {x: v for x, v in s[n]["environment"].items() if x.startswith("NEST_DATABASE_") and "POOL" not in x and x != "NEST_DATABASE_REQUIRED"}; print(k("controller") == k("migrate"))'`
  prints `True` (values are compared in memory, never printed).
- [ ] **Plaintext refused by the server.**
  `docker compose run --rm --no-deps migrate env NEST_DATABASE_TLS_REQUIRED= NEST_DATABASE_SSLROOTCERT_DATA= NEST_DATABASE_SSLMODE=disable nest-db verify`
  exits `3` with `pg_hba.conf rejects connection … no encryption`.
- [ ] **The other deployment's CA is refused.** With the *other* deployment's public
  `ca.crt` (not a secret):
  `docker compose run --rm --no-deps -e NEST_DATABASE_SSLROOTCERT_DATA="$(cat ../nest-db-tls-release/ca.crt)" migrate nest-db verify`
  on Main exits `3` with `certificate verify failed` (and the reverse on Release).
- [ ] **Regression.** The deployment's usual smoke checks pass (sign-in, one bounded
  test Run), with no new database errors in the Controller log.
- [ ] **Certificate dates recorded.** `openssl x509 -in server.crt -noout -enddate`
  from the operator's copy, and a renewal reminder set (see below).

## Roll back

Rollback restores the current plaintext behaviour with the same data volume:

1. In the application's environment set `NEST_POSTGRES_TLS='off'` and remove (or set
   to `false`) `NEST_DATABASE_TLS_REQUIRED`. Change **both** in the same deploy:
   clients that still require TLS refuse a server without it, and a server that
   requires TLS refuses clients configured with `sslmode=disable`.
2. Redeploy. PostgreSQL is recreated and serves plaintext from the unchanged volume
   (its own `pg_hba.conf` in the data directory applies again).
3. Check `nest-db verify` and the Controller log. Restore the backup from step 1 of
   the rollout only if data was damaged, which this change does not do.

The certificate values may stay in the environment while `NEST_POSTGRES_TLS=off`;
they are not read.

## Certificate lifecycle

- **Validity.** Server certificates of at most 397 days; the CA longer (the example
  uses five years). Record both expiry dates and set reminders at 30 and 7 days.
- **Renew the server certificate** (same CA): issue a new `server.crt`/`server.key`
  as in step 1, replace `NEST_POSTGRES_TLS_CERT` / `NEST_POSTGRES_TLS_KEY`, and
  redeploy. Clients need no change. The pair is read at container start, so the
  redeploy restarts PostgreSQL briefly, as in the rollout; plan it like any database
  restart. Re-run the first three checklist items.
- **Rotate the CA:** (1) put the old and new CA certificates together in
  `NEST_DATABASE_SSLROOTCERT_DATA` and redeploy; (2) switch the server to a pair from
  the new CA and redeploy; (3) remove the old CA from the bundle and redeploy.
- **Suspected key compromise:** issue a new server pair (and a new CA if its key may
  be affected), rotate the database password, redeploy, and check the role's sessions
  with `nest-db tls-status`.
- **Expired or wrong certificate:** clients fail closed (`certificate verify failed`,
  `does not match host name`) and the Controller does not start; there is no
  fallback. Fix the certificate, not the client settings.

## Configuration precedence

- The `NEST_DATABASE_*` variables are the only source of TLS settings in the
  required mode. `sslmode`, `sslrootcert`, `sslnegotiation`, `requiressl` and
  `gssencmode` in the URL query are refused, and GSSAPI encryption (which would
  replace TLS) is disabled; giving a setting both in the URL and as a variable was
  already refused in every mode.
- Nest always passes `sslmode` and `sslrootcert` to libpq explicitly, so libpq's own
  `PGSSLMODE` / `PGSSLROOTCERT` environment variables cannot weaken them.
- A Unix-socket host (`/path`, `%2F…` or `host=/…`) is refused in the required mode:
  PostgreSQL never encrypts sockets.
- The Controller and `migrate` (and `nest-db`, the only other client) use one loader
  and one connection class. The deploy doctor and the container healthcheck never
  connect to the database.

## Failure reference

| Message | Cause | Fix |
| --- | --- | --- |
| `NEST_DATABASE_TLS_REQUIRED=true needs sslmode=verify-full` | `NEST_DATABASE_SSLMODE` weaker than `verify-full` | Unset it or set `verify-full`. |
| `NEST_DATABASE_TLS_REQUIRED=true needs the CA …` | No `NEST_DATABASE_SSLROOTCERT_DATA` / `_SSLROOTCERT` | Add this deployment's `ca.crt`. |
| `server does not support SSL, but SSL was required` | Server has `NEST_POSTGRES_TLS=off` | Set `NEST_POSTGRES_TLS=required` with its pair. |
| `certificate verify failed` | Wrong CA (for example the other deployment's), or an expired / not yet valid certificate | Use this deployment's CA; renew the certificate. |
| `server certificate for "…" does not match host name "postgres"` | SAN does not name the URL's host | Reissue with `DNS:postgres` (or the host in the URL). |
| `pg_hba.conf rejects connection … no encryption` | A client connected without TLS to a TLS-only server | Configure the client with `NEST_DATABASE_TLS_REQUIRED=true` and the CA. |
| `nest-postgres: NEST_POSTGRES_TLS=required needs …` (postgres exits) | The pair is missing | Set both `NEST_POSTGRES_TLS_CERT` and `NEST_POSTGRES_TLS_KEY`. |
| `nest-postgres: … an unencrypted PEM private key` (postgres exits) | Not PEM, or an encrypted key | Provide the PEM certificate and an unencrypted PEM key. |
| `The connection to PostgreSQL at … is not encrypted, but NEST_DATABASE_TLS_REQUIRED=true` | Post-connect check found an unencrypted session | Should not occur with `verify-full`; treat as a misconfiguration and inspect the server. |
