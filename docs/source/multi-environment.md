# Run Main and Release side by side on one Dokploy host

This page explains how to run two independent Nest deployments on the same Dokploy
host and Traefik. Both use the same reviewed `compose.dokploy.yaml`. Main is
deployed from the `main` branch and Release from one approved, immutable `v*` tag.
A Main deploy must never replace, route to, migrate, overwrite or use the state of
the Release deployment, and the reverse holds too (#118).

|                | Main / development                                     | Release / Early Access                                 |
| -------------- | ------------------------------------------------------ | ------------------------------------------------------ |
| Source         | `main` branch                                          | one approved immutable `v*` tag (first target `v0.1.0a5`) |
| Web and sign-in | `https://main.nest.cerulean.works`                    | `https://nest.cerulean.works`                          |
| gRPC           | `grpc.main.nest.cerulean.works:443`                    | `grpc.nest.cerulean.works:443`                         |
| Audience       | authorized developers and operators                    | approved hosted users                                  |
| SDK selection  | explicit endpoint and origin with verified TLS ([below](#connect-the-sdk-to-main)) | the canonical zero-setting path, only after H09 (#90) |
| Template       | [`deploy/environments/main.env.example`](https://github.com/cerulean-works/nest/blob/main/deploy/environments/main.env.example) | [`deploy/environments/release.env.example`](https://github.com/cerulean-works/nest/blob/main/deploy/environments/release.env.example) |

Web and sign-in go through the existing Cloudflare Tunnel HTTP ingress to Dokploy's
Traefik, and from there to each Controller's port 8080. gRPC uses DNS-only records
and Traefik's TCP `HostSNI` TLS passthrough with PROXY v2 to each deployment's own
Envoy, which forwards to its Controller over private h2c. There are no public gRPC
host ports and no HTTP Domain routes for gRPC. See
[Run the public gRPC gateway pilot](public-grpc-gateway).

Everything on this page is operator work. The repository provides templates,
read-only checks and a disposable test. Nobody deploys, changes DNS, the Tunnel or
OAuth, issues a tag or moves data for you.

## What keeps the two apart

Dokploy runs each Compose application under its own project name, its `appName`.
That name scopes every container, network and volume that the file defines. The
external edge network (`dokploy-network`) and the Traefik on it are the only things
the two applications share. Every collision on this page comes from that shared
network or from shared outside resources (DNS, certificates, the Tailnet, the HPC
cluster).

| Resource | Isolated by | What must differ | Checked by |
| --- | --- | --- | --- |
| Containers, `tailnet`, `grpc-origin`, `acme` networks | Compose project (appName) | one Dokploy application each; never the default project `nest` twice | `preflight` `project_identity` |
| Controller and migrate image (the revision) | **not isolated by the project**: an image tag is shared by the whole Docker daemon | `NEST_CONTROLLER_IMAGE`: one tag per application (`nest-controller:main`, `nest-controller:release`) | `preflight` `controller_image`, `controller_revision` |
| `grpc-origin` subnet and gateway address | settings | `NEST_GRPC_ORIGIN_SUBNET`, `NEST_GRPC_GATEWAY_ADDRESS`, `NEST_GRPC_TRUSTED_PROXIES`, `NEST_GRPC_ALLOWED_PEERS` | `preflight` `origin_subnet_free` (names the other deployment) |
| `controller-grpc-origin` (gateway upstream) | it exists only on the project's own `grpc-origin` (#109) | nothing; keep it | `gateway-runtime` `upstream_alias`, `upstream_dns` |
| Gateway name on the edge network | **`NEST_GRPC_EDGE_ALIAS`** (new, default `nest-grpc-gateway`) | one unique alias per deployment | `preflight` and `gateway-runtime` `edge_alias`; the entrypoint refuses a Compose service name |
| Traefik route | its own file, rendered with **`render.sh --instance`** | router, service and serversTransport names, SNI name, target alias | `preflight` `route_names`, `route_sni`, `route_target` |
| Public name and certificate | `NEST_GRPC_PUBLIC_HOST`; `grpc-certificates` and `grpc-acme-state` volumes | name; ACME account; Cloudflare token where practical | `preflight` `public_host` |
| PostgreSQL | `postgres-data` volume, `postgres` on the project's `tailnet` only | password (`NEST_DATABASE_PASSWORD`); with verified TLS, its own CA and server name (`nest-postgres-main` / `nest-postgres-release`, [database TLS](database-tls)) | `preflight` `database_host` (no other container on the edge answers to `postgres`), `database_tls` |
| Tailnet node | `tailscale-state` volume | `NEST_TAILSCALE_HOSTNAME`; its own enrollment key | `preflight` `tailnet_hostname` |
| Web origin, OAuth callback, cookies | Dokploy Domain per application; host-only `__Host-` cookies | `NEST_GOOGLE_REDIRECT_URL`, `NEST_PUBLIC_URL`, Google client secret where practical | manual (#96) |
| HPC workdir (runtime, environments, jobs) | settings | `NEST_SLURM_WORKDIR` or each `NEST_PLATFORM_<ID>_WORKDIR` | `preflight` `hpc_workdir` |
| HPC capacity | **not isolated by separate databases** | an operator-approved split, see [HPC capacity](#hpc-capacity) | `preflight` `hpc_account` (warning) |

Why the edge alias matters: before #118 every gateway joined `dokploy-network` as
`nest-grpc-gateway`, and every route file named the same router
(`nest-grpc`), service (`nest-grpc-gateway`) and transport (`nest-grpc-proxy-v2`).
With a second deployment, `nest-grpc-gateway` resolves to both gateways, so Traefik
can hand one name's connection to the other deployment's Envoy. That Envoy refuses
it, because it serves only its own name. On top of that, when two files define the
same router, service or transport name differently, Traefik's file provider keeps
only one definition, so the other deployment's name is not routed at all.
`tests/smoke_two_environments.sh` reproduces both failures with real Traefik and
Envoy: with two default route files, one name was refused outright (Traefik's own
certificate) and the other failed about a third of its handshakes. The Compose service name `grpc-gateway` resolves on the edge network
too, to every deployment's gateway, so a route must never use it.

The single-deployment behavior does not change. Without `NEST_GRPC_EDGE_ALIAS`
the alias is still `nest-grpc-gateway`. `render.sh NAME VERSION` without options
prints exactly the reviewed files, byte for byte, so the existing staging route
stays valid.

## Decisions the maintainer must make

These are not settled by this page, and nothing here assumes an answer. Record
each decision in #118 before you take the step that depends on it.

1. **Which application keeps today's Tailnet node** (`nest-controller`). The
   recommendation, and what the SDK's `HOSTED_DEPLOYMENTS` binding assumes since #96,
   is that Main keeps it, because it is the same Dokploy application and the same
   `tailscale-state` volume. Release enrolls a new `nest-controller-release` node.
   Moving a name later means re-enrolling the nodes and changing that binding in the
   SDK.
2. **Release's starting data:** see [options](#starting-data-for-release).
3. **The HPC capacity split,** or separate Slurm accounts: see
   [HPC capacity](#hpc-capacity).
4. **Which Dokploy trigger the Release application uses** (a fixed tag, or a tag
   pattern). Verify what your Dokploy version actually does before you rely on it:
   see [Create the Release application](#create-the-release-application).
5. **When Main stops serving the existing staging name.** Settled on 2026-12-05
   (#118): Main serves `grpc.main.nest.cerulean.works` and the staging name was
   removed. The route file `nest-grpc.yml` was edited in place and is now Main's
   live route, so it is **not** removed: see
   [Migrate the existing staging application](#migrate-the-existing-staging-application-to-main).

## Before you start

On the Dokploy host, from each application's checkout, with its real appName:

```bash
docker compose ls                       # appNames; the stopped legacy app is listed too
docker exec dokploy-traefik traefik version | awk '/^Version/{print $2}'
ls -l /etc/dokploy/traefik/dynamic/     # existing route files; change none of them yet
python3 scripts/nest-deploy-doctor.py preflight --project <appName> --env-file <its .env>
```

`preflight` compares this deployment with every other Nest deployment on the
host, stopped ones included, such as the legacy tag-triggered application. A
conflict with a running deployment fails. A conflict with a stopped one warns,
because starting it again would collide. Do not delete the legacy application or
its volumes, and do not assume they hold nothing.

### Swarm overlay edge network

Dokploy runs Docker in Swarm mode, so `dokploy-network` is usually an overlay
network (`Driver=overlay`, `Scope=swarm`). Its `.Containers` list then also holds
a virtual load-balancer endpoint, `lb-dokploy-network`, named
`dokploy-network-endpoint`. This endpoint is not a container, so
`docker container inspect` rejects it.

The doctor handles each record of the edge network as follows:

- **The load-balancer endpoint** is skipped. It must be exactly `lb-<network>`
  named `<network>-endpoint`, on an overlay, swarm-scoped network.
- **`ep-*` endpoints**, which have no local container, are skipped, as before.
- **Real containers** are always inspected, for the `database_host` and
  `edge_alias` checks of `preflight` and for `gateway-runtime`. This applies
  even with `public-grpc` off.
- **Any other record fails the check.** This includes an `lb-*` record that does
  not match the exact pattern above, or a malformed entry.

If a listed container cannot be inspected, the doctor reads the network once
more and inspects each container on its own:

- A container that has left the network is dropped.
- A container that is still listed but cannot be inspected is a FAIL. It never
  produces a PASS, and the doctor does not abort.

To see what the doctor sees, read-only:

```bash
docker network inspect dokploy-network --format 'Driver={{.Driver}} Scope={{.Scope}}'
docker network inspect dokploy-network \
  --format '{{range $id, $c := .Containers}}{{$id}} {{$c.Name}}{{println}}{{end}}'
docker ps -a --no-trunc --format '{{.ID}} {{.Names}}'
```

Every 64-character ID in the second listing should appear in the third.
Neither command prints container environments.

Take a database backup of the existing application before any change
([Store Controller records in PostgreSQL](database)), and keep it off the host.

## Create the Release application

1. Create a **new** Dokploy Compose application. Use the same repository and
   `compose.dokploy.yaml`, and the source is the approved tag. Do not reuse the
   stopped legacy application or its volumes.
2. **Verify the trigger.** Confirm in Dokploy what deploys this application, and
   record your answers in #118. Find out whether a push to `main` can trigger it
   (it must not). Find out whether a new `v*` tag deploys automatically or only
   the configured tag does, and whether a manual Deploy uses the configured tag.
   With automatic deploys, pushing a tag becomes a production rollout, which is
   the maintainer's separate decision (#116). Prefer a fixed tag with manual
   deploys until that is settled.
3. Fill in its Environment panel from
   [`release.env.example`](https://github.com/cerulean-works/nest/blob/main/deploy/environments/release.env.example)
   and the settings in [Deploy on Dokploy](dokploy). Use new secrets throughout: a
   new database password, a new one-time Tailscale key, the Release DNS-01 token,
   and Google sign-in settings for the Release origin. Never paste the Main
   application's `.env`.
4. Run `preflight` (above). Then deploy **without** the `public-grpc` profiles
   first, and add them once `preflight` passes with the real Tailnet bridge subnet
   in `NEST_GRPC_ALLOWED_PEERS`.
5. Approve the new Tailnet node (tag `tag:nest-controller`), then set
   `NEST_TAILSCALE_AUTHKEY` to `''`.

## Keep each application's revision

Both applications build the Controller image from their own checkout, Main from
`main` and Release from its tag. The `controller` and `migrate` services use the
same `NEST_CONTROLLER_IMAGE`, so within one application they always agree. An image
tag, however, belongs to the whole Docker daemon, not to a Compose project. If both
applications used the same tag (`nest-controller:local`, the default), Main's next
build would retag it. Release's next recreate, restart recovery or migration would
then run Main's revision.

- Set a tag of its own in each application: `NEST_CONTROLLER_IMAGE='nest-controller:main'`
  and `'nest-controller:release'`, as the templates do. Changing Main's tag is a
  normal redeploy: it builds the same checkout under the new tag.
- `preflight`'s `controller_image` fails while another deployment's `controller` or
  `migrate` container uses the same tag (a warning if that deployment is stopped).
  It also fails on a digest reference (`...@sha256:...`): `compose.dokploy.yaml`
  builds the image (`pull_policy: build`), and Docker cannot tag a build with a
  digest. Pinning Release to a reviewed digest needs a published Controller image and
  a Compose definition that pulls it instead of building. Nest has neither today,
  and adding them is a separate decision.
- `controller_revision` warns when the Controller and the deployment's last
  migration ran different images.
- `tests/smoke_two_environments.sh` checks this. It builds a new revision under
  Main's tag, then recreates and migrates Main. Release's Controller and migrate,
  recreated afterwards, still run Release's revision.

## Route each gRPC name

Each deployment gets its own route file, with its own names and target:

```bash
# On the Dokploy host. VERSION is the installed Traefik's version.
deploy/public-grpc/traefik/render.sh grpc.nest.cerulean.works "$VERSION" --instance release \
  > /tmp/nest-grpc-release.yml
python3 scripts/nest-deploy-doctor.py preflight --project <release appName> --env-file <its .env> \
  --traefik-dynamic-dir /etc/dokploy/traefik/dynamic      # route_target WARN: not installed yet
sudo install -m 0644 /tmp/nest-grpc-release.yml /etc/dokploy/traefik/dynamic/nest-grpc-release.yml
python3 scripts/nest-deploy-doctor.py preflight --project <release appName> --env-file <its .env>
python3 scripts/nest-deploy-doctor.py gateway-runtime --project <release appName>
```

- `--instance release` names the router `nest-grpc-release`, the service
  `nest-grpc-gateway-release` and the transport `nest-grpc-proxy-v2-release`. The
  route dials `nest-grpc-gateway-release:8443`, which must be the deployment's
  `NEST_GRPC_EDGE_ALIAS`. Use `--edge-alias` for any other alias.
- Both Traefik families are supported, as before: v2.x to v3.4 take PROXY v2 on the
  loadBalancer, and v3.5 and later on a serversTransport. `render.sh` picks the form.
- Install new files under new names. **Never overwrite or edit the existing staging
  route file** (`nest-grpc.yml`). Traefik reloads a new file by itself. Removing that
  file is the rollback.
- `preflight` must show `route_names`, `route_sni`, `route_target` and `edge_alias`
  as PASS. Then run the credential-free external checks for that name from a machine
  outside the Tailnet ([Validate](public-grpc-gateway)).
- Certificates: each deployment's `grpc-certificates` service requests only its
  own name, with its own ACME account in its own volume. Both start on Let's
  Encrypt **staging**. Switching Release to the production directory is part of H09
  (#90) and needs its approval. Main stays on staging unless a production
  certificate for its name is approved separately. Observation, not a live
  check: on 2026-12-05 the public probe found `grpc.nest.cerulean.works` serving a
  certificate that verifies against public roots (Let's Encrypt, ISRG Root X2,
  expiring 2027-02-27), and the earlier staging name a Let's Encrypt staging
  certificate (#90). Which ACME directory Release is configured for, and the
  approval behind it, are recorded with the operator's R0 and R3 evidence. On
  2026-12-05 Main's lego also issued from the Let's Encrypt production directory
  for `grpc.main.nest.cerulean.works` (expiring 2027-03-05, #118).

## Web and sign-in

- Add one Dokploy Domain for each application, on the `controller` service, port
  8080: `main.nest.cerulean.works` for Main and `nest.cerulean.works` for Release.
  Dokploy names each router after the application, so the routers do not collide.
- The Cloudflare Tunnel's public hostnames must point at Dokploy's Traefik (with the
  `Host` header kept), **never** at `controller:8080`. On the shared edge network,
  `controller` resolves to both Controllers.
- Each origin has its own `NEST_GOOGLE_REDIRECT_URL` (registered in Google) and
  `NEST_PUBLIC_URL`. Session cookies are `__Host-` cookies, host-only, so a browser
  session for one origin is never sent to the other, and each Controller accepts
  only the sessions in its own database.
- The canonical origin, the retired `auth.nest.cerulean.works` and the Console's
  connection profiles are in [Move the sign-in origin](origin-migration) (#96).
  `auth.nest.cerulean.works` was Main's origin; the maintainer retired it on
  2026-12-06, so it routes to neither application and is listed in neither
  `NEST_AUTH_LEGACY_ORIGINS`. Any legacy origin a deployment does keep must route to
  the same application, and so the same database, as its canonical origin.
- Both applications currently share one Google OAuth client, each with its own
  callback URI, sessions and database. The maintainer accepted this for now; see
  [Shared Google OAuth client](origin-migration#shared-google-oauth-client) for the
  rotation risk. Keep
  `NEST_CONSOLE_HOSTED_PROFILE=off` and `HOSTED_PROFILE_DEFAULT=False` until H09.

## Migrate the existing staging application to Main

The existing application keeps its appName, volumes, database and Tailnet node.
Its route file `nest-grpc.yml` was kept too, edited in place for Main's new name
(decision 5).

**Current state (recorded 2026-12-05, #118).** Main's gRPC name is now
`grpc.main.nest.cerulean.works`. The operator changed `NEST_GRPC_PUBLIC_HOST` and
the route's `HostSNI` and redeployed Main; the edge alias stayed
`nest-grpc-gateway`. At 20:10 UTC an external probe off the Tailnet, and the
host's own checks, found: the name resolving DNS-only, a Let's Encrypt
**production** certificate for that name only verifying against system roots,
ALPN `h2`, the public gRPC verifier 7/7, `gateway-runtime` all passing, and
`grpc.staging.nest.cerulean.works` no longer resolving. Release's containers and
certificate were unchanged. These are dated, recorded observations, not a check
made when you read this. The maintainer retired `auth.nest.cerulean.works`.
Signed-in checks on `https://main.nest.cerulean.works` and the redeploy-isolation
drill are still pending (#118).

1. **Phase 1, no change to Main.** Create Release as above with alias
   `nest-grpc-gateway-release` and origin subnet `10.253.251.0/28`. Main keeps the
   default alias `nest-grpc-gateway`, its `10.253.250.0/28` subnet, its current
   gRPC name and sign-in origin, and its existing staging route. The two aliases
   already differ, and `preflight` checks both. `main.env.example` is this phase:
   its Main values are commented out under *PHASE 2 ONLY*. `preflight`'s
   `route_change` fails if Main's settings would change the running gateway's alias
   or name while an installed route still depends on it.
2. **Phase 2, Main's new names: done on 2026-12-05 by a variant path (#118).**
   The planned path rendered a second route, `nest-grpc-main.yml`, for a new alias
   `nest-grpc-gateway-main`. Instead, the operator set
   `NEST_GRPC_PUBLIC_HOST=grpc.main.nest.cerulean.works`, edited `HostSNI` in place
   in the existing `nest-grpc.yml` (keeping a backup outside the Traefik dynamic
   directory) and redeployed Main. The alias stayed `nest-grpc-gateway`. So
   `nest-grpc.yml` is now **Main's only live gRPC route**, no `nest-grpc-main.yml`
   exists, and `NEST_GOOGLE_REDIRECT_URL` and `NEST_PUBLIC_URL` name Main's own
   origin, with no `NEST_AUTH_LEGACY_ORIGINS` (the earlier origin is retired).
   - **Never** pass `--retire-route nest-grpc.yml` to `preflight` and never remove
     that file: it carries `grpc.main`.
   - Renaming the alias to `nest-grpc-gateway-main` is not part of this phase and
     not needed for isolation (Release's alias already differs). It would need its
     own reviewed runbook that installs the new alias's route first and never
     leaves two routers claiming the same `HostSNI`.
3. **Verify Main** with `preflight`, `gateway-runtime`, the external checks with
   **system roots** (Main's certificate is from the Let's Encrypt production
   directory; use a staging CA file only while a staging certificate is served),
   and sign-in on the Main origin. The gRPC checks are recorded in #118; the
   signed-in checks are pending.
4. **Rollback of phase 2:** restore the backed-up `nest-grpc.yml` into the Traefik
   dynamic directory and Main's previous `NEST_GRPC_PUBLIC_HOST`, then redeploy
   Main. Serving the earlier name again also needs its DNS record, which was
   removed: that is a separate operator decision. Release is not touched at any
   point.

## Starting data for Release

Main and Release never share a writable database. Pick one option and record the
choice (decision 2). The Release application must not start serving users before
then.

| Option | What it means | Trade-offs |
| --- | --- | --- |
| A. Fresh | A new, empty database, migrated by `nest-db upgrade`. The bootstrap admin signs in, then Projects, memberships, Platform grants and Slurm account links are recreated for the approved cohort. | No inherited state or test data. Users and Projects are recreated by hand, and existing CLI sessions are not valid on Release. |
| B. Copy | Quiesce Main, `pg_dump` it, restore into Release's own volume before Release's Controller first serves, then run the two check and revoke scripts below. | Keeps Projects and users, but also copies Main's test data, and the two copies diverge from then on. The dump holds personal data and must be handled as a secret. |
| C. Move | As B, but Main is then reset to a new database. | Main loses its history. It needs a Main backup and an explicit decision, and is rarely worth it. |

Whichever option you pick, the schema must match the Release tag's minimum: the
`migrate` profile runs `nest-db upgrade`, and `nest-db verify` checks the result.
The rollback for B or C is the backup taken first. Restore it only into the
application it came from.

### Copy procedure (options B and C)

A live Main database holds more than Projects and users. It also holds:

- execution attempts in flight, with Main's Slurm job IDs and the admission
  reservations they hold. Release's recovery would query Slurm for jobs it does
  not own, look for their outcomes in its own workdir, fail them after the grace
  period, and count their reservations against its limits until then;
- invite links and email invitations, whose bearer tokens were issued to Main's
  developer audience, and queued emails that Release's worker would send;
- user and service sessions, service principals, workload trust policies and
  grants.

None of that may carry over. In order, with `dc` the Compose command of each
application (`docker compose -p <appName> -f compose.dokploy.yaml`, from its
checkout):

1. **Quiesce Main.** Tell Main's users to stop submitting. Wait until
   `dc exec controller nest-db execution list` prints no attempt (reconcile any
   `unknown` one with `nest-db execution reconcile`). Then stop Main's Controller,
   `dc stop controller`, so nothing new starts, and dump from Main's own PostgreSQL:
   `dc exec -T postgres pg_dump -U nest -Fc nest > main-<time>.dump`. Keep the file
   private and delete it when done. Start Main's Controller again.
2. **Restore into Release, offline.** Deploy Release once, on its own new volume,
   then `dc stop controller` on Release. Restore into an empty database, as in
   [Back up and restore](database#back-up-and-restore). Replacing Release's
   just-created database is safe only because Release has never served:

   ```bash
   dc exec -T postgres psql -v ON_ERROR_STOP=1 -U nest -d postgres \
     -c 'DROP DATABASE nest' -c 'CREATE DATABASE nest OWNER nest'
   dc exec -T postgres pg_restore -U nest --no-owner --role=nest --exit-on-error -d nest < main-<time>.dump
   dc run --rm migrate          # nest-db upgrade to the Release tag's schema
   ```
3. **Check:** `dc exec -T postgres psql -v ON_ERROR_STOP=1 -U nest -d nest < deploy/environments/release-copy-check.sql`.
   It fails while the copy holds a live attempt or a held reservation; then go back
   to step 1. Otherwise it prints how many invite links, invitations, sessions and
   service principals, policies and grants remain usable.
4. **Revoke what Main issued:**

   ```bash
   dc exec -T postgres psql -v ON_ERROR_STOP=1 -U nest -d nest \
     -c "SET nest.revoker = '<Release platform admin User ID>'" \
     -c "SET nest.operator = '<your name>'" -f - < deploy/environments/release-copy-revoke.sql
   ```

   Keep the `-f -`: with `-c` alone psql never reads standard input, runs only the
   two `SET` commands, and still exits 0. The script runs in one transaction. It
   revokes every invite link, pending invitation, user and service session, and
   every service principal, trust policy and grant. It also deletes every unsent
   email copied from Main's outbox, so Release never sends Main's queued messages.
   The database's audit triggers record the operator and a fixed reason. The
   script ends by checking that nothing from Main is left usable, and rolls back
   if anything is. Run step 3 again: every count must be 0. Record the run in #118.
5. Start Release's Controller (`dc start controller`). Recreate on Release only the
   service principals the operator re-approves for it, with Release's own
   `NEST_WORKLOAD_OIDC_AUDIENCE` (`nest-db service-principal create`, `trust`,
   `grant`), and invite users again as needed. Review Project memberships, Platform
   grants and Slurm account links for Release's cohort.

`tests/test_multi_environment.py` runs both scripts against PostgreSQL, and runs
step 4's exact `psql` command line when `psql` is installed. A copy with a live
attempt fails the check. After revocation nothing from Main remains usable, and
the changes are in the security audit log. A missing `nest.revoker` or
`nest.operator` changes nothing.

## HPC capacity

Separate databases give each deployment its own Execution Registry and admission
ledger. If both submit to **the same Slurm account on the same cluster**, each one
admits up to its own limits, so the cluster sees the sum. Two deployments with
`NEST_LIMIT_ACTIVE_PER_PLATFORM=4` can hold 8 jobs. The policy:

1. **Separate workdirs, always.** Each deployment deploys its own runtime version
   into `<workdir>/project`. It also keeps its own `environments/` cache and
   `jobs/` inputs, outputs and worker state. Use distinct paths such as
   `<cluster path>/nest-main` and `<cluster path>/nest-release` on every Platform.
   `preflight` fails when another deployment on the host uses the same workdir or a
   nested one, **whatever login hosts each names**. One Slurm cluster often has
   several login nodes on one shared filesystem, so different login hosts are not
   taken as proof of separate clusters; give each deployment its own path even if
   you believe they are. It reads this deployment's platforms file
   (`NEST_PLATFORMS_ENV_FILE`, default `./platforms.env` next to `--env-file`) and the
   Platform variables that file gives other Controllers. When another
   deployment's targets cannot be read, it warns and never passes; compare those by
   hand.
2. **Account and quota.** Prefer separate Slurm accounts, or QoS limits set by the
   cluster administrator (`GrpTRES`, `GrpJobs`), which Slurm itself enforces across
   both deployments. If one account is shared, the operator approves a split, and
   each deployment's `NEST_LIMIT_ACTIVE_PER_PLATFORM`, `..._PER_PROJECT`,
   `..._CPU_PER_PROJECT` and `..._GPU_PER_PROJECT` are set so that Main's plus
   Release's stay within the approved allocation. `preflight` warns about a shared
   account name and names the deployments, also when their login hosts differ.
   Only the operator can confirm that two accounts of the same name belong to
   separate clusters; record that in #118. It never changes a limit.
   A deployment with `NEST_ADMISSION_POLICY=slurm` has no Nest quotas to split:
   there the account's Slurm association and QoS limits are the whole policy, and
   they must already cap both deployments together.
3. **Attribution.** Jobs from both deployments are named `nest-worker`. The working
   directory tells them apart:
   `sacct --format=JobID,JobName,Account,WorkDir%60,AllocTRES%40`. Each deployment's
   audit log records its own submissions.
4. Main is for authorized developers. Keep its cohort and limits small. Do not
   submit live jobs to check this setup: the checks above are read-only.

## Connect the SDK to Main

Main is never chosen by default, and Release's hosted session is never sent to it.
Developers name Main explicitly, over verified TLS:

```bash
export NEST_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443
export NEST_CONTROLLER_TLS=true
export NEST_AUTH_URL=https://main.nest.cerulean.works
uv run nest login        # a Main session, stored for that origin
```

Main's certificate verified against system roots when it was recorded on
2026-12-05, so no CA file is needed. Only while Main serves a Let's Encrypt
staging certificate, add
`export NEST_CONTROLLER_TLS_CA_FILE=/path/to/lets-encrypt-staging-roots.pem`.

- Sessions are stored per sign-in origin, so a Main session and a Release session
  live side by side.
- If `NEST_AUTH_URL` is Release's origin, the SDK refuses to send that session to
  any of Main's Controllers (its node or its gateway), even if
  `NEST_HOSTED_SESSION_ADDRESS` names one. The same holds for a Main session and
  Release's Controllers (`nest.config.HOSTED_DEPLOYMENTS`). Without `NEST_AUTH_URL`,
  calls to Main carry no session at all.
- The hosted profile (`NEST_PROFILE=hosted`, and `HOSTED_PROFILE_DEFAULT` after
  H09) only ever names the Release gateway. `tests/test_multi_environment.py`
  checks these rules.

## Monitoring

The R10 collectors and alerts ([Monitor the hosted pilot](monitoring)) identify one
deployment unless they are given `--environment`. For two deployments on one host:

- Run one set of collector units per deployment
  ([One set per deployment](monitoring#one-set-per-deployment)), each with its own
  `--project <appName>`, `--environment main` or `--environment release`, and its
  own `--state-dir` (for example `/var/lib/nest-monitor-release`). Copy the units
  under new names, such as `nest-monitor-release.service`, with their own
  environment file. Every series then carries `environment="<name>"`, and the
  files are named `nest_<name>_<collector>.prom`, so the two deployments share
  one textfile directory without overwriting each other.
- Run one probe per public name, each with its own trust root (`--ca-file` for a
  staging certificate, `--system-roots` for a production one) and its own
  `--environment`.
- Render the rules once per deployment:
  `nest_alerts.py grafana --environment release ...`, and the same for
  `prometheus`. Each set is limited to `job="nest",environment="<name>"`, and has
  its own group, rule UIDs and titles and an `environment` label, so a Main alert
  never fires for Release and Main's series never satisfy a Release rule. The same
  `nest` scrape job serves both.
- An environment name is a lower-case letter followed by up to 7 lower-case letters or digits. Without
  `--environment`, the output is exactly the single-deployment output. Re-render
  and re-provision when moving an existing single deployment to a named one, and
  delete its old unnamed rules only after the named ones work.

No monitoring infrastructure is changed by this page.

## Verify

For each application, after every deploy, restart or route change:

```bash
python3 scripts/nest-deploy-doctor.py preflight --project <appName> --env-file <its .env>
python3 scripts/nest-deploy-doctor.py gateway-runtime --project <appName>
# from outside the Tailnet, no credentials:
uv run python scripts/verify-public-grpc.py <its gRPC name>:443 [--ca-file <staging root>]
```

Also check that the other application was not restarted: its containers'
`docker inspect --format '{{.State.StartedAt}}'` values and its route file are
unchanged.

## Roll back one environment

- **Release:** remove `nest-grpc-release.yml` (gRPC stops for that name only), stop
  or redeploy the Release application at its previous tag, and restore its own
  backup if needed. Main's containers, route and volumes are not touched.
- **Main:** redeploy the previous `main` commit, or restore its previous
  Environment values. Its route file, if changed, goes back to the kept copy.
- Never run `docker compose down --volumes` on either application, never
  `docker network prune`, and never delete the other application's route file. The
  doctor reports problems, and its fixes change nothing on the host.

## Evidence

| Claim | Evidence | Kind |
| --- | --- | --- |
| Old fixed alias resolves to both gateways; doctor fails both; with duplicate route names Traefik routes only one name | `tests/smoke_two_environments.sh` part 1 | synthetic, real Traefik and Envoy containers |
| Per-deployment aliases and `--instance` routes: right gateway, Controller and certificate for each name, PROXY v2 attribution, unknown name refused, no cross-origin path, no host ports; Traefik pre-v3.5 and v3.5+ | part 2 | synthetic, real containers |
| Main recreated, rolled back and unrouted while Release serves every handshake; Release containers, route and database untouched; Main's data survives | part 3 | synthetic, real containers |
| Negative preflights: subnet, alias, name, Tailnet hostname, workdir; service-name alias refused | part 4; `tests/test_multi_environment.py` | synthetic |
| Platforms files compared; a route orphaned by a changed alias or name refused; Main template is Phase 1 | `tests/test_multi_environment.py` | synthetic |
| Same or nested workdir refused, and a shared account flagged, also on different login hosts | `tests/test_multi_environment.py` | synthetic |
| One image tag per application: Main's new build leaves Release's Controller and migrate revision unchanged; a shared tag is refused | `tests/smoke_two_environments.sh` part 3b and 4; `tests/test_multi_environment.py` | synthetic, real containers |
| Copy scripts: a live attempt blocks the copy; nothing Main issued stays usable; changes audited | `tests/test_multi_environment.py` (PostgreSQL) | synthetic, real PostgreSQL |
| Monitoring: per-environment files, state, labels and rules; default output unchanged | `tests/test_multi_environment.py` | synthetic |
| Swarm overlay edge network: the load-balancer endpoint is never inspected; real containers still are; a misleading `lb-*` record, a malformed record or a container that cannot be inspected fails; `ep-*` and bridge handling unchanged (#120) | `tests/test_multi_environment.py` `SwarmEndpointTests` | synthetic |
| Single-deployment output unchanged | `tests/test_multi_environment.py` | synthetic |
| Dokploy trigger semantics, DNS, Tunnel routes, OAuth sign-in on both origins, certificates, data migration, Tailnet enrollment, HPC smoke | **PENDING**: operator only | live |

## Not verified here

- Real Dokploy: application creation, trigger behavior and whether it rewrites the
  file (the smoke test runs Compose directly, as Dokploy does).
- Cloudflare Tunnel and DNS records, Google OAuth on the new origins, Let's
  Encrypt issuance for the new names, and Tailnet enrollment of a second node.
- Anything on the HPC cluster. The workdir and account checks compare settings
  only.
