# Hosted gRPC rollout runbook and evidence (H09)

This page is the operator runbook for taking the public gRPC gateway from staging
to production. It also records the evidence for each gate, from
[#90](https://github.com/cerulean-works/nest/issues/90). It follows the H06
feasibility study ([#78](https://github.com/cerulean-works/nest/issues/78),
[Public gRPC transport](public-grpc-transport)), H07/F02a
([#87](https://github.com/cerulean-works/nest/pull/87)), and the H08/E07/E08
implementation ([#88](https://github.com/cerulean-works/nest/pull/88),
[Run the public gRPC gateway pilot](public-grpc-gateway)).

> [!IMPORTANT]
> **Nothing on this page activates anything.** `nest.config.HOSTED_PROFILE_DEFAULT`
> stays `False` until every gate below is **live passed** and the operator
> explicitly approves H09 and the security and workload policy. Two things are
> separate:
>
> - **Trusted Early Access pilot on the production name.** The Release deployment's
>   gateway already answers on `grpc.nest.cerulean.works:443`, and the maintainer
>   directed onboarding docs for an approved, trusted cohort that opts in with
>   `NEST_PROFILE=hosted` ([#133](https://github.com/cerulean-works/nest/issues/133),
>   [Hosted Early Access pilot](early-access)). The evidence for that name is a
>   historical operator report (rows B4 and C1), not an independent observation.
>   The cohort is operator policy, enforced through Project membership, Provider
>   approval and Platform grants, not by a per-user allowlist; the negative cases
>   (B5, R6) are still pending live.
> - **H09 default activation and broader access.** Making the hosted profile the
>   SDK's default, admitting anyone beyond the approved cohort, and any further
>   change to public DNS, routes or firewall wait for every gate below and the
>   operator's explicit H09 approval. The production switch is a separate,
> small pull request after that approval. It is never merged automatically, and it
> never weakens TLS or session binding. CI results are synthetic evidence. They
> never count as live acceptance.

## Status legend

| Status | Meaning |
| --- | --- |
| **Implemented** | In this repository, reviewed |
| **CI** | Passes in CI or a reproducible local fixture: synthetic, no live system |
| **Live passed** | Run against the staging or production deployment, with the evidence recorded below |
| **PENDING** | Needs a live run that has not happened. The exact commands and expected results are given. |
| **BLOCKED** | Needs a dependency, an access or a decision first; named in the row |
| **Approved** | The operator signed it off, with name and date in the evidence record |

## Evidence matrix

| Gate | Implemented | CI / synthetic | Live | Approved |
| --- | --- | --- | --- | --- |
| A1. Deploy fails at network creation on an overlapping subnet; operator override | Yes | **CI**: `tests/repro_migrate_stall.sh` step 1, `test_deploy_doctor.py` | Seen on 2026-11-26 (override `10.253.250.0/28`); `preflight` not yet run on the host: **PENDING** | n/a |
| A2. Subnet, gateway, trusted-proxy, allowed-peer and edge consistency preflight | Yes (`nest-deploy-doctor.py preflight`) | **CI** | **PENDING** (run R1) | n/a |
| A6. Gateway upstream resolves only to grpc-origin; the Controller's actual peer is the gateway's /32 (#109) | Yes (`controller-grpc-origin` alias, entrypoint resolution check, mapped-address handling, `nest-deploy-doctor.py gateway-runtime`) | **CI**: `smoke_public_grpc_networks.sh` (Dokploy-like multi-network topology, old configuration fails, current passes), `test_deploy_doctor.py`, `test_public_api_security.py` | Failure seen on 2026-11-26: preflight passed, but the generic upstream resolved to the edge address and `unauthenticated_refused` got `PERMISSION_DENIED`. Staging at `5ab0c04` (fix deployed): `gateway-runtime` 7/7 passed, correlated gateway-to-origin probe seen at both ends (operator report recorded in [#112](https://github.com/cerulean-works/nest/issues/112)) | n/a |
| A7. The gateway follows the edge proxy when Dokploy recreates Traefik on another address, without widening the /32 (2026-12-06 outage) | Yes (`NEST_GRPC_EDGE_PROXY` unset: `NEST_GRPC_EDGE_PROXY_NAME` resolved at start and re-resolved, Envoy's RBAC reloaded from `edge/edge-rbac.yaml`, on-link addresses only, an ambiguous name admits nobody; `gateway-runtime` `edge_proxy_runtime`) | **CI**: `test_public_gateway.py` `EdgeProxyFollowTests` (real Envoy, including a squatter across a Traefik recreation), `smoke_public_grpc_networks.sh` phase 4, `test_deploy_doctor.py` | Outage seen on 2026-12-06 on Main and Release (Traefik 10.0.1.54 to 10.0.1.19; fixed by hand with the new /32). Rollout: **PENDING** maintainer sign-off on the DNS-name trust boundary ([Trust assumption](public-grpc-gateway#follow-the-edge-proxy)) and operator approval ([Roll out to Main and Release](public-grpc-gateway#roll-out-to-main-and-release)) | |
| A3. Stuck `migrate` (interrupted recreate) detected, bounded, recovered without bypassing the migration | Yes (`migrate-status`, `wait-migrate`, `recover-migrate`) | **CI**: reproduced with Compose v5.7.1, Engine 29.9.3 | Incident recovered by hand on 2026-11-26; doctor not yet run on the host: **PENDING** (R1) | n/a |
| A4. Failed migration fails closed; repeated migrations; volumes, sign-in and Tailnet kept | Yes (existing) | **CI**: `smoke_compose_env.sh`, `smoke_compose_postgres_upgrade.sh`, repro step 4 | Private SDK login, Project selection and a remote call passed after the 2026-11-26 recovery (operator report) | n/a |
| A5. Cause of the 2026-11-26 interruption | n/a | Mechanism verified; trigger **not confirmed** (see [Preflight and recover](deployment-recovery#verified-cause-and-open-hypotheses)) | **BLOCKED**: needs Compose v5.8.0 and Dokploy's deploy log of the failed attempt | n/a |
| B1. Traefik SNI passthrough with PROXY v2 on the installed Traefik | Yes (`render.sh`, two route files) | **CI**: Traefik v2.11 to v3.6.2 (`check_traefik_passthrough.sh`) | **PENDING** (R2) | |
| B2. ACME DNS-01 staging issuance, renewal and reload | Yes (existing) | Partly (renewal script fails closed; atomic publication and reload with the real Envoy, #126) | **PENDING** (R3) | |
| B3. TLS/SNI/ALPN h2, certificate verification, unauthenticated refusal, health path refused, origin bypass refused, from outside the Tailnet | Yes (existing verifier) | **CI** (real Envoy) | Staging, one external client with the explicit staging CA: 7/7 passed (operator report, #112). Second network (cloud): **PENDING** (R4) | |
| B4. Signed-in listing and one execution through the gateway; client address in the audit log; no token in logs | Yes | **CI** | Staging: fresh CLI login, signed-in listing and one execution (`--signed-in --execute`, 8/8, result `nest-public-grpc-ok`) passed (operator report, #112). Release on the production name, 2026-11-29, revision `5aeb74acf464f80ad6da9433dfad79c9b64af486`: signed-in remote result through the gateway (historical operator report, [#112](https://github.com/cerulean-works/nest/issues/112#issuecomment-7365673208); not independently observed). Audit client address and token-in-log checks: **PENDING** (R5) | |
| B5. Non-member, revoked member, wrong Project, unauthenticated, spoofed `x-forwarded-for`, batch script: refused, nothing submitted | Yes | **CI** | **PENDING** (R6) | |
| B6. Size, rate, concurrency and admission limits; saturation measured | Yes | **CI** (rate limits) | **PENDING** (R7) | |
| B7. Deadlines; cancellation before `sbatch` | Yes (H07) | **CI** | **PENDING** (R8) | |
| B8. Cancellation after `sbatch` reconciled | Yes (C03/C04, [#125](https://github.com/cerulean-works/nest/issues/125)): `SubmitExecution`, `CancelExecution` | **CI** (`tests/test_detached.py`, synthetic FakeHpc) | **PENDING**: operator-only [R8 live runbook](detached-executions#r8-live-acceptance-operator-only) on the exact candidate | |
| B9. Tailnet path unchanged throughout; rollback | Yes | **CI** | **PENDING** (R9) | |
| C1. Hosted opt-in without Tailscale from an external client; verified TLS; no plaintext or insecure fallback | Yes (E08) | **CI** (`test_hosted_profile.py`) | Staging with the explicit staging CA from an external client: passed as part of R5 above (operator report; Tailscale-off instructed, not independently observed). Production name with `NEST_PROFILE=hosted`, 2026-11-29 at `5aeb74a`: verified TLS against public roots and a signed-in remote result (historical operator report, [#112](https://github.com/cerulean-works/nest/issues/112#issuecomment-7365673208); not independently observed, and not from an independent client proven to be off the Tailnet). Independent outside client and the approved-partner [clean-client check](early-access#clean-client-check-for-an-approved-partner): **PENDING** | |
| C2. Project discovery and selection: one eligible, saved, override, several, revoked, none | Yes (E07) | **CI** (`test_project_selection.py`) | One eligible: private path passed 2026-11-26, staging gateway passed in R5 (operator reports). Saved, override, several, revoked, none: **PENDING** live | |
| C3. Quickstart, Project selection and hosted docs; minimal uv example | Yes (refreshed in [#112](https://github.com/cerulean-works/nest/issues/112)) | Docs build, `tests/test_docs_quickstart.py` | n/a | |
| D1. This runbook, rollback and monitoring | Yes | n/a | n/a | **PENDING** |
| D2. Approved cohort, NCHC/HPC workload policy, public ingress | n/a | n/a | n/a | **PENDING** (operator). The maintainer's request in [#133](https://github.com/cerulean-works/nest/issues/133) directs Early Access onboarding docs for a trusted, approved cohort; the formal sign-off record (name, date, cohort and workload policy) is not yet recorded here |
| D3. `HOSTED_PROFILE_DEFAULT=True` (default activation) and access beyond the approved Early Access cohort | **Not done, on purpose** | n/a | n/a | **BLOCKED** on every row above |

Prerequisites outside this pilot: live acceptance of C03/C04 (implemented in
#125, R8 runbook pending) for broad or long-running public use and for a
Cloudflare-proxied edge; D02, D05, D06 and H05 for untrusted users or code.

## Record each live run

Copy this block into the issue for each gate. Leave out tokens, session or user
IDs, email addresses, keys, `.env` contents and full logs:

```text
Gate:            B3 (R4)
Date (UTC):      2026-..-..
Operator:        <name>
Nest revision:   <git rev-parse --short HEAD on the Dokploy checkout>
Images:          controller <digest>, envoy v1.36.2, lego v4.25.2, traefik <version>
Client network:  residential | cloud (<provider/region>)
Command:         <exact command>
Result:          <the JSON lines, or the sanitized summary>
Status:          live passed | failed (<what>) | blocked (<what>)
```

## Runbook

Run each step on **staging** first: name `grpc.staging.<domain>` and the Let's
Encrypt **staging** directory.

On the Dokploy host, start every session with the same invocation Dokploy uses:
its project name (the application's `appName`, from `docker compose ls`), its
checkout, `compose.dokploy.yaml` (not the repository's `compose.yaml`) and the
`.env` Dokploy wrote, which also sets `COMPOSE_PROFILES`. Every `dc` command
below goes through this helper:

```bash
APP=<appName>
CODE=/etc/dokploy/compose/$APP/code
cd "$CODE"
dc() { docker compose -p "$APP" --project-directory "$CODE" -f "$CODE/compose.dokploy.yaml" --env-file "$CODE/.env" "$@"; }
dc config --services   # names only; lists grpc-gateway and grpc-certificates once their profiles are on
```

Run it from a clean shell. Variables exported in the shell override `.env` for
`docker compose` and for `nest-deploy-doctor.py preflight`, which warns when one
does. Never run plain `dc config`: it prints every secret in `.env`.

### R0. Revision and rollback point

```bash
git -C "$CODE" rev-parse HEAD
docker compose ls
docker image ls --digests | grep -E 'nest-controller|envoy|lego|traefik'
python3 scripts/nest-deploy-doctor.py migrate-status --project "$APP"
```

Record them, sanitized, in one shared R0 record per deployment (Main or Release),
together with the applied migration head (`nest-db status` in the Controller
image) and the HPC runtime: the Platform checkout's commit and the SIF or image
digest (see [Build and roll out the HPC runtime image](runtime-image)). This is
the evidence a new SDK pin needs: the Console bundle, a branch head or a docs
page does not establish what is deployed. The rollback point is the previous Dokploy deployment of the same
application. Its volumes (`postgres-data`, `tailscale-state`) are kept by every
step on this page.

### R1. Deployment preflight and migration (A1 to A4)

```bash
python3 scripts/nest-deploy-doctor.py preflight      --project "$APP" --env-file "$CODE/.env"
# Start this as you press Deploy in Dokploy (or pass --since <deploy start, RFC 3339>):
python3 scripts/nest-deploy-doctor.py wait-migrate   --project "$APP" --timeout 300
python3 scripts/nest-deploy-doctor.py migrate-status --project "$APP"
# With public-grpc, once the deploy is up (and after every redeploy or restart):
python3 scripts/nest-deploy-doctor.py gateway-runtime --project "$APP"
```

Expected: every preflight line `PASS` (a `SKIP` only with the reason checked by
hand), then `completed: <appName>-migrate-1` and exit 0. That line counts only a
migration that finished after the wait started. A timeout while `migrate-status`
shows `waiting-dependency` means PostgreSQL is not healthy; check it, and do not
recover `migrate`. On exit 3, follow
[Recover a stuck migrate](deployment-recovery#recover-a-stuck-migrate). On exit 4,
fix the cause from `--logs 40`. With `public-grpc`, every `gateway-runtime` line
must be `PASS` before R4 (see
[The upstream name and the private path](public-grpc-gateway#the-upstream-name-and-the-private-path)),
including `edge_proxy_runtime`: the RBAC peer Envoy enforces is Traefik's current
address. Rerun it after any Traefik restart or Dokploy update; with
`NEST_GRPC_EDGE_PROXY` unset the gateway follows a moved Traefik by itself (see
[Follow the edge proxy](public-grpc-gateway#follow-the-edge-proxy)).
Then check that the private path still works, from a Tailnet client:
`nest projects current` and one small remote call.

### R2. Edge route (B1)

```bash
docker exec dokploy-traefik traefik version
version=$(docker exec dokploy-traefik traefik version | awk '/^Version/{print $2}')
sh deploy/public-grpc/traefik/render.sh grpc.staging.<domain> "v$version" \
  > /etc/dokploy/traefik/dynamic/nest-grpc.yml
docker logs --since 2m dokploy-traefik 2>&1 | grep -iE 'nest-grpc|error' | head
```

Expected: no error naming `nest-grpc`. Confirm the DNS record is **DNS only**
(grey cloud): `dig +short grpc.staging.<domain>` returns the Dokploy host's
public address, not a Cloudflare one. Check that no host port 50051 or 8443 is
open and that the deployment's own HTTPS Web/Auth Domain still answers (for Main,
`https://main.nest.cerulean.works`; `auth.nest.cerulean.works` is retired and is
expected to serve no sign-in):

```bash
docker ps --format '{{.Names}} {{.Ports}}' | grep -E ':(50051|8443)->' || echo "no published gRPC ports"
curl -sS -o /dev/null -w '%{http_code}\n' https://<web origin of this deployment>/console
```

### R3. Certificate (B2)

```bash
dc logs grpc-certificates | tail -n 20
dc logs grpc-certificate-publisher | tail -n 20
dc exec grpc-certificate-publisher /bin/sh /opt/nest-grpc/publish-certificate.sh --status
dc logs grpc-gateway | grep -i -E 'secret|certificate' | tail -n 5
```

Expected:

- lego reports a certificate for the staging name from the staging CA, then
  `nest-grpc-certificate: handed the certificate for <name> to the publisher`.
- The publisher reports `published generation <id> (serial ..., sha256 ..., expires ...)`.
  On the first start after upgrading, it reports `adopted the existing pair`.
- `--status` shows that generation as active, with `live names: symlinks through current/`.
- Envoy reports loading it.

See [Certificate publication](public-grpc-gateway#certificate-publication) for
the mechanism.

**Renewal and reload continuity (bounded live evidence).** Run this in staging only.
In production, wait for the natural renewal 30 days before expiry and collect the
same evidence; never force a production issuance for it.

1. Record the starting point:
   - the publisher's `--status`
   - the gateway's start time and restart count: `docker inspect -f '{{.State.StartedAt}} {{.RestartCount}}' $(dc ps -q grpc-gateway)`
   - the current UTC time
2. From an outside client, keep verified TLS/h2 handshakes going for a bounded
   window: 600 one-second attempts. Each line records the serial served or a
   failure. Nothing here carries a credential:

   ```bash
   for i in $(seq 600); do
     if out=$(openssl s_client -connect grpc.staging.<domain>:443 -servername grpc.staging.<domain> \
          -alpn h2 -verify_return_error -CAfile letsencrypt-staging-roots.pem </dev/null 2>/dev/null) \
        && echo "$out" | grep -q '^ALPN protocol: h2'; then
       echo "$(date -u +%T) ok $(echo "$out" | openssl x509 -noout -serial)"
     else
       echo "$(date -u +%T) FAIL"
     fi
     sleep 1
   done > handshakes.log
   ```

3. While it runs, renew once in staging with the same state and token, then hand
   the pair off. No container restart is needed:

   ```bash
   dc exec grpc-certificates sh -c \
     'CLOUDFLARE_DNS_API_TOKEN_FILE=/run/secrets/cloudflare_dns_api_token /lego --accept-tos --email "$NEST_GRPC_ACME_EMAIL" --server "${NEST_GRPC_ACME_SERVER:-https://acme-staging-v02.api.letsencrypt.org/directory}" \
      --path /var/lib/lego --dns cloudflare --domains "$NEST_GRPC_PUBLIC_HOST" renew --days 90'
   dc exec grpc-certificates /bin/sh /opt/nest-grpc/renew-certificate.sh --once
   ```

   The publisher's `--watch` loop publishes the pair within a minute.
4. Evidence to keep (serials and counts only, never key material):
   - `--status` shows a new active serial.
   - `handshakes.log` holds only the old serial, then only the new one, and
     `grep -c FAIL handshakes.log` is `0`.
   - `dc logs grpc-gateway --since <start> | grep -c KEY_VALUES_MISMATCH` is `0`.
   - The gateway's start time and restart count are unchanged.
   - `verify-public-grpc.py` reports the new `days_left`.

**Recovery.** The publisher keeps the active pair whenever a candidate is
refused; the log line gives the reason.

- To go back to the previous pair: `publish-certificate.sh --rollback`. The pair
  left is held, so later renewal checks do not bring it back. Only a newly issued
  pair, or an explicit `--publish` of the held one, replaces the rollback.
  A rollback checks only that the older pair is still valid for
  `NEST_GRPC_CERT_MIN_VALIDITY` (3600 s by default), and lego schedules renewal
  from the newer pair it holds, so the older pair can lapse first. After a
  rollback, record the active pair's `expires` from `--status`, and before that
  date return with `--publish` of the held pair or a deliberate issuance.
- A certificate volume that was lost, replaced or restored from an older snapshot
  gets lego's current pair back on the next check, without a new issuance. The
  hand-off follows a successful `lego renew`, so that check still needs the ACME
  directory and Cloudflare to be reachable.
- If the publisher is stopped, the gateway keeps serving the active generation.
  Candidates wait in the inbox until it is back.
- A renewal the publisher refuses is not lost. It stays in the inbox and is
  retried every pass, logged as `kept candidate ...`. Fix the cause the log names,
  for example `NEST_GRPC_CERT_TRUST`, `NEST_GRPC_PUBLIC_HOST` or a full volume, and
  the next pass publishes it, with no new issuance. A candidate is removed only once
  it is published, already active, or older than the active certificate.
- A gateway that fails to start TLS points to a volume that was never adopted,
  with a mismatched legacy pair. Check `--status`, then publish a valid pair with
  the streamed `--publish` command in
  [Certificate publication](public-grpc-gateway#certificate-publication), or let
  the next renewal do it.

R3 stays **PENDING** until this live evidence exists for the deployment being
accepted. The repository tests use local certificates only.

### R4. Outside the Tailnet, no credential (B3)

From a machine **without Tailscale running**, once on a residential network and
once on a cloud VM:

```bash
uv run python scripts/verify-public-grpc.py grpc.staging.<domain>:443 \
  --ca-file letsencrypt-staging-roots.pem \
  --origin <dokploy-public-ip>:50051 --origin <dokploy-public-ip>:8443
```

Expected: every line `"ok": true`, exit 0. That covers `tls` (TLS 1.2+, ALPN `h2`,
the certificate verifies against the explicit staging roots),
`tls_wrong_name_refused`, `tls_http1_only_not_h2`, `unauthenticated_refused`,
`non_nest_path_refused`, and both `origin_unreachable_*`.

### R5. Signed in, hosted SDK, one execution (B4, C1, C2)

On the same outside client. For staging, name the staging gateway and its CA
explicitly; the hosted profile itself accepts only public roots:

```bash
export NEST_CONTROLLER_ADDRESS=grpc.staging.<domain>:443
export NEST_CONTROLLER_TLS=true
export NEST_CONTROLLER_TLS_CA_FILE=letsencrypt-staging-roots.pem
export NEST_AUTH_URL=https://main.nest.cerulean.works   # the web origin of the deployment under test
export NEST_HOSTED_SESSION_ADDRESS=grpc.staging.<domain>:443
uv run nest login
uv run nest projects list
uv run nest projects current
uv run python scripts/verify-public-grpc.py grpc.staging.<domain>:443 \
  --ca-file letsencrypt-staging-roots.pem --signed-in --execute
uv run examples/hosted_remote.py
```

Expected: `sdk_target` passes before any session is read; `signed_in` lists the
pilot Project; `execute` returns the expected result; the example prints `42`
twice. Then on the host:

```bash
dc exec controller nest-db audit list --limit 5   # client_address is the outside client's public address
```

**No credential in any log (B4).** Never put a real token in a command, a shell
variable, a file or an issue: `grep "<token>"` would leave it in shell history and
in the process list. `nest-deploy-doctor.py log-leak-check` reads the values from
standard input (or prompts without echo), searches every container log of the
project in memory, and prints only a count per container. It exits 0 when nothing
matches, 1 when something does, and 2 when any log could not be read. A failed
read never counts as clean.

1. A synthetic canary first. It is not a credential, so it may appear in commands.
   From the outside client, send it as a bearer token. The gateway must answer
   `UNAUTHENTICATED`:

   ```bash
   canary=nest-canary-$(python3 -c 'import secrets; print(secrets.token_hex(12))')
   uv run python - "$canary" <<'PY'
   import sys, grpc
   from nest.proto import execution_pb2, execution_pb2_grpc
   roots = open("letsencrypt-staging-roots.pem", "rb").read()
   channel = grpc.secure_channel("grpc.staging.<domain>:443", grpc.ssl_channel_credentials(roots))
   stub = execution_pb2_grpc.ExecutionServiceStub(channel)
   try:
       stub.ListEligibleProjects(execution_pb2.ListEligibleProjectsRequest(), timeout=10,
                                 metadata=[("authorization", "Bearer " + sys.argv[1])])
   except grpc.RpcError as error:
       print(error.code().name)   # UNAUTHENTICATED
   PY
   echo "$canary"   # give this to the host check below
   ```

   ```bash
   # host: 0 occurrences everywhere, exit 0
   python3 scripts/nest-deploy-doctor.py log-leak-check --project "$APP" --canary <canary>
   ```

2. The real pilot session used in R5. Pipe its tokens from the client's credential
   store straight into the host check over SSH. They are never printed, and never
   appear in an argument, the shell history or a file:

   ```bash
   # client: the stored session's access and refresh tokens, one per line, to the host's stdin
   uv run python -c 'import sys
   from nest.config import load_cli_auth_config
   from nest.login import CredentialStore
   config = load_cli_auth_config()
   session = CredentialStore(config.credentials_file).load(config.url)
   sys.stdout.write(session.access_token + "\n" + session.refresh_token + "\n")' \
     | ssh <dokploy-host> 'cd /etc/dokploy/compose/<appName>/code && python3 scripts/nest-deploy-doctor.py log-leak-check --project <appName>'
   ```

   Expected: a `PASS <container>: 0 occurrence(s)` line for every container of the
   project, and exit 0. Tokens from an earlier refresh of the same session are not
   covered, so run R5 with a fresh `nest login`, and this check right after it.

If the check reports `LEAK`:

- Do not open, copy or attach the logs. Record only the gate, the container name
  and the count.
- End the session at once: `nest logout` on the client, and on the host
  `dc exec controller nest-db sessions revoke` for that User (see
  [Revoke sessions](authentication#revoke-sessions)).
- Stop public traffic ([Roll back](public-grpc-gateway#roll-back), step 1). Then
  discard the affected container's log by recreating it:
  `dc up -d --force-recreate <service>`. With the `json-file` driver that removes
  its log file. Mark B4 failed until the cause is fixed and the check passes.

Also cover the selection cases with one pilot account each: a saved choice
(`nest projects use`), an explicit `NEST_PROJECT_ID`, several eligible Projects
with no terminal (`ProjectSelectionError`, nothing runs), and a revoked membership
(refused, and the saved choice is forgotten). After production approval, repeat
R4 and R5 with `NEST_PROFILE=hosted` and none of the variables above, against
`grpc.nest.cerulean.works:443` with system roots.

### R6. Refusals (B5)

With a non-member, a revoked member, and a member who names a wrong
`NEST_PROJECT_ID`, run the same small call, then send one call without a session,
one with a forged `x-forwarded-for`, and one `SubmitJob` batch script
(`examples/grpc_slurm_jobs.py` with the R5 settings). Expected:
`RemoteAccessDeniedError` or `UNAUTHENTICATED`, and `FAILED_PRECONDITION`
(`limit_batch_scripts_unbounded`) for the batch script. Each audit record names
the real client address, never the forged one. Then check that nothing reached
Slurm:

```bash
dc exec controller nest-db audit list --limit 20
# on the login node, as the service account: no job from these attempts
squeue -u <service account> --start; sacct -u <service account> -S <start time> -n -X -o JobID,JobName,State
```

### R7. Limits and saturation (B6)

Within the approved pilot only, with the pilot limits from
`deploy/public-grpc/staging.env.example`. Use a load tool (for example `ghz`)
against `ListEligibleProjects` with a pilot session, never `Execute`. Raise the
rate until you see `RESOURCE_EXHAUSTED` from the gateway (`200` request burst, 50
per second) and from the Controller (`rate_limited`). Record the latency
percentiles, the error mix, and Envoy's and the Controller's memory
(`docker stats --no-stream`). Check admission with `NEST_LIMIT_ACTIVE_PER_USER + 1`
concurrent small calls: the extra one is refused with `limit_active_per_user`.
The pilot runs with `NEST_ADMISSION_POLICY=bounded` (the default; the pilot refuses
`slurm` at start). Slurm-authoritative admission on hosted Main or Release needs
its own reviewed policy and revised negative tests first; see
[Slurm-authoritative admission](admission-limits#trusted-deployments-only).

### R8. Deadlines and cancellation (B7, B8)

- A call with `NEST_RPC_TIMEOUT=30` to a function that sleeps 60 s ends in
  `DEADLINE_EXCEEDED`, and the submission is not repeated.
- A long silent call inside the bounded pilot (for example 900 s) completes
  through the gateway (idle bound 1200 s).
- Interrupt a call (Ctrl-C) while the result is still uploading or waiting for
  admission. Expected: `CANCELLED` before `sbatch`, with no job in `sacct`.
- Cancellation before and after `sbatch` (B8), with a candidate that includes
  C03/C04: follow the operator-only
  [R8 live runbook](detached-executions#r8-live-acceptance-operator-only). On a
  candidate without them, mark B8 **BLOCKED**, unless the operator records that
  the pilot's bounded job length accepts it.

### R9. Tailnet regression and rollback (B9)

Throughout R2 to R8, a Tailnet client runs `nest projects current` and one small
call; both must keep working. Then rehearse the
[rollback](public-grpc-gateway#roll-back): delete
`/etc/dokploy/traefik/dynamic/nest-grpc.yml`, and check that R4's `tls` check now
fails to connect while the Tailnet client still works. Restore the file
afterwards.

### R10. Monitoring

Before production, alerts must exist and be delivered for:

- `days_left` under 14, from a daily `verify-public-grpc.py` run without credentials;
- a rising share of `RESOURCE_EXHAUSTED`, or `UH`/`UF` flags, in Envoy's access log;
- the Controller's `RPC refused` and `RPC rate-limited` warnings;
- `migrate-status` other than `completed` after a deploy.

[Monitor the hosted pilot](monitoring) has the collectors
(`scripts/nest-monitor.py`), the separate `nest` scrape job, the Grafana-managed
rules routed to one operator-approved contact point, safe drills and rollback. It
changes neither the vLLM job nor the default contact point, and needs a reviewed
change in the separately owned monitoring stack. R10 is **PENDING** until the
checklist in [Live acceptance (R10)](monitoring#live-acceptance-r10) is recorded:
the repository implementation and its CI tests are synthetic evidence only.

## Production activation (after approval only)

1. The operator approves, in the issue: every gate above **live passed** (or
   **BLOCKED** with an accepted, recorded scope decision for B8), the pilot
   cohort, and the NCHC/HPC workload policy.
2. Repeat R2 and R3 with the production name and
   `NEST_GRPC_ACME_SERVER=https://acme-v02.api.letsencrypt.org/directory`. The
   production DNS record (DNS only) already serves the trusted Early Access pilot
   (see the note at the top of this page); confirm it is still DNS only instead of
   creating it. Repeat R4, R5 and R9 against `grpc.nest.cerulean.works:443` with
   system roots and `NEST_PROFILE=hosted`.
3. Open the follow-up pull request that sets `HOSTED_PROFILE_DEFAULT = True`, with
   the evidence linked. It is reviewed and merged by a person.
4. Rollback at any time: revert that pull request (clients go back to the local
   default, and the Tailnet path is untouched), then follow
   [Roll back](public-grpc-gateway#roll-back).
