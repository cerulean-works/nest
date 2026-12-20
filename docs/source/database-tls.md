# Verify the database connection with TLS

This page is for operators of a hosted deployment (Main and Release on the Dokploy
host). It describes the **verified TLS** between the Controller and `migrate` and the
`local-db` PostgreSQL of their own Compose project (`compose.dokploy.yaml`), how its
certificates are issued and rotated, and how to verify, override and diagnose it.

With the `local-db` profile, verified TLS is on by default and needs no setting.
Each deployment has **its own internal CA**, created inside the deployment on its
first start (#432). The CA issues the server a short-lived certificate and reissues
it before it expires. PostgreSQL reloads the new certificate without a restart. The
Controller and `migrate` verify the server with that CA (`sslmode=verify-full`).
No certificate, key or CA is entered in Dokploy, and no key leaves the host.

An operator-issued certificate (#127) is still supported as an explicit
[override](#operator-certificate-override).

External PostgreSQL is unchanged. It uses `verify-full` with the provider's CA when
you configure it (see [TLS](database#tls)). Nest never falls back to another
database, an implicit server or plaintext.

> [!IMPORTANT]
> The first deploy of this version recreates the `postgres` container of every
> `local-db` deployment: expect a short database outage while it restarts. A
> deployment with no TLS settings switches to the internal CA on that deploy. Main
> and Release keep their operator certificates until the operator
> [switches them](#switch-main-and-release-to-the-internal-ca).

## Policy

| Deployment | Database connection |
| --- | --- |
| Hosted (Main, Release, anything with the `public-grpc` profile or real Users) | **Verified TLS required**: `NEST_DATABASE_TLS_REQUIRED=true`, `verify-full`, this deployment's internal CA (or an operator CA of its own). |
| Any other `compose.dokploy.yaml` deployment with `local-db` | `verify-full` with the internal CA by default. Add `NEST_DATABASE_TLS_REQUIRED=true` to make it a startup requirement. |
| External PostgreSQL, any deployment | `verify-full` with the provider's CA (see [TLS](database#tls)). Add `NEST_DATABASE_TLS_REQUIRED=true` to make it a startup requirement. |
| Local development, `compose.yaml`'s loopback-only `local-db`, tests | Unchanged: no TLS needed; the defaults still work. |

`NEST_DATABASE_TLS_REQUIRED` is off by default. `scripts/nest-deploy-doctor.py
preflight` reports a hosted deployment without it (`database_tls` WARN).

## Security scope: the internal CA key stays on the host

The rule for the operator CA (#127) was to keep the CA's private key **off the Dokploy
host**. For the internal database TLS only, the maintainer relaxed it on 2026-12-20:
each deployment's database CA key lives in a Docker volume on the host. That volume
belongs to the deployment and only the `postgres-tls` service mounts it. The reasons:

- The database is reachable only on the deployment's own internal Docker network, and
  no port is published.
- The certificate proves only "this is my own PostgreSQL" to the Controller and
  `migrate` of the same deployment. It is never presented to Users or to another host.
- A CA of one deployment never verifies another deployment's database: each CA is
  created separately, so Main's CA does not verify Release's server.
- Anyone who can read that volume already has root on the Docker host, and so has
  the database password, the data volume and the Controller's credentials too.

The relaxation covers **only** the internal database TLS. The **public gRPC
certificates** (the [public gRPC gateway](public-grpc-gateway)'s ACME certificate,
and any `NEST_TLS_CERT`/`NEST_TLS_KEY` of the Controller) are unchanged. An operator CA
used for the [override](#operator-certificate-override) keeps the old rule: its key
stays offline.

## How the internal CA works

`compose.dokploy.yaml` adds a `postgres-tls` service to the `local-db` profile. It is
built from the PostgreSQL image (`deploy/postgres-tls/`), for openssl and the
`postgres` user. It has no network, a read-only filesystem and only the `CHOWN`
capability. It writes three volumes, which survive redeploys:

| Volume | Holds | Mounted by | Modes |
| --- | --- | --- | --- |
| `postgres-tls-ca` | One directory per CA (`ca-<time>-<id>/`, key and certificate) and symlinks that name them: `active` (signs), `previous` (still trusted, key deleted, during a rotation) and `next` (staged by an unfinished `rotate-ca`). | `postgres-tls` only | directory `0700` root, key `0600` root |
| `postgres-tls` | One directory per server certificate (`gen-<time>-<id>/`), and `current`, a symlink to the one in use. | `postgres-tls`; `postgres` read-only | `0750` root:postgres; key `0600` postgres; certificate `0644` |
| `postgres-tls-trust` | `ca.crt`: the CA certificates the clients trust. | `postgres-tls`; Controller and `migrate` read-only | `0644` |

- **First start.** The service creates the CA (EC P-256, 10 years) and a server
  certificate (EC P-256) for `postgres` and, when set, `NEST_POSTGRES_TLS_HOSTNAME`,
  with `serverAuth` and a lifetime of `NEST_POSTGRES_TLS_LEAF_LIFETIME` (90 days by
  default). `postgres` waits until the service is healthy.
- **Leaf rotation.** The service checks the certificate at least hourly. It
  reissues the certificate once two thirds of its lifetime have passed, when its names
  change, when it is not from the active CA, or when its key's mode or owner is wrong.
  Every reissue has a new key. The new certificate goes into a new generation
  directory, and `current` then switches to it atomically, so the server never reads
  a certificate and a key that do not belong together. The replaced generation is
  kept until the next rotation.
- **Reload.** The `postgres` healthcheck runs every 5 seconds. When it sees
  `current` point to a new generation, it sends the postmaster `SIGHUP`, like
  `pg_reload_conf()`. PostgreSQL logs `received SIGHUP, reloading configuration files`
  and serves the new certificate to new connections. Existing connections keep their
  session, and nothing restarts. A new key with the wrong mode is not loaded, and the
  container turns unhealthy.
- **Clients.** The Controller and `migrate` get `NEST_DATABASE_INTERNAL_CA_FILE=
  /var/lib/nest-database-ca/ca.crt` from Compose. When no other CA is configured and
  that file exists, it is the CA, and `sslmode` defaults to `verify-full`. libpq reads
  the file on every new connection, so a CA rotation reaches running clients without a
  restart. Leaf rotations need no client change at all.
- **Never printed.** No key is ever written to a log or to `status` output, and
  neither is anything derived from one. The logs show only events, such as
  `issued server certificate gen-... for postgres,nest-postgres-main, valid 7776000s`.

## Settings

| Variable | Where | Default | Value |
| --- | --- | --- | --- |
| `NEST_POSTGRES_TLS_HOSTNAME` | `postgres`, `postgres-tls` | Unset | A deployment-specific name on the project's network, such as `nest-postgres-main`. It is added to the certificate after `postgres`. One lowercase DNS label. |
| `NEST_POSTGRES_TLS_LEAF_LIFETIME` | `postgres-tls` | `90d` | The server certificate's lifetime: `90d`, `12h`, `30m`, `600s`. From 60 seconds to 397 days. It is reissued with a third left. |
| `NEST_DATABASE_URL` | Controller, `migrate` | | `postgresql://nest@postgres:5432/nest`, or the `NEST_POSTGRES_TLS_HOSTNAME` name instead of `postgres`. |
| `NEST_DATABASE_TLS_REQUIRED` | Controller, `migrate` | Unset | `true` on hosted deployments. |
| `NEST_DATABASE_INTERNAL_CA_FILE` | Controller, `migrate` | Set by `compose.dokploy.yaml` | The internal CA bundle. Used only when no CA is set any other way (`NEST_DATABASE_SSLROOTCERT[_DATA]`, the URL's `sslrootcert`), no explicit `sslmode` weaker than `verify-ca` is set, and the file exists. Without `local-db` no file is written, so it has no effect. |

Leave `NEST_DATABASE_SSLMODE` and `NEST_DATABASE_SSLROOTCERT[_DATA]` unset. An
explicit `sslmode` of `disable`, `allow`, `prefer` or `require` leaves the internal CA
unused. The server still requires TLS, so `disable` is refused.

## Verify

Check each item, for Main and for Release, and keep a record with timestamps and
the deployed revision. Keep passwords, keys and real user identifiers out of the
record. `dc` is the application's `docker compose -p <appName> -f compose.dokploy.yaml`.

1. `python3 scripts/nest-deploy-doctor.py preflight --project <appName> --env-file <.env>`:
   `database_tls` PASS (`verify-full to the local-db server ..., with its internal CA`),
   and no other new FAIL.
2. `python3 scripts/nest-deploy-doctor.py database-tls-runtime --project <appName>`
   exits 0:
   - `internal_ca_modes` PASS: CA directory `0700` root, CA key `0600` root, server
     certificate volume `0750` root:postgres, server key `0600` postgres, clients'
     bundle `0644`.
   - `internal_ca_leaf` PASS: the certificate is from the active CA and has more than
     a quarter of its lifetime left.
   - `internal_ca_expiry` PASS: the CA has more than a year, or two certificate
     lifetimes, left. Otherwise it warns: [rotate the CA](#rotate-the-ca).
   - `internal_ca_san` PASS: the certificate gives exactly `postgres` and
     `NEST_POSTGRES_TLS_HOSTNAME`.
   - `internal_ca_served` PASS: the running server presents that certificate.
3. The `postgres` log shows `TLS required for TCP connections (certificate from the
   internal CA, gen-...)` and no `nest-postgres: warning`.
4. `migrate` log: `Schema is at version ... (already current)`, exit 0.
5. `dc run --rm --no-deps migrate nest-db tls-status`: exit 0 with `sslmode:
   verify-full`, `sslrootcert: /var/lib/nest-database-ca/ca.crt`, `tls_required:
   true`, `server_ssl: on`, `client_ssl_in_use: true`, `encrypted: true`, `protocol:
   TLSv1.2` or `TLSv1.3`, `verified: true`.
6. Controller log: `Database connected ... sslmode=verify-full tls=TLSv1.x/... tls_required=true`,
   and no `may be unencrypted` warning.
7. Server-side, every Controller connection encrypted:
   `dc exec -T postgres psql -U nest -d nest -tAc "SELECT count(*) FILTER (WHERE s.ssl), count(*) FROM pg_stat_activity a JOIN pg_stat_ssl s USING (pid) WHERE a.application_name = 'nest-controller'"`
   returns two equal, non-zero numbers.
8. Plaintext refused: `dc exec -T postgres sh -c 'PGPASSWORD=x psql "host=127.0.0.1 user=nest dbname=nest sslmode=disable" -c "SELECT 1"'`
   fails with `no encryption` (the password is never checked).
9. Regression: Console sign-in, `nest-db verify`, the deployment's usual bounded
   smoke run, and records present as before.

`dc exec postgres-tls nest-postgres-tls status` prints the same facts as the doctor:
modes, the certificate's names, expiry and fingerprint. It never prints a key.

## Switch Main and Release to the internal CA

Main and Release were set up with operator certificates (#127). After this version is
deployed, they keep using them: the [override](#operator-certificate-override) wins.
To switch a deployment, do Main first and observe it before Release:

1. **Prepare.** Note the deployed revision, confirm that this revision is deployed
   (`dc ps postgres-tls` shows the service healthy), and take a backup of the
   database, kept off the host ([Back up and restore](database#back-up-and-restore)):

   ```bash
   dc exec -T postgres pg_dump -U nest -Fc nest > <deployment>-before-internal-ca-$(date -u +%Y%m%dT%H%M%SZ).dump
   ```

2. **Remove the three override values** from the application's Environment:
   `NEST_POSTGRES_TLS_CERT`, `NEST_POSTGRES_TLS_KEY` and
   `NEST_DATABASE_SSLROOTCERT_DATA`. Keep `NEST_POSTGRES_TLS_HOSTNAME`,
   `NEST_DATABASE_URL` (it names that host) and `NEST_DATABASE_TLS_REQUIRED=true`.
   Run `preflight`: `database_tls` must PASS with `with its internal CA`. If it fails
   with `... is set but NEST_POSTGRES_TLS_CERT and NEST_POSTGRES_TLS_KEY are not`, one
   of the three is still set.
3. **Deploy.** `postgres-tls` then gives the clients the internal CA, and `postgres`
   is recreated with the internal certificate, a short outage. `migrate` runs first
   and must succeed before the Controller starts.
4. **Verify**: every item of [Verify](#verify).

Removing only the server's pair, and not the CA, stops `migrate` and the Controller
with `certificate verify failed`, never a weaker connection. **Roll back** by setting
the three values again and deploying. The internal CA's volumes stay, and so do the
data volume and its files.

## Rotate the CA

The CA is valid for 10 years. Rotate it if its key may have been exposed, as
scheduled by your policy, or when `database-tls-runtime` warns `internal_ca_expiry`
(a year ahead). A server certificate never outlives its CA: near the CA's end it is
issued only until then, and `postgres-tls` logs a warning to run `rotate-ca`. If the CA
expires, new connections fail closed. Rotate one deployment at a time:

1. `dc exec postgres-tls nest-postgres-tls rotate-ca`. This creates a new CA and
   adds it to the clients' bundle, keeps the old CA's *certificate* trusted
   (`postgres-tls-trust` holds both), switches signing to the new CA, deletes the
   old CA key, and only then issues a server certificate from the new CA. `postgres` reloads it
   within seconds. Clients read the bundle on every new connection, so nothing
   restarts, and connections made during the overlap succeed whichever certificate
   they meet.
2. Verify: `database-tls-runtime` all PASS (`internal_ca_served`: the new
   certificate), and `dc run --rm --no-deps migrate nest-db verify`.
3. `dc exec postgres-tls nest-postgres-tls retire-ca` ends the overlap: the bundle
   holds only the new CA. It refuses if the server certificate is not yet from the new
   CA. `rotate-ca` refuses to start another rotation until this is done.

**Interrupted rotation.** Every step is one atomic rename, so an interrupted
`rotate-ca` (a crash, a stopped container) never leaves the deployment without a CA:
the server keeps a trusted certificate, and the clients already trust the staged CA.
`postgres-tls` logs `an interrupted rotate-ca`, never replaces the CA on its own, and
`retire-ca` refuses. Run `rotate-ca` again: it finishes with the CA it staged (or
starts over if it stopped before staging one). Then continue with step 2.

**Key compromise** (of the CA or the server key): run `rotate-ca`, confirm
`internal_ca_served`, then `retire-ca` at once. Then change the database password
([Persistent storage](dokploy#persistent-storage)).

**Start over** (for example, a lost or damaged volume): stop the application, delete
the three `postgres-tls*` volumes, and deploy. The service creates a new CA. The data
volume is not involved.

## Leave local-db

When a deployment moves to an external database and drops `local-db` from
`COMPOSE_PROFILES`, delete the `postgres-tls`, `postgres-tls-ca` and
`postgres-tls-trust` volumes too (after the data has moved). Otherwise the
Controller and `migrate` still find the old internal CA. With no other CA set, they
verify the external server with it and refuse it (`certificate verify failed`), which
fails closed but points at the wrong CA. Setting the external database's CA
(`NEST_DATABASE_SSLROOTCERT_DATA`) also avoids it, since an explicit CA always wins.
`preflight` warns `internal_ca_stale` while such a volume remains.

## Operator certificate override

Set `NEST_POSTGRES_TLS_CERT`, `NEST_POSTGRES_TLS_KEY` and
`NEST_DATABASE_SSLROOTCERT_DATA` **together** to use a certificate issued by your own
CA instead of the internal one:

| Variable | Where | Value |
| --- | --- | --- |
| `NEST_POSTGRES_TLS_CERT` | `postgres` | The server certificate, then any intermediates, PEM. Real line breaks (double-quoted) or `\n`. |
| `NEST_POSTGRES_TLS_KEY` | `postgres` | Its private key, PEM, unencrypted. A secret. |
| `NEST_DATABASE_SSLROOTCERT_DATA` | Controller, `migrate` | The CA certificate, PEM (`\n` allowed). Not secret. |
| `NEST_POSTGRES_TLS_HOSTNAME` | `postgres` | The certificate's server name, such as `nest-postgres-main`; `NEST_DATABASE_URL` names it. |

With the override, `postgres` uses the operator's pair, and `postgres-tls` removes
`ca.crt` from the clients' volume, so the clients trust only the operator's CA. The
internal CA keeps its own certificate current, so a later switch needs no wait.
Setting only one of the server's two values stops `postgres` (`exit 64`). Setting the
CA without the pair fails closed (`certificate verify failed`). Both cases are
`database_tls` FAIL in `preflight`.

Requirements for the certificate: `subjectAltName=DNS:<server name>` (libpq checks
the SAN, not the CN), `extendedKeyUsage=serverAuth`, ECDSA P-256 or RSA 2048+, and a
lifetime the operator will actually rotate (one year or less). Use a different CA and
a different server name for each deployment. Keep each **operator** CA's private key
**off the Dokploy host and out of Dokploy**.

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

Verify an override with the items of [Verify](#verify), except that
`database-tls-runtime` skips `internal_ca_served`, and `tls-status` shows
`sslrootcert: inline`. Also check:

- The source files are root-only regular files:
  `dc exec -T postgres stat -c '%a %U %F %n' /run/nest-postgres-tls-source/server.crt /run/nest-postgres-tls-source/server.key`
  prints `root regular file` for both, with mode `400` (Compose v5.7.1, which applies
  `mode: 0400` to content-sourced configs) or `620` (Compose v5.8.1, which does not
  and leaves `0620`). Both are accepted: the entrypoint refuses to start (exit 64,
  `readable by group or other`) if the key is readable by group or other, warns on
  group or other write or execute bits such as `0620`, and installs the copies the
  server uses with fixed modes (`/run/nest-postgres-tls` `0700`, `server.key` `0600`,
  owned by `postgres`).
- The certificate the server presents is the one entered in Dokploy:
  `dc exec -T postgres sh -c 'openssl s_client -starttls postgres -connect 127.0.0.1:5432 </dev/null 2>/dev/null | openssl x509 -noout -subject -enddate -fingerprint -sha256'`
  matches `openssl x509 -in <server cert> -noout -subject -enddate -fingerprint -sha256`
  on the operator's copy.

Lifecycle of an override, all by hand:

- **Watch expiry.** Set a reminder at least 30 days before the certificate expires.
  An expired certificate fails every new connection, and a restart or deploy stops at
  `migrate`.
- **Renew** (same CA): replace both `NEST_POSTGRES_TLS_CERT` and
  `NEST_POSTGRES_TLS_KEY` and redeploy. The certificate is also a label of the
  service, so the change recreates `postgres`. Always replace both together: a key
  change alone would not recreate it. Confirm the new fingerprint as above.
- **Rotate the operator CA:** set `NEST_DATABASE_SSLROOTCERT_DATA` to the old and new
  CA certificates concatenated and redeploy. Then switch the server to a certificate
  from the new CA and redeploy. Only then remove the old CA and redeploy.
- The material entered in Dokploy is in the application's `.env` and the `postgres`
  container's root-only config files. Restrict who can read the Dokploy application
  and the host, as for every other credential.

## How it works

Server side (`compose.dokploy.yaml`, `postgres`, profile `local-db`):

- The entrypoint starts PostgreSQL with `ssl=on`, `ssl_min_protocol_version=TLSv1.2`
  and a `pg_hba` generated in the memory-only `/run/nest-postgres-tls` (`0700`):

  ```text
  local     all all      trust          # the container's own Unix socket, as before
  hostssl   all all all  scram-sha-256  # every TCP connection: TLS and a password
  hostnossl all all all  reject         # plaintext TCP is refused by the server
  ```

  The data volume's own `pg_hba.conf` and `postgresql.conf` are not edited.
- Internal CA: `ssl_cert_file` and `ssl_key_file` are
  `/var/lib/nest-postgres-tls/current/server.{crt,key}`, read through the `current`
  link at every reload. The entrypoint refuses to start (exit 64) unless the key is
  `0600` and owned by `postgres`, or if there is no certificate (`is postgres-tls
  running?`). It writes the healthcheck's reload script.
- Override: the certificate and key arrive as Compose configs, root-owned files never
  in the container's environment or `docker inspect`, and are copied into the tmpfs
  with the key `0600` for `postgres`. Unset, each is the placeholder `none`: an empty
  Compose config would bind-mount the project directory, with its `.env`, into the
  container. `postgres-tls` receives only whether the certificate is set, never its
  content.
- `NEST_POSTGRES_TLS_HOSTNAME` adds a deployment-specific name for the server on the
  project's own network. No port is published.

Client side (Controller, `migrate`, `nest-db`; one loader, so one policy):

- `NEST_DATABASE_TLS_REQUIRED=true` refuses to start unless the effective `sslmode`
  is `verify-full` and a CA is configured. The CA can be the internal CA,
  `NEST_DATABASE_SSLROOTCERT[_DATA]`, or `sslrootcert` in the URL; a URL CA needs
  `sslmode=verify-full` in the URL too. The URL must also name a TCP host: libpq
  never uses TLS on a Unix socket, and a percent-encoded path such as
  `%2Fvar%2Frun%2Fpostgresql` is a socket. `gssencmode` must be unset or `disable`.
  libpq's own `PGSSLMODE`, `PGREQUIRESSL`, `PGSSLROOTCERT`, `PGSSLNEGOTIATION` and
  `PGGSSENCMODE` must be unset. Nothing is defaulted to a weaker mode.
  `scripts/nest-deploy-doctor.py preflight` applies the same rules (`database_tls`).
- After connecting, every direct connection (the startup probe, `nest-db
  upgrade`/`verify`/`status`/`tls-status`) and every new pooled connection must be
  reported as TLS both by libpq (`PQsslInUse`) and by the server's `pg_stat_ssl`,
  and is refused otherwise.
- The startup line records the evidence, with no secret:
  `Database connected url=postgresql://nest@nest-postgres-main:5432/nest sslmode=verify-full tls=TLSv1.3/TLS_AES_256_GCM_SHA384 tls_required=true ...`

| Condition | Result |
| --- | --- |
| Wrong or another deployment's CA, or the operator's CA with the internal certificate | `certificate verify failed`; Controller and `migrate` exit 3. |
| URL host not in the certificate | `server certificate for "..." does not match host name`; exit 3. |
| Expired or not-yet-valid certificate | `certificate verify failed`; exit 3. |
| Server without TLS (an older revision, a wrong server) | `server does not support SSL, but SSL was required`; exit 3. |
| Plaintext client to the TLS server | Refused by the server's `pg_hba` (`no encryption`). |
| `sslmode` other than `verify-full`, no CA, a socket, a `PGSSL*` variable | Configuration error; exit 2. |

## Diagnose

| Message | Cause and fix |
| --- | --- |
| `nest-postgres: no internal TLS certificate in /var/lib/nest-postgres-tls; is postgres-tls running?` | `postgres-tls` has not issued a certificate: check its log and `dc ps postgres-tls`. |
| `nest-postgres: .../server.key is ..., not 600:postgres; refusing to start` | The server key's mode or owner changed. `postgres-tls` reissues it within its check interval; restart `postgres-tls` to do it now. |
| `nest-postgres-tls: NEST_POSTGRES_TLS_LEAF_LIFETIME must be ...` or `... one lowercase DNS label` | An invalid setting stops `postgres-tls`, so `postgres` does not start. |
| `postgres` unhealthy, healthcheck output `... not reloading` | A new server key with the wrong mode; see above. The server keeps serving the previous certificate. |
| `internal_ca_served` FAIL | The server has not reloaded the current certificate: check the `postgres` health and log. |
| `internal_ca_leaf` WARN or FAIL | The certificate was not reissued in time: check the `postgres-tls` log. |
| `internal_ca_expiry` WARN, or `nest-postgres-tls: warning: the CA expires before a full certificate lifetime` | The CA is near its 10-year end: [rotate the CA](#rotate-the-ca). |
| `internal_ca_rotation` WARN, or `nest-postgres-tls: warning: an interrupted rotate-ca` | Run `rotate-ca` again: [Interrupted rotation](#rotate-the-ca). |
| `internal_ca_stale` WARN | `local-db` is off but its CA volume remains: [Leave local-db](#leave-local-db). |
| `NEST_DATABASE_TLS_REQUIRED=true requires sslmode=verify-full` | A weaker `NEST_DATABASE_SSLMODE` or URL `sslmode`; unset it. |
| `... requires the CA that signed the database server certificate` | No CA: without `local-db` there is no internal CA, so set `NEST_DATABASE_SSLROOTCERT_DATA`. With `local-db`, check that `postgres-tls` is healthy. |
| `... unset PGSSLMODE` | A libpq variable in the container's environment; remove it. |
| `certificate verify failed` | A CA that did not sign the certificate: `NEST_DATABASE_SSLROOTCERT_DATA` left over after [switching](#switch-main-and-release-to-the-internal-ca), another deployment's CA, or an expired certificate. |
| `does not match host name` | `NEST_DATABASE_URL` must use `postgres` or `NEST_POSTGRES_TLS_HOSTNAME`. |
| `server does not support SSL, but SSL was required` | The server has no TLS: check the `postgres` log. |
| `no pg_hba.conf entry ... no encryption` | A client without TLS reached the TLS server. |
| `nest-postgres: set both NEST_POSTGRES_TLS_CERT and NEST_POSTGRES_TLS_KEY` | Only one is set; the server does not start. |
| `could not load private key file` / `private key file ... has group or world access` | A malformed operator key; the entrypoint sets the ownership itself, so check the PEM. |

## Limitations

- Only the Dokploy file's `local-db` has TLS. `compose.yaml`'s `local-db` stays
  loopback-only without TLS, for local development.
- Clients authenticate with the password (SCRAM) inside TLS; client certificates
  remain available through `NEST_DATABASE_SSLCERT[_DATA]` for external servers but
  are not configured for `local-db`.
- Inside the `postgres` container the Unix socket keeps the image's `trust`, as
  before; only someone who can already run commands in that container can use it.
- The internal CA is not revocable: the server certificate is short-lived instead,
  and a CA rotation with `retire-ca` replaces a compromised CA.
- Switching to or from the override, and the first deploy of this version, restart
  PostgreSQL. Leaf and CA rotations do not.
