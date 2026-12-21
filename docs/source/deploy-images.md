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
not a stale `:local` build, not an image someone tagged by hand. Set only the
variables for the profiles you enable.

**The image guard.** `compose.dokploy.yaml` starts a one-shot `image-guard`
service first, and every other service waits for it to exit successfully
(`depends_on: condition: service_completed_successfully`). It runs on the pinned
Tailscale image with no network, no capabilities and a read-only filesystem, and
refuses the deploy before any other container starts if an image is not an
`image@sha256:<64 hex>` reference: `NEST_CONTROLLER_IMAGE` and
`NEST_TAILSCALE_IMAGE` always, the others when their profile is in
`COMPOSE_PROFILES` (an image set for a disabled profile must still be a digest).
Its log says which variable is wrong. Only `compose.build.yaml` switches it to
development mode.

## How CI publishes them

`.github/workflows/deploy-images.yml` (`Deploy images`) runs on GitHub-hosted
runners only:

- **Every pull request** checks that the deploy Compose files contain no `build:`
  key (`scripts/deploy-images.py check`), renders `compose.dokploy.yaml` alone and
  with `compose.build.yaml`, and builds and smoke-tests every image. It has a
  read-only token, no secrets, and publishes nothing.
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

**Main** deploys the images of the merged `main` commit it runs: the `main` lines
of that commit's `Deploy images` run. Compose cannot see which checkout Dokploy
cloned, so nothing in the deploy file can tie the checkout to the images. Keep
the two together by procedure:

- **Turn Main's auto-deploy off.** A push to `main` would otherwise redeploy the
  new checkout with the previous commit's images.
- **One save per rollout.** After the commit's `Deploy images` run succeeds,
  point the application at that commit and paste that run's `main` lines in a
  single Environment save.
- **Preflight first.** Before saving, run the doctor's `preflight` against that
  checkout and the new lines. `image_revision` fails when the Controller image
  was built from another tree than the checkout next to `--env-file`, so a
  mismatch is caught before the deploy, and before `migrate` runs.

**Release** deploys the digests approved at promotion: the `release` lines of the
approved candidate commit, which the release tag then promotes unchanged as
`v<version>`. See the Release-prep checklist in [Releasing](releasing).

Resolve and verify them from a workstation with registry read access, not on the
deployment host:

```bash
# Main: the merged main commit
python3 scripts/deploy-images.py resolve main <commit> --verify
# Release: the approved candidate commit, or its tag once published
python3 scripts/deploy-images.py resolve release <commit> --verify
python3 scripts/deploy-images.py resolve release v<version> --verify
```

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
before it for every image of an enabled profile that is unset or not pinned by
digest (a warning with `--allow-unpinned-images`, for development stacks only).

**Saving Dokploy's Environment tab redeploys the application**, even with
auto-deploy off. Pasting new lines and saving *is* the rollout: record the
previous lines first (they are the rollback), and save only when you would press
Deploy. Each save then only pulls the pinned images and recreates the containers
whose configuration changed; nothing is built.

**Roll back the checkout and the digests together.** A rollback points the
application back at the previous compose revision *and* pastes the previous
lines in the same save; the images and the deploy file of one commit belong
together, and `preflight` (`image_revision`) must pass for the pair before you
save. The schema a newer Controller migrated stays migrated: check the schema
compatibility first, and a rollback across a migration needs the backup and
restore steps in [Releasing](releasing) and [Database](database).

**After every deploy (required):** run `preflight` and, with the `public-grpc`
profile, `gateway-runtime`, which must pass `edge_proxy_runtime` (the peer Envoy
admits is Traefik's current address; see
[Follow the edge proxy](public-grpc-gateway#follow-the-edge-proxy)). Main and
Release follow the edge proxy by name by default; a pinned
`NEST_GRPC_EDGE_PROXY` is the rollback.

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

- `scripts/deploy-images.py check` (in the `Deploy images` workflow and
  `tests/test_deploy_images.py`): no deploy Compose file has a `build:` key, a build
  pull policy, an `extends:` or an `include:` (or any unknown top-level key); each
  published service reads its image from its variable with the fail-closed
  default; `postgres` and `tailscale` default to digests; the `image-guard`
  service exists, checks every image variable, and every service depends on it;
  and `compose.build.yaml` builds exactly the published services.
- `scripts/deploy-images.py check-rendered --require-digests` (in the workflow):
  `docker compose config` of every profile, with sample digests, builds nothing
  and names only digest references.
- `tests/smoke_deploy_images.sh` (the `Deploy images` workflow's smoke job): on a host with no image cache, a deploy of
  `compose.dokploy.yaml` from a local registry only pulls; a tag pushed over with
  other content after the deploy does not change what a redeploy runs; an unset or
  empty variable fails at the pull and runs nothing, even with a stale `:local`
  image on the host; the development override still builds and starts the
  services; and the image guard refuses a tag before anything starts and passes
  digests.

Not checked here: a live deploy on Dokploy. Before switching an existing
deployment, confirm on its host that the deploy log shows pulls and no build, that
`image-guard` exited 0, that `docker inspect` of each container names the pinned
digest, and that the deployment doctor's `preflight` and `gateway-runtime`
(`edge_proxy_runtime`) pass.
