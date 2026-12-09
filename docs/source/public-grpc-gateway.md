# Run the public gRPC gateway pilot

This page is for operators. It deploys, validates and rolls back the public gRPC gateway for the **bounded trusted pilot**, through which clients reach the hosted Controller at `grpc.nest.cerulean.works:443` over verified TLS, without a VPN or Tailnet.

> [!WARNING]
> This is a pilot gateway, not a production release. On the production name it is
> offered only to the approved, trusted [Early Access](early-access) cohort. Its
> SDKs reach it by default from `v0.1.0a5` (H09, #90), and earlier ones with
> `NEST_PROFILE=hosted`. The cohort is operator policy,
> enforced only through Project membership, Provider approval and Platform grants:
> the gateway has no per-user allowlist, and the Console pilot mark
> (`nest-db pilot`) controls visibility only. Switching the SDK's hosted default
> on, any access beyond the approved cohort, and any further public DNS, route or
> firewall change are not done: they wait for the production rollout and security
> approval (H09; see [Connect to Cerulean-hosted Nest](hosted-connection) and
> [Roll out the hosted gRPC endpoint](hosted-rollout)). Reaching the gateway
> grants nothing: every call still needs a Nest session, Project membership,
> Provider approval and a Platform grant. Execution is still trusted Python run as
> one HPC account (see [Security](security)); the gateway is not for untrusted
> users or untrusted code. Cancellation and reconciliation after `sbatch` have not
> been validated on a live cluster yet, so broader or long-running public
> workloads, and a Cloudflare-proxied edge, are not supported.

The design is topology D of the [public gRPC transport study](public-grpc-transport),
with the controls described in [Public API security](public-api-security) and
[Admission limits](admission-limits).

## Topology

```text
SDK (NEST_PROFILE=hosted, or NEST_CONTROLLER_ADDRESS=grpc.nest.cerulean.works:443)
  │ TLS 1.2+/1.3, SNI grpc.nest.cerulean.works, ALPN h2, :443
  ▼
Cloudflare DNS only (grey cloud): resolves the name; carries no traffic
  ▼
Dokploy host :443 ── Traefik TCP router HostSNI(grpc.nest.cerulean.works), TLS passthrough,
  │                  PROXY protocol v2 (every other name: the unchanged HTTPS routers)
  ▼  dokploy-network
Envoy grpc-gateway :8443 (TLS termination; no published port)
  │  h2c on grpc-origin, an `internal` network with a fixed subnet
  │  (NEST_GRPC_ORIGIN_SUBNET; check it with nest-deploy-doctor.py preflight),
  │  to controller-grpc-origin:50051, a name that exists only on grpc-origin
  ▼
Controller :50051 (NEST_PUBLIC_PILOT=true; publishes no port)
  └── still on the Tailnet through Tailscale Serve: existing users and rollback
```

## What each layer enforces

| Layer | Enforces | Configured in |
| --- | --- | --- |
| Cloudflare | DNS only. No proxy, so no 100 s proxy timeout and no WAF; Cloudflare Access does not apply to gRPC. | The zone (operator) |
| Traefik | One SNI name passed through to Envoy without decrypting it, with the client address in a PROXY v2 header. | `deploy/public-grpc/traefik/nest-grpc.yml` |
| Envoy | Connections only from Traefik's address (RBAC on the TCP peer, always one host prefix, so no other container can claim a client address; [followed by name](#follow-the-edge-proxy) when Traefik moves); only the SNI name, TLS 1.2+, ALPN h2; 1024 connections overall, 512 on the listener, 100 new connections per second (burst), 200 requests (refill 50 per second) answered `RESOURCE_EXHAUSTED`, 16 streams per connection, 16 KiB of headers, 10 s to send them; only `/nest.ExecutionService/*` (health and reflection are 404, seen as `UNIMPLEMENTED`); no retries; no upstream PINGs; idle and deadline bound 1200 s; access log without headers or bodies; certificate reloaded on renewal without a restart. | `deploy/public-grpc/envoy.yaml.template`, rendered and validated by `gateway-entrypoint.sh` |
| Controller | Only connections from the gateway and the Tailnet (`NEST_GRPC_ALLOWED_PEERS`); client address from Envoy's `x-forwarded-for` only (`NEST_GRPC_TRUSTED_PROXIES`), recorded as `client_address` in audit records; per-address and per-User rate limits; a Nest session; `run.submit`, Provider approval and Platform grant; registry-backed admission with its limits and reservations; batch scripts refused; message size, metadata and concurrency bounds. `NEST_PUBLIC_PILOT=true` refuses to start unless all of these are set. | Controller environment |

## Files

| File | Purpose |
| --- | --- |
| `deploy/public-grpc/envoy.yaml.template` | The gateway's Envoy configuration, with placeholders only for deployment values |
| `deploy/public-grpc/gateway-entrypoint.sh` | Validates those values (refusing a wide or default-route edge address, an edge proxy name that does not resolve to exactly one address, and malformed names), renders the configuration and the edge RBAC filter (`edge/edge-rbac.yaml`), runs Envoy and, when following the edge proxy by name, re-resolves it while Envoy runs. `--render DIR` only renders, for review and `envoy --mode validate`; `--health` is the container's health check |
| `deploy/public-grpc/renew-certificate.sh` | Obtains and renews the certificate with lego (DNS-01 through Cloudflare) and hands a newly issued pair to the publisher's inbox; never writes the live pair |
| `deploy/public-grpc/publish-certificate.sh` | Validates a candidate pair and makes it live atomically, keeps the previous pair on any failure, adopts a volume from the earlier layout, rolls back ([Certificate publication](#certificate-publication)) |
| `deploy/public-grpc/Dockerfile` | Bakes the three scripts and the Envoy template into each gRPC service's image at `/opt/nest-grpc`, on the pinned Envoy or lego image ([Redeploys](#redeploys-the-files-come-from-the-image)) |
| `deploy/public-grpc/traefik/nest-grpc.yml` | The Traefik TCP passthrough router for Traefik v2.x to v3.4 (`proxyProtocol` on the load balancer), for `/etc/dokploy/traefik/dynamic/` |
| `deploy/public-grpc/traefik/nest-grpc.servers-transport.yml` | The same router for Traefik v3.5 and later (`proxyProtocol` on a TCP `serversTransport`) |
| `deploy/public-grpc/traefik/render.sh` | Prints the right one of the two for a name and a Traefik version; `--instance ID` gives one deployment's file its own router, service, transport and target alias (`--edge-alias`) |
| `deploy/environments/main.env.example`, `release.env.example` | The settings that keep two deployments on one host apart ([Run Main and Release side by side](multi-environment)) |
| `deploy/public-grpc/staging.env.example` | Every staging setting, with placeholders, for the Dokploy Environment panel |
| `scripts/nest-deploy-doctor.py` | `preflight`: before a deploy, checks the origin subnet against Docker networks and host routes and checks the gateway settings against the running Traefik and Tailnet bridge (see [Preflight and recover a Dokploy deployment](deployment-recovery)). `gateway-runtime`: after a deploy, checks what the running gateway resolves and which address the Controller actually sees (see [The upstream name and the private path](#the-upstream-name-and-the-private-path)) |
| `compose.dokploy.yaml` profiles `public-grpc` and `public-grpc-acme` | The `grpc-gateway` (Envoy `v1.36.2`), `grpc-certificate-publisher` (the same Envoy image) and `grpc-certificates` (lego) services, each built from `deploy/public-grpc/Dockerfile`, the internal `grpc-origin` network, and the external edge network |
| `scripts/verify-public-grpc.py` | The live validation checks below |
| `tests/check_traefik_passthrough.sh` | Runs a Traefik image with the rendered route and checks that it delivers a PROXY v2 header on SNI passthrough |
| `tests/smoke_two_environments.sh` | Two deployments on one edge network with one real Traefik: reproduces the shared-alias collision, then checks per-deployment routing, certificates, attribution, and redeploy and rollback of one without disturbing the other |
| `tests/smoke_public_grpc_networks.sh` | Rebuilds the Dokploy staging topology (Controller and gateway on both the edge network and grpc-origin) and runs real gRPC through Envoy and the origin guard with the old and the current configuration |

## Deploy to staging

Run everything first against a **staging name**, such as `grpc.staging.<domain>`,
and the ACME **staging** directory. Production DNS, the production name and
production certificates change only after the staging checklist passes, with the
operator's approval. These steps are operator actions; nothing in this repository
performs them.

1. **Upgrade the Controller** to this release (`nest-db upgrade`, then redeploy).
   This release needs no schema change.

2. **Controller settings** (Dokploy Environment panel). Start from
   `deploy/public-grpc/staging.env.example`, which lists every value below with
   placeholders. The Tailnet path stays, so add its network to the allowed peers:

   ```bash
   NEST_GRPC_ORIGIN_SUBNET=<free private /28>            # e.g. 10.253.250.0/28; see preflight below
   NEST_GRPC_GATEWAY_ADDRESS=<its second host>           # e.g. 10.253.250.2
   NEST_PUBLIC_PILOT=true
   NEST_EXECUTOR=slurm
   NEST_CONTROLLER_AUTH=session
   NEST_EXECUTION_REGISTRY=required
   NEST_LIMIT_BATCH_SCRIPTS=refuse
   NEST_CONTROLLER_ALLOW_PLAINTEXT=true                  # h2c on grpc-origin and the Tailnet bridge only
   NEST_GRPC_ALLOWED_PEERS=<NEST_GRPC_ORIGIN_SUBNET>,<tailnet bridge subnet>
   NEST_GRPC_TRUSTED_PROXIES=<NEST_GRPC_GATEWAY_ADDRESS>/32   # exactly the gateway
   NEST_ENVIRONMENT_TIMEOUT=540                          # with NEST_RESULT_TIMEOUT=600: under 1200 s
   NEST_PROVIDER_APPROVALS=database                      # or an explicit list, never '*'
   ```

   The defaults (`172.31.250.0/28`, gateway `172.31.250.2`) fall inside Docker's
   own address pools and collided on the hosted host. Choose the subnet with
   `preflight` (step 5). The Controller takes a dynamic address on the same
   subnet, usually its first free host, so a gateway address further up (such as
   `.3`, as on the staging host) avoids a clash when the Controller starts first.
   Nothing pins the Controller's address: the gateway reaches it by name.

   Find the Tailnet bridge subnet with
   `docker network inspect <project>_tailnet --format '{{(index .IPAM.Config 0).Subnet}}'`.
   The Controller refuses to start, listing every unmet requirement, if any of these
   is missing (see `NEST_PUBLIC_PILOT` in
   [Environment variables](configuration#controller)). Keep the pilot's admission
   limits small (see [Admission limits](admission-limits)) and approve only the
   invited, trusted Projects for the Provider.

3. **The edge proxy.** Envoy accepts connections, and PROXY headers, only from
   Traefik. Find Traefik's address on the edge network:

   ```bash
   docker inspect dokploy-traefik \
     --format '{{(index .NetworkSettings.Networks "dokploy-network").IPAddress}}'
   ```

   Pin it, as the env examples do: `NEST_GRPC_EDGE_PROXY=<that address>/32`. A
   pinned gateway refuses every connection (it fails closed) when Traefik's
   address changes, until the setting is updated and the gateway recreated.
   Alternatively, with `NEST_GRPC_EDGE_PROXY` unset, the gateway resolves
   `NEST_GRPC_EDGE_PROXY_NAME` (default `dokploy-traefik`, the container Dokploy
   runs) on the edge network, admits only its one address as a /32, and follows it
   when Dokploy recreates Traefik on another address. That trusts a DNS name
   instead of an address; read [Follow the edge proxy](#follow-the-edge-proxy),
   including its trust assumption, before you opt in.

4. **Certificate.** Either let the `public-grpc-acme` profile obtain it, or publish
   your own pair with `publish-certificate.sh --publish` (see
   [Certificate publication](#certificate-publication)); do not copy files over
   `fullchain.pem` and `privkey.pem` by hand. For the ACME profile set:

   ```bash
   NEST_GRPC_PUBLIC_HOST=grpc.staging.<domain>
   NEST_GRPC_ACME_EMAIL=<ops contact>
   NEST_GRPC_ACME_ACCEPT_TOS=true                        # after reading the CA's terms
   NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN=<token>            # Zone:DNS:Edit on that zone only
   # NEST_GRPC_ACME_SERVER unset: Let's Encrypt staging
   ```

   lego adds and removes only the `_acme-challenge` TXT record. The token reaches
   only the `grpc-certificates` container, as a secret file. Renewal runs twice a
   day and renews 30 days before expiry; the publisher validates the renewed pair
   and Envoy reloads it without a restart. Alert when `verify-public-grpc.py`
   reports `days_left` under 14.

5. **Preflight, then start the gateway**: set
   `COMPOSE_PROFILES=public-grpc,public-grpc-acme` (plus any profile already in
   use), then on the Dokploy host:

   ```bash
   python3 scripts/nest-deploy-doctor.py preflight --project <appName> --env-file .env
   ```

   Every line must be `PASS` (or `SKIP` with the reason checked by hand). It fails
   closed on an overlapping subnet or route, a trusted proxy other than the
   gateway's /32, allowed peers missing the gateway or the actual Tailnet bridge,
   and a pinned edge address that is not the running Traefik's (or, unpinned, an
   edge proxy name that does not name Traefik alone). Then redeploy. Check
   `dc logs grpc-gateway` (`dc` is the Dokploy invocation of the
   [rollout runbook](hosted-rollout#runbook)) for `rendered for grpc.staging.<domain>`, and
   `python3 scripts/nest-deploy-doctor.py migrate-status --project <appName>`. If
   the deploy hangs on `migrate`, see
   [Recover a stuck migrate](deployment-recovery#recover-a-stuck-migrate).
   The gateway's log also shows
   `upstream controller-grpc-origin resolves only inside <subnet>`. If that name
   resolves anywhere else, the gateway exits before Envoy starts.
   Then check the running deployment, before any outside probe:

   ```bash
   python3 scripts/nest-deploy-doctor.py gateway-runtime --project <appName>
   ```

   Every line must be `PASS` (a `WARN containers` line only notes that the
   Controller restarted after the gateway). See
   [The upstream name and the private path](#the-upstream-name-and-the-private-path).

6. **Route it.** Render the route for the staging name and the installed
   Traefik, then install it:

   ```bash
   version=$(docker exec dokploy-traefik traefik version | awk '/^Version/{print $2}')
   sh deploy/public-grpc/traefik/render.sh grpc.staging.<domain> "v$version" \
     > /etc/dokploy/traefik/dynamic/nest-grpc.yml
   ```

   This is the single-deployment form. When a second Nest deployment shares the
   host and Traefik (Main next to Release), give each its own
   `NEST_GRPC_EDGE_ALIAS` and its own file from `render.sh NAME VERSION --instance ID`,
   and never overwrite another deployment's file: see
   [Run Main and Release side by side](multi-environment).

   Traefik reloads the file by itself; no other router changes. Do not use a
   Dokploy HTTP Domain for this name: it would terminate TLS in Traefik and bypass
   the gateway's controls. The PROXY v2 setting depends on the Traefik version,
   checked against real images by `tests/check_traefik_passthrough.sh`:

   | Traefik | `nest-grpc.yml` (load balancer `proxyProtocol`) | `nest-grpc.servers-transport.yml` |
   | --- | --- | --- |
   | v2.11, v3.2, v3.3, v3.4.5 | Works | Refused (`field not found, node: proxyProtocol`), routes nothing |
   | v3.5.3, v3.6.2 | Works, logged as deprecated | Works (chosen by `render.sh`) |

   Either mismatch fails closed. Envoy refuses connections without a PROXY header,
   and a refused file routes nothing.

7. **DNS.** Create the staging record as **DNS only** (grey cloud), pointing at the
   Dokploy host. Do not proxy it and do not change any production record.

## The upstream name and the private path

Preflight reasons about settings and subnets before a deploy. It cannot see what
Docker DNS answers inside the running gateway, or which address a connection
really comes from. Both can be wrong even when every preflight check passes, as
happened once on a staging host:

- Dokploy had attached the Controller to `dokploy-network`, the external edge
  network, for its HTTPS Domain, so the Controller and Envoy shared two networks.
- The gateway dialled the generic `controller` name. Docker resolves a service
  name on every network the container joins, and inside Envoy it answered the
  Controller's edge address.
- Envoy therefore connected over the edge network from its own edge address. The
  Controller, which admits only the gateway's grpc-origin /32, refused every call:
  `PERMISSION_DENIED`, `nest-error-kind: origin_not_allowed`, "This Controller
  accepts calls only through its gateway".

The current `compose.dokploy.yaml` removes the ambiguity rather than widening any
allowlist:

- The Controller has the alias `controller-grpc-origin` on `grpc-origin` only. A
  network-scoped alias is never answered on another network, whatever Dokploy
  attaches. The generic `controller` name stays as it was, for Tailscale Serve
  (`controller:50051` on the Tailnet bridge) and every other private path.
- The gateway's upstream is `controller-grpc-origin:50051`, and its cluster
  resolves IPv4 only (`grpc-origin` is IPv4).
- The gateway receives `NEST_GRPC_ORIGIN_SUBNET`. At every start its entrypoint
  resolves the upstream with `getent` and starts Envoy only if every address lies
  inside that subnet. An unresolvable name, an address elsewhere or an IPv6 address
  stops it with the reason in `dc logs grpc-gateway`. Envoy re-resolves the alias
  (`STRICT_DNS`), so a recreated Controller with a new address is followed without
  a gateway restart.
- The Controller's guard reads every spelling gRPC uses for a peer: `ipv4:a.b.c.d:p`,
  `ipv6:[addr]:p`, and the URI-escaped `ipv6:%5Baddr%5D:p` of current gRPC. An
  IPv4-mapped IPv6 peer (`::ffff:10.253.250.3`, as on a dual-stack listener) is
  compared as its IPv4 address, for `NEST_GRPC_ALLOWED_PEERS`, for
  `NEST_GRPC_TRUSTED_PROXIES` and for `x-forwarded-for` hops alike. Ordinary IPv6
  is unchanged, and a peer it cannot parse is still refused.
  `x-forwarded-for` is still read only from a trusted proxy. Write both settings
  with IPv4 networks: an entry in IPv4-mapped form (`::ffff:10.0.0.0/104`) stops
  the Controller at start-up, and both doctor commands fail on it. Such an entry
  would otherwise be an IPv4 range that the pilot's checks do not see (for
  example, `::ffff:0:0/96` is every IPv4 address). No IPv6 entry ever admits an
  IPv4 peer.

`nest-deploy-doctor.py gateway-runtime --project <appName>` checks the running
result. Run it after every deploy, restart or recreate of the gateway or the
Controller, and after any network change in Dokploy. It exits 1 on any FAIL, and a
check that cannot run fails:

| Check | Fails when |
| --- | --- |
| `grpc-gateway_container`, `controller_container` | Not exactly one running container of the service (a stale container from an earlier deploy, or a restarting one) |
| `origin_network` | Either container is not attached to `<appName>_grpc-origin` |
| `upstream_setting` | The gateway's `NEST_GRPC_UPSTREAM` is the generic `controller` (an older checkout) or malformed |
| `upstream_alias` | The upstream name is a DNS name of the Controller on any network other than `grpc-origin` |
| `upstream_dns` | Inside the gateway the name does not resolve, or resolves to anything but exactly the Controller's grpc-origin address |
| `edge_proxy_runtime` | The RBAC peer Envoy enforces, read from its admin config dump on the gateway's loopback, is not exactly the /32 of the one container that answers to the edge name on the edge network (`NEST_GRPC_EDGE_PROXY_NAME`, default `dokploy-traefik`); or `edge-rbac.yaml` says something else; or no container, or more than one, answers to that name. When the gateway follows the name, also when the name resolves inside the gateway to anything but that address, or the gateway's watcher does not report `ok`, or its last `ok` is older than three refresh intervals (at least 30 s, the `--health` window). A pinned `NEST_GRPC_EDGE_PROXY` that no longer matches Traefik fails here, with the fix (see [Follow the edge proxy](#follow-the-edge-proxy)) |
| `controller_trust` | The Controller's `NEST_GRPC_TRUSTED_PROXIES` is not exactly the gateway's grpc-origin /32, its `NEST_GRPC_ALLOWED_PEERS` misses it, or either admits one of the gateway's other addresses. Those include its IPv4 and native IPv6 (`GlobalIPv6Address`) edge addresses. Either setting fails if it contains an IPv4-mapped IPv6 network. |
| `private_path` | Positive, correlated evidence of the private path. A silent TCP probe runs from the gateway to the upstream; no byte is sent. It is identified by the socket it holds, and its 4-tuple must run from the gateway's grpc-origin address to the Controller's grpc-origin address and port. The Controller must hold the mirror of that tuple. Every other connection between any gateway address and any Controller address on that port, IPv4, IPv4-mapped or native IPv6, read from both containers' socket tables, must use the same two origin addresses. A probe that never connects fails, as does a socket table that exists but cannot be read. An absent `/proc/net/tcp6` (no IPv6) is fine. |

Only addresses and network names are printed. The Controller's environment is
read for those two settings and nothing else.

### Migrate an existing Dokploy deployment

1. Deploy the revision that contains this change, without changing the
   Environment panel. The gateway's upstream and the Controller's alias come from
   the Compose file. `NEST_GRPC_ORIGIN_SUBNET` is already set for the Controller's
   network, and the gateway now reads the same value. Never widen
   `NEST_GRPC_ALLOWED_PEERS` or `NEST_GRPC_TRUSTED_PROXIES` to the edge network to
   work around the refusal.
2. Check that Dokploy recreated both `controller` and `grpc-gateway` (their
   container creation times), then run `gateway-runtime`. If a `*_container` check
   names two containers, remove the stale one, then rerun.
3. Rerun the seven no-credential checks of [Validate](#validate) from outside the
   Tailnet: `unauthenticated_refused` must now report `UNAUTHENTICATED`.

**Roll back** by redeploying the previous revision. That restores the generic
upstream, and on a host where Dokploy attaches the edge network the gateway path
fails closed again (`PERMISSION_DENIED`); the Tailnet path is unaffected either
way. To stop public traffic instead, follow [Roll back](#roll-back). No data or
volume changes in either direction.

## Redeploys: the files come from the image

A Dokploy redeploy re-clones the checkout. The gRPC services used to bind-mount
`deploy/public-grpc` from it at `/opt/nest-grpc`. A service the redeploy did not
recreate kept the deleted directory and saw an empty `/opt/nest-grpc`: its health
check failed with `cannot open /opt/nest-grpc/gateway-entrypoint.sh` (although
Envoy kept serving), `publish-certificate.sh --status` was gone, and the next
certificate renewal or gateway reload would have run against nothing.

Now `grpc-gateway`, `grpc-certificate-publisher` and `grpc-certificates` run
images built from `deploy/public-grpc/Dockerfile` on every deploy
(`pull_policy: build`): the pinned `NEST_ENVOY_IMAGE` or `NEST_LEGO_IMAGE` with the
scripts and the Envoy template copied to `/opt/nest-grpc`. Nothing they run is
read from the checkout. A deploy that changes those files builds a new image, and
Compose recreates the services that use it. A deploy that does not change them
rebuilds the same image and leaves the running containers alone, still complete.
Compose names each image after the project (`<appName>-grpc-gateway`), so Main
and Release never share one. The `tailscale` sidecar likewise writes its default Serve
configuration from its entrypoint instead of mounting `docker/tailscale-serve`. `tests/check_shared_compose.py` fails if any service
in `compose.dokploy.yaml` bind-mounts, or reads a config or secret file from, the
checkout.

**Check a running deployment** after a redeploy, with `dc` the Dokploy invocation
of the [rollout runbook](hosted-rollout#runbook):

```bash
dc exec -T grpc-gateway ls /opt/nest-grpc
dc exec -T grpc-certificate-publisher ls /opt/nest-grpc
dc exec -T grpc-certificates ls /opt/nest-grpc   # with the public-grpc-acme profile
docker inspect --format '{{.Name}}: {{range .Mounts}}{{.Type}}:{{.Destination}} {{end}}' $(dc ps -q)
```

Each service must list `envoy.yaml.template gateway-entrypoint.sh
publish-certificate.sh renew-certificate.sh`, and no `bind:/opt/nest-grpc` mount.
An empty listing, or a `bind:/opt/nest-grpc` mount, is a container created before
this change that the redeploy left running. The first deploy of this revision
recreates all three, because their configuration changes. If one was skipped,
recreate it. That is a deploy step: do it only in an approved window, and expect
the gateway's public path to drop for the few seconds Envoy takes to start:

```bash
dc up -d --no-deps --force-recreate grpc-gateway grpc-certificate-publisher grpc-certificates
```

Leave out `grpc-certificates` when the `public-grpc-acme` profile is not enabled.
Then run `gateway-runtime` and the checks in [Validate](#validate).

## Follow the edge proxy

Envoy's first network filter admits only the edge proxy: an RBAC rule on the TCP
peer (`direct_remote_ip`), checked before the PROXY header that names the client
is trusted. When Docker recreates `dokploy-traefik`, its address on
`dokploy-network` can change, and a gateway pinned to the old /32 refuses every
RPC until the operator sets the new address by hand. Following the edge proxy by
name avoids that outage. The rule stays a single host; what changes is where the
address comes from.

Following is an **opt-in** that changes the public-ingress trust boundary
(**Trust assumption** below), and it waits for the maintainers' sign-off on that
boundary. It has not been approved for Cerulean's hosted Main
and Release deployments. Every env example pins `NEST_GRPC_EDGE_PROXY`, and a
deployment follows the name only once that pin is deleted from its environment.

**How it works.** With `NEST_GRPC_EDGE_PROXY` unset (the opt-in):

- At start, `gateway-entrypoint.sh` resolves `NEST_GRPC_EDGE_PROXY_NAME` (default
  `dokploy-traefik`) with `getent`, that is through Docker's DNS on the networks
  the gateway joins. Exactly one address is required, and it must lie in a subnet
  one of the gateway's own interfaces is attached to (read from the container's
  routing table). For a name it does not know, Docker's DNS forwards the query to
  the host's resolvers, and such an answer is refused. The address becomes the
  only peer: a /32, or a /128 for IPv6; resolution never yields a wider prefix.
  Zero addresses, several (two containers claiming the name, or an IPv4 and an
  IPv6 address), an off-link address, or anything that is not a host address stop
  the gateway before Envoy starts, with the reason in `dc logs grpc-gateway`.
- The rule is not in `envoy.yaml` itself. Envoy loads it from
  `edge/edge-rbac.yaml` in the gateway's run directory, as a file-based extension
  config (ECDS) for the network filter. The file is alone in the directory Envoy
  watches, so only its own rename makes Envoy reload it. `version_info` in the
  file names the peer, which Envoy reports as
  `extension_config_discovery.network_filter.edge_rbac.version_text`.
- While Envoy runs, a watcher in the same container re-resolves the name every
  `NEST_GRPC_EDGE_PROXY_REFRESH` seconds (default 10, 1 to 300). When the one
  address changes, it writes the new rule and moves it into place with one
  rename. Envoy applies it to new connections. The old address is refused from
  then on. The watcher writes `status=ok` to `edge-proxy.state` only once Envoy's
  admin statistics show it accepted the new peer.
- If the name stops resolving, resolves off-link, or Envoy does not confirm a new
  rule, nothing is rewritten: Envoy keeps enforcing the last peer it accepted,
  never anything wider and never an open rule. The watcher logs the problem once,
  marks the state `stale` with the reason, and the container's health check
  (`gateway-entrypoint.sh --health`) fails until the name resolves again. An
  `ok` older than three refresh intervals (at least 30 s) also fails it, so a
  stopped watcher shows up.
- If the name resolves to more than one address, another container claims it,
  and nothing tells the watcher which holder is Traefik. The peer Envoy enforces
  may itself be a claimant that held the name alone while Traefik was being
  recreated. So no holder is trusted, and that includes connections it already
  opened:
  - The watcher rewrites the network rule to admit nobody
    (`version_info: "none"`), so no new connection is accepted.
  - It switches the *edge gate* to `refused`. The gate is an HTTP RBAC filter,
    loaded the same way from `gate/edge-gate.yaml`, which Envoy evaluates on
    every request, so every further call on a connection admitted earlier is
    refused (gRPC `PERMISSION_DENIED`). A call already in progress runs to its
    end.
  - It marks the state `refused` and stops following the name for good. The
    state says `peer=none` only once Envoy has confirmed both files.
  - If either file cannot be written, or Envoy does not confirm both in time,
    the refusal cannot be verified. Each admin request is bounded at 2 s, and
    each wait has a 15 s deadline by the clock, so the decision comes within
    about 36 s even if the admin port accepts and then stalls. The watcher then stops Envoy, so
    every connection closes and nothing is served. The container restarts and
    refuses to start while the name is still ambiguous.

  Every public RPC then fails until an operator removes the other holder and
  recreates the gateway. That outage is deliberate: it is visible, and an
  impostor is never kept as the peer, not even on a connection it already holds.
  The refusal lives in the gateway's tmpfs, so a container restart clears it as
  well as a recreation does. The gateway then starts afresh: it refuses to start
  while the name is still ambiguous, and otherwise follows the name's one holder.
  So remove the other holder before restarting the gateway.
- `gateway-runtime`'s `edge_proxy_runtime` check fails in all these cases.

**What happens to connections.** Only the network filter's configuration changes.
The listener is neither replaced nor drained, so connections open when the address
changes are not dropped: the RBAC rule is evaluated when a connection starts, and an
established connection keeps carrying calls (a long `Execute` included). After a
move these connections can only come from the old Traefik container, which Docker
has already stopped, so in practice they have already closed. The real-Envoy
tests check that the listener counters do not change and that a connection opened
before the move still carries calls on the same TCP connection. An ordinary move
never touches the edge gate. Only an ambiguous name closes the gate, and then
calls on open connections are refused too (above), which the real-Envoy tests
check on the same TCP connection.

**Trust assumption.** Following the name moves Envoy's origin protection from an
IP pin to trust in a DNS name. That is a change to the public-ingress trust
boundary. Before the rollout below, it needs the maintainers' explicit sign-off,
recorded on the pull request or issue that tracks the rollout, plus the operator's
approval for each deployment.

- **What is trusted.** The gateway trusts the one container that Docker's DNS
  answers for the edge name, at an address on one of its own networks. In
  practice that means a container with that container name or network alias on
  `dokploy-network`. The gateway's other network, `grpc-origin`, is internal to
  the deployment.
- **Who can claim the name.** Every Dokploy application and Compose project that
  Traefik routes joins `dokploy-network`. Deploy rights on any project on the
  host are therefore enough to claim `dokploy-traefik`. A Compose service of
  that name is enough on its own, because Compose adds the service name as an
  alias on every network the service joins (the same reason
  `NEST_GRPC_EDGE_ALIAS` must not be a service name). Those rights do not
  otherwise include changing this deployment's gateway. Treat other deployments
  on the host as a separate party.
- **What the gateway does about it.**
  - A claimant that appears beside Traefik makes the name ambiguous. The
    gateway refuses to start, or a running one admits nobody and stops
    following, as described above. Either way it is an outage, never a takeover.
  - A claimant that is already present when Traefik is recreated is never
    followed: the earlier ambiguity stopped following before Traefik went away.
  - Neither `--health` nor `edge_proxy_runtime` prevents these cases; they
    report them.
- **What remains.**
  - A claimant that first appears while Traefik is absent, and is the name's
    only holder, is followed. It stays the peer until Traefik comes back. At that
    point the name is ambiguous: nobody is admitted, and calls on the
    connections the claimant opened meanwhile are refused too. So the exposure
    is limited to the window in which Traefik is missing, typically seconds
    during a recreation, plus at most one refresh interval and any call already
    in progress when the gate closes. During that window the claimant can send PROXY headers naming
    any client address, which affects per-address rate limits and the client
    address in audit records. It still needs valid credentials for any call.
  - The same applies at gateway start, for example after a host reboot that
    starts the claimant before Traefik.
  - The same applies to anyone with Docker access on the host. Such a person can
    change the gateway itself anyway.
- **The default.** Pinning `NEST_GRPC_EDGE_PROXY` removes the dependency on DNS,
  at the cost of the outage when Traefik moves. It is what the env examples set,
  needs no sign-off, and stays fully supported; it is also the rollback for
  following by name. Keep it on any host where other deployers are not
  trusted with the edge.

**Pinned, the default.** An explicit `NEST_GRPC_EDGE_PROXY` keeps its exact checks
(an IPv4 /8 to /32 or IPv6 /32 to /128 CIDR, no default route) and is never
re-resolved. The name is then used only by `gateway-runtime`, to find the
container it compares the pinned peer with.

### Roll out to Main and Release

The change ships in the gateway's files and `compose.dokploy.yaml`. A deployment
that keeps its pin behaves exactly as before, also after the new files are
deployed. Following takes effect only when a deployment's pin is removed and its
`grpc-gateway` container is recreated. That is a deploy: do it only with the
maintainers' sign-off on the trust assumption above, recorded on the pull request
or issue that tracks the rollout, and with the operator's approval for that
deployment. Go one deployment at a time (Release,
then Main), and leave Dokploy, Traefik and every other service as they are.

1. Before: `python3 scripts/nest-deploy-doctor.py gateway-runtime --project <appName>`.
   On a gateway that still runs the previous files, `edge_proxy_runtime` fails
   with "could not read the RBAC peer in effect"; that is expected.
2. In the deployment's Environment panel, remove `NEST_GRPC_EDGE_PROXY` (leave
   `NEST_GRPC_EDGE_PROXY_NAME` unset unless Traefik's container is named something
   other than `dokploy-traefik`). Run `preflight`: `edge_proxy` must say
   `NEST_GRPC_EDGE_PROXY unset: the gateway follows dokploy-traefik, now <address>/32`.
3. Deploy, so Dokploy recreates `grpc-gateway`. Its log must show
   `edge proxy <address>/32 (followed: dokploy-traefik, re-resolved every 10s)`,
   then `edge proxy dokploy-traefik is <address>/32; Envoy enforces it`.
   Connections open on the old gateway end with its container.
4. After: every `gateway-runtime` line `PASS`, with
   `PASS edge_proxy_runtime: Envoy admits only <address>/32, which is dokploy-traefik on dokploy-network (following dokploy-traefik)`,
   `docker inspect --format '{{.State.Health.Status}}'` on the gateway `healthy`,
   and the no-credential checks of [Validate](#validate) from outside the Tailnet.

**Roll back** by setting `NEST_GRPC_EDGE_PROXY` to Traefik's current address as a
/32 again and recreating the gateway: it then behaves exactly as before this
change and nothing is re-resolved. To redeploy the previous revision instead, set
`NEST_GRPC_EDGE_PROXY` first: that revision refuses to start without it. Nothing
else changes in either direction.

## Validate

From a network outside the Tailnet, as a pilot user who ran `nest login`:

```bash
uv run python scripts/verify-public-grpc.py grpc.staging.<domain>:443 \
  --ca-file letsencrypt-staging-roots.pem \
  --origin <dokploy-host-public-ip>:50051 --origin <dokploy-host-public-ip>:8443
```

Each check prints one JSON line and the script exits 1 if any fails. Then, with the
SDK pointed at the staging name (`NEST_CONTROLLER_ADDRESS=grpc.staging.<domain>:443`,
`NEST_CONTROLLER_TLS=true`, `NEST_CONTROLLER_TLS_CA_FILE` for the staging roots,
`NEST_AUTH_URL` set to the origin of the deployment under test (for Cerulean's
Main, `https://main.nest.cerulean.works`; the earlier `https://auth.nest.cerulean.works`
is retired), and `NEST_HOSTED_SESSION_ADDRESS=grpc.staging.<domain>:443` to entrust the staging
gateway with the hosted session), add `--signed-in` and, only in
the approved pilot, `--execute`, which submits one real Slurm job. Both first run
the `sdk_target` check: the SDK must name the same address over TLS with the same
roots as `--ca-file` (or system roots). If it names another Controller, such as
your Tailnet one, the run fails before any session is read or any job is
submitted; the script never redirects a session to the address you give it.
Finally, check that no credential reached any log, with a synthetic canary and the
real pilot session's tokens, as [rollout step R5](hosted-rollout#r5-signed-in-hosted-sdk-one-execution) describes (*No credential
in any log*):

```bash
python3 scripts/nest-deploy-doctor.py log-leak-check --project <appName> --canary <canary>
```

The real tokens are piped in on standard input, never typed into a command. Never
`grep` a log for a pasted token: that leaves it in the shell history and the
process list.

The checks that need a live deployment (a real name, a public CA and an outside
network), with their commands and expected results, are in
[Roll out the hosted gRPC endpoint](hosted-rollout).

### Automated tests

The repository tests (`tests/test_public_gateway.py`, `tests/test_project_selection.py`,
`tests/test_hosted_profile.py`, `tests/check_shared_compose.py`) are synthetic: they
use no live deployment. The Envoy tests run
the pinned Envoy binary with the rendered configuration, in front of the real
Controller, PostgreSQL and the fake login node, behind a local stand-in for
Traefik's PROXY passthrough. They cover:

- `envoy --mode validate` accepts the production configuration;
- TLS 1.2+, SNI and ALPN `h2`; another name is refused; HTTP/1.1-only gets no `h2`;
- an unauthenticated call is `UNAUTHENTICATED` with the Controller's message, and
  the health path is refused;
- the hosted SDK selects the only eligible Project and runs through the gateway;
  the audit record names the PROXY-protocol client, not an address the client set
  in `x-forwarded-for`;
- revocation is enforced on the next call, and per-User rate limits answer
  `rate_limited` through the gateway;
- a timeout reaches the SDK and the submission is not repeated;
- a direct connection to Envoy from anything but the edge proxy is refused;
- the operator script passes end to end, and no token appears in Envoy's log;
- following the edge proxy by name (`EdgeProxyFollowTests`, the real entrypoint and
  its watcher with three stand-in edge proxies on three loopback addresses): when
  the name moves, Envoy accepts the new peer (`version_text`), admits the new
  address and refuses the old one for new connections, a connection opened before
  the move still carries calls on the same TCP connection, and no listener counter
  changes; an unresolvable or off-link name keeps the last peer, marks the state
  `stale` and fails the health check; an ambiguous name makes Envoy admit nobody
  and stops following, both when a claimant appears beside Traefik and when one
  that held the name alone while Traefik was away is joined by the new Traefik,
  and a harmless call on a channel admitted before is then refused on the same
  TCP connection (the edge gate); `gateway-runtime` reads the peer, or no peer,
  from this Envoy's admin port, and fails a watcher whose last `ok` is older than
  the `--health` window.

The compose check covers no published ports, the internal origin network, the
gateway's fixed address, the grpc-origin-only upstream alias, and that only the
ACME client gets the Cloudflare token. The Controller tests cover every
`NEST_PUBLIC_PILOT` requirement, and `tests/test_public_api_security.py` covers
every peer spelling, IPv4-mapped addresses and spoofed `x-forwarded-for`.

`tests/smoke_public_grpc_networks.sh` (CI group `public-grpc-networks`) rebuilds
the staging topology with Compose. Both the Controller and the gateway join an
external edge network and `grpc-origin`, a stand-in for Traefik sends PROXY v2,
and an outside client network sees only that stand-in. The real Envoy, Controller
and PostgreSQL run. With the old upstream it reproduces the staging failure
(`controller` resolves to the edge address, the Controller sees the gateway's
edge address, the verifier gets `PERMISSION_DENIED`), and `gateway-runtime`
fails. With the old upstream and the new entrypoint the gateway refuses to start.
With the current files it checks, at deploy, after a restart, after the Controller
is recreated on a different address and after the gateway is recreated:
`gateway-runtime` passes with socket evidence; the verifier's no-credential
checks pass from outside, with `UNAUTHENTICATED` and `nest login` guidance; the
Controller attributes the call to the outside client's address; direct and
spoofed `x-forwarded-for` calls from the edge network are refused
(`origin_not_allowed`); and the Tailnet bridge path still answers. The gateway
follows the stand-in edge proxy by its name; when that container is recreated on
another address, the running gateway admits the new address without a restart, a
container on the old address is refused before TLS, and the checks above pass
again; pinned to the old /32 instead, `gateway-runtime` fails `edge_proxy_runtime`
with the mismatch. The test
environment has no IPv6, so a live dual-stack peer is covered by the guard's unit
tests and the doctor's socket parsing, not by this run.

`tests/check_traefik_passthrough.sh` runs real Traefik v2.11 to v3.6 images with
the route `render.sh` chooses for each, and checks SNI routing with TLS passthrough
and a PROXY v2 header; the wrong file for a version routes nothing.

## Monitor

- Envoy's access log: path, gRPC status, response flags, sizes and duration.
  Watch for `RESOURCE_EXHAUSTED` (gateway or Controller limits), `UH`/`UF` flags
  (Controller unreachable) and certificate reload messages.
- `RPC refused: connection from outside NEST_GRPC_ALLOWED_PEERS` on calls that came
  through the gateway means the private path is broken: run `gateway-runtime`.
- The Controller's `RPC rate-limited` and `RPC refused` warnings, and its audit log
  (`client_address`, actor, Project, reason) in [the security audit log](audit-log).
- `days_left` from the validation script, daily.

To turn these signals into alerts, see [Monitor the hosted pilot](monitoring).

## Certificate publication

Issuance and publication are separate. If the new key and the new chain were
renamed one after the other into the directory Envoy watches, each rename would
trigger a reload, and between them Envoy would read a new key with the old
certificate and refuse the pair (`KEY_VALUES_MISMATCH`). A gateway restarted at
that moment could not start TLS at all. Publication avoids this with a single
switch:

| Step | Who | What |
| --- | --- | --- |
| Issue | `grpc-certificates` (lego) | `lego run` once, then `lego renew --days 30` twice a day. The ACME account and issued certificates stay in `grpc-acme-state`, which only this service mounts |
| Hand off | `grpc-certificates` | Only when the certificate volume holds the issued pair's exact bytes neither live nor waiting in the inbox: copies it to `inbox/<id>/` (root-only, `0700`) and makes it appear with one directory rename. An unchanged certificate is never republished. The decision rests on the certificate volume alone, so a volume that is missing, replaced or restored from an older snapshot gets the pair back on the next check without a new issuance |
| Validate | `grpc-certificate-publisher` | Holding a lock, on a private copy: certificate and key parse; the key is not encrypted, and the certificate file holds no key; the public keys match; the leaf is valid for `NEST_GRPC_PUBLIC_HOST`, for TLS servers, is within its validity period and has more than an hour left; it verifies against the intermediates sent with it (`NEST_GRPC_CERT_TRUST=chain`) or a CA bundle; and it does not expire before the active certificate |
| Publish | `grpc-certificate-publisher` | Writes `generations/<id>/` (directory `0750`, key `0640`, group 101), syncs it, then renames one symlink, `current -> generations/<id>`. That rename is the only change Envoy can observe |
| Serve | `grpc-gateway` | Unchanged SDS paths: `fullchain.pem -> current/fullchain.pem` and `privkey.pem -> current/privkey.pem`, read-only. `watched_directory` reloads on the rename, and both files resolve through the same generation |

Guarantees, each covered by `tests/test_certificate_publication.py` with the real
Envoy:

- **Previous pair kept, renewal not lost.** A refused candidate (mismatched,
  malformed, wrong name, expired, foreign chain, encrypted key) is never written to
  a generation. It stays in the inbox and is retried on every pass, so a refusal
  caused by configuration or by the volume is published once that is fixed: the
  ACME client hands each pair off only once. A candidate leaves the inbox only when
  it is published, already active, older than the active certificate, or was handed
  off before one that was published. An error that is not a verdict on the pair,
  such as a full or unreadable volume, stops the run and keeps the candidate. A
  publisher killed at any step before the switch leaves the active pair serving,
  and its partial files are removed by the next run. One killed after the switch
  serves the new pair.
- **Idempotent and serialized.** Publishing the active pair again changes nothing.
  "The active pair" means the byte-identical chain and key. The same leaf and key
  with a different chain, for example the complete chain for an adopted pair whose
  chain was missing, is published as a new generation.
  Concurrent runs (the `--watch` loop, an operator's `--publish`, a restart) wait
  for one lock. A candidate older than the active certificate is refused, so a stale
  hand-off can never replace a newer pair.
- **Existing volumes.** On first start, the publisher adopts regular
  `fullchain.pem`/`privkey.pem` from the earlier layout as a generation. It first
  checks that they parse and match, and replaces the names with symlinks to the
  same bytes, so the served pair does not change. A live pair that does not match
  is left as it is (logged) until a valid candidate replaces it. Volumes are never
  deleted, and Main and Release keep their own volumes.
- **Restarts.** A restarted gateway reads the active generation. Restarting the
  gateway is never part of renewal.

Commands, run inside the publisher (`dc` as in [the rollout runbook](hosted-rollout)):

```bash
P='dc exec grpc-certificate-publisher /bin/sh /opt/nest-grpc/publish-certificate.sh'
$P --status                   # active generation, serial, SHA-256, expiry; kept generations
$P --rollback                 # back to the previous generation (validated again; the pair left is held)
$P --rollback <generation>    # or a named one from --status
```

An operator-supplied pair (`./pair/fullchain.pem` and `./pair/privkey.pem`). The
publisher's root filesystem is read-only and its `/tmp` is a tmpfs, which
`docker cp` cannot write to. Stream the pair in through `exec` instead. It lands in
a private directory on the tmpfs, is published (or refused, with the reason), and
the copy is removed in either case. The publisher holds no `CAP_FOWNER`, so `tar`
must not restore the archive's owner and modes:

```bash
tar -C ./pair -cf - fullchain.pem privkey.pem \
  | dc exec -T grpc-certificate-publisher sh -euc '
      umask 077; d=$(mktemp -d); trap "rm -rf \"$d\"" EXIT
      tar --no-same-owner --no-same-permissions -C "$d" -xf -
      /bin/sh /opt/nest-grpc/publish-certificate.sh --publish "$d"'
```

`tests/smoke_public_grpc_networks.sh` runs this exact command against the real
service.

`--status` and the publisher log print serials and fingerprints, never key
material. `--publish DIR --force` accepts a pair that expires before the active one.
That is deliberate: switching from a production certificate back to a staging one
is refused without it.

**Operator choices hold.** `--rollback` and `--publish` record the pair they replace
in `held/` on the certificate volume (named by the SHA-256 of chain and key; no key
material). lego usually still holds that pair, but the ACME client does not hand it
off again, and the publisher drops any candidate with those bytes. The next 12-hour
check, or a restart of `grpc-certificates`, therefore cannot undo a rollback.
`--status` lists the holds. A hold is released in two ways:
- **explicitly:** publishing those exact bytes with `--publish`;
- **automatically:** a newly issued pair is published, and the age check then
  refuses the older held pair anyway.

A rolled-back pair stays active until its own expiry, while lego schedules renewal
from the newer pair. Check `expires` in `--status` after a rollback and return
with `--publish` of the held pair, or a deliberate issuance, before it lapses.

**Staging and production CA.** `NEST_GRPC_ACME_SERVER` selects the CA, and it is
Let's Encrypt staging unless set. lego keeps one certificate per name in
`grpc-acme-state`. Changing the server does not reissue by itself: `renew --days 30`
renews only near expiry. So the switch from staging to production is one deliberate
issuance by the operator against the production directory:

```bash
dc exec grpc-certificates sh -c 'CLOUDFLARE_DNS_API_TOKEN_FILE=/run/secrets/cloudflare_dns_api_token /lego --accept-tos --email "$NEST_GRPC_ACME_EMAIL" --server "$NEST_GRPC_ACME_SERVER" --path /var/lib/lego --dns cloudflare --domains "$NEST_GRPC_PUBLIC_HOST" run'
dc exec grpc-certificates /bin/sh /opt/nest-grpc/renew-certificate.sh --once   # hands it off
```

The production certificate expires later than the staging one it replaces, so the
publisher accepts it. `NEST_GRPC_CERT_TRUST=/etc/ssl/certs/ca-certificates.crt` then
additionally requires a publicly trusted chain. This change does not alter the
configured CA, and it never forces a renewal.

## Roll back

Fastest first. The Tailnet path stays in place throughout, so only clients that
switched to the public address change back (unset `NEST_PROFILE`, or restore their
Tailnet `NEST_CONTROLLER_ADDRESS`).

1. **Stop public traffic:** delete the route file of the deployment you are
   rolling back, and only that one. Traefik drops the route at once; every other
   router is untouched. Check first that the file's `HostSNI` names the host you
   mean to stop and that its service targets this deployment's gateway alias
   (`NEST_GRPC_EDGE_ALIAS`).
   - A single deployment, such as staging: the route file you installed, by
     default `/etc/dokploy/traefik/dynamic/nest-grpc.yml`.
   - On the shared Main and Release host: Release (the production name) is
     `nest-grpc-release.yml`; Main is `nest-grpc.yml`, which is Main's only live
     route. Never delete the other deployment's route file; see
     [Roll back one environment](multi-environment#roll-back-one-environment).
2. **Remove the gateway:** take `public-grpc` and `public-grpc-acme` out of
   `COMPOSE_PROFILES` and redeploy. The `grpc-certificates` and `grpc-acme-state`
   volumes keep the certificate for a later retry; delete them to discard it.
   To go back to an older release whose `renew-certificate.sh` writes the live
   pair itself (before the separate publisher), redeploy it as usual: its
   `renew-certificate.sh` renames regular files over the two symlinks, and its
   gateway reads the same paths. The `generations/`, `inbox/` and `current` entries
   it leaves are unused; nothing needs deleting, and a later upgrade adopts
   whatever pair is live then.
3. **DNS:** for a staging deployment, delete its staging record and revoke its
   Cloudflare token. Do not delete the Main or production records, or a token
   another deployment still uses, as part of rolling back one deployment.
4. **Controller:** unset `NEST_PUBLIC_PILOT` (or leave it: the settings it
   requires are safe for the Tailnet path), and remove the grpc-origin subnet from
   `NEST_GRPC_ALLOWED_PEERS`. No data changes. Keep `NEST_GRPC_ORIGIN_SUBNET` and
   `NEST_GRPC_GATEWAY_ADDRESS`: the Controller still joins `grpc-origin`, and
   changing the subnet recreates the network.
