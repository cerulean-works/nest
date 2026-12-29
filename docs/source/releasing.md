# Release checklist

This page is for maintainers. It explains how a tagged Early Access release differs
from `main` and lists what to check before creating the next pre-release tag.
Creating a tag, changing the package version, publishing a release and deploying
are explicit maintainer and operator actions; nothing in this repository does them
on its own initiative. The [Release workflow](#the-release-workflow) only prepares
the version change as a pull request that a maintainer merges, and publishes only
the exact commit and version a maintainer asks it to, after the `pypi`
environment's approval.

## Four kinds of version

| Kind | Where it lives | What it tells you |
| --- | --- | --- |
| **Source package version** | `version` in `pyproject.toml` (and the `cerulean-nest` entry of `uv.lock`) | The version string Python reports. It is changed only by a reviewed pull request (the [Release workflow](#the-release-workflow) prepares its branch), so many commits share it |
| **Release tag** | A `v*` Git tag and its GitHub Release | An immutable commit that a maintainer chose to publish |
| **Commit** | The SHA pinned in a user's `uv.lock`, or the Controller's checkout | What is actually installed or running. Compare commits, not version strings |
| **Deployed revision** | The commit, schema and HPC runtime digest of a running Controller | Ask the operator; `nest-db status` shows the schema and [the runtime image page](runtime-image) shows the digest |

## Check what is released

The newest published tag is the newest entry on the
[Releases page](https://github.com/cerulean-works/nest/releases); a tag that is not
listed there is only planned. The source package version on `main` is `version` in
`pyproject.toml`. The tags `v0.1.0a1` to `v0.1.0a4` were created without a version
bump, so they all report `0.1.0a1`. `main` is published at
[docs.cerulean.works/nest/main/guide/](https://docs.cerulean.works/nest/main/guide/),
the `release` branch at
[docs.cerulean.works/nest/release/guide/](https://docs.cerulean.works/nest/release/guide/)
(see [Release branch docs](#release-branch-docs)), and each `v*` tag publishes its
own version of the docs.

**What users install:** the [Quickstart](quickstart) and
[Install Nest](installation) install the release `v0.1.0b1` once it is listed on
the Releases page; nobody installs it before it is listed there. Developers install the
development build from `main`, labeled as such. Before `v0.1.0a5`, members of the
hosted Early Access pilot installed the Early Access commit `5aeb74a` (no
`.submit()`); the maintainer decided on 2026-12-09 to replace that pin with the
release rather than keep it as a fallback. The tags `v0.1.0a1` to `v0.1.0a4` predate
session authentication: an SDK installed from them has no `nest` command and sends
no session, so an authenticated Controller refuses its calls with
`UNAUTHENTICATED`.

## How `main` and tagged docs differ

doc-builder builds a tag's docs from the tagged commit's own `docs/source`. The
version (`main` or `v0.1.0a5`) changes only the URL base and, when the build is
given one (`--source_ref`), the Git ref that API source links point at. Links
written into a page, such as `blob/main/examples/...`, are not rewritten.
doc-builder has no conditional content, so a tag's docs
and the `main` docs at the same commit have the same text, with one exception: once
the Main docs channel is turned on (see
[Turn on the Main docs channel](#turn-on-the-main-docs-channel)), the `main` build
alone runs `scripts/render_docs_channel.py`, which replaces the
Quickstart's marked `channel:` blocks with the Main deployment's values from
`docs/channels/main/` and adds the Main-only page *Main development deployment*.
The committed text is Release's, so the `release` branch and every tag build it
unchanged, and promoting a commit can never carry Main settings into them.
`tests/test_docs_channel.py` fails if a Main address appears in the committed
Quickstart. Edit a block's Release text and its Main file together. The release-prep pull
request therefore writes the release install so that it is true both before and
after the tag:

- Until the release-prep pull request, the [Quickstart](quickstart) installs the
  hosted pilot's full commit pin, the commit the Release deployment runs, because
  the planned tag does not exist yet. A full commit hash names one tree in any
  version of the docs.
- The [Quickstart](quickstart) and [Install Nest](installation) first say to
  check that the tag is listed on the
  [Releases page](https://github.com/cerulean-works/nest/releases), then give the
  pinned `@v0.1.0a5` command as the ordinary install. A reader of the tag's immutable
  docs therefore gets the released SDK, never a later, possibly incompatible
  `main`.
- The development build (`@main`) follows in a separately labeled fallback: only
  while the tag is not published, or for the Main deployment. Choosing the Main
  deployment's endpoint stays an explicit setting.
- Values known only after the merge (the final `main` commit and the HPC
  runtime image digest) are not written into `docs/source`. They go into the
  GitHub Release text, drafted in
  [`docs/release-notes/`](https://github.com/cerulean-works/nest/tree/main/docs/release-notes).

`tests/test_docs_release.py` checks that the package version, `uv.lock`, the
pinned commands and the "published" condition agree. To compare the two
renderings, build both versions locally: their rendered page text is the same,
and only the `/nest/<version>/` link base differs:

```bash
.venv/bin/doc-builder build nest docs/source --version main --build_dir build/main --html
.venv/bin/doc-builder build nest docs/source --version v0.1.0a5 --build_dir build/tag --html
```

The tag's own docs keep the conditional wording, which stays true after the tag.

## Release branch docs

The Release deployment is deployed from the current head of the `release`
branch, and only when the operator presses **Deploy** on the Release application
in Dokploy (see [Run Main and Release side by side](multi-environment)). It has no
automatic deploys: merging into `release` does not deploy by itself, and neither
does pushing a tag. A `v*` tag is a label for a release, not the deploy source.
Before pressing Deploy, the operator records, read-only from Dokploy, the commit
the Release deployment runs now (the rollback target), runs the preflight, takes
a backup and verifies that it restores (before any migration runs), and records
the approval of the rollout (step 5).

Every push to `release` publishes that branch's own `docs/source` **publicly** at
[docs.cerulean.works/nest/release/guide/](https://docs.cerulean.works/nest/release/guide/).
This channel moves: each push replaces it, and it shows the branch head, which may
be ahead of what the Release deployment currently runs until the operator presses
Deploy. Treat a push to `release` as publishing docs, not as deploying.

GitHub runs the `Docs` workflow file of the pushed commit, so the channel starts
only once a push to `release` contains the workflow change that adds the `release`
trigger. Until then `/nest/release/` does not exist.

Tags remain the stable record. Later pushes to `main` or `release` never touch
`/nest/<tag>/`, and its source is always the tagged commit, so link to a tag's docs
from release notes and anywhere a reader needs the text that shipped with a
version. That stability is a convention, not enforced: a manual run or re-run of
the `Docs` workflow on a tag rebuilds the tag's docs with the current
`doc-builder@main` and republishes them (see
[Publishing](developing#publishing)). `/nest/main/` follows `main` and the Main
deployment.

### Turn on the Main docs channel

The `main` build renders the Main deployment's Quickstart and the Main-only page
only when the repository variable `NEST_DOCS_MAIN_CHANNEL` is `true`. It is off by
default, so `/nest/main/` keeps the Release text, which the README and earlier
links send hosted pilot users to. Turn it on only in this order; each step is a
maintainer or operator action:

1. Push a `release` commit that contains the `release` docs trigger, and check
   that [docs.cerulean.works/nest/release/guide/quickstart](https://docs.cerulean.works/nest/release/guide/quickstart)
   serves the hosted pilot Quickstart. The Main pages link there.
2. Merge a pull request that moves the README's Quickstart and guide links to
   `/nest/release/`, so pilot users are not sent to Main's instructions.
3. Set `NEST_DOCS_MAIN_CHANNEL=true` under the repository's Actions variables, and
   push to `main` (or run `Docs` on `main`). Check that `/nest/main/guide/quickstart`
   now shows the Main warning and `main.nest.cerulean.works`.

To turn it off again, delete the variable and rebuild `main`.

Once the Main channel is on, `/nest/guide/` and `/nest/latest/` should point at
Release (`/nest/release/`), not Main: they are the addresses pilot users and older
links use, and Main is the development deployment. Set that in the docs
host's redirect configuration, outside this repository, as part of step 3.

## What a `v*` tag triggers

| Workflow or system | On a tag push |
| --- | --- |
| `Docs` (`.github/workflows/docs.yml`) | Builds and publishes a separate docs version for the tag |
| `HPC runtime image` (`.github/workflows/hpc-runtime-image.yml`) | Adds the tag to the digest `main` already published for that commit; fails if the commit is not on `main` or its `sha-` image is missing (see [Published images](runtime-image#published-images)) |
| `Deploy images` (`.github/workflows/deploy-images.yml`) | Adds the tag to each deploy image's `release-<commit>` digest `main` already published, after verifying its provenance, and records the `NEST_*_IMAGE` lines the Release deployment pins; never rebuilds (see [Deploy prebuilt images](deploy-images)) |
| Dokploy (configured outside this repository) | Nothing. The Release application deploys the head of the `release` branch, only when the operator presses Deploy (see [Release branch docs](#release-branch-docs)). It is a separate Compose application from the Main deployment, which follows `main` |
| `Release` (`.github/workflows/release.yml`) | Nothing: it runs only by hand. Its `publish` creates the tag itself, then starts `Docs`, `HPC runtime image` and `Deploy images` on it, since a tag created with `GITHUB_TOKEN` starts no workflow (see [The Release workflow](#the-release-workflow)) |
| `Tests` (`.github/workflows/tests.yml`), `Windows locks` (`.github/workflows/windows-locks.yml`) | Run the test suite, and its lock tests on Windows, again on the tagged commit |
| `Controller container`, `Deployment smokes`, `Code Quality` | Not triggered by tags; they run on `main` and pull requests |

## Release-prep checklist

A tag publishes the tagged commit's **own, immutable** documentation. It does not
deploy anything: the Release deployment changes only when the operator presses
Deploy on the head of `release`. Everything the tagged release
should say, including its pinned install command, must therefore be on `main`
**before** the tag: a later commit to `main` cannot change the tag's docs. The
order below follows from that.

**Before the tag (release-prep pull request).** The maintainer:

1. **Chooses the target tag.** The next pre-release follows `v0.1.0a4`; the exact
   name is the maintainer's decision. Confirm it does not exist yet. Until it is
   published, the docs call it planned and never tell users to install it.
2. **Merges a reviewed release-prep pull request** that names the approved target
   (nothing on this page makes these changes):
   - `version` in `pyproject.toml`, so that the package reports the tag's version
     (PEP 440: tag `v0.1.0aN` matches version `0.1.0aN`), and `uv lock` so the
     `nest` entry in `uv.lock` matches;
   - the Early Access paragraph in `README.md`. The README release badge reads the
     newest GitHub pre-release by itself: it shows `v0.1.0a4` until the new tag is
     published, then the new tag, with no edit;
   - every user-facing install, release first: [Install Nest](installation), the
     [Quickstart](quickstart), [Connect to Cerulean-hosted Nest](hosted-connection),
     the docs landing page and the README. Each first says to check that the
     target is listed on the Releases page, then gives the pinned command
     `uv add "cerulean-nest==<target-version>"` as
     the ordinary install (see [How `main` and tagged docs differ](#how-main-and-tagged-docs-differ)),
     with the example `uv.lock` entry and upgrade output that show the version
     string;
   - `@main` only as a separately labeled *development build*, for the Main
     deployment or while the target is unpublished;
   - any hosted pilot commit pin (the Quickstart, README, landing page,
     [Hosted Early Access pilot](early-access) and `examples/hosted_remote.py`),
     replaced by the release pin. Because a tag's docs cannot change, the
     replacement is part of the tagged commit; before the tag, the Release
     deployment runs a `release` head whose tree matches that commit (step 3),
     and the SDK installed from the candidate commit (`@<candidate SHA>`) is
     checked against it, with that evidence in the GitHub Release text. The
     release pin needs no `NEST_PROFILE=hosted`, since `v0.1.0a5` makes the hosted
     profile the default (#221). For `v0.1.0a5` this replaces the Early Access
     commit `5aeb74a` (maintainer decision
     [M3](https://github.com/cerulean-works/nest/issues/116#issuecomment-7549776267), 2026-12-09).
     A replacement commit pin before the tag needs recorded evidence of the
     Release deployment's actual Controller revision and image, applied
     migrations and HPC runtime, and a check that the new SDK commit works with
     them, including `.submit()` if the docs offer it. The Console bundle, the
     `release` branch head and `main` are not that evidence;
   - the Console's install command (`nest.auth.console.INSTALL_COMMAND`), which a
     Release deployment must serve as the release pin (see the gates below).
3. **Checks `main` at the commit to tag:** all `main` push workflows succeeded on
   that exact commit (Tests, Code Quality, Controller container, Deployment
   smokes, HPC runtime image, Deploy images, Docs), the HPC runtime image's
   `sha-<commit>` tag is published, and so are the deploy images' `release-<commit>` tags.
   A tag must be on `main`, while Release deploys the head of `release`, a merge
   commit that is never on `main`. So check that the `release` head to deploy is
   the merge of this candidate, with the same tree, and record both SHAs:

   ```bash
   git fetch origin
   git merge-base --is-ancestor <candidate> origin/release   # the candidate is merged
   git diff --quiet <candidate> origin/release               # and the trees are identical
   ```

   If either fails, `release` is not the candidate: do not Deploy or tag until it is.
4. **Writes the release notes:** the changes since the last tag, the minimum
   Controller schema, the HPC runtime image digest, the worker bundle ID of the
   Controller image built from the commit, and the compatibility rule
   *SDK at or after the Controller's commit*. Mark Early Access, and state which
   live validations are still outstanding, such as the hosted profile default.
5. **Prepares and approves one exact `release` commit.** The rollout is the
   operator pressing Deploy on the Release application, which deploys whatever
   the head of `release` is at that moment; merging into `release` or pushing the
   tag does not deploy by itself. Because that head can move, everything below is
   tied to the SHA recorded in step 3, and all of it comes before Deploy:
   - **Record the rollback target,** read-only: the commit the Release
     deployment runs now, its `nest-db status`, its staged worker bundle ID
     (`python -m nest.worker_bundle status`; for a Controller from before worker
     bundles, the worker script revision in each Platform's
     `NEST_SLURM_WORKDIR/project` checkout) and the HPC runtime digest.
   - **Record the admission policy** the release will run with, including
     `NEST_ADMISSION_POLICY`, `NEST_LIMIT_WALLTIME` and `NEST_LIMIT_MEMORY_PER_NODE`
     (see the release notes' *Operator upgrade path*). Do not change a policy
     silently, and do not weaken a public-pilot requirement to make startup pass.
   - **Drain or reconcile** running and unknown attempts, then take a backup and
     verify that it restores, before any migration runs. Keep Release jobs drained
     or quiesced through the worker checkout and Deploy until the first-job checks
     pass, and keep the time between the two short: the required worker-first
     order (#228) does not protect calls already queued in the mixed window.
   - **Run the deployment preflight** in
     [Preflight and recover a Dokploy deployment](deployment-recovery), and record
     the operator's explicit approval of the rollout **naming the exact `release`
     SHA**.
   - **Resolve the Release images** of the candidate, the `release-<candidate>`
     digests `main` published (`scripts/deploy-images.py resolve release
     <candidate> --verify --expect nest-images-release.env`, with the record from
     the candidate's `deploy-images` artifact; see
     [Deploy prebuilt images](deploy-images)), and
     record them with the approval, next to the deployment's current
     `NEST_*_IMAGE` lines as the image rollback target. The tag later promotes
     exactly these digests. Saving them in Dokploy's Environment tab is part of
     the rollout, not a preparation step: treat every save as a rollout, and run
     the mandatory preflight (`--env-file` with these lines and
     `NEST_DEPLOY_CHANNEL='release'`, `--images` with the record) before it.
   - **Freeze `release`:** merge no other promotion into `release` from the
     approval until the deployed commit is confirmed below.
   - **Immediately before pressing Deploy,** run `git fetch origin` and check that
     `git rev-parse origin/release` is still the approved SHA. If it moved, do not
     Deploy: repeat steps 3 and 5 for the new head.
   - **After Deploy,** confirm that the commit Dokploy deployed is the approved
     SHA, the Controller is healthy and the migration succeeded. If it is not the
     approved SHA, treat it as an unapproved rollout: stop and roll back.

   **Code rollback is stop-only until an exact-commit rollback is verified.**
   Pressing Deploy again deploys the
   current head of `release`, so it cannot bring back an earlier commit, and
   `release` is never force-pushed to an older commit. No verified exact-commit
   rollback exists for the Release application yet: the code rollback is
   **stop-only**. The first Deploy may go ahead on that basis only once the
   operator **explicitly accepts and records that risk** before pressing Deploy,
   as part of gate G7. If the deploy fails, stop the Release application, restore
   the pre-upgrade backup before any older code runs (never start older code on
   the newer schema; see [Back up and restore](database#back-up-and-restore)),
   reconcile the jobs submitted after the backup with Slurm, and put the recorded
   worker script and HPC runtime back. Verifying how this Dokploy application
   deploys an exact earlier commit without moving a shared branch is a
   recommended follow-up, not a gate.

**Release-specific gates.** The maintainer can set additional gates for a
release. They are listed in that release's draft notes in `docs/release-notes/`,
and each one needs evidence before step 6. While any of them lacks evidence, the
release is **blocked**, not ready, whatever CI says.

For `v0.1.0a5`, the tag waits for all of these:

- the canonical Console and sign-in origin `https://nest.cerulean.works` (#96) is
  merged, and the candidate to tag contains it, including its docs;
- the exact reviewed candidate is verified on a separately approved pre-tag
  staging or canary deployment. No tag is pushed to bootstrap this;
- production TLS and the gateway at `grpc.nest.cerulean.works:443` are verified
  against system roots;
- a clean client with **no `NEST_*` settings and no Tailnet** passes on the
  production endpoint **before the tag**, with the SDK installed from the exact
  candidate commit (`@<candidate SHA>`, since the tag does not exist yet): `nest
  login` at the new origin, automatic selection of the sole eligible Project, `42`
  locally and remotely, the matching audit records, and no unauthorized work. The
  Release Console's *Connect* command is checked as text: it names the `v0.1.0a5`
  tag (`NEST_CONSOLE_INSTALL_REF=v0.1.0a5`). Installing from the tag itself is
  verified **after** the tag, in step 7; no tag is pushed merely to run this check;
- the production rollout and security review of the hosted profile (H09) is
  explicitly approved, including the reviewed switch of
  `nest.config.HOSTED_PROFILE_DEFAULT` (G5: approved for the trusted Early Access
  cohort in #90; the switch is #221);
- the release docs are re-checked after the origin change (#96), so that the
  tagged Quickstart, Install, [Connect to Cerulean-hosted Nest](hosted-connection) and landing pages
  describe the zero-env hosted path as the canonical path; the Tailnet connection
  block (`nest-controller.tail8e5ba1.ts.net`, today the Main/staging application)
  is paired with the release pin only if it reaches a Release Controller; and
  `examples/hosted_remote.py` no longer offers `@main` to Release users;
- the Console's install command (`nest.auth.console.INSTALL_COMMAND`, served by
  `GET /api/connect`) pins the `v0.1.0a5` tag on the Release deployment and
  `@main` on the Main deployment. The image derives its default (#424): the
  release tag it was built from when the build checkout or `--build-arg
  NEST_BUILD_TAG` is exactly that tag, else, when the Release deployment sets
  `NEST_BUILD_CHANNEL=release` (once, in its environment; it never changes per
  release), `v` plus the package version, since `release` only receives tagged trees.
  A version that is not a final or pre-release (`.dev`, local, post) logs a warning
  and keeps the build's commit instead. So after that one-time setting, setting
  `NEST_CONSOLE_INSTALL_REF` per release is optional; an explicit
  `NEST_CONSOLE_INSTALL_REF` or `install_ref` still overrides, and the Main
  deployment and untagged builds keep `main`. The operator
  records the running value of each deployment read-only. It accepts only `main` or a tag, so before the tag
  the Release Console cannot show the Early Access commit, and users follow the
  Quickstart;
- Main and Release run as independent deployments on the shared host (#118),
  reviewed and verified by the operator: distinct edge gateway aliases and
  Traefik router, service and transport names, separate routes and certificates
  (`main.nest.cerulean.works` and `grpc.main.nest.cerulean.works` versus
  `nest.cerulean.works` and `grpc.nest.cerulean.works`), credentials, PostgreSQL
  databases and volumes, Tailnet identity, and HPC workdirs and runtime state; an
  operator-approved aggregate capacity policy if both use the same HPC account;
  a redeploy of one that leaves the other's routes and state untouched;
  runtime-state isolation, checked on the first Release job after Deploy on each
  Platform: the worker's `HOME`, working directory, uv and XDG caches and other
  deployment-specific binds (not the normal site and system mounts) are under
  the Release deployment's `NEST_SLURM_WORKDIR` and the host home directory is
  not visible, the job log has no Apptainer `--home` or `--pwd` warning and GPU
  jobs still see their GPUs (`--nv`), and each Platform's site `apptainer.conf`
  has `user bind control = yes` (#224, #228, whose first-job checks 0 to 4 run on
  each Platform; hardening, not a sandbox or
  tenant-isolation guarantee; the worker checkout must be updated to the release
  SHA before Deploy, with Release jobs drained or quiesced until these checks
  pass);
  and,
  before the first Release Deploy, the operator's recorded acceptance that the
  code rollback is stop-only (step 5).

**The tag.**

6. **Publishes the commit checked in step 3** with the
   [Release workflow](#the-release-workflow)'s `publish`, given that commit's SHA
   and `v<version>`'s version, which `pyproject.toml` must already name (set by
   the release-prep pull request). The commit must still be the head of `main`.
   The `pypi` environment's reviewer approves the run only after steps 3–5 have
   passed on that SHA. The run tags it `v<version>`, publishes it to PyPI, and
   then publishes the GitHub Release (a pre-release for an `a`, `b` or `rc`
   version). Merging the release-prep pull request publishes nothing.

**After the tag.**

7. **Verifies the published release:** the tag's docs version exists and its
   Install page shows the pinned command for this tag (the docs site is behind
   Cloudflare Access, so a signed-in operator makes this check); a fresh
   `uv add "cerulean-nest==<version>"` installs from PyPI the wheel the `Release`
   workflow built from the commit verified before the tag (its sha256 matches the
   one the GitHub Release records), installs the package version
   that matches the tag, and `uv run nest --help` works; the same install from a
   clean client completes the hosted run checked before the tag; the runtime image
   tag points at the reviewed digest; and the operator confirms the deployed
   Controller revision, its staged worker bundle ID
   (`python -m nest.worker_bundle status`), a healthy Controller and a migration
   success. The worker bundle comes with the Controller image, so there is no
   HPC checkout to update first and no rollout order between the cluster and the
   Controller. A failure here is
   fixed forward (step 8), not by moving the tag.
8. **Fixes forward, never by moving the tag.** If the tagged docs or release are
   wrong, publish a corrected follow-up tag through the same steps; published tags
   and image tags are not rewritten.

Pushing a tag does not switch on the hosted profile default
(`nest.config.HOSTED_PROFILE_DEFAULT`), change DNS or open the public gateway:
those are separate, reviewed actions in the [rollout runbook](hosted-rollout).
When a release depends on them, as `v0.1.0a5` does, they are completed and
verified **before** the tag, as release-specific gates.

## The Release workflow

`.github/workflows/release.yml` runs only by hand (*Actions* > *Release* >
*Run workflow*, on `main`). No push, merge or tag starts it, and it never pushes to
`main`. It has two actions.

1. **`prepare`** takes a bump (`patch`, `minor` or `major`) or an exact version. It
   sets the version with `uv version`, moves the docs' release pins with
   `scripts/release/set_version.py` (which also turns
   `docs/release-notes/unreleased.md` into `v<version>.md`), pushes the result as
   the branch `release-prep/v<version>`, opens its pull request into `main`, and stops.
   The workflow opens the pull request with its `GITHUB_TOKEN`, so no checks run
   on it: it only changes the version, and `main`'s checks run on the merge
   commit, which `publish` requires. It needs the usual review, and a maintainer
   merges it. Add the rest of the release-prep changes
   to the branch (checklist step 2). Merging it publishes nothing. Closing it and
   deleting the branch drops the release.

   Because that pull request gets no pre-merge CI, run the docs tests locally on
   the branch before merging it (they read the version pins `prepare` moves):

   ```console
   uv run pytest tests/test_docs_release.py tests/test_docs_quickstart.py tests/test_docs_channel.py
   ```

   The branch prefix is `release-prep/`, not `release/`: a ref named `release/...`
   cannot coexist with the long-lived `release` branch.

   **The first release on PyPI** is the one exception. The docs still install the
   last tag in `GIT_ONLY_TAGS` from Git (`nest @ git+…@<tag>`), and `set_version.py` moves only
   `cerulean-nest==` pins. So that release's branch changes the release installs
   to `cerulean-nest==<version>` by hand, with the example `pyproject.toml` and
   `uv.lock` entries and the move from the Git install. The docs tests fail until
   it does: for a version after the tags in `GIT_ONLY_TAGS`
   (`nest.auth.console`), they expect the PyPI install.
2. **`publish`** takes the full SHA of one commit and its version, once the
   candidate is accepted (checklist steps 3–5). It publishes nothing unless all of
   these hold:
   - the run is on `main` and the SHA is the head of `main`, so the workflow that
     runs is the one in that commit;
   - `pyproject.toml` at the SHA names that version;
   - `v<version>` does not exist yet, or already names that SHA;
   - every workflow in `REQUIRED_WORKFLOWS` (`scripts/release/release_checks.py`:
     `Tests`, `Windows locks`, `Code Quality`, `Console`, `Docs`, `Controller container`,
     `Deployment smokes`, `HPC runtime image`, `Deploy images`) has a run for the push of that SHA to `main` that
     concluded `success`. A missing, unfinished, skipped, neutral or failed run
     blocks publishing; the run does not wait. `tests/test_release_workflow.py`
     fails if a workflow that runs on a push to `main` is not in the list.

   It then builds the wheel and sdist from the SHA in a job that runs nothing but
   uv, and checks them in another (names, versions, `twine check`, a smoke install,
   `SHA256SUMS`). The `pypi` job runs in the `pypi` environment, so it waits for
   that environment's protection rules. After the approval it checks again that
   the SHA is still the head of `main` and that the newest run of every required
   workflow on it still succeeded (a run re-run during the wait counts). Then it
   creates the tag `v<version>` at the SHA and uploads the files to PyPI with
   trusted publishing. Next it creates the GitHub Release from
   `docs/release-notes/v<version>.md`, with the files and a table of their sha256
   digests. Last, it runs `Docs`, `HPC runtime image` and `Deploy images` on the
   tag, since a tag created with `GITHUB_TOKEN` starts no workflow by itself, and
   waits for them: the run fails unless all of them succeed on the tag. `Deploy
   images` records the digests approved for this release; the Release deployment
   pins exactly those (see [Deploy prebuilt images](deploy-images)).

**Re-running `publish`** for the same SHA and version finishes a partial release:

- a file PyPI already has is skipped if its sha256 matches the new build, and fails
  the run if it does not;
- a tag that already names the SHA is kept. A tag on any other commit fails the
  run. The workflow never moves, deletes or re-creates a tag;
- a GitHub Release that already exists gets its missing files, and fails the run
  if one of its files differs;
- `Docs`, `HPC runtime image` or `Deploy images` is started on the tag again if its newest run there
  is missing or failed. One that succeeded or is still running is not started
  twice. If only that last job failed, re-running it alone is enough.

The build sets `SOURCE_DATE_EPOCH` to the commit's time, so a re-run builds the same
files. If PyPI's copy still differed, the sha256 check would stop the run rather
than replace it.

The SHA must still be the head of `main`. If `main` has moved on, finish the release
by hand from the run's artifacts, or publish a new version.

Merging the release pull request into `main` redeploys the Main deployment like any
other merge. The Release deployment is unaffected: it changes only when an operator
presses Deploy (see [Release branch docs](#release-branch-docs)).

**Set up by the maintainer, before the first run.** The workflow does not
create, change or check these settings:

1. A GitHub environment named `pypi`, with the protection the maintainer decides:
   required reviewers who approve each publish, and deployments only from `main`
   (and release tags, if wanted).
2. On PyPI, a trusted publisher for `cerulean-nest` bound to this repository, the
   workflow file `release.yml` and the environment `pypi` (a *pending publisher*
   until the first upload).

3. Under *Settings* > *Actions* > *General*, **Allow GitHub Actions to create and
   approve pull requests**, so that `prepare` can open the release pull request.
   No job of the workflow approves or merges a pull request.

The workflow needs no ruleset bypass. It pushes the `release-prep/v<version>` branch,
opens its pull request and creates the tag with its own `GITHUB_TOKEN`; if a
setting or ruleset refuses any of them, that run fails, and a refused tag fails `publish` before
anything is uploaded.
