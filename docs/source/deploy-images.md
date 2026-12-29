# Deploy prebuilt, digest-pinned images

This page is for operators of a `compose.dokploy.yaml` deployment, such as
Cerulean's Main and Release. It covers which images a deployment runs, where they
come from, how to pin them, registry access and local development builds.

A deployment host **never builds an image**. Building on the host that runs
production shares its Docker daemon with every other deployment there, and a
crash inside that daemon's builder stops all of them. CI builds every image
`compose.dokploy.yaml` needs on GitHub-hosted runners, publishes it to GHCR and
records its digest. The deployment pins each image by that digest, so a deploy
only pulls and recreates containers (#467).

## The images

| Variable | Image | Services | Built from |
| --- | --- | --- | --- |
| `NEST_CONTROLLER_IMAGE` | `ghcr.io/cerulean-works/nest-controller` | `controller`, `migrate` | `Dockerfile`, once per channel (`NEST_BUILD_CHANNEL` is baked in) |
| `NEST_POSTGRES_TLS_IMAGE` | `ghcr.io/cerulean-works/nest-postgres-tls` | `postgres-tls` (profile `local-db`) | `deploy/postgres-tls` on `postgres:17.12-bookworm` |
| `NEST_GRPC_GATEWAY_IMAGE` | `ghcr.io/cerulean-works/nest-grpc-gateway` | `grpc-gateway`, `grpc-certificate-publisher` (profile `public-grpc`) | `deploy/public-grpc` on `envoyproxy/envoy:v1.36.2` |
| `NEST_GRPC_CERTIFICATES_IMAGE` | `ghcr.io/cerulean-works/nest-grpc-certificates` | `grpc-certificates` (profile `public-grpc-acme`) | `deploy/public-grpc` on `goacme/lego:v4.25.2` |

`postgres` and `tailscale` run their upstream images unchanged
(`NEST_POSTGRES_IMAGE`, `NEST_TAILSCALE_IMAGE`); their defaults in
`compose.dokploy.yaml` are pinned by digest too, and an override must be a digest
reference. All images are `linux/amd64`. The list lives in
`scripts/deploy-images.py`; the [`Deploy images` workflow](#how-ci-publishes-them)
and the checks read it from there.

**Unset fails closed.** A variable you leave unset (or empty) falls back to
`nest-image-not-set.invalid/<image>@sha256:000…0`. The `.invalid` domain never
resolves and no image has that digest, so nothing on the host can answer to it:
not a stale `:local` build, not an image someone tagged by hand. Set all four
`NEST_*_IMAGE` lines CI recorded, whatever profiles the deployment enables: the
preflight checks every image the deploy file references, so no profile selector
(`*`, an unknown or a future one) can bring in an unchecked image.

**The image guard.** `compose.dokploy.yaml` starts a one-shot `image-guard`
service first, and every other service waits for it to exit successfully
(`depends_on: condition: service_completed_successfully`). Its own image is a
literal digest in `compose.dokploy.yaml` that no setting can change, so the image
under check never runs the check. It has no network, no capabilities and a
read-only filesystem, and refuses the deploy before any other container starts
if an image is not an
`image@sha256:<64 hex>` reference: `NEST_CONTROLLER_IMAGE` and
`NEST_TAILSCALE_IMAGE` always, the others when their profile is in
`COMPOSE_PROFILES` (an image set for a disabled profile must still be a digest).
Its log says which variable is wrong. Only `compose.build.yaml` switches it to
development mode.

**The guard keeps unreviewed images from running; it does not keep the running
revision up.** Compose replaces every container whose configuration changed in
its create phase, and only then, in its start phase, waits for `image-guard`. So
a refused value that pulls (a tag, for example) leaves the replaced services
stopped until a corrected deploy: it fails closed, with an outage. An unset
image fails at its pull, before any container is touched. What keeps the running
revision up is the [mandatory dry run](#preflight-before-every-save) before every
save, and the [guard-first deploy command](#required-dokploy-deploy-command).

## How CI publishes them

`.github/workflows/deploy-images.yml` (`Deploy images`) runs on GitHub-hosted
runners only:

- **A pull request that changes what an image is built from**, and every push to
  `dev`, renders `compose.dokploy.yaml` alone and with `compose.build.yaml`, and
  builds and smoke-tests every image, all in one job. It has a read-only token, no
  secrets, and publishes nothing. Every pull request checks that the deploy Compose
  files contain no `build:` key (`tests/test_deploy_images.py`).
- **A push to `main`** builds each image once as an OCI archive with an SBOM and
  provenance, on base images pinned to their current digests, smoke-tests that
  archive, and publishes exactly those bytes to GHCR. Each image gets the
  immutable tags `main-<commit>` and `release-<commit>`; for the Controller they
  are two builds (`NEST_BUILD_CHANNEL=main` and `release`), for the others one
  digest under both tags. Each digest gets a build provenance attestation. The
  run's summary, and its `deploy-images` artifact (`nest-images-main.env`,
  `nest-images-release.env`), hold the `NEST_*_IMAGE` lines to deploy.
- **A release tag** `v<version>`, started by the Release workflow
  (see [Releasing](releasing)), rebuilds nothing.
  It checks that the tagged commit is on `main`, resolves each image's
  `release-<commit>` digest, verifies its provenance (this workflow, on `main`),
  adds the tag `v<version>` to that digest and records the lines in its summary
  and the `deploy-images-v<version>` artifact.

`Deploy images` is one of the workflows the Release workflow requires on the
commit it publishes, so a release cannot be tagged without its images.

Tags are never moved: `scripts/publish-runtime-tag.sh` refuses to repoint an
existing tag to another digest. The deployment does not rely on that, though; it
pins the digest itself.

## Pin a deployment

**Set the required deploy command first.** The
[required Dokploy deploy command](#required-dokploy-deploy-command) is required
for Main and Release and must be set on the application before the first save
or deploy with this revision.

**Main** deploys the images of the merged `main` commit it runs: the `main` lines
of that commit's `Deploy images` run. Compose cannot see which checkout Dokploy
cloned, so nothing in the deploy file can tie the checkout to the images. Keep
the two together by procedure:

- **Turn Main's auto-deploy off.** A push to `main` would otherwise redeploy the
  new checkout with the previous commit's images.
- **One save per rollout.** After the commit's `Deploy images` run succeeds,
  point the application at that commit and paste that run's `main` lines in a
  single Environment save.
- **Preflight first.** The [mandatory dry run](#preflight-before-every-save)
  must pass on that checkout, the new lines and the commit's recorded set before
  you save.

**Release** deploys the digests approved at promotion: the `release` lines of the
approved candidate commit, which the release tag then promotes unchanged as
`v<version>`. See the Release-prep checklist in [Releasing](releasing).

Resolve and verify them from a workstation with registry read access, not on the
deployment host:

```bash
# Main: the merged main commit, against its run's deploy-images artifact
python3 scripts/deploy-images.py resolve main <commit> --verify --expect nest-images-main.env
# Release: the approved candidate commit, or its tag once published
python3 scripts/deploy-images.py resolve release <commit> --verify --expect nest-images-release.env
python3 scripts/deploy-images.py resolve release v<version> --verify --expect nest-images-release.env
```

`--verify --expect` is mandatory in a Main or Release rollout; the command
without them is for inspection only.

It reads each tag's digest from the registry with `skopeo` (required), and
refuses (`…: refused`, exit 1) an image whose `org.opencontainers.image.revision`
label is not that commit, or a Controller whose `works.cerulean.nest.channel`
label is not that channel. With `--verify` it checks each digest's provenance
with `gh attestation verify`, bound to this workflow on `refs/heads/main`, to the
commit (`--source-digest`) and to GitHub-hosted runners. With `--expect FILE` it
also refuses unless the digests equal a recorded `nest-images-<channel>.env`,
such as the one in the commit's `deploy-images` artifact or the release's
`deploy-images-v<version>` artifact. It prints the lines to paste:

```ini
NEST_CONTROLLER_IMAGE=ghcr.io/cerulean-works/nest-controller@sha256:<digest>
NEST_POSTGRES_TLS_IMAGE=ghcr.io/cerulean-works/nest-postgres-tls@sha256:<digest>
NEST_GRPC_GATEWAY_IMAGE=ghcr.io/cerulean-works/nest-grpc-gateway@sha256:<digest>
NEST_GRPC_CERTIFICATES_IMAGE=ghcr.io/cerulean-works/nest-grpc-certificates@sha256:<digest>
```

The values must be digest references. A tag, even `main-<commit>`, names whatever
the registry says at pull time; a digest names the content, and Docker refuses an
image whose content does not match it. The image guard refuses anything else at
deploy time, and the deployment doctor's `preflight` fails (`image_pinning`)
before it for every image the deploy file references, in any profile, that is
unset or not pinned by digest (a warning with `--allow-unpinned-images`, for development stacks only).

**Treat every save of Dokploy's Environment tab as a rollout.** Whether a save
starts a deploy by itself depends on the Dokploy version and setup (in Dokploy
v0.31.13's source it only stores the variables, which the next deploy uses), so
never leave a partial or unverified set saved: record the previous lines first
(they are the rollback), save the full verified set only when you would press
Deploy, and deploy. A deploy only pulls the pinned images and recreates the
containers whose configuration changed; nothing is built.

### Preflight before every save

The doctor's `preflight` is a mandatory dry run before every save or deploy of a
Main or Release application. Run it on the host, from the checkout the deploy
will use, with the new lines in `--env-file` and the record those lines came
from:

```bash
python3 scripts/nest-deploy-doctor.py preflight --project <appName> \
  --env-file .env --images nest-images-<channel>.env
```

It must exit 0. The image checks fail closed:

These checks cover every image the deploy file references, whatever profiles
`COMPOSE_PROFILES` enables (`*` included): the doctor does not reimplement
Compose's profile selection, so a service a profile leaves off must still name
the reviewed image.

- `env_file_syntax`: every line of `--env-file` is `KEY=VALUE`, with no space
  on either side of `=`, the value unquoted or in one pair of quotes closed on
  that line (no `\'` or `\"` escape inside them, which Compose reads as leaving
  the quote open). Compose also reads other forms
  (`KEY: VALUE`, `export`, multi-line values); the doctor does not, so a line in
  any of them fails, by its number, rather than being read differently from
  Compose.
- `compose_config`: preflight runs `docker compose --env-file <file> config`
  on the `compose.dokploy.yaml` next to `--env-file`, every profile enabled, and
  compares each image setting and `NEST_DEPLOY_CHANNEL` as Compose renders them
  with what the doctor read, and every service the file lists with the image
  the doctor expects for it. Compose runs without the shell's `NEST_*` and
  `COMPOSE_*` variables, which it would otherwise prefer to the file. Any
  difference, a service missing or added, or unreadable output fails, so a line Compose reads
  differently from the doctor cannot pass. Run preflight where Docker Compose is
  installed (the deploy host): Compose missing, or `config` failing, fails too.
- `compose_version`: Docker Compose on the host is v2.26 or newer, which
  `compose.dokploy.yaml` needs.
- `image_source`: the image checks read every `NEST_*_IMAGE` from `--env-file`
  alone, since Dokploy deploys that file, not the shell that runs preflight. A
  shell variable that sets one differently, empty, or where the file has no line
  fails; unset it. So does a `$` in any image setting, even an optional upstream
  one: an image line is a literal `image@sha256:<digest>`. (`NEST_DEPLOY_CHANNEL` is read the same way, under
  `image_revision`.)
- `image_pinning`: every Nest image, and any `postgres` or `tailscale` override,
  is an `image@sha256` reference. Third-party images get only this check.
- `image_revision`: every Nest image (the Controller, which
  `migrate` runs too, `postgres-tls`, the gateway and its publisher, the ACME
  client) has an `org.opencontainers.image.revision` label that is the checkout's
  commit, or a commit with the same tree (Release's merge of the candidate), and
  a `works.cerulean.nest.channel` label that names the channel the deployment
  declares in `NEST_DEPLOY_CHANNEL` (`main` or `release`, in its Environment): a
  main-channel Controller on Release, or a release one on Main, is refused. The
  channel is read from `--env-file` alone, since that is what Dokploy deploys: a
  shell `NEST_DEPLOY_CHANNEL` that disagrees with the file fails, and never stands
  in for a missing line. An optional `--channel` must agree with it. Missing
  evidence fails: no `--env-file`, no, an unknown or a `$`-interpolated
  `NEST_DEPLOY_CHANNEL` line, a directory
  that is not a Git checkout, labels that cannot be read, no revision or channel
  label, or a commit the checkout lacks.
- `image_bundle`: every `NEST_*_IMAGE` equals its line in `--images`, the
  record that `resolve --verify --expect` checked. No record fails.

`--allow-unpinned-images` turns these five into warnings, for development stacks
only; never use it for Main or Release. It does not lower the Compose version: only
a version that cannot be read becomes a warning, and v2.26 stays the minimum.
Preflight cannot see a save Dokploy has not made yet, so run it on exactly the lines
you are about to save.

### Required Dokploy deploy command

Dokploy's default compose command is a single `up`. The guard-first command is
required for Main and Release. In a test with three images pinned and the
Controller left on an old local tag, the default command replaced and stopped
all seven services, PostgreSQL included. With the guard-first command nothing
was touched. Set the application's custom compose command (Advanced, **Command**)
so that the guard runs alone first and a refusal stops nothing:

```text
compose -p <appName> -f compose.dokploy.yaml --env-file .env run --rm --no-deps image-guard && docker compose -p <appName> -f compose.dokploy.yaml --env-file .env up -d --remove-orphans
```

Dokploy prefixes `docker` and allows only `&&`-chained `docker compose` commands.
`<appName>` is the application's Dokploy app name, the Compose project. The first
command only starts the guard; if it refuses, `&&` skips the `up` and every
running container stays as it was (`tests/smoke_deploy_images.sh` checks this
command shape). Dokploy runs the first command with a cleared environment and the
second with its own, so keep `NEST_*` variables out of the Dokploy server's
environment. Applying the command is an operator action; check the deploy log
for the guard's line before the `up`.

With `public-grpc`, the guard also refuses a `NEST_GRPC_ORIGIN_IP_RANGE` that is
malformed, outside the subnet or includes the gateway's address. **Known limit:**
with Dokploy's default command such a wrong range is noticed only after Compose has
stopped the services to recreate the network, which is an outage. Only a missing
range is refused before anything stops with either command
([Keep the gateway's address free](deployment-recovery#keep-the-gateways-address-free)).

**Never enable "fresh volumes"** on these applications: Dokploy then runs
`docker compose down --volumes` before the deploy, which deletes the database,
the Tailscale state and the certificates.

**Roll back the checkout and the digests together.** A rollback points the
application back at the previous compose revision *and* pastes the previous
lines in the same save; the images and the deploy file of one commit belong
together, and [preflight](#preflight-before-every-save) must pass for the pair,
with the previous commit's record, before you save. The schema a newer Controller migrated stays migrated: check the schema
compatibility first, and a rollback across a migration needs the backup and
restore steps in [Releasing](releasing) and [Database](database).

**After every deploy (required):** run `preflight` again (with `--images`) and, with the `public-grpc`
profile, `gateway-runtime`, which must pass `edge_proxy_runtime` (the peer Envoy
admits is Traefik's current address; see
[Follow the edge proxy](public-grpc-gateway#follow-the-edge-proxy)). Main and
Release follow the edge proxy by name by default; a pinned
`NEST_GRPC_EDGE_PROXY` is the rollback.

### Scheduled cleanup on the host

> [!WARNING]
> Dokploy has a daily cleanup. When it is enabled, it deletes every image and
> every volume that no container uses. It can remove images pulled ahead of a
> rollout, the previous images needed for a rollback, and the data volumes of a
> stack whose containers were removed.

- **Check every image before stopping anything.** Right before stopping
  anything, check that every image of the rollout and of the rollback is present
  on the host. This read-only loop prints `present` or `MISSING` for every image
  the deploy file runs, PostgreSQL, Tailscale and the guard included. Run it with
  the rollout's `.env`, and in the previous checkout with the previous one:

  ```bash
  for ref in $(docker compose -f compose.dokploy.yaml --env-file .env config --images | sort -u); do
    if docker image inspect "$ref" >/dev/null 2>&1; then
      echo "present $ref"
    else
      echo "MISSING $ref"
    fi
  done
  ```

- **Keep the previous images in an archive outside Docker, with a checksum.**
  `docker save` them to a file, record the checksum with `sha256sum`, and check
  it with `sha256sum --check` before `docker load`:

  ```bash
  # Before the rollout: archive the previous images and record the checksum.
  docker save -o nest-previous-images.tar <image@sha256 reference> ...
  sha256sum nest-previous-images.tar > nest-previous-images.tar.sha256
  # Before a rollback: check the archive, then load it.
  sha256sum --check nest-previous-images.tar.sha256
  docker load -i nest-previous-images.tar
  ```

  An image loaded from an archive may not carry its registry digest reference,
  so after loading, check that `docker image inspect <image@sha256 reference>`
  finds it. If it does not, pull the image from the registry again.

- **Stay away from the cleanup time.** Do not roll out close to the scheduled
  cleanup time.

- **Keep the stack's containers while its volumes are still needed.** Never
  remove them (`docker compose down`, or deleting them) while its volumes are
  still needed: with no container left, the next cleanup can delete the database
  volume. Stopped containers still count as using their volumes.

## Registry access

**Prefer public packages.** The images hold only this public repository's files
(the installed package, worker bundle, entrypoint and gateway scripts) on public
base images. Nothing secret is baked in: the build context of the Controller
excludes everything but its sources (`.dockerignore`), no credential is a build
argument, and CI fails if an image's configuration has a credential-like
variable. Every credential reaches the containers at run time from the
Environment tab.

GHCR creates a package **private** on its first push. Making each of the four
packages public is an organization owner's decision, made once in the package
settings; the workflow reports each package's visibility in its summary and never
changes it.

**If a package stays private**, give the deployment host a pull credential that is
read-only and limited to packages: a token whose only scope is `read:packages`,
owned by a dedicated account with read access to these packages and nothing
else. Enter it in Dokploy's registry settings for `ghcr.io`, or log the host's
Docker in once with it. Never put it in the repository, the Environment tab of an
application, a Compose file or a log. Rotate it like any other credential.

## Build locally

`compose.build.yaml` adds the builds back for development and tests:

```bash
docker compose -f compose.dokploy.yaml -f compose.build.yaml up -d --build
```

It builds every image from the checkout under its variable's tag (the `:local`
defaults unless you set others), with the same build arguments and base image
defaults as CI. Docker cannot tag a build with a digest, so leave the
`NEST_*_IMAGE` variables unset or set tags. Never use the override on a
deployment host. `docker compose build` with only `compose.dokploy.yaml` builds
nothing.

The other Compose files ([Docker Compose](docker-compose),
[Share a Controller over Tailscale](tailscale-shared)) still build the Controller
from the checkout; they are not deploy files for a shared production host.

## Checks

- `scripts/deploy-images.py check` (in `tests/test_deploy_images.py`): no deploy Compose file has a `build:` key, a build
  pull policy, an `extends:` or an `include:` (or any unknown top-level key); each
  published service reads its image from its variable with the fail-closed
  default; `postgres` and `tailscale` default to digests; the `image-guard`
  service exists, runs on a literal digest with no variable, checks every image
  variable, and every service depends on it; and `compose.build.yaml` builds
  exactly the published services and changes nothing of the guard but its
  environment.
- `scripts/deploy-images.py check-rendered --require-digests` (in the workflow):
  `docker compose config` of every profile, with sample digests, builds nothing
  and names only digest references.
- `tests/smoke_deploy_images.sh` (by hand; CI does not run it): on a host with no image cache, a deploy of
  `compose.dokploy.yaml` from a local registry only pulls; a tag pushed over with
  other content after the deploy does not change what a redeploy runs; an unset or
  empty variable fails at the pull and runs nothing, even with a stale `:local`
  image on the host; the development override still builds and starts the
  services; the image guard refuses a tag before anything starts and passes
  digests; a doctored `NEST_TAILSCALE_IMAGE` tag whose shell passes anything does
  not run the check; and a refused redeploy over a running stack keeps the running
  container with the guard-first command, while a plain `up` runs nothing
  unpinned.
- `tests/smoke_deploy_hardening.sh` (by hand; CI does not run it. Run it with Compose
  v2.26.0 and v5.8.1 before changing the origin network or the deploy command): over a running stack of `main` before #494 and of v0.1.0b1, with stand-in
  containers and a TCP relay for the gateway, a missing or wrong range touches nothing,
  a range or subnet change and a rollback keep the gateway's address, the traffic and
  PostgreSQL's data, and `secrets-runtime` tells a rotated secret from a stale one.

Not checked here: a live deploy on Dokploy. Before switching an existing
deployment, confirm on its host that the deploy log shows pulls and no build, that
`image-guard` exited 0, that `docker inspect` of each container names the pinned
digest, and that the deployment doctor's `preflight` and `gateway-runtime`
(`edge_proxy_runtime`) pass.
