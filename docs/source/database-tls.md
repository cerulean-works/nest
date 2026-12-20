# Verify the database connection with TLS

This page is for operators of a hosted deployment (Main and Release on the Dokploy
host). It turns on **verified TLS** between the Controller and `migrate` and the
`local-db` PostgreSQL of their own Compose project, and is the runbook for rolling
it out, verifying it, rolling it back, and keeping its certificates current.

Without these settings that connection uses libpq's default, `sslmode=prefer`,
which the bundled server answers without TLS: passwords, sessions and job records
cross the Compose network unencrypted, and nothing verifies which server answered.
The startup line `Database connected ... tls=off` and `nest-db tls-status` show it.

The procedure changes no data and no data-volume file, and needs no new service:
external PostgreSQL stays the default, `local-db` stays optional, and Nest never
falls back to another database, an implicit server or plaintext.

> [!IMPORTANT]
> Applying this to Main or Release is an operator decision with a maintenance
> window (the database restarts). Nothing on this page is applied automatically:
> the operator runs the rollout and the [verification checklist](#verify-the-rollout).

## Policy

| Deployment | Database connection |
| --- | --- |
| Hosted (Main, Release, anything with the `public-grpc` profile or real Users) | **Verified TLS required**: `NEST_DATABASE_TLS_REQUIRED=true`, `verify-full`, a CA of this deployment's own. |
| External PostgreSQL, any deployment | `verify-full` with the provider's CA (see [TLS](database#tls)); add `NEST_DATABASE_TLS_REQUIRED=true` to make it a startup requirement. |
| Local development, `compose.yaml`'s loopback-only `local-db`, tests | Unchanged: no TLS needed; the defaults still work. |

`NEST_DATABASE_TLS_REQUIRED` is off by default, so no existing deployment changes
until its operator sets it. `scripts/nest-deploy-doctor.py preflight` reports a
hosted deployment without it (`database_tls` WARN).

## Settings

| Variable | Where | Value |
| --- | --- | --- |
| `NEST_POSTGRES_TLS_CERT` | `postgres` | The server certificate, then any intermediates, PEM. Real line breaks (double-quoted) or `\n`. |
| `NEST_POSTGRES_TLS_KEY` | `postgres` | Its private key, PEM, unencrypted. A secret. |
| `NEST_POSTGRES_TLS_HOSTNAME` | `postgres` | This deployment's server name, matching the certificate: `nest-postgres-main`, `nest-postgres-release`. |
| `NEST_DATABASE_URL` | Controller, `migrate` | `postgresql://nest@<NEST_POSTGRES_TLS_HOSTNAME>:5432/nest` |
| `NEST_DATABASE_SSLROOTCERT_DATA` | Controller, `migrate` | This deployment's CA certificate, PEM (`\n` allowed). Not secret. |
| `NEST_DATABASE_TLS_REQUIRED` | Controller, `migrate` | `true` |

Leave `NEST_DATABASE_SSLMODE` unset (a CA selects `verify-full`) or set it to
`verify-full`. The password settings do not change.

## Certificates

Each deployment has **its own CA and its own server name**, so a certificate,
key or CA of one can never authenticate the other's database:

| | Main | Release |
| --- | --- | --- |
| CA | Main database CA | Release database CA (a different key) |
| Server name and SAN | `nest-postgres-main` | `nest-postgres-release` |
| Database password | Main's | Release's (already different) |

Requirements for each server certificate: `subjectAltName=DNS:<server name>`
(libpq checks the SAN, not the CN), `extendedKeyUsage=serverAuth`, ECDSA P-256 or
RSA 2048+, and a lifetime the operator will actually rotate (one year or less).
Keep each CA's private key **off the Dokploy host and out of Dokploy**: only the
leaf certificate, the leaf key and the CA *certificate* are entered there.

The operator generates the material on a trusted workstation; for example, for Main:

```bash
umask 077
name=nest-postgres-main
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 1825 \
  -subj "/CN=Nest Main database CA" \
  -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign \
  -keyout main-db-ca.key -out main-db-ca.crt
openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=$name" \
  -keyout "$name.key" -out "$name.csr"
printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature\n' "$name" > "$name.ext"
openssl x509 -req -in "$name.csr" -CA main-db-ca.crt -CAkey main-db-ca.key -CAcreateserial \
  -days 365 -extfile "$name.ext" -out "$name.crt"
openssl verify -CAfile main-db-ca.crt "$name.crt"
openssl x509 -in "$name.crt" -noout -checkhost "$name" -enddate
# Single-line forms for the Dokploy panel:
awk '{printf "%s\\n", $0}' "$name.crt"; awk '{printf "%s\\n", $0}' main-db-ca.crt
```

Store `main-db-ca.key` offline; it is needed only to issue the next server
certificate. Repeat with Release's own names and a new CA.

## Roll out

Do Main first and observe it before Release. Each deployment takes two redeploys,
so each step can be checked and undone alone.

**0. Prepare.** Note the deployed revision, check that this revision of Nest is
deployed (`nest-db tls-status` exists), and take a backup of the deployment's
database, kept off the host ([Back up and restore](database#back-up-and-restore)):

```bash
dc exec -T postgres pg_dump -U nest -Fc nest > <deployment>-before-db-tls-$(date -u +%Y%m%dT%H%M%SZ).dump
```

(`dc` is the application's `docker compose -p <appName> -f compose.dokploy.yaml`.)
The dump runs over the container's Unix socket, so it works the same before and
after TLS.

**1. Server TLS.** Add `NEST_POSTGRES_TLS_CERT`, `NEST_POSTGRES_TLS_KEY` and
`NEST_POSTGRES_TLS_HOSTNAME` to the application's Environment and redeploy. The
`postgres` container is recreated (a short database outage; the Controller's pool
reconnects). The Controller still uses `postgres` and `prefer`: libpq now
negotiates TLS, so the connection is encrypted but **not yet verified**. Check:

```bash
dc logs postgres | grep 'nest-postgres: TLS required for TCP connections'
dc exec -T postgres psql -U nest -d nest -tAc "SHOW ssl"            # on
dc exec -T postgres psql -U nest -d nest -tAc \
  "SELECT a.application_name, s.ssl, s.version FROM pg_stat_activity a JOIN pg_stat_ssl s USING (pid) WHERE a.backend_type = 'client backend'"
```

**2. Verified client.** Set `NEST_DATABASE_URL` to the new name,
`NEST_DATABASE_SSLROOTCERT_DATA` to the CA and `NEST_DATABASE_TLS_REQUIRED=true`.
Run `python3 scripts/nest-deploy-doctor.py preflight --project <appName> --env-file <.env>`
(`database_tls` must PASS), then redeploy. `migrate` runs first with the same
settings and must succeed before the Controller starts. Then run the
[verification checklist](#verify-the-rollout).

## Verify the rollout

Check each item, for Main and for Release, and keep a record with timestamps and
the deployed revision. Keep passwords, keys and real user identifiers out of the
record.

1. `preflight`: `database_tls` PASS, no other new FAIL.
   Also record the host's `docker compose version`, and that the source files are
   root-only regular files on that version:
   `dc exec -T postgres stat -c '%a %U %F %n' /run/nest-postgres-tls-source/server.crt /run/nest-postgres-tls-source/server.key`
   prints `root regular file` for both, with mode `400` (Compose v5.7.1, which
   applies `mode: 0400` to content-sourced configs) or `620` (Compose v5.8.1, which
   does not and leaves `0620`). Both are accepted: the files are root-owned, and the
   entrypoint enforces the result. It refuses to start (exit 64, `readable by group
   or other`) if the key is readable by group or other, warns on group or other
   write or execute bits such as `0620`, and installs the copies the server uses
   with fixed modes: `/run/nest-postgres-tls` is `0700` and `server.key` is `0600`,
   both owned by `postgres`, whatever the source modes were.
2. `migrate` log: `Schema is at version ... (already current)` on
   `postgresql://nest@nest-postgres-<deployment>:5432/nest`, exit 0.
3. `dc run --rm --no-deps migrate nest-db tls-status`: exit 0 with `sslmode:
   verify-full`, `sslrootcert: inline`, `tls_required: true`, `server_ssl: on`,
   `client_ssl_in_use: true`, `encrypted: true`, `protocol: TLSv1.2` or `TLSv1.3`, `verified: true`.
4. Controller log: `Database connected ... sslmode=verify-full tls=TLSv1.x/... tls_required=true`,
   and no `may be unencrypted` warning.

   **4a.** The certificate the server actually presents is the one entered in Dokploy:
   `dc exec -T postgres sh -c 'openssl s_client -starttls postgres -connect 127.0.0.1:5432 </dev/null 2>/dev/null | openssl x509 -noout -subject -enddate -fingerprint -sha256'`
   matches `openssl x509 -in <server cert> -noout -subject -enddate -fingerprint -sha256`
   run on the operator's copy.
5. Server-side, every Controller connection encrypted:
   `dc exec -T postgres psql -U nest -d nest -tAc "SELECT count(*) FILTER (WHERE s.ssl), count(*) FROM pg_stat_activity a JOIN pg_stat_ssl s USING (pid) WHERE a.application_name = 'nest-controller'"`
   returns two equal, non-zero numbers.
6. Plaintext refused: `dc exec -T postgres sh -c 'PGPASSWORD=x psql "host=127.0.0.1 user=nest dbname=nest sslmode=disable" -c "SELECT 1"'`
   fails with `no encryption` (the password is never checked).
7. App and `migrate` parity: items 2–4 report the same URL host and `sslmode`.
8. Regression: Console sign-in, `nest-db verify`, the deployment's usual bounded
   smoke run, and records present as before (for example the Project and Platform
   counts recorded in step 0).
9. Release only: Main's CA in Release's `NEST_DATABASE_SSLROOTCERT_DATA` is refused
   (`certificate verify failed`); optional, and only if the operator approves a
   one-off `dc run --rm --no-deps migrate env NEST_DATABASE_SSLROOTCERT_DATA=... nest-db verify`.

## Roll back

Each step reverts by removing what it added, then redeploying. No data or volume
file changes, so no restore is needed:

- **Undo step 2:** set `NEST_DATABASE_URL` back to `postgresql://nest@postgres:5432/nest`
  and remove `NEST_DATABASE_SSLROOTCERT_DATA` and `NEST_DATABASE_TLS_REQUIRED`.
- **Undo step 1** (after step 2 is undone): remove `NEST_POSTGRES_TLS_CERT`,
  `NEST_POSTGRES_TLS_KEY` and `NEST_POSTGRES_TLS_HOSTNAME`.

Undoing step 1 while the Controller still requires TLS stops `migrate` and the
Controller with `server does not support SSL` instead of connecting in plaintext:
undo step 2 first. Rolling back to a Nest revision without this feature is the
same: undo both steps first, since an older Controller ignores
`NEST_DATABASE_TLS_REQUIRED` and an older Compose file starts the server without
TLS. Restore the step 0 backup only if data was damaged by something else.

## Certificate lifecycle

- **Watch expiry.** `openssl x509 -in <server cert> -noout -enddate` at issue time;
  set a reminder at least 30 days before. When the server certificate expires,
  every new connection fails verification: a running Controller fails as its pool
  reconnects, and a restart or deploy stops at `migrate`. No fallback.
- **Renew the server certificate** (same CA): issue a new certificate and key
  with the same name, replace both `NEST_POSTGRES_TLS_CERT` and
  `NEST_POSTGRES_TLS_KEY`, and redeploy. Confirm the `postgres` container was
  recreated (`dc ps postgres` shows a new start time) and that item 4a now shows
  the **new** fingerprint and expiry; then repeat items 3–5. If the container was
  not recreated, run `dc up -d --no-deps --force-recreate postgres` and check
  again. Do not record the renewal until 4a shows the new certificate.
- **Rotate the CA:** set `NEST_DATABASE_SSLROOTCERT_DATA` to the old and new CA
  certificates concatenated and redeploy; then switch the server to a certificate
  from the new CA and redeploy, and confirm with item 4a that it is served; only
  then remove the old CA and redeploy.
- **Key compromise:** issue a new CA and server certificate (CA rotation as above,
  but replace the CA in one step), confirm with item 4a that the compromised
  certificate is no longer served, and change the database password
  ([Persistent storage](dokploy#persistent-storage)).
- The material entered in Dokploy is in the application's `.env` and the
  `postgres` container's root-only config files. Restrict who can read the Dokploy
  application and the host, as for every other credential.

## How it works

Server side (`compose.dokploy.yaml`, `postgres` service, profile `local-db`):

- With `NEST_POSTGRES_TLS_CERT` and `NEST_POSTGRES_TLS_KEY` set, the entrypoint copies
  them into a private memory-only directory (`/run/nest-postgres-tls`, `0700`; key
  `0600`, owned by `postgres`) and starts PostgreSQL with `ssl=on`,
  `ssl_min_protocol_version=TLSv1.2` and a `pg_hba` generated there:

  ```text
  local     all all      trust          # the container's own Unix socket, as before
  hostssl   all all all  scram-sha-256  # every TCP connection: TLS and a password
  hostnossl all all all  reject         # plaintext TCP is refused by the server
  ```

  The data volume's own `pg_hba.conf` and `postgresql.conf` are not edited, so
  removing the two settings restores the previous server exactly.
- The certificate and key arrive as Compose configs: root-owned files in
  the container (`0400` or, on Compose 5.8.x, `0620`; see check 1), never in its environment or `docker inspect`. They are still in
  the Dokploy `.env`, as every other credential of the application is. Unset, each
  is the placeholder `none`: an empty Compose config would instead bind-mount the
  project directory, with its `.env`, into the container.
- Compose does not notice a change to a config's content, so the certificate
  (public) is also a label of the service. A new certificate therefore recreates
  the `postgres` container on the next ordinary deploy. **Always replace the
  certificate and the key together**: a key change alone would not recreate it.
- Setting only one of them stops the container (`exit 64`) instead of serving
  without TLS. A malformed certificate or key stops PostgreSQL itself.
- `NEST_POSTGRES_TLS_HOSTNAME` adds a deployment-specific name for the server on
  the project's own network, such as `nest-postgres-main`; it is the name the
  certificate gives and the Controller dials. No port is published.

Client side (Controller, `migrate`, `nest-db`; one loader, so one policy):

- `NEST_DATABASE_TLS_REQUIRED=true` refuses to start unless the effective
  `sslmode` is `verify-full`, a CA is configured (`NEST_DATABASE_SSLROOTCERT[_DATA]`
  or `sslrootcert` in the URL; a URL CA needs `sslmode=verify-full` in the URL too),
  the URL names a TCP host (libpq never uses TLS on a Unix socket, including a
  percent-encoded path such as `%2Fvar%2Frun%2Fpostgresql`), `gssencmode` is unset
  or `disable`, and libpq's own `PGSSLMODE`, `PGREQUIRESSL`, `PGSSLROOTCERT`,
  `PGSSLNEGOTIATION` and `PGGSSENCMODE` are unset. Nothing is defaulted to a weaker
  mode. `scripts/nest-deploy-doctor.py preflight` applies the same rules
  (`database_tls`).
- After connecting, every direct connection (the startup probe, `nest-db
  upgrade`/`verify`/`status`/`tls-status`) and every new pooled connection must be
  reported as TLS both by libpq (`PQsslInUse`) and by the server's `pg_stat_ssl`,
  and is refused otherwise.
- The startup line records the evidence, with no secret:
  `Database connected url=postgresql://nest@nest-postgres-main:5432/nest sslmode=verify-full tls=TLSv1.3/TLS_AES_256_GCM_SHA384 tls_required=true ...`

| Condition | Result |
| --- | --- |
| Wrong or another deployment's CA | `certificate verify failed`; Controller and `migrate` exit 3. |
| URL host not in the certificate (for example `postgres`) | `server certificate for "..." does not match host name`; exit 3. |
| Expired or not-yet-valid certificate | `certificate verify failed`; exit 3. |
| Server without TLS (settings removed, wrong server) | `server does not support SSL, but SSL was required`; exit 3. |
| Plaintext client to the TLS server | Refused by the server's `pg_hba` (`no encryption`). |
| `sslmode` other than `verify-full`, no CA, a socket, a `PGSSL*` variable | Configuration error; exit 2. |

## Diagnose

| Message | Cause and fix |
| --- | --- |
| `NEST_DATABASE_TLS_REQUIRED=true requires sslmode=verify-full` | A weaker `NEST_DATABASE_SSLMODE` or URL `sslmode`; unset it or use `verify-full`. |
| `... requires the CA that signed the database server certificate` | Set `NEST_DATABASE_SSLROOTCERT_DATA`. |
| `... unset PGSSLMODE` | A libpq variable in the container's environment; remove it. |
| `certificate verify failed` | Wrong CA (another deployment's?) or an expired certificate: `openssl verify -CAfile <ca> <cert>`. |
| `does not match host name` | `NEST_DATABASE_URL` must use `NEST_POSTGRES_TLS_HOSTNAME`, and the certificate's SAN must be that name. |
| `server does not support SSL, but SSL was required` | The server has no TLS: check `NEST_POSTGRES_TLS_CERT`/`_KEY` and the `postgres` log. |
| `no pg_hba.conf entry ... no encryption` | A client without TLS reached the TLS server; set the client settings above. |
| `nest-postgres: set both NEST_POSTGRES_TLS_CERT and NEST_POSTGRES_TLS_KEY` | Only one is set; the server does not start. |
| `could not load private key file` / `private key file ... has group or world access` | A malformed key; the entrypoint sets the ownership itself, so check the PEM. |

## Limitations

- Only the Dokploy file's `local-db` gains TLS. `compose.yaml`'s `local-db` stays
  loopback-only without TLS, for local development.
- Clients authenticate with the password (SCRAM) inside TLS; client certificates
  remain available through `NEST_DATABASE_SSLCERT[_DATA]` for external servers but
  are not configured for `local-db`.
- Inside the `postgres` container the Unix socket keeps the image's `trust`, as
  before; only someone who can already run commands in that container can use it.
- Enabling, renewing or removing server TLS restarts PostgreSQL.
