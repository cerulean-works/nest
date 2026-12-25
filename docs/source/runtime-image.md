# Build and roll out the HPC runtime image

This page is for hosts who operate a Nest Controller. It covers the Apptainer
(or SingularityCE; see
[Container program](configuration#container-program-apptainer-or-singularityce))
image at `images/uv-python314.sif` in the [HPC work directory](deploy#hpc-work-directory):
what it contains, where CI publishes it, how to build and verify it, and how to
replace it safely.

## What the image contains

Every Slurm job runs in this image. `scripts/environment-smoke.sbatch` uses it to
run `uv sync --frozen --no-dev --no-install-project` for a user's `uv.lock`, and
`scripts/worker.sbatch` uses it to run the deployed Nest runtime with `uv run`.

The image is the `hpc-runtime` target of the repository's `Dockerfile`, next to
the Controller image and built from the same base and uv:

| Component | Source | Why |
| --- | --- | --- |
| Python 3.14 | `python:3.14-slim-bookworm` | Interpreter for Nest and user environments |
| uv 0.13.1 | `ghcr.io/astral-sh/uv:0.13.1` | Builds and runs the frozen environments |
| Git | Debian `git` | uv clones Git dependencies with the `git` executable |
| CA certificates | Debian `ca-certificates` | Git verifies HTTPS servers |
| OpenSSH client | Debian `openssh-client` | `ssh://` Git URLs |
| InfiniBand verbs | Debian `rdma-core`, `libibverbs1`, `ibverbs-providers`, `librdmacm1` | NCCL and MPI in [distributed calls](multinode) use the HCAs Apptainer binds from `/dev/infiniband`; without them NCCL falls back to TCP |
| C compiler | Debian `gcc`, `libc6-dev` | Triton builds a small CPython extension with `cc` the first time a process runs a `torch.compile` or Triton kernel (FlashAttention 3 and 4 included); uv also needs it to build a source distribution that has no wheel |

An image without the verbs libraries still runs distributed calls, over TCP
sockets. On NCHC Nano4 (Apptainer 1.4.3, unprivileged, the SIF mounted with
`squashfuse_ll` and `fuse-overlayfs` rather than unpacked), `/dev/infiniband` is
visible in the container, but an older image had no `libibverbs.so.1` or
`/etc/libibverbs.d`, so it could not use the HCAs. Verify a new image with `apptainer exec --nv <sif> ibv_devinfo -l` on an allocated node, which
should list the node's `mlx5_*` devices.

An image without Git can install PyPI-only lockfiles but fails on a cold cache as
soon as `uv.lock` pins a Git source other than Nest, such as
`six @ git+https://github.com/benjaminp/six@<commit>`. uv then reports
`Git executable not found`. The build script detects this case before
running uv; see [Diagnostics](#diagnostics).

An image without a C compiler runs ordinary PyTorch code, but a call that reaches
Triton's compiler fails inside the worker with `Failed to find C compiler. Please
specify via CC environment variable`, and an environment whose `uv.lock` needs a
package built from source fails its build. Images built from the `hpc-runtime`
target since `gcc` was added carry `cc`; an older SIF keeps failing until the
operator rolls out a new one (see [Roll out](#roll-out-without-disrupting-jobs)).

## Published images

The `HPC runtime image` workflow (`.github/workflows/hpc-runtime-image.yml`) builds
the `hpc-runtime` target for `linux/amd64` once per run, smoke-tests that exact
image, and records its build manifest. What it does depends on the event:

| Event | Builds and tests | Publishes | Credentials |
| --- | --- | --- | --- |
| Pull request, including forks | Yes | No | Read-only `contents` token, no secrets |
| Manual run (`workflow_dispatch`) | Yes | No | Read-only `contents` token, no secrets |
| Push to `main` (a merged, reviewed change) | Yes | `sha-<commit>` and `main` | `packages: write`, `id-token: write` and `attestations: write`, only in the publish job, which runs no build |
| Push of a `v*` tag | No | `<tag>`, pointing at the digest `main` already published for that commit | `packages: write`, only in the promote job |

Images are published to `ghcr.io/cerulean-works/nest-hpc-runtime`:

- **`sha-<40-character commit>`** is immutable: once pushed it is never repointed.
  A rerun that finds it at the same digest does nothing; one that finds a different
  digest fails, because a rebuild of the same commit is not bit-identical.
- **`v<version>`** is immutable and never rebuilt. The promote job checks that the
  tagged commit is on `main`, that its `sha-` tag exists, and that the digest has
  provenance from this workflow on `refs/heads/main`, then adds the tag.
- **`main`** is a convenience tag. It moves only to a digest that already has a
  `sha-` tag, and only when the run's commit is still the tip of `main`.

Deploy by digest (`@sha256:…`), not by tag. A tag tells you where to look; the
digest is what you verify, pull and record.

The first publishing push to `main` creates the package. A
package created by a workflow is private unless the organization's settings say
otherwise, and its visibility, linked repository and access are organization
decisions that CI never changes. The publish job reports the package's actual
visibility and linked repository in its run summary. Until an organization owner
has reviewed that, treat the namespace and visibility as unverified.

### What a run records

The build job writes `hpc-runtime.manifest.json` (artifact `hpc-runtime-manifest`,
kept 30 days) and the same fields to the run summary. It is produced by
`scripts/runtime_image_manifest.py` from the tested OCI archive:

| Field | Meaning |
| --- | --- |
| `digest` | The OCI image index digest that is published and pulled |
| `platform`, `platform_manifest` | `linux/amd64` and its per-platform manifest digest |
| `source.commit`, `source.run` | The commit (also the `org.opencontainers.image.revision` label) and the workflow run |
| `base_images` | The digests `python:3.14-slim-bookworm` and `ghcr.io/astral-sh/uv:0.13.1` were pinned to for this build |
| `tools`, `debian_packages` | Python, uv, Git, OpenSSH and C compiler versions and the Debian package versions, read from inside the image |
| `compatibility` | The Nest version and the SHA-256 of `Dockerfile`, `worker.sbatch`, `environment-smoke.sbatch` and `apptainer-smoke.sbatch` at that commit |
| `attestations` | Whether the image carries an SBOM (SPDX) and SLSA provenance; the build fails without both |

The image is tested with, and compatible with, the Controller and the batch
scripts from the same commit. A later Controller is compatible as long as
`Dockerfile`, `worker.sbatch` and `environment-smoke.sbatch` keep the same
requirements; compare `compatibility.files_sha256` when in doubt, and use the
image from the commit you deploy when they differ.

On `main`, the OCI archive itself is also kept for 30 days as the
`hpc-runtime-oci` artifact of the run, for the
[archive alternative](#pull-from-an-approved-archive).

### Verify a published image

Before deploying a digest, check where it came from. With the GitHub CLI and
access to the package:

```bash
digest=sha256:<digest from the run summary or manifest>
gh attestation verify oci://ghcr.io/cerulean-works/nest-hpc-runtime@$digest \
  --repo cerulean-works/nest \
  --signer-workflow cerulean-works/nest/.github/workflows/hpc-runtime-image.yml \
  --source-ref refs/heads/main
docker buildx imagetools inspect ghcr.io/cerulean-works/nest-hpc-runtime@$digest \
  --format '{{json .Provenance}}' > provenance.json
docker buildx imagetools inspect ghcr.io/cerulean-works/nest-hpc-runtime@$digest \
  --format '{{json .SBOM}}' > sbom.json
```

The release and provenance policy is:

1. Deploy only digests that `gh attestation verify` accepts with the signer
   workflow above and `--source-ref refs/heads/main`. Pull request builds are
   never published, so a digest without that provenance did not come from here.
2. The digest's `org.opencontainers.image.revision` label, the `sha-` tag and the
   manifest's `source.commit` must name the same commit, and that commit must be
   the Controller commit you deploy or one whose `compatibility` hashes match it.
3. A release tag must resolve to the same digest as `sha-<its commit>`. If it does
   not, stop and report it; do not deploy either.
4. Never deploy by `main` alone. Resolve it to a digest, verify the digest, and
   record the digest.
5. Published tags are never deleted or overwritten by CI. Removing a bad image
   is a deliberate, reviewed action by a package administrator.

### Pull by digest on the login node

Where site policy allows the login node to reach `ghcr.io`, Apptainer can build a
SIF directly from the registry image, without Docker, root or `--fakeroot`.
Build it into a temporary directory and move only the finished file into place:

```bash
cd <workdir>/images
digest=sha256:<verified digest>
tmp=$(mktemp -d "${TMPDIR:-/tmp}/nest-runtime.XXXXXX")
APPTAINER_CACHEDIR="$tmp/cache" APPTAINER_TMPDIR="$tmp" \
  apptainer pull "$tmp/uv-python314.sif" \
  "docker://ghcr.io/cerulean-works/nest-hpc-runtime@$digest"
mv "$tmp/uv-python314.sif" uv-python314.sif.new
rm -rf "$tmp"
sha256sum uv-python314.sif.new
```

The node-local temporary directory avoids file systems that cannot hold
Apptainer's build files, and a private cache keeps the pull from reusing or
leaving layers in a shared one. Then [verify](#verify-the-new-image-before-rollout)
and [roll out](#roll-out-without-disrupting-jobs) `uv-python314.sif.new` as for a
locally built image.

If the package is private, the pull needs a read-only registry credential
(`apptainer registry login docker://ghcr.io` with a token limited to
`read:packages`). Keep it in the operator's own Apptainer configuration, never in
the work directory, a batch script, a Project or a log. If a credential on the
login node is not acceptable, use an archive instead.

### Pull from an approved archive

Where the login node cannot or may not reach `ghcr.io`, transfer an archive.
On a workstation with skopeo:

```bash
digest=sha256:<verified digest>
skopeo copy --override-os linux --override-arch amd64 \
  "docker://ghcr.io/cerulean-works/nest-hpc-runtime@$digest" \
  docker-archive:nest-hpc-runtime.docker.tar:nest-hpc-runtime:candidate
sha256sum nest-hpc-runtime.docker.tar
scp nest-hpc-runtime.docker.tar <login-node>:<workdir>/images/
```

On the login node, convert it as for a [locally built image](#build-the-image):
`apptainer build uv-python314.sif.new docker-archive://nest-hpc-runtime.docker.tar`.
Record the archive's SHA-256 next to the digest so the transfer can be checked.
The run's `hpc-runtime-oci` artifact is an alternative source of the same image;
check that `tar -xOf hpc-runtime.oci.tar index.json` names the verified digest.
Use whichever transfer path the site has approved.

### Record the deployment

The OCI digest and the SIF's SHA-256 are different values and identify
different things: the digest names the registry image; the SIF's SHA-256 names
the converted file on the cluster and is the image half of every environment's
runtime ID. Converting the same digest twice can yield different SIF hashes.
Record both:

| Field | Example source |
| --- | --- |
| OCI digest | Run summary, `hpc-runtime.manifest.json` `digest` |
| Source commit | Manifest `source.commit`, image label |
| Provenance check | Output of `gh attestation verify` |
| Archive SHA-256 (if used) | `sha256sum` of the transferred archive |
| SIF SHA-256 | `sha256sum images/uv-python314.sif.new`, and the `apptainer-smoke.sbatch` output |
| Compute-node smoke | Job ID and result of `apptainer-smoke.sbatch` |
| Activated / previous | Date of the rename, SHA-256 of `uv-python314.sif.previous` |

No published image has been validated on real compute nodes yet, and the
package's visibility has not been reviewed. CI exercises the image in Docker only.

## Build the image

On a workstation or CI host with Docker, from a clean checkout of the commit you
intend to deploy:

```bash
bash scripts/build-runtime-image.sh build/uv-python314.sif
```

The script builds `docker build --target hpc-runtime`, prints and checks the
Python, uv, Git and SSH versions inside the image, saves a Docker archive, and
writes `build/uv-python314.manifest` with the commit, image ID, base image
digest, versions, and archive checksum. Set `NEST_RUNTIME_PLATFORM` if the
compute nodes are not `linux/amd64`.

If Apptainer is installed on the build host, the script also writes the SIF and
its SHA-256. Otherwise, copy the archive to the login node and convert it there.
Converting an archive needs neither root nor `--fakeroot`:

```bash
scp build/uv-python314.docker.tar <login-node>:<workdir>/images/
ssh <login-node>
cd <workdir>/images
apptainer build uv-python314.sif.new docker-archive://uv-python314.docker.tar
sha256sum uv-python314.sif.new
```

Keep the manifest and the SIF's SHA-256 with your deployment notes. The SHA-256 is
the image half of every environment's runtime ID, so it identifies which image
built which cached environment.

## Verify the new image before rollout

Build the SIF under a temporary name, such as `uv-python314.sif.new`, and verify it
before it replaces the deployed image. On the login node:

```bash
apptainer exec --cleanenv images/uv-python314.sif.new git --version
apptainer exec --cleanenv images/uv-python314.sif.new uv --version
apptainer exec --cleanenv images/uv-python314.sif.new python --version
apptainer exec --cleanenv images/uv-python314.sif.new cc --version
```

Then check it on a compute node, where jobs actually run. Copy
`scripts/apptainer-smoke.sbatch` from the commit you built to the work directory
(it is an operator check, not part of the [worker bundle](deploy#worker-bundle)),
and adjust its partition and account lines for your cluster:

```bash
sbatch apptainer-smoke.sbatch "$PWD" "$PWD/images/uv-python314.sif.new"
```

On a Platform whose `CONTAINER_EXECUTABLE` is not `apptainer`, pass it as the third
argument, so the check starts containers the way the Platform's jobs do (for
SingularityCE, `singularity exec --no-oci` with the same options):

```bash
sbatch apptainer-smoke.sbatch "$PWD" "$PWD/images/uv-python314.sif.new" singularity
```

The same SIF runs under either program. On a login node with only SingularityCE,
use `singularity exec --no-oci --cleanenv ...` and `singularity build` in place of
the `apptainer` commands on this page.

The worker bundle's Python must match the image's: a bundle built for Python 3.14
runs only on an image whose interpreter is `python3.14`.

The job prints the image's SHA-256 and checks Python, uv, Git, the SSH client,
the CA bundle and the C compiler, which must build and import a CPython extension
module the way Triton does. To test a Git dependency end to end, stage a project that pins one,
such as `tests/fixtures/git-dependency`, and call a function defined in it after the
rollout below. Its build log, `env-<job>.out` in the work directory, should show
`+ six==1.17.0 (from git+https://github.com/benjaminp/six@...)`.

## Roll out without disrupting jobs

The Controller and the batch scripts identify a cached environment by the SHA-256
of `images/uv-python314.sif` and the host architecture. Replacing the image
therefore never reuses an environment built by the old image: each project's
next call rebuilds its environment under a new runtime directory, and the old
runtime directories are left in place.

1. Drain Nest jobs. Wait until the Nest account has no queued or running
   `nest-worker` or `nest-env-test` jobs (`squeue --me`), or announce a short
   window. A worker that was submitted against the old runtime but starts after
   the swap computes the new runtime ID, finds no ready environment, and fails
   with `Environment is not ready`; its caller can retry.
2. Keep the current image for rollback, then swap the new one in with a rename on
   the same file system. Never copy over the deployed file in place; a rename
   is atomic for new jobs and leaves running containers on the old file.

   ```bash
   cd <workdir>/images
   cp -p uv-python314.sif uv-python314.sif.previous
   mv uv-python314.sif.new uv-python314.sif
   sha256sum uv-python314.sif
   ```

3. Run a call with [project dependencies](project-dependencies) from a trusted client. The first call for each
   project is a cache miss and takes longer while its environment rebuilds.
4. To roll back, rename `uv-python314.sif.previous` back to `uv-python314.sif`.
   The old runtime directories are still ready, so calls hit their caches again.

Old runtime directories under `environments/*/runtimes/` are not removed
automatically. Delete them only when no job uses them.

## Git dependencies: supported scope

The frozen build installs **public** Git dependencies over HTTPS that compute
nodes can reach, exactly as pinned in `uv.lock`. The user's project, the host, and
the cluster need no changes, root access, or runtime package installation.

Each build runs Git with no operator credentials:

- `HOME` is an empty per-build directory, removed after the build, so `~/.netrc`,
  `~/.gitconfig`, `~/.git-credentials` and uv's credential store are not read.
  uv keeps its cache and Python installations in the deployment's own `cache/`
  and `home/` directories under the HPC work directory, never in the host home
  directory, which containers do not see (see
  [Container isolation](deploy#container-isolation)).
- Git ignores system and global configuration and never prompts
  (`GIT_TERMINAL_PROMPT=0`).
- SSH reads no `ssh_config` and offers no keys, agent, host-based or Kerberos
  authentication. `StrictHostKeyChecking=yes` and `BatchMode=yes` stay set.
- `apptainer exec --cleanenv` (or `singularity exec --no-oci --cleanenv`) already
  drops the job's environment, so variables
  such as `GIT_SSL_NO_VERIFY` cannot disable TLS verification.

The Controller's SSH key stays on the Controller. Managed SSH profiles always set
`ForwardAgent=no`; with a file-based SSH configuration, keep `ForwardAgent` unset
or `no` for the login node. Even a forwarded agent would not reach a build, as the
build unsets `SSH_AUTH_SOCK` and uses `IdentityAgent=none`.

These limits are deliberate. Two related needs are separate concerns and are not
bypassed:

- **Private Git repositories.** They need a credential the user, not the
  operator, controls, for example a read-only deploy token scoped to one
  repository. Nest has no mechanism yet to deliver such a credential to a build.
  A private dependency fails with `could not read Username` or
  `Permission denied (publickey)`, and the build log says that builds use no
  operator credentials.
- **Restricted compute-node networks.** Some clusters block outbound access from
  compute nodes or require a proxy. `--cleanenv` drops proxy variables from the
  job, so such a cluster needs an approved network path, an image-defined proxy,
  or a mirror, agreed with the cluster administrators. Builds then fail with a
  connection or name resolution error.

## Diagnostics

The build log `env-<job>.out` is in the HPC work directory. The Controller reports
`Environment build <job> failed: FAILED` to the caller, followed by the last lines
of that log (at most 40), and the runtime is never marked ready after a failed
build. A partial `.venv` is removed. The log belongs to the Controller's HPC
account, so the excerpt hides the work directory (shown as `<workdir>`), home
directories (`/home/<user>`), the Slurm accounts and the HPC user (`<hidden>`), and
masks URL credentials, GitHub tokens, `Authorization` header values, credential
query parameters (`?token=`, `api_key=`, …) and the secrets the Controller knows
of. A log path that is a symbolic link, FIFO or directory is never read. The
excerpt is kept with the build: `nest execution status`, `GetExecution`
(`EnvironmentBuild.log_tail`) and the Console show it (the Console in colour: the
stored excerpt keeps ANSI colour sequences, which the SDK, the CLI and gRPC status
details strip), with the build's failure
reason, to whoever may read the run's output; others see the build's state. The attempt itself records no Slurm job for a failed build; the
build job's ID stays with the build.

| Message | Cause | Fix |
| --- | --- | --- |
| `uv.lock pins Git dependencies, but … has no git executable` | The deployed SIF predates the `hpc-runtime` target | Build and roll out the image as above |
| `uv sync failed with exit status N` followed by a Git hint | uv could not fetch a Git dependency: no route, DNS, TLS, or a private repository | Check the error above the hint, then the [supported scope](#git-dependencies-supported-scope) |
| `uv sync failed with exit status N` with no Git hint | Resolution or download from a package index failed | Read uv's error above it |
| `Failed to build <package>` and `error: command 'cc' failed` (or `gcc`) above `uv sync failed` | A package in `uv.lock` has no wheel for this platform and the SIF predates the C compiler | Roll out an image built from the current `hpc-runtime` target |
| `Failed to find C compiler` in a call's traceback (Triton, `torch.compile`) | The SIF predates the C compiler | Roll out an image built from the current `hpc-runtime` target |

uv and Git output is filtered before it reaches the log: credentials embedded in
URLs (`https://user:secret@host`) and GitHub tokens are replaced with `***`.

### Publication and pull failures

| Message | Cause | Fix |
| --- | --- | --- |
| `no linux/amd64 image (found: …)` | The archive was built for another platform | Build with `--platform linux/amd64`, matching the compute nodes |
| `label org.opencontainers.image.revision is …, expected …` | The image was not built from the run's commit | Rebuild from a clean checkout; never publish it |
| `no sbom or provenance attestation` | The builder could not attach attestations (for example the plain `docker` driver without the containerd image store) | Use a `docker-container` Buildx builder, as the workflow does |
| `tool check failed (exit …)` | Python, uv, Git, OpenSSH or the CA bundle is missing in the image | Fix the `hpc-runtime` target; the smoke test shows which tool |
| `Archive digest … differs from the build's …` | The archive on disk is not the one Buildx produced | Rerun the job; do not publish the archive |
| `immutable tag … already resolves to …` | A `sha-` or release tag already points at another digest, usually from a rebuild of the same commit | Leave the published tag; if it must change, a package administrator removes it after review |
| `is …, expected the reviewed digest …` | The image being tagged is not the tested or verified one | Stop; find which run produced each digest |
| `could not inspect …` with `denied` or `unauthorized` | The registry login failed or the token lacks package access; on a first publication, the organization may not allow workflows to create packages | Check the package's Actions access, or ask an organization owner |
| `No published …:sha-<commit>` in the promote job | The tag was pushed before `main` published that commit | Wait for the `main` run, then rerun the promote job |
| `gh attestation verify` fails | The digest has no provenance from this workflow on `main` | Do not deploy it |
| `apptainer pull` fails with `unauthorized` | The package is private | Use a read-only credential or the archive path |
| `apptainer pull` fails with a connection or TLS error | The login node cannot reach `ghcr.io` | Use the archive path; do not weaken TLS verification |

### Updated Controller, old image

Deploying a new Controller, or new `scripts/*.sbatch` in the work directory, does
**not** change `images/uv-python314.sif`. A site whose SIF predates the
`hpc-runtime` target keeps an image without Git until the operator replaces the
file. Symptoms:

- the caller sees `Environment build <job> failed: FAILED`, and the build log's
  last lines it receives, like `env-<job>.out` in the HPC work directory, end with
  `uv.lock pins Git dependencies, but … has no git executable` and
  `Environment build failed; the runtime was not marked ready.`;
- `sacct -j <job>` shows the build job exited with status 3, which
  `environment-smoke.sbatch` uses only for this check, before uv runs.

PyPI-only lockfiles keep working with such an image, so the failure appears only
for Projects that pin a Git source other than Nest: the build never installs Nest
itself (`nest` or `cerulean-nest`; the worker supplies it), so a Git-pinned Nest
alone needs no Git.
The line after the error names the Git dependencies. Confirm it on the login node:

```bash
apptainer exec --cleanenv images/uv-python314.sif git --version   # fails: no git
sha256sum images/uv-python314.sif
```

Fix it with a new image, never by installing Git on the host or at job time:

1. Build the canonical image from the commit you deploy
   ([Build the image](#build-the-image)): `docker build --target hpc-runtime`
   through `scripts/build-runtime-image.sh`, converted to SIF. This is the
   reproducible path and the one to record in deployment notes. CI also
   [publishes](#published-images) this image from `main`; a verified published
   digest, pulled [by digest](#pull-by-digest-on-the-login-node) or from an
   [approved archive](#pull-from-an-approved-archive), is equivalent.
2. Verify it under a temporary name: `git`, `uv` and `python` inside the image on
   the login node, then `apptainer-smoke.sbatch` on a compute node
   ([Verify](#verify-the-new-image-before-rollout)).
3. Drain Nest jobs, keep the old file as `uv-python314.sif.previous`, and swap the
   new one in with `mv` on the same file system
   ([Roll out](#roll-out-without-disrupting-jobs)). Back up the old SIF first;
   do not overwrite it in place.
4. No cache needs clearing. The runtime ID is derived from the SIF's SHA-256 and
   the host architecture, so the swapped image's digest selects new runtime
   directories, and each Project's next call rebuilds once. Record the new
   SHA-256.

**Site-specific workaround.** Where Docker is not available to build the
canonical image, an operator may build an image on the cluster with Apptainer
instead, for example by adding Git to the existing image. Whether this works
depends on the site: `apptainer build --fakeroot` needs user-namespace and
subordinate-ID support that not every cluster grants, and some file systems used
for home directories do not support it. On one site such an incremental repair
succeeded when built in node-local `/tmp` after the same build failed in the
shared home directory; the result was then moved into `images/` and verified as
above. Treat an image built this way as a stopgap: it is not reproducible from
the repository, its contents are not described by a manifest, and it should be
replaced by the canonical `hpc-runtime` build. Do not assume other sites allow
fakeroot, or give compute nodes outbound access to package mirrors or
github.com; check with the cluster administrators.

## Not verified yet

CI and the repository's tests build the image and run the build and worker scripts
in Docker, with an `apptainer exec` emulator. These have not been verified on a
real cluster yet:

- the canonical `hpc-runtime` image (built here or published) deployed on real
  compute nodes, with a cold-cache environment build recorded against its SHA-256;
- a real Apptainer conversion and `apptainer exec` of that image;
- compute-node network access to github.com on any Platform.

Before relying on Git dependencies on a Platform, run the verification and rollout
steps above there and record the SIF's SHA-256 and the result.