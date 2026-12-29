# Preflight and recover a Dokploy deployment

This page is for operators of a `compose.dokploy.yaml` deployment. It covers two
ways a deploy can fail before the Controller starts, how to check for them first,
and how to recover safely. The tool for all of it is
`scripts/nest-deploy-doctor.py`. It needs only Python 3.9+ and the Docker CLI on
the Dokploy host, and it does not import Nest.

```bash
# On the Dokploy host, from the deployment's checkout:
cd /etc/dokploy/compose/<appName>/code
python3 scripts/nest-deploy-doctor.py preflight      --project <appName> --env-file .env
python3 scripts/nest-deploy-doctor.py migrate-status --project <appName>
```

`<appName>` is the Compose project name Dokploy uses (`docker compose ls` lists
it). The doctor only reads the network settings from `.env`, reads them literally,
and never prints any other value. Only `recover-migrate --apply` changes anything,
and all it can do is remove one container that never started.

A failed Docker or Compose command is reported without Docker's own text, which
can quote secrets. The message names the step, the exit code (when there is one)
and a command to run by hand to see why. A command shown drops the data it would
print to standard output (`>/dev/null`, or `docker logs --tail 0`), keeping only
the error. The exception is a probe that runs a script inside a container: it
reports the step and exit code, without a command. A Compose command is built
from the call that failed (`env -u`, project, files and profiles, and the unset
origin range handled as in the preflight override); its output can quote the env
file and must not be shared. When Compose names a line, the message names the file
and line and gives no command. When removing the stuck container fails, the message
suggests running `migrate-status`, then `recover-migrate` again, never a raw
`docker rm`.

Both failures have occurred on a hosted Dokploy deployment:

1. **The deploy fails creating `grpc-origin`.** Its default subnet
   `172.31.250.0/28` overlaps an existing Docker network (for example
   `172.31.0.0/16`). The running containers stay as they were. Fix it with
   [preflight](#before-a-deploy-preflight).
2. **The deploy waits forever on `migrate`.** The `migrate` container's name has a
   12-hex-digit prefix, and it is in state Created, with PID 0 and empty logs, while
   PostgreSQL and Tailscale are healthy. Fix it with
   [Recover a stuck `migrate`](#recover-a-stuck-migrate).

## Before a deploy: preflight

Run `preflight` before any deploy that creates or changes `grpc-origin`, such as
the first deploy of this release, a new `NEST_GRPC_ORIGIN_SUBNET`, or enabling
`public-grpc`. It exits 1 if any check fails.

It reads the values the way `docker compose --env-file .env` resolves them. A
variable exported in the invoking shell wins over `.env`, even when it is empty.
An empty or unset value takes the Compose file's default, as `${NAME:-default}`
does. A `.env` value that Compose would interpolate (a `$` outside single quotes)
is refused rather than guessed. Run it from a clean shell: Dokploy deploys from
`.env` alone, and the doctor warns (`WARN settings`) when the shell overrides it.

| Check | Fails when |
| --- | --- |
| `settings` | A `.env` value it checks uses `$` interpolation (FAIL), or the shell environment overrides `.env` (WARN) |
| `origin_subnet` | `NEST_GRPC_ORIGIN_SUBNET` is not an IPv4 network (host bits set count too), or is not a /16 to /29 |
| `gateway_address` | `NEST_GRPC_GATEWAY_ADDRESS` is outside the subnet, or is its network, broadcast or first host (Docker gives the first host to the bridge) |
| `origin_ip_range` | `NEST_GRPC_ORIGIN_IP_RANGE` is set but is not an IPv4 network, is not inside the subnet, or is smaller than a /30 |
| `origin_gateway_free` | With `public-grpc` only. Another running container holds the gateway's address on `grpc-origin`, and the deploy would keep that network ([Keep the gateway's address free](#keep-the-gateways-address-free)) |
| `gateway_reserved` | With `public-grpc` (or `*`) only. Docker can give the gateway's address to the Controller: `NEST_GRPC_ORIGIN_IP_RANGE` is unset, not a network, or includes it. It names a range that works for the configured subnet and gateway address ([Keep the gateway's address free](#keep-the-gateways-address-free)) |
| `compose_version` | Docker Compose on this host is older than v2.26, which `compose.dokploy.yaml` needs, or its version cannot be read |
| `origin_subnet_free` | Another Docker network overlaps the subnet; it is named with its subnet. This project's own `grpc-origin` with the same subnet is fine. If its subnet or allocation range differs, you get a warning: see [Change the address range or subnet](#change-the-address-range-or-subnet). |
| `origin_routes` | A host route overlaps the subnet (from `ip -json -4 route show table all`), for example a VPN or cloud route. Reported as SKIP, never PASS, when `ip` is missing. |
| `public_pilot`, `trusted_proxies`, `allowed_peers`, `edge_proxy`, `traefik_version` | With `public-grpc` in `COMPOSE_PROFILES` only. `NEST_PUBLIC_PILOT` is off. `NEST_GRPC_TRUSTED_PROXIES` is not exactly the gateway's /32. `NEST_GRPC_ALLOWED_PEERS` misses the gateway or the actual `<appName>_tailnet` bridge subnet (Tailnet users would be refused), or is wider than the origin subnet. `NEST_GRPC_EDGE_PROXY` is set but is not the running Traefik's /32 on the edge network; or it is unset (the gateway then [follows the edge proxy by name](public-grpc-gateway#follow-the-edge-proxy)) and `NEST_GRPC_EDGE_PROXY_NAME` (default `dokploy-traefik`) does not name the `--traefik-container`, or also names another container there. The last check names the [Traefik route file](public-grpc-gateway#deploy-to-staging) that matches the installed Traefik version. |
| `project_identity` | Containers of this Compose project come from more than one checkout: two deployments share one project name, and with it every network, volume and database. A WARN for the default project `nest`. |
| `edge_alias`, `public_host` | With `public-grpc` only. `NEST_GRPC_EDGE_ALIAS` is malformed or a Compose service name, or another container on the edge network answers to it; or another deployment's gateway serves the same `NEST_GRPC_PUBLIC_HOST`. A conflict with a running deployment fails and one with a stopped deployment warns ([two deployments on one host](multi-environment)). |
| `database_host` | The short database host name in `NEST_DATABASE_URL` (such as `postgres`) also names another project's container on the edge network, which the Controller joins. The URL is never printed. |
| `tailnet_hostname` | Another deployment's Tailscale sidecar uses the same `NEST_TAILSCALE_HOSTNAME`. |
| `controller_image`, `controller_revision` | `NEST_CONTROLLER_IMAGE` is unset (FAIL: the deploy file's fail-closed default is never pullable). `NEST_CONTROLLER_IMAGE` is a tag and another deployment's `controller` or `migrate` container uses the same tag: a build or pull of either retags it for both (FAIL; WARN if that deployment is stopped). A digest reference, the deployed form, always passes: it is immutable, so sharing it is harmless. This deployment's Controller and its last migration ran different images (WARN). |
| `env_file_syntax` | A line of `--env-file` that is not `KEY=VALUE` on one line (`KEY: VALUE`, `export KEY=…`, a space before or after `=`, a quote not closed on the line), by its number. Compose reads those forms; the doctor refuses them rather than read them differently. |
| `compose_config` | `docker compose --env-file <file> config` (every profile, on the `compose.dokploy.yaml` next to `--env-file`) renders an image setting or `NEST_DEPLOY_CHANNEL` differently from what the doctor read, misses or adds a service, or gives a service another image than the doctor expects (Compose runs without the shell's `NEST_*` and `COMPOSE_*` variables). Also a FAIL when Compose is missing or `config` fails: run preflight where Compose is installed. |
| `image_source` | A `NEST_*_IMAGE` in `--env-file` contains `$` (image lines are literal digests), or a shell variable sets one differently from the file, empty, or where the file has no line. The image checks read the file alone, since Dokploy deploys it; unset the variable. SKIP without `--env-file`. |
| `image_pinning` | A FAIL for each prebuilt image (`NEST_CONTROLLER_IMAGE`, `NEST_POSTGRES_TLS_IMAGE`, `NEST_GRPC_GATEWAY_IMAGE`, `NEST_GRPC_CERTIFICATES_IMAGE`), whatever profiles are enabled, that is unset or not an `image@sha256:<digest>` reference, and for `NEST_TAILSCALE_IMAGE` or `NEST_POSTGRES_IMAGE` set to anything but a digest: the deploy's `image-guard` would refuse it ([Deploy prebuilt, digest-pinned images](deploy-images)). `--allow-unpinned-images` turns these into WARNs, for development stacks only. |
| `image_revision` | Any Nest image, whatever profiles are enabled (Controller and `migrate`; `postgres-tls`; gateway and publisher; ACME client) has an `org.opencontainers.image.revision` label that is neither the commit of the checkout next to `--env-file` nor a commit with the same tree, or a `works.cerulean.nest.channel` label that does not name the deployment's `NEST_DEPLOY_CHANNEL` (main or release; an optional `--channel` must agree with it). The channel is read from `--env-file` alone; a shell `NEST_DEPLOY_CHANNEL` that disagrees fails. Fails closed: no `--env-file`, no, an unknown or an interpolated `NEST_DEPLOY_CHANNEL` line in it, not a Git checkout, unreadable labels, no revision or channel label, a commit the checkout lacks, or an unpinned image are all FAIL. Run it on the checkout and lines you are about to save: it is what ties the deploy file to the images, before `migrate` runs. |
| `image_bundle` | A `NEST_*_IMAGE` (any profile) differs from its line in `--images`, the `nest-images-<channel>.env` CI recorded for the commit, or is missing from it; no `--images` is a FAIL. |
| `hpc_workdir`, `hpc_account` | Another deployment on this host uses the same or a nested HPC workdir (FAIL), or the same Slurm account (WARN: their admission limits add up), whatever login hosts each names: one cluster can have several login nodes. Values are never printed. This deployment's platforms file (`NEST_PLATFORMS_ENV_FILE`, default `./platforms.env` next to `--env-file`; FAIL if named but unreadable) and the Platform variables an `env_file` gives other Controllers are compared; a deployment whose targets cannot be read is a WARN, never a PASS. |
| `route_change` | With `public-grpc` only. The settings would change the running gateway's edge alias or public name while an installed route file still dials that alias or routes that name. `--retire-route FILE` turns a recorded retirement into a WARN. |
| `route_names`, `route_sni`, `route_target` | Read from `--traefik-dynamic-dir` (default `/etc/dokploy/traefik/dynamic`; SKIP if unreadable). A TCP router, service or transport name is defined in two files (Traefik keeps one definition and the other name is not routed), one SNI name has two routers, or this deployment's route does not dial exactly `NEST_GRPC_EDGE_ALIAS`:8443 (WARN while no route is installed). |

`--allow-unpinned-images` turns `image_source`, `image_pinning`, `image_revision`, `image_bundle` and `compose_config` into WARNs, for development stacks only. For `compose_version` it turns only the FAIL for a version that cannot be read into a WARN. Compose older than v2.26 fails with or without the flag, since it cannot deploy `compose.dokploy.yaml`: update Compose. Preflight with `--images` is the mandatory dry run before every save of a Main or Release application ([Preflight before every save](deploy-images#preflight-before-every-save)).

If `origin_subnet_free` or `origin_routes` fails, pick a private /28 that
`docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'`
and `ip route show table all` do not list. Set both variables in Dokploy's
Environment panel, with the gateway on the subnet's second host:

```ini
NEST_GRPC_ORIGIN_SUBNET='10.253.250.0/28'
NEST_GRPC_GATEWAY_ADDRESS='10.253.250.2'
```

With the public gateway, also
[keep its address free](#keep-the-gateways-address-free).
Run `preflight` again. Never delete a network you did not create to free a subnet.

`preflight` checks settings before a deploy. After a deploy with `public-grpc`,
`nest-deploy-doctor.py gateway-runtime --project <appName>` checks the running
gateway's upstream resolution and the address the Controller actually sees (see
[The upstream name and the private path](public-grpc-gateway#the-upstream-name-and-the-private-path)),
and that the RBAC peer Envoy enforces is the edge proxy's current address
(`edge_proxy_runtime`).

After a deploy with `local-db`, `nest-deploy-doctor.py database-tls-runtime --project
<appName>` checks the running internal database CA (#432): the CA and server key
volumes' modes (`internal_ca_modes`), the server certificate's remaining lifetime
(`internal_ca_leaf`, a warning below a quarter of it) and names (`internal_ca_san`),
the CA's remaining lifetime (`internal_ca_expiry`, a warning a year ahead), an
unfinished `rotate-ca` (`internal_ca_rotation`),
and that PostgreSQL presents the current certificate (`internal_ca_served`). It prints
only modes, names, times and fingerprints. See
[Verify the database connection with TLS](database-tls#verify).

### An interrupted CA rotation

If `rotate-ca` stopped part-way (the `postgres-tls` log says `an interrupted
rotate-ca`, or `retire-ca` refuses), the database keeps working: the old CA still
signs and the clients already trust the staged one. Do not delete the
`postgres-tls*` volumes. Run `dc exec postgres-tls nest-postgres-tls rotate-ca` again;
it finishes with the staged CA. Then verify with `database-tls-runtime` and continue
at [Rotate the CA](database-tls#rotate-the-ca), step 2. Commands wait for each
other (a lock on the CA volume), so a rerun cannot race the running service.

### Keep the gateway's address free

The gateway has a fixed address on `grpc-origin`. The Controller takes a dynamic
one, usually the first free host, and starts first. If it takes the gateway's
address, the gateway fails to start with `Address already in use`.
`gateway-runtime` then reports `FAIL origin_gateway_free` with the holder's name.

`NEST_GRPC_ORIGIN_IP_RANGE` limits dynamic addresses to part of the subnet. It is
**required with the `public-grpc` profile** (#494) and has no default. Pick a range
inside `NEST_GRPC_ORIGIN_SUBNET` that leaves out `NEST_GRPC_GATEWAY_ADDRESS`:
`preflight` names the half of the subnet without it, here the upper half of the
/28:

```ini
NEST_GRPC_ORIGIN_SUBNET='10.253.250.0/28'
NEST_GRPC_ORIGIN_IP_RANGE='10.253.250.8/29'
NEST_GRPC_GATEWAY_ADDRESS='10.253.250.2'
```

The gateway keeps its address, so `NEST_GRPC_TRUSTED_PROXIES` and
`NEST_GRPC_ALLOWED_PEERS` do not change.

Without the range, Compose refuses `compose.dokploy.yaml` while loading it, before
any container is stopped, whatever the deploy command:

```text
service "grpc-origin-range" refers to undefined config NEST_GRPC_ORIGIN_IP_RANGE-is-required-with-public-grpc.for-the-default-subnet-use-172.31.250.8-slash-29.for-another-run-nest-deploy-doctor-preflight: invalid compose project
```

A name cannot hold a `/`: `172.31.250.8-slash-29` means
`NEST_GRPC_ORIGIN_IP_RANGE='172.31.250.8/29'`. That example is right only for the
default subnet and gateway address; for others, `preflight` names the range. Every other `docker compose` command on the file, such as `ps`, `logs` or
`stop`, is refused too until the range is set; set it, or use plain `docker ps`,
`docker logs` and `docker stop` with the container's name meanwhile. Compose v2.24
and v2.25 give this error even with the profile off: they are too old for the file.

A range that is set but wrong is refused by `preflight` and by the
[guard-first deploy command](deploy-images#required-dokploy-deploy-command) before
anything stops. With a plain `up` it can stop the running services first.

- **New deployment**: set it before the first deploy.
- **Existing deployment**: adding or changing it recreates `grpc-origin`, the
  Controller and the gateway, a short outage. PostgreSQL and every volume stay. Follow
  [the next section](#change-the-address-range-or-subnet).
- **Rollback** to a revision from before the requirement: leave the range set. The
  older file uses it too, and nothing has to be recreated for it.

**Recover** a gateway that stays in `created` with `Address already in use`: stop
the Controller, start the gateway, then start the Controller, which takes another
free address. Use the container names from `docker ps --all`; running executions
continue on the cluster. Then set the range, so the next deploy cannot repeat it.

```bash
docker stop <appName>-controller-1
docker start <appName>-grpc-gateway-1
docker start <appName>-controller-1
```

### Change the address range or subnet

This applies to adding or changing `NEST_GRPC_ORIGIN_IP_RANGE` or
`NEST_GRPC_ORIGIN_SUBNET` on a running deployment. `preflight` warns
`origin_network` when a deploy will do it.

What a deploy does to the old network depends on Docker Compose:

| Compose | A plain save and deploy |
| --- | --- |
| v2.31 and newer (measured: v2.31.0, v5.4.0, v5.8.1) | recreates the network, the Controller and the gateway. Enough by itself with this revision's `compose.dokploy.yaml` |
| v2.26 to v2.30 (measured: v2.26.0) | keeps the old network, so the new range has no effect: use the steps below |

With a `compose.dokploy.yaml` from before #494, Compose v5.4 and newer recreates the
network but only reattaches the two containers. The gateway then has another address
and the Controller has lost its name on the network: every public call fails while both
containers stay healthy. Use the steps below there too, or roll out this revision and
the range in one save.

The steps work with every supported Compose:

1. Run `preflight` on the new values, and check that the images are on the host.
2. Save the new values without deploying. If a save starts a deploy in your Dokploy
   version, turn that off first.
3. On the host, remove the two containers and the network. Public gRPC and the
   Controller are down from here; running executions continue on the cluster.

   ```bash
   docker stop <appName>-grpc-gateway-1 <appName>-controller-1
   docker rm <appName>-grpc-gateway-1 <appName>-controller-1
   docker network rm <appName>_grpc-origin
   ```

4. Deploy. An old Docker Compose also replaces (measured on v2.26.0) or restarts
   (v2.31.0) PostgreSQL's container and the others that wait for the changed guard. The
   volumes and the data stay.
5. Run `gateway-runtime`. `origin_address`, `origin_range`, `upstream_alias` and
   `upstream_dns` must pass: they read what Docker really gave the network and the two
   containers, which their health checks do not show.

Never use `down -v`, and never remove another container or network for this.

### Every public RPC fails after Dokploy recreated Traefik

When Docker recreates `dokploy-traefik`, its `dokploy-network` address can change.
If a gateway has `NEST_GRPC_EDGE_PROXY` pinned to the old /32, Envoy's RBAC refuses
every connection from Traefik: TLS through the public name fails for every client
while the Tailnet path keeps working. `gateway-runtime` reports it as
`FAIL edge_proxy_runtime: pinned by NEST_GRPC_EDGE_PROXY=<old>/32: Envoy admits
<old>/32 but dokploy-traefik is <new>/32 on dokploy-network`.

- **Immediate fix**, no code change: set `NEST_GRPC_EDGE_PROXY` to the new
  address as a /32 (from `docker inspect dokploy-traefik --format '{{(index
  .NetworkSettings.Networks "dokploy-network").IPAddress}}'`) and recreate the
  gateway. Never widen it to the edge network's /24.
- **Lasting fix**: remove `NEST_GRPC_EDGE_PROXY` so the gateway
  [follows the edge proxy by name](public-grpc-gateway#follow-the-edge-proxy), as
  the Main and Release env examples do (#467): never pin Traefik's IP. A
  recreated Traefik is then followed within `NEST_GRPC_EDGE_PROXY_REFRESH` seconds,
  without a redeploy. This trusts the name rather than an address. The
  maintainers have signed off on that trust assumption (described on that page)
  for Main and Release on #469; removing an existing pin is still the operator's
  action, approved for your deployment. Then `gateway-runtime`'s
  `edge_proxy_runtime` must pass after the deploy. The pin stays the rollback.
- **A following gateway refuses everyone**: `--health` says `edge proxy refused`,
  and `edge_proxy_runtime` reports `Envoy admits no peer` with the watcher state
  `refused: dokploy-traefik resolves to 2 addresses`. Another container claims the
  edge name. Find it with
  `docker network inspect dokploy-network --format '{{range .Containers}}{{.Name}} {{.IPv4Address}}{{"\n"}}{{end}}'`
  and look for a container named or aliased `dokploy-traefik` besides Traefik.
  Have its owner remove that name, then recreate the gateway. Until then,
  set `NEST_GRPC_EDGE_PROXY` to Traefik's address as a /32 and recreate the gateway.

### A gRPC service sees no scripts after a redeploy

Before #246, `grpc-gateway`, `grpc-certificate-publisher` and `grpc-certificates`
bind-mounted `deploy/public-grpc` from the deployment's checkout. A redeploy
re-clones the checkout, which replaces that directory. A container the redeploy
did not recreate keeps the old, deleted directory and sees an empty
`/opt/nest-grpc`: the gateway's health check fails with `cannot open
/opt/nest-grpc/gateway-entrypoint.sh` while Envoy keeps serving, and
`publish-certificate.sh --status` or a certificate renewal cannot run.

The services now run images with these files baked in, built from
`deploy/public-grpc/Dockerfile` by CI and pinned by digest
([Deploy prebuilt, digest-pinned images](deploy-images)), and nothing in `compose.dokploy.yaml` bind-mounts
the checkout (`tests/check_shared_compose.py` fails if a service does;
`tests/smoke_redeploy_reclone.sh` replaces a checkout under running services and
checks them). A new
revision of the scripts is a new image, so Compose recreates the service on the
next deploy; a container that is not recreated keeps a complete, consistent copy.
A deploy with unchanged digests and settings leaves them running.

The first deploy of this change recreates the three services. A container left
running from before it still has the bind mount. Check each running service:

```bash
# On the Dokploy host; <appName> is the application's Compose project.
for s in grpc-gateway grpc-certificate-publisher grpc-certificates; do
  c=$(docker ps --quiet --filter "label=com.docker.compose.project=<appName>" \
      --filter "label=com.docker.compose.service=$s")
  [ -n "$c" ] || continue
  printf '%s: ' "$s"
  docker exec "$c" ls -A /opt/nest-grpc | tr '\n' ' '
  docker inspect --format '{{range .Mounts}}{{if eq .Type "bind"}} BIND {{.Source}}{{end}}{{end}}' "$c"
done
```

Each should list `envoy.yaml.template gateway-entrypoint.sh publish-certificate.sh
renew-certificate.sh` and no `BIND`. If one lists nothing or shows a `BIND`,
recreate it from the deployment's checkout and `.env` (Dokploy's **Deploy** does the
same). It pulls the pinned image if the host lacks it and builds nothing:

```bash
docker compose -p <appName> -f compose.dokploy.yaml up -d --no-build --force-recreate \
  grpc-gateway grpc-certificate-publisher grpc-certificates
```

Leave out `grpc-certificates` without the `public-grpc-acme` profile. Recreating
the gateway briefly interrupts public gRPC; the certificate volumes are kept.

## After a host-wide Docker restart

When the Docker daemon itself restarts (a crash that systemd restarts, an upgrade
or a reboot), every container on the host stops with it, including Main, Release
and Dokploy's own services. Containers with `restart: unless-stopped` are normally
started again by the daemon, but not in dependency order, and one that was stopped
by hand, failed during the restart or was left `created` stays down. Bring the
existing containers back **without a deploy**:

- Do not press **Deploy** and do not save the Environment tab: either one is a
  rollout that recreates containers (a save may start a deploy by itself,
  depending on the Dokploy version). A deploy of `compose.dokploy.yaml` only pulls pinned images
  ([Deploy prebuilt, digest-pinned images](deploy-images)), but recovery needs
  neither a pull nor a recreate.
- Do not use `docker compose up`: it recreates any container whose configuration
  differs from the checkout and `.env` on disk. `docker start` starts exactly the
  existing container, with the image and environment it was created with.

First check what is down, for each Compose project on the host:

```bash
docker ps --all --filter label=com.docker.compose.project=<appName> \
  --format '{{.Label "com.docker.compose.service"}} {{.Status}}'
```

Then start in this order, waiting for each step:

1. **Dokploy and its Traefik** (`dokploy-traefik`). The gateway resolves its edge
   proxy by name at start and refuses to start until it resolves to exactly one
   address ([Follow the edge proxy](public-grpc-gateway#follow-the-edge-proxy)).
2. **For each deployment**, one at a time (the one with users first), in
   dependency order:

   ```bash
   P=<appName>
   cid() { docker ps --all --quiet --filter "label=com.docker.compose.project=$P" \
     --filter "label=com.docker.compose.service=$1"; }
   healthy() { # service
     for _ in $(seq 60); do
       [ "$(docker inspect --format '{{.State.Health.Status}}' "$(cid "$1")")" = healthy ] && return
       sleep 5
     done
     echo "$1 is not healthy" >&2; return 1
   }
   # Sidecar and database: the internal CA first, then PostgreSQL (local-db only).
   docker start "$(cid tailscale)"
   [ -n "$(cid postgres-tls)" ] && docker start "$(cid postgres-tls)" && healthy postgres-tls
   [ -n "$(cid postgres)" ] && docker start "$(cid postgres)" && healthy postgres
   # The Controller. Its image has not changed, so its last migration still
   # applies; migrate is a one-shot and is not started.
   docker start "$(cid controller)"
   # Public gRPC (public-grpc profiles only): publisher, gateway, ACME client.
   for s in grpc-certificate-publisher grpc-gateway grpc-certificates; do
     [ -n "$(cid "$s")" ] && docker start "$(cid "$s")"
   done
   ```

   A container that is already running is left as it is. If one exits again, read
   its logs before anything else; do not recreate it to get past an error.
3. **Verify** each deployment as after a deploy: `migrate-status` must not report
   a stuck container, `preflight` and `gateway-runtime` must pass (commands in
   [Before a deploy: preflight](#before-a-deploy-preflight) and the gateway page),
   and the Controller must be healthy. Check the other deployment too.

## During or after a deploy: the migration

The Controller starts only after `migrate` (`nest-db upgrade`) exits 0. Nothing on
this page bypasses that. Compose YAML cannot put a timeout on its own `depends_on`
wait, and Dokploy runs Compose itself, so the doctor is the bounded check:

```bash
# Start it as you press Deploy, or name the deploy's start time:
python3 scripts/nest-deploy-doctor.py wait-migrate --project <appName> --timeout 300
python3 scripts/nest-deploy-doctor.py wait-migrate --project <appName> --since 2026-11-26T09:00:00Z
```

It counts only a migration that finished after `--since`, which defaults to when
the command starts. The previous deploy's finished `migrate` container is still
there at the start of a deploy, and it never counts as this deploy's result. The
command exits 0 when this deploy's migration finished and 4 when it failed. It
exits 3 when a container has been `stuck-created` (below) for `--stuck-after`
seconds (default 60), and 5 on timeout. It starts and stops nothing. On a plain Docker host, without Dokploy,
`docker compose -p <appName> -f compose.dokploy.yaml up -d --wait --wait-timeout 300`
gives the same bound, but the deploy itself fails rather than waits.

`migrate-status` explains what it sees. `--logs 40` adds the last lines of a
failed or running container, capped at 200; `nest-db` never logs credentials.

| State | Meaning | What to do |
| --- | --- | --- |
| `completed` | `nest-db upgrade` exited 0 | Nothing |
| `failed` | It exited non-zero; the Controller stays down (fails closed) | Read `--logs 40`, fix the cause (database reachability, password, TLS, a schema from a newer Nest; see [Troubleshooting](database#troubleshooting)), then deploy again. Never reset the database or start the Controller by hand. |
| `running` | The upgrade is still running | Wait; a long upgrade on a large database is normal. Check PostgreSQL if it does not finish. |
| `waiting-dependency` | Created but not started yet, because this project's PostgreSQL is not healthy. Compose creates `migrate` first and starts it only once PostgreSQL's health check passes, which can take minutes on a first start or a slow volume. | Wait. If it lasts, check the `postgres` container's health and logs. Never remove the `migrate` container. |
| `pending` | Created less than `--min-age` seconds ago (default 300, longer than PostgreSQL's health window) and not started yet | Wait |
| `stuck-created` | Created at least `--min-age` seconds ago and never started (PID 0, no start time, no logs), although PostgreSQL is healthy (or the project has none). `replacement prefix` when the name carries Compose's temporary prefix. | Recover as below |

`migrate-status` exits 0 for `completed`, 4 for `failed`, 3 for `stuck-created`,
and 5 while the migration is still in progress (`running`, `waiting-dependency`,
`pending`).

### Recover a stuck `migrate`

```bash
python3 scripts/nest-deploy-doctor.py recover-migrate --project <appName>          # prints the command
python3 scripts/nest-deploy-doctor.py recover-migrate --project <appName> --apply  # runs it
```

It acts only on `stuck-created` containers: they carry this project's label and
the `migrate` service label, have been in Created without ever starting for at
least `--min-age` seconds, and PostgreSQL, when the project has one, is healthy.
It never touches a container that is `waiting-dependency` or `pending`. It waits
`--settle` seconds (default 10), so that Compose can start a container whose
PostgreSQL has only just become healthy. Then it reads PostgreSQL's health and
each container again right before acting, and runs plain `docker rm <id>` without `-f` or `-v`, so it
cannot remove a running container or any volume. If a Dokploy deploy is still
waiting on that container, the deploy fails at once instead of hanging. Then
press **Deploy** again: Compose creates a fresh `migrate`, runs
`nest-db upgrade`, and starts the Controller only after it succeeds. Finally:

```bash
python3 scripts/nest-deploy-doctor.py migrate-status --project <appName>   # completed
docker compose ls                                                          # the project is running
docker volume ls --filter label=com.docker.compose.project=<appName>      # postgres-data, tailscale-state kept
```

Then run [Verify](dokploy#verify), including a private SDK call over the Tailnet.

A manual recovery, `docker start -a <that container>`, also works. It runs the
migration with the configuration that container was created with, and it only
helps while a deploy is still waiting. Prefer `recover-migrate` and a fresh
deploy: the migration then always runs with the current configuration.

### Never do these

- `docker compose down --volumes`, deleting `postgres-data` or `tailscale-state`, or
  `nest-db` commands that reset data. A failed deploy never needs them.
- Starting the Controller without a successful migration, or removing the `migrate`
  profile to get past a failure.
- `docker rm -f`, or deleting networks or containers that belong to another
  application.
- Pasting `.env`, `docker inspect` output of the Controller, or logs with tokens
  into an issue. The doctor's output is safe to share: it contains only container
  names, states, network names and subnets.

## Why a `migrate` container gets stuck

`tests/repro_migrate_stall.sh`, a busybox-only copy of `compose.dokploy.yaml`'s
start order, reproduces the failure on Docker Engine 29.9.3 with Compose v5.7.1.
Compose v5.8.0 and Dokploy itself were not tested.

- Compose recreates a container by first creating its replacement as
  `<first 12 hex of the old ID>_<name>`, then removing the old one, then renaming.
  Interrupting it in between leaves the replacement in Created (PID 0, never
  started).
- The next `docker compose up -d` adopts that container, removes the old one, and
  waits on it forever without starting it. `--wait --wait-timeout N` bounds that
  wait, but the deploy still fails
  (`controller … not started: condition "service_completed_successfully" of service "migrate" not met`).
- Removing the never-started container makes a waiting deploy fail at once, and the
  next deploy runs `migrate` and starts the Controller with every volume kept.
- What interrupted the first recreate on Dokploy is **not confirmed**. Compose
  starts `migrate`'s recreate while it is still creating networks. A network
  failure that lands after the replacement was created, a Dokploy-side timeout or
  cancellation, or a Compose v5.8.0 behavior change are all consistent with it. A
  failed network create alone did not leave the container in local tests. No
  upstream bug is claimed.

The default `172.31.250.0/28` is inside Docker's default address pools
(`172.17.0.0/16` to `172.31.0.0/16`, then `192.168.0.0/16`), so a host with many
networks can already hold it. A subnet that overlaps an existing network makes the
deploy fail at network creation
(`invalid pool request: Pool overlaps with other one on this address space`).

### Why private deployments still allocate `grpc-origin`

The Controller always joins `grpc-origin`, so every `compose.dokploy.yaml` deploy
creates it, including deploys with the public pilot off. Compose has no way to join
a network only when a profile is on. Dokploy needs the one self-contained file, so
an override file is not an option either. The fixed subnet is also what lets the
Controller trust exactly the gateway's address (`NEST_GRPC_TRUSTED_PROXIES`). A
Docker-assigned subnet would not give the gateway a known address. The default
stays for compatibility, and `preflight` catches an overlap. Moving the default
outside Docker's pools, or giving private-only deployments a Compose file without
`grpc-origin`, would change every existing deployment's network, so neither is
done.
