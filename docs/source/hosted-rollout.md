# Roll out the hosted gRPC endpoint

This runbook is for operators who take the public gRPC gateway from staging to
production. It gives the commands and expected results for each step (R0 to R10),
how to turn on the hosted default after approval, and how to roll back. For the
gateway itself, see [Run the public gRPC gateway pilot](public-grpc-gateway); for
the design, see [Public gRPC transport](public-grpc-transport).

> [!IMPORTANT]
> **Nothing on this page turns anything on by itself.** Keep these limits in mind:
>
> - **The hosted profile is the default from `v0.1.0a5`.** The maintainer approved
>   H09 for the trusted Early Access cohort in
>   [#90](https://github.com/cerulean-works/nest/issues/90#issuecomment-7548063534), accepting that the staging evidence below is incomplete, and
>   [#222](https://github.com/cerulean-works/nest/pull/222) (merged) set
>   `nest.config.HOSTED_PROFILE_DEFAULT = True` for `v0.1.0a5`, which is published. Earlier
>   SDKs, including the Early Access commit `5aeb74a` (no `.submit()`) that the
>   pilot installed before `v0.1.0a5`, use the public endpoint only with
>   `NEST_PROFILE=hosted`. The SDK switch deploys nothing: the `v0.1.0a5`
>   operator gates still apply before the tag and before any Release Deploy.
> - **Trusted Early Access pilot only.** The Release deployment's gateway already
>   answers on `grpc.nest.cerulean.works:443` for an approved, trusted cohort (see
>   [Hosted Early Access pilot](early-access)).
>   The cohort is operator policy, enforced through Project membership, Provider
>   approval and Platform grants. There is no per-user allowlist for access:
>   `nest-db pilot` (`approve`, `revoke`) only sets whether the Console *shows* a
>   User the hosted connection profile
>   ([Hosted pilot visibility](origin-migration#hosted-pilot-visibility)). It
>   controls visibility, not authorization: a User without the mark can still call
>   the gateway with a valid session, and removing the mark stops nothing.
> - **Not for untrusted users or untrusted code.** Execution is trusted Python run
>   as one HPC account (see [Security](security)). Broad or long-running public use,
>   and a Cloudflare-proxied edge, also need cancellation after `sbatch` to be
>   validated on a live cluster. That is validated on Main and still pending on
>   Release (R8 below).
> - **Wider access waits for approval.** Admitting anyone beyond the approved
>   cohort, and any further change to public DNS, routes or firewall, happen only
>   after every step below has passed on the live deployment and the operator has
>   approved the security and workload policy in writing, recorded where the
>   rollout is tracked. The default switch was a separate, small pull request,
>   reviewed and merged by a person; it never weakens TLS or session binding. CI
>   results do not replace the live runs.
> - **Rollback is always available.** Deleting the Traefik route stops public
>   traffic at once and leaves the Tailnet path untouched
>   ([Roll back](#roll-back)). The Main and Release env examples follow the edge
>   proxy by name rather than a pinned IP (#467); removing an existing pin needs
>   the maintainers' recorded sign-off and the operator's approval for the
>   deployment, and setting the pin again is the rollback for following
>   ([Follow the edge proxy](public-grpc-gateway#follow-the-edge-proxy)).

## Current status

| Item | Status |
| --- | --- |
| C1. Hosted opt-in without Tailscale from an external client, with verified TLS and no plaintext or insecure fallback | On the production name with `NEST_PROFILE=hosted`: verified TLS against public roots and a signed-in remote result, from a historical operator report, not independently observed. A check from an independent client proven to be off the Tailnet, and the approved-partner [clean-client check](early-access#clean-client-check-for-an-approved-partner): **PENDING** |
| D2. Approved cohort, HPC workload policy and public ingress | Operator approval: **PENDING** |
| D3. `HOSTED_PROFILE_DEFAULT=True` (default activation) and access beyond the approved cohort | Default activation for the trusted cohort: **APPROVED** by the maintainer in [#90](https://github.com/cerulean-works/nest/issues/90#issuecomment-7548063534) with the staging evidence accepted as incomplete; the switch is [#222](https://github.com/cerulean-works/nest/pull/222) (merged), shipped in the published `v0.1.0a5`; it reaches users with an SDK that contains it, not the Early Access commit `5aeb74a` the pilot installed before `v0.1.0a5`. Access beyond the approved cohort, and broad or untrusted use: **BLOCKED** until every step below has passed on the live deployment and the approval above is given |

Validated on **Main**, in part, from the recorded acceptance runs (not repeated
on Release). These are historical results at the revisions named, not a check of
the current deployment:

- **R1, deployment preflight and migration: partial.** The deployed Main revision
  and migration head were read from the Dokploy host
  ([#118](https://github.com/cerulean-works/nest/issues/118#issuecomment-7444233655)),
  and the preflight after the Main gateway restore was reported by the operator
  ([#90](https://github.com/cerulean-works/nest/issues/90#issuecomment-7444616299)).
  R1 expects every preflight line `PASS` and a completed migration; that report is
  operator-reported, passing except the known `hpc_account` and `database_tls`
  warnings, which stay open. Rerun R1 for the revision deployed now.
- **R8, deadlines and cancellation: cancellation subset only.** Validated on Main:
  cancel before `sbatch` ends `CANCELLED` with no Slurm job, and cancel after
  `sbatch` signals `scancel`, holds the reservation until Slurm reports
  `CANCELLED`, and a second cancel is `ALREADY_FINAL`
  ([#90](https://github.com/cerulean-works/nest/issues/90#issuecomment-7452891761),
  one authorized job on Main at `ce6d195`). Cancellation after `sbatch` is
  **pending on Release**. The other R8 cases are **pending** everywhere: the
  `NEST_RPC_TIMEOUT` deadline, the long silent call through the gateway, and an
  interrupt during upload or admission.

Not yet validated on a live deployment: the edge route and certificate renewal
(R2, R3), the check from a cloud network (R4), the audit and log checks
(R5), the refusals (R6), the limits (R7), R1 and R8 on Release, the remaining R8 cases, the Tailnet
regression and rollback (R9), and monitoring (R10). The remaining live checks are
tracked in [#329](https://github.com/cerulean-works/nest/issues/329).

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

Record each step's sanitized result where the rollout is tracked (the issue or
pull request for the rollout): the date, the operator, the Nest revision on the
Dokploy checkout, the image versions, the client network, the exact command, the
result and its status (passed, failed or blocked). Leave out tokens, session or
user IDs, email addresses, keys, `.env` contents and full logs.

### R0. Revision and rollback point

```bash
git -C "$CODE" rev-parse HEAD
docker compose ls
docker image ls --digests | grep -E 'nest-controller|envoy|lego|traefik'
python3 scripts/nest-deploy-doctor.py migrate-status --project "$APP"
```

Write these down once per deployment (Main or Release), sanitized, together with
the applied migration head (`nest-db status` in the Controller image) and the HPC
runtime: the staged worker bundle ID (`python -m nest.worker_bundle status` in the
Controller image, which comes with the Controller revision; see
[Worker bundle](deploy#worker-bundle)) and the SIF or image digest (see
[Build and roll out the HPC runtime image](runtime-image)). There is no separate
HPC checkout to update or record. This record, not the
Console bundle, a branch head or a docs page, is what establishes what is
deployed, for example before you pin a new SDK commit. The rollback point is the
previous Dokploy deployment of the same application. Its volumes (`postgres-data`,
`tailscale-state`) are kept by every step on this page.

> [!WARNING]
> Dokploy's
> [scheduled cleanup on the host](deploy-images#scheduled-cleanup-on-the-host)
> can delete images pulled ahead of a rollout, the previous images a rollback
> needs, and the data volumes of a stack whose containers were removed. Check
> that the rollout and rollback images are present on the host before stopping
> anything.

### R1. Deployment preflight and migration

```bash
python3 scripts/nest-deploy-doctor.py preflight      --project "$APP" --env-file "$CODE/.env"
# Start this as you press Deploy in Dokploy (or pass --since <deploy start, RFC 3339>):
python3 scripts/nest-deploy-doctor.py wait-migrate   --project "$APP" --timeout 300
python3 scripts/nest-deploy-doctor.py migrate-status --project "$APP"
# With public-grpc, once the deploy is up (and after every redeploy or restart):
python3 scripts/nest-deploy-doctor.py gateway-runtime --project "$APP"
```

Set the
[required Dokploy deploy command](deploy-images#required-dokploy-deploy-command)
on the application before the first save or deploy with this revision. Before that
save, also check that `docker compose version` on the host is v2.26 or newer, and,
with `public-grpc`, that `NEST_GRPC_ORIGIN_IP_RANGE` is in the lines you save.

**From v0.1.0b1 (Release's revision, which builds on the host).** The first save must
also add the settings that revision did not have. Without the range Compose refuses the
file, and without the images the guard-first command refuses to deploy; both leave the
running stack as it is. `preflight` names each of them:

| Add | With | Named by |
| --- | --- | --- |
| `NEST_DEPLOY_CHANNEL='release'` | always | `image_revision` |
| `NEST_CONTROLLER_IMAGE` as a digest, instead of its tag | always | `image_pinning` |
| `NEST_POSTGRES_TLS_IMAGE` | `local-db` | `image_pinning` |
| `NEST_GRPC_GATEWAY_IMAGE` | `public-grpc` | `image_pinning` |
| `NEST_GRPC_CERTIFICATES_IMAGE` | `public-grpc-acme` | `image_pinning` |
| `NEST_GRPC_ORIGIN_IP_RANGE` | `public-grpc` | `gateway_reserved` |

A `NEST_POSTGRES_IMAGE` or `NEST_TAILSCALE_IMAGE` that is a tag must become a digest or
go. `NEST_ENVOY_IMAGE` and `NEST_LEGO_IMAGE` are no longer read; remove them. No profile
is new. The new `postgres-tls` service starts with `local-db`, and PostgreSQL's container
is replaced while its volume and data stay. `preflight` cannot see Dokploy's deploy
command, so check that one yourself.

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
address. Rerun it after any Traefik restart or Dokploy update. A pinned
`NEST_GRPC_EDGE_PROXY` must be updated by hand when Traefik moves; only a gateway
that follows the edge proxy by name tracks it by itself (see
[Follow the edge proxy](public-grpc-gateway#follow-the-edge-proxy)).
Then check that the private path still works, from a Tailnet client:
`nest projects current` and one small remote call.

### R2. Edge route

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

### R3. Certificate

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

**Check renewal and reload continuity.** Run this in staging only. In production,
wait for the natural renewal 30 days before expiry and check the same results;
never force a production issuance for it. The repository tests use local
certificates only, so run this on each live deployment.

1. Note the starting point:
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
4. Expected (keep serials and counts only, never key material):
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
  rollback, note the active pair's `expires` from `--status`, and before that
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

### R4. Outside the Tailnet, no credential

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

### R5. Signed in, hosted SDK, one execution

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

**No credential in any log.** Never put a real token in a command, a shell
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

- Do not open, copy or attach the logs. Note only the container name and the
  count.
- End the session at once: `nest logout` on the client, and on the host
  `dc exec controller nest-db sessions revoke` for that User (see
  [Revoke sessions](authentication#revoke-sessions)).
- Stop public traffic ([Roll back](public-grpc-gateway#roll-back), step 1). Then
  discard the affected container's log by recreating it:
  `dc up -d --force-recreate <service>`. With the `json-file` driver that removes
  its log file. Treat this step as failed until the cause is fixed and the check
  passes.

Also cover the selection cases with one pilot account each: a saved choice
(`nest projects use`), an explicit `NEST_PROJECT_ID`, several eligible Projects
with no terminal (`ProjectSelectionError`, nothing runs), and a revoked membership
(refused, and the saved choice is forgotten). After production approval, repeat
R4 and R5 with `NEST_PROFILE=hosted` and none of the variables above, against
`grpc.nest.cerulean.works:443` with system roots.

### R6. Refusals

With a non-member, a revoked member, and a member who names a wrong
`NEST_PROJECT_ID`, run the same small call, then send one call without a session,
one with a forged `x-forwarded-for`, and one `SubmitJob` batch script
(`examples/grpc_slurm_jobs.py` with the R5 settings plus `NEST_SLURM_WORKDIR`,
which it reads; a placeholder path is enough, because the batch-script check
refuses the call before anything reaches Slurm). Do not set `NEST_SLURM_ACCOUNT`,
so that the Project's default account is used: a named account that is not linked
to the Project is refused earlier, as `not_permitted`, and never reaches the
batch-script check:

```bash
export NEST_SLURM_WORKDIR=/placeholder/workdir
uv run examples/grpc_slurm_jobs.py
```

Expected:
`RemoteAccessDeniedError` or `UNAUTHENTICATED`, and `FAILED_PRECONDITION`
(`limit_batch_scripts_unbounded`) for the batch script. Each audit record names
the real client address, never the forged one. Then check that nothing reached
Slurm:

```bash
dc exec controller nest-db audit list --limit 20
# on the login node, as the service account: no job from these attempts
squeue -u <service account> --start; sacct -u <service account> -S <start time> -n -X -o JobID,JobName,State
```

### R7. Limits and saturation

Within the approved pilot only, with the pilot limits from
`deploy/public-grpc/staging.env.example`. Use a load tool (for example `ghz`)
against `ListEligibleProjects` with a pilot session, never `Execute`. Raise the
rate until you see `RESOURCE_EXHAUSTED` from the gateway (`200` request burst, 50
per second) and from the Controller (`rate_limited`). Note the latency
percentiles, the error mix, and Envoy's and the Controller's memory
(`docker stats --no-stream`). Check admission with `NEST_LIMIT_ACTIVE_PER_USER + 1`
concurrent small calls: the extra one is refused with `limit_active_per_user`.
The pilot runs with `NEST_ADMISSION_POLICY=bounded` (the default; the pilot refuses
`slurm` at start). Slurm-authoritative admission on hosted Main or Release needs
its own reviewed policy and revised negative tests first; see
[Slurm-authoritative admission](admission-limits#trusted-deployments-only).

### R8. Deadlines and cancellation

- A call with `NEST_RPC_TIMEOUT=30` to a function that sleeps 60 s ends in
  `DEADLINE_EXCEEDED`, and the submission is not repeated.
- A long silent call inside the bounded pilot (for example 900 s) completes
  through the gateway (idle bound 1200 s).
- Interrupt a call (Ctrl-C) while the result is still uploading or waiting for
  admission. Expected: `CANCELLED` before `sbatch`, with no job in `sacct`.
- Cancellation before and after `sbatch`, on a revision that includes detached
  executions (`SubmitExecution`, `CancelExecution`): follow the operator-only
  [live cancellation check](detached-executions#live-cancellation-check-operator-only).

### R9. Tailnet regression and rollback

Throughout R2 to R8, a Tailnet client runs `nest projects current` and one small
call; both must keep working. Then rehearse the
[rollback](#roll-back) for the deployment under test only: move its route file
aside (production: `nest-grpc-release.yml`; never Main's `nest-grpc.yml` for the
production name), and check that R4's `tls` check now fails to connect while the
Tailnet client and the other deployment still work. Restore the file afterwards.

### R10. Monitoring

Before production, alerts must exist and be delivered for:

- the Controller or the gateway not running, unhealthy or restarting repeatedly;
- sign-ins failing for operator-side reasons, or most sign-ins failing, and the
  hosted pilot approval check failing;
- a high share of remote calls failing for platform reasons (not the function
  raising or its environment build failing);
- an environment build failing for an operator-side reason, from the recorded
  failure reason;
- `days_left` under 14, from a daily `verify-public-grpc.py` run without credentials;
- a rising share of `RESOURCE_EXHAUSTED`, or `UH`/`UF` flags, in Envoy's access log;
- the Controller's `RPC refused` and `RPC rate-limited` warnings;
- `migrate-status` other than `completed` after a deploy.

[Monitor the hosted pilot](monitoring) has the collectors
(`scripts/nest-monitor.py`), the separate `nest` scrape job, the Grafana-managed
rules routed to one operator-approved contact point, safe drills and rollback. It
changes neither the vLLM job nor the default contact point, and needs a reviewed
change in the separately owned monitoring stack. This step is done when every item
in its [Live acceptance checklist](monitoring#live-acceptance-checklist) holds on
the live deployment; the repository's CI tests use synthetic series only.

## Turn on the hosted default (after approval only)

1. The operator approves in writing, recorded where the rollout is tracked: every
   step above passed on the live deployment, with its sanitized result recorded
   (or cancellation after `sbatch` is blocked and the operator's decision to scope
   it out is recorded there too), the pilot cohort, and the NCHC/HPC workload
   policy.
2. Repeat R2 and R3 with the production name and
   `NEST_GRPC_ACME_SERVER=https://acme-v02.api.letsencrypt.org/directory`. The
   production DNS record (DNS only) already serves the trusted Early Access pilot;
   confirm it is still DNS only instead of creating it. Repeat R4, R5 and R9
   against `grpc.nest.cerulean.works:443` with system roots and
   `NEST_PROFILE=hosted`. On the production name, R9's rollback rehearsal removes
   Release's route file, `nest-grpc-release.yml`, never `nest-grpc.yml`.
3. Open the pull request that sets `HOSTED_PROFILE_DEFAULT = True`, with the
   recorded live results and the approval linked. A person reviews and merges it.
   For `v0.1.0a5` this was [#222](https://github.com/cerulean-works/nest/pull/222),
   under the approval in #90.
4. To undo it, revert that pull request in a new SDK release (clients of that
   release go back to the local default, already installed SDKs keep theirs, and
   the Tailnet path is untouched), then follow [Roll back](#roll-back) if public
   traffic must stop too.

## Roll back

To go back to the previous revision, keep `NEST_GRPC_ORIGIN_IP_RANGE` set: older
files use it too, so the network and the gateway's address stay as they are. This is the
default way back for the deployment files; `gateway-runtime` of the newer checkout
confirms the result.

- A revision from before the image guard (v0.1.0b1) has no `image-guard` service, so
  the guard-first command refuses to deploy it and changes nothing. Clear Dokploy's
  deploy command for that deploy only, and set it again afterwards.
- That revision also cannot run on the migrated database: it refuses a schema newer than
  its own. Restore the backup from before the upgrade first
  ([Releasing](releasing), [Database](database)).

The other parts, fastest first. The Tailnet path stays in place throughout.

1. **Stop public traffic:** delete the route file of the deployment that serves
   the name, and only that one. Traefik drops the route at once.
   - Production (`grpc.nest.cerulean.works`, the Release deployment):
     `/etc/dokploy/traefik/dynamic/nest-grpc-release.yml`.
   - Main (`grpc.main.nest.cerulean.works`):
     `/etc/dokploy/traefik/dynamic/nest-grpc.yml`.

   Never delete the other deployment's route file: `nest-grpc.yml` is Main's only
   live route, and removing it for a production incident takes Main down and
   leaves the production name serving. Check first that the file's `HostSNI` names
   the host you mean to stop. The per-deployment procedure is in
   [Roll back one environment](multi-environment#roll-back-one-environment); removing
   the gateway is in [Roll back](public-grpc-gateway#roll-back).
2. **Hosted default:** revert the pull request that set
   `HOSTED_PROFILE_DEFAULT = True` (#222). Only SDKs released after the revert go
   back to the local default; stopping public traffic (step 1) is what reaches
   every installed SDK.
3. **Edge proxy:** if a deployment follows the edge proxy by name, set
   `NEST_GRPC_EDGE_PROXY` to Traefik's current address as a /32 again and recreate
   the gateway (see [Roll out to Main and Release](public-grpc-gateway#roll-out-to-main-and-release)).
4. **A whole deployment:** redeploy the previous Dokploy deployment recorded in
   R0. Its volumes are kept.
