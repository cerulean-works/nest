# Nest — changes since v0.1.0b1 (unreleased)

> **Draft for the maintainer.** Entries for the next release after `v0.1.0b1`,
> collected as pull requests merge. The next version is not chosen yet: when it
> is, the release-prep pull request renames this file to `v<version>.md`, adds the
> changes merged without an entry here (`git log --first-parent v0.1.0b1..<candidate>`),
> and adds the release's gates and status.

## Releasing

- **The `Release` workflow's `prepare` pushes `release-prep/v<version>`**, not
  `release/v<version>`, for the release pull request into `main` (#420, #421).
  The `v0.1.0b1` notes name the old branch.

## Deployment

- **Deploys pull prebuilt, digest-pinned images; the host never builds (#467).**
  `compose.dokploy.yaml` has no `build:` key: the `Deploy images` workflow builds
  the Controller (per channel), PostgreSQL TLS, gRPC gateway and ACME client images
  on GitHub-hosted runners, publishes them to GHCR as `<channel>-<commit>` with
  provenance, and records the digests; a release tag promotes the release digests
  as `v<version>`. **Operator action before the first deploy of this revision:**
  set `NEST_CONTROLLER_IMAGE`, `NEST_POSTGRES_TLS_IMAGE` (with `local-db`),
  `NEST_GRPC_GATEWAY_IMAGE` (with `public-grpc`) and
  `NEST_GRPC_CERTIFICATES_IMAGE` (with `public-grpc-acme`) to those digests, and
  give the host pull access unless the packages are public. An unset image fails
  closed (a never-pullable `.invalid` default), and a new `image-guard` one-shot,
  which every service waits for, refuses any image that is not a digest before
  anything starts; the upstream `postgres` and `tailscale` defaults are pinned by
  digest too. Development builds use `compose.build.yaml`. The deployment doctor
  checks every image the deploy file references whatever the profiles: it fails
  `image_pinning` on an unpinned image, the new `image_revision` unless
  every Nest image provably is the checkout's revision and built for the
  channel the deployment declares in the new `NEST_DEPLOY_CHANNEL`, read from
  `--env-file` alone (missing evidence, or a shell value that disagrees, fails),
  the new `image_bundle` unless the images equal the recorded set
  (`--images`), the new `image_source` when the shell overrides an image
  setting of `--env-file` (whose values the image checks read alone) or an image
  setting is interpolated, the new `env_file_syntax` on any env-file line
  that is not `KEY=VALUE`, and the new `compose_config` when `docker compose
  config` renders the image settings or channel differently from the doctor (or
  Compose is unavailable); `--allow-unpinned-images` is the explicit development escape.
  Preflight is the mandatory dry run before every save: the guard, which runs on
  its own literal digest, keeps unreviewed images from running, but a refused
  value can stop replaced services, so the docs require a guard-first Dokploy
  deploy command for Main and Release, set before the first save with this
  revision, and warn never to enable "fresh volumes". `scripts/deploy-images.py resolve` refuses an image whose
  revision or channel label does not match, binds `--verify` to the commit, and
  compares with a recorded run with `--expect`; only `vX.Y.Z[aN|bN|rcN]` tags are
  promoted. Turn Main's auto-deploy off and roll out a commit with one
  Environment save of its lines; roll back the checkout and the digests together.
  `Deploy images` joins the Release workflow's required and tag workflows. Docs:
  treat every Environment save as a rollout; the Main and Release examples follow the edge
  proxy by name (signed off on #469), with the pin kept as the rollback and
  `edge_proxy_runtime` a required post-deploy check; restarting existing
  containers in order after a host-wide Docker restart.
- **`NEST_GRPC_ORIGIN_IP_RANGE` is required with `public-grpc`, and Docker Compose
  v2.26 is the minimum (#494).** Without the range Docker could give the gateway's
  address to the Controller, and the gateway did not start. **Operator action before
  the first save of this revision, with `public-grpc`:** set the range that
  `preflight` names (`gateway_reserved` now fails without one). Setting it recreates
  the `grpc-origin` network, the Controller and the gateway, a short outage. A new label
  with the subnet and range on those two makes Compose recreate them: without it
  Compose v5.4 and newer reattached them without the gateway's address and the
  Controller's name, and public gRPC failed while both stayed healthy. **Every
  deployment's Controller is recreated once by that label, also without
  `public-grpc`** (an old Compose, measured on v2.26.0 and v2.31.0, also
  replaces or restarts PostgreSQL's container then; its data stays). Jobs already
  submitted to Slurm continue; a run still being prepared ends as `FAILED` and has to be
  submitted again, and one caught during `sbatch` becomes `UNKNOWN` until reconciled.
  On a revision from before this one, and with Compose older than v2.31, do not set or change the range by a plain save alone: the docs have the steps.
  `gateway-runtime` now checks the gateway's fixed address and the network's range
  (`origin_address`, `origin_range`). Without the range, Compose refuses
  `compose.dokploy.yaml` before anything stops, also for `ps`, `logs` and `stop`. The
  guard-first command also refuses a wrong range; Dokploy's default command does not.
  **Docker Compose older than v2.26 cannot deploy this revision**, with or without
  `public-grpc`: check `docker compose version` on the host first. The docs said v2.23
  and later, which was wrong already: v2.23.1 to v2.24.0 could not load the previous
  file either. The doctor checks the version (`compose_version`).
- **Changed secrets (#494).** A redeploy keeps a container whose mounted secret
  changed, such as `grpc-certificates` after a new DNS token. The docs list which
  service to recreate, and the new `nest-deploy-doctor.py secrets-runtime` says for
  every secret from the environment whether the running container has the configured
  value: yes, no or not set. Change the database role before `NEST_DATABASE_PASSWORD`:
  a plain save locks the Controller out.
- **The doctor accepts the `.env` Dokploy writes (#494).** `env_file_syntax` failed on
  the doubled backslashes of PEM and SSH values. It now accepts exactly the form
  Dokploy writes, and `compose_config` checks that Compose reads the same text. Neither
  repeats a Compose error message any more, since it can quote the file.
- **Scheduled image and volume pruning on the host.** Dokploy has a daily
  cleanup: when enabled, it deletes every image and every volume that no
  container uses, so it can remove images pulled ahead of a rollout, the
  previous images needed for a rollback, and the data volumes of a stack whose
  containers were removed. The deploy docs say to check that every rollout and
  rollback image is present on the host before stopping anything, keep the
  previous images in an archive outside Docker with a checksum, avoid rollouts
  close to the cleanup time, and never remove a stack's containers while its
  volumes are still needed (#494).

- **The Controller observes finished runs without a client poll (#462, item 3).**
  With `NEST_OBSERVE_INTERVAL=<seconds>` (unset, so off, by default; also
  `controller.observe_interval` in `nest.toml`), the Controller asks Slurm for
  every live attempt of its Platform in one batched pass per interval: one
  `squeue`, then one `sacct` for the jobs that left the queue, each naming at
  most 200 jobs. A run that finished while no client asked for its status is then
  recorded within one interval, where the recovery sweep alone takes at least 13
  minutes and up to two commands per attempt. One pass per interval is shared by
  all replicas of a Platform through new database migration `0054_slurm_observers`
  (additive, empty while the setting is off), and one pass runs at a time: the
  Controller that starts one keeps the Platform's turn until it ends, and a pass
  that lasts longer than the interval is followed at once by the next one. A
  Controller that stops in the middle of a pass loses the turn once it has gone
  twice `NEST_SSH_TIMEOUT` without renewing it (120 seconds with the default
  timeout); another replica then takes the pass over. Only a state Slurm reports
  settles an attempt; a failed query or `UNKNOWN` leaves it as it was, and Mode B attempts are
  never asked for with the Controller's credentials. New signals
  `nest_slurm_observes_total` and `nest_slurm_commands_total` and the alert
  `NestSlurmObservationFailing` (see *Slurm observation* in the monitoring docs).
  The per-job state query now also reads every run of a requeued job (`sacct -D`),
  as the accounting collector does, and reports the state of its newest record.
  When that record says Slurm requeued the job, nothing is applied until its next
  run has a record. A pass counts no accounting record dated before the second in
  which the attempt's own submission began (Slurm may give a job ID to a newer
  job), with no margin for a clock difference: if the cluster's clock runs behind
  the database's, the recovery sweep, not the pass, settles the job. If the
  cluster's clock runs ahead of the database's, a record of an older job with
  the same ID can fall into the time since the submission and cannot be told
  apart by its date. Slurm does not give an ID out again while it still holds
  the ended job's record, for at least `MinJobAge` (300 seconds by default), so
  this needs a clock that is ahead by more than that, or a controller that lost
  its state. Turn the setting on only when `MinJobAge` is not set below 60
  seconds (`0` is fine) and the two clocks differ by much less than it:
  `scontrol show config | grep MinJobAge` shows the first, and the time on the
  login node (`date -u`) next to `SELECT now()` on the database shows the second.
  A `squeue` answer that
  failed without saying which job it no
  longer knows fails its whole batch instead of reading every job of it as
  finished.
  Choosing that run relies on `sacct` printing a job's records oldest first (found
  in the Slurm source for 22.05 and master); it was not checked on a cluster.
  Sites may limit `squeue`/`sacct` rates, so agree on the interval with the
  Platform's operator.

## gRPC rate limits

- **Configurable burst, and polite SDK polling (#462).**
  `NEST_GRPC_RATE_BURST_PER_USER` and `NEST_GRPC_RATE_BURST_PER_PEER` (also
  `grpc.rate_burst_per_user` / `_per_peer` in `nest.toml`) set the token bucket's
  size; unset keeps `max(5, rate // 10)`, so nothing changes until an operator
  sets one. A value outside 1 to the matching rate limit stops startup. The SDK
  jitters its status polls and retries a `rate_limited` refusal with bounded
  exponential backoff (honoring `retry-after`) instead of ending progress.

## SDK

- **A lock whose only local sources are `virtual` workspace members builds its
  environment (#483).** Such a member installs nothing, so the call now sends the
  source root's `pyproject.toml` and `uv.lock` and runs in the environment built
  from them, instead of in the standard runtime. Only the root's dependencies are
  installed: a member's own third-party dependencies are not, unless the root
  depends on that member. With this, the deprecated `project=` is no longer
  needed for such workspaces.
- **Behaviour change: a lock that installs other local packages now refuses the
  call (#483).** When the source root's `uv.lock` would be sent and installs a
  package from a local directory or file (a workspace member that is a package,
  `editable = "..."`, or a `path`/`directory` dependency), `.remote()`,
  `.submit()`, `.submit_with_key()` and distributed calls (`nodes=`) now raise
  `nest.source.SourcePackagingError` before anything is sent, naming the packages.
  These calls used to run without the project environment, with a hint. To keep
  running them that way, add `exclude = ["uv.lock"]` to `[tool.nest.source]` in
  the source root's `pyproject.toml`: the source is still sent, local packages
  inside the root still import from it, and the hint for an unsent `uv.lock` is
  printed as before. Alternatively make those members virtual (`[tool.uv]
  package = false`, then `uv lock`) or depend on the packages from an index or
  Git. Unchanged: local calls, `source=False`, a `pyproject.toml` without
  `uv.lock` (hint only), the deprecated `project=` (it still sends such a lock,
  with a warning), and batch jobs (`SubmitJob` sends no environment files). This
  is an SDK change only, with no protocol change: older clients keep their
  behaviour against any Controller.

- **`nest` says when your login is about to end (#506).** From 3 days before the end,
  commands that use the login print one line to standard error, at most once a day per
  sign-in origin; never with `--json` or a CI service identity. `nest auth status`
  shows the end in local time and that using Nest doesn't extend it. Its `--json`
  output is unchanged.

## Execution history

- **Execution history filters by recorded GPU type and environment digest (#609).**
  `nest execution list` (`--gpu-type`, `--environment-digest`),
  `execution.list_executions`, `ListExecutions` (additive fields 11 and 12) and
  the Console's Executions page take `gpu_type` and `environment_digest` and
  combine them with the existing run search filters, states and time bounds before
  the listing is paged. `gpu_type` matches the latest attempt's recorded resolved
  logical GPU type (or the recorded requested type when the attempt resolved
  none), never measured hardware, a node or a partition; `environment_digest`
  matches the exact canonical `sha256:` digest recorded on the latest attempt. A
  missing value never matches. Page tokens are bound to the complete filter set,
  and invalid values are refused without being echoed. Clients send the recorded
  filters only after `GetCapabilities` lists `execution_search_gpu_environment`
  and fail explicitly against a Controller that does not; clients that send
  neither filter are unchanged.

## Sign-in

- **Logins last 30 days by default (#506).** `NEST_AUTH_REFRESH_TTL` was 24 hours and
  `NEST_AUTH_SESSION_MAX_LIFETIME` 7 days; both are now 30 days, for the browser and the
  command line. An explicit value still wins. The end is stored at sign-in, so existing
  logins keep their 7 days: sign in again to get 30. With only
  `NEST_AUTH_SESSION_MAX_LIFETIME` set, to less than 30 days, the refresh lifetime
  follows it, so such a deployment still starts. **Security:** a stolen refresh secret
  that nobody else uses now stays valid for up to 30 days instead of 24 hours. To keep
  the earlier limits, set `NEST_AUTH_REFRESH_TTL=86400` and
  `NEST_AUTH_SESSION_MAX_LIFETIME=604800`. An operator ends every session of a User with
  `nest-db sessions revoke --user-id`.
- **Windows: commands that run at once no longer end the login (#509).** Windows had no
  lock around the refresh, so two commands could send the same refresh secret, which
  Nest takes for a stolen one and ends the login. They now take turns, as on Linux and
  macOS, waiting at most 120 seconds. Replacing a credentials file that another program
  has open is retried for 10 seconds; after that the renewed login goes into a second
  file, `<credentials file>.next-<session ID>`, which also holds a secret and which older
  versions don't know. The next command that can replace the credentials file removes it.
  On every system, a renewed login that can't be saved, for example on a full disk, no
  longer fails the command: it goes there too, or the command says that the next one may
  need a new sign-in.
  A system without file locks no longer refreshes: it asks for `nest login`. See *Several
  commands at once* in the command-line sign-in guide.
- **Only Nest's own refusal signs you out (#511).** A `404`, `429` or a proxy's page in
  answer to a refresh, for example during an upgrade, no longer deletes the stored login.
  The command goes on while its access token is valid, and otherwise fails with exit
  status 3 and the HTTP status. `nest logout` shows the status when Nest doesn't confirm
  that the session ended. The refusal must be complete: an answer that breaks off keeps the
  login. The CLI's sign-in requests don't follow redirects; if the Nest address answers with
  one, the message asks you to check it (`NEST_AUTH_URL`).
- **CI sign-in and the Google sign-in exchange don't follow redirects.** Requests that
  carry credentials don't follow redirects. If the Nest address answers a CI job with one,
  the error asks to check `NEST_AUTH_URL`.
- **Unfinished login files are deleted (#511).** A `nest` command that was killed while it
  wrote the login could leave a private file with a secret in it beside the credentials
  file. The next command now deletes it. Files that earlier versions left, named
  `.credentials-` and eight characters, stay: delete them yourself. See *Unfinished files*
  in the command-line sign-in guide.
- **Time limit and connection limit of the web listener.** The listener for sign-in and the
  Console waits at most 30 seconds for a request, its line, headers and body together. At
  most 1,000 connections are open at once, or half the files the Controller process may
  open if that is lower. One more closes the connection that has waited longest for its
  request. When every connection is being answered, the new one gets `503` with
  `Retry-After`. At most a fifth of the connections finish a Google sign-in at once; one
  more is asked to load the page again. There is no new setting. See *Connections of the
  listener* in the Google sign-in guide.

- **Sessions of ended logins can be cleaned up (#508).** Each refresh of a login
  adds a session, and rows were never deleted: a login that lasts the default 30
  days has about 2,900. Migration `0055_ended_session_cleanup` stores when a User
  was last active per User instead of reading every session for it, and adds
  indexes for the checks a submission and a sign-out make. With the new
  `NEST_AUTH_SESSION_CLEANUP_INTERVAL` set (off by default; 60 seconds to 30
  days; in the configuration file `[auth] session_cleanup_interval`), the
  Controller deletes the sessions of a login once every session of it is revoked
  or has expired, in batches of up to 1,000 sessions, in the background. A login
  that can still be refreshed keeps every session, so a refresh secret used twice
  is still detected, and a sign-out, a revocation, a disabling or a deletion still
  stops a submission that waits for them. The security audit log and the sign-in
  requests of the command line are kept, and nothing shown to a User or an
  operator changes when sessions are deleted.
  **Measured** (PostgreSQL 16 with default settings, one submission re-check per
  run; median milliseconds by sessions in the login's family):

  | Sessions in the family | 1 | 670 | 2,900 |
  | --- | --- | --- | --- |
  | Before | 0.5 to 0.7 | 2.1 to 2.6 | 7.1 to 7.5 |
  | After | 0.7 to 0.8 | 0.6 to 1.0 | 0.8 to 0.9 |

  The clean-up deleted the 580,000 sessions of 200 ended logins of 2,900 sessions
  each in about 22 seconds, in 200 batches of 98 ms (median). **Upgrade:** the
  migration adds a table, a trigger and indexes only; it deletes nothing and
  changes no existing row. It takes the lock of the sign-in cap and table locks on
  `users`, `user_sessions` and `cli_login_requests` first, and holds them until
  it commits. While it runs, CLI sign-ins, disabling and deleting Users, sign-out
  everywhere and refreshes wait until the migration has finished: 0.7 to 0.9
  seconds in a measurement on 25,000 Users with 725,000 sessions, on a test
  server with `fsync` off, so a lower bound. Submissions wait as well, as they
  lock a User. A deployment that grants per table grants the Controller's role
  `INSERT` and `UPDATE` on the new table `user_last_active` once the migration
  has run, before the Controller starts: its trigger runs at every sign-in and
  refresh with the setting off too, and without the grants they fail. The first
  pass with the setting on deletes ended logins of existing Users in the
  background.
  **Rollback:** restore the backup taken before the upgrade before starting a
  Controller of an earlier version; it does not start on the upgraded database,
  as `nest-db verify` refuses a migration that version does not have. See
  *0055: Sessions of ended logins* in the database docs.

## Console

- **The header's actions wrap below the title on a narrow screen (#460).** In
  a viewport below 1024 px, when the actions in a page's header (a range picker,
  an export button) do not fit beside the title, they take a row of their own
  under the title, right-aligned, and wrap there. Before, they stayed on the row
  of the title: the title was cut short, and on a phone 360 px wide they ran
  past the edge of the screen. A header whose actions fit beside its title is
  as before, at any width. From 1024 px up the header is as before, except
  for the range picker (next entry). Before #538 this held below 640 px only,
  and at 768 px the actions of a usage page ran past the edge of the screen and
  its title was cut short. Other pages change at 768 px only where their
  actions do not fit beside the title. On the execution page that is so for
  most executions, since the width of the execution's ID in the title decides
  whether the *Refresh* button fits: where it does not, it moves below the
  title.
- **The custom dates of a usage page stay inside the screen on a phone
  (#538).** With *Custom* picked, the two date fields and the choice of the
  range are 561 px together, more than the header of a phone holds. Before, the
  *From* field was cut off at the left edge of the screen. Now the range picker
  wraps: the two date fields come first and the choice (*This month*, *Last 30
  days*, *Custom*) sits below them on its own row, 4 px lower, right-aligned.
  This holds on `/usage`, on a Project's usage page and on `/admin/usage`.
  From 1024 px up the picker is on the row of the title where it fits beside
  it, and the header is one row of 44 px. Where it does not fit, which at
  1024 px is the case on a Project's usage page, with its *Export CSV* link
  beside it, only the picker wraps there too: the two date fields stay on the
  row of the title, the choice sits below them, and the header is one line
  taller. Before, the title of that page was cut short at such a width.
- **The Usage page shows an error when Nest's answer cannot be read (#460).**
  The Console checks the shape of the answer of the usage page before it draws
  any figure from it. An answer of the wrong shape, or one that does not come
  within 30 seconds, shows the page's error with *Try again* instead of broken
  figures. While another range is being read, or after its read failed, the
  figures of the range shown before stay on screen and the page says that they
  are from it. Only the newest read counts: an answer or a failure that comes
  after another range was picked, or after the range picked was read again,
  changes nothing. A Project's usage page and the admin usage page get the same
  correction: only the newest of their reads counts. On them, a read made after
  the range changes ends after the same 30 seconds, and their first read has no
  limit.
- **Platform status pages (#455).** *Platform → Platforms* lists the Platform catalog
  (name, slug, operator, scheduler, source, status, CPU-only and default markers), and each
  Platform's page shows its summary at once and loads two separate sections on their own: run
  storage health from `GET /api/admin/platforms/<slug>/storage` (archive, sweep and input deletion
  counts, latest disk check, and why all-zero counts may just mean the scratch features are off)
  and recent interconnect preflight results from
  `GET /api/admin/platforms/<slug>/interconnect?limit=50` (counts by status, latest-result time,
  an oldest-first status strip and a results table that fits a 320 px-wide page). The Console
  checks each answer's shape before showing it, shows an error in that section if an answer is
  malformed, and gives each read 10 seconds before showing a timeout error; one failed or slow
  section never hides the summary or the other section.
- **Runtime settings: import and edit the Console connection (#428 items 1 and 3).**
  *Platform → Runtime settings* shows each deployment setting (`console.*`,
  `limits.*`) with its effective value and source, and every Controller replica's
  lease and drift report. A platform administrator imports the deployment `console`
  section from env/file as version 1 (explicit values only, reason required), then
  edits `console.install_ref`, `controller_address`, `controller_tls` and
  `hosted_profile` with optimistic concurrency, startup validation and
  `settings.imported` / `settings.changed` audit; refused writes are audited as
  `admin.settings.*` with outcome `denied`. Cross-origin refusals of the two
  settings writes are also audited as denied with reason `cross_origin` and no
  request values. Before the import is confirmed, its dialog warns that importing
  fences every earlier Controller release: after the import, every earlier release
  refuses to start on this database. Going back to an earlier release then means
  restoring a backup taken before the import, so take a backup first; this release
  has no settings release or rollback command. Changes apply on the next Console
  render without a restart, env/file values for the section are ignored with a
  drift warning, and an invalid stored version fails closed (`config_invalid`) and
  can be repaired by writing a valid version. Before its first successful read of
  stored settings, a Controller answers `/api/connect` with `503 config_unavailable`
  and never uses env or file values. The Console validates the shape of every
  settings answer and gives settings requests 10 seconds, so a malformed or
  unfinished answer is shown as an error, never as success, and after a timed-out
  or malformed save the page reads the current version before enabling another
  attempt. Values with surrounding whitespace or control characters are refused,
  and a lost unique or sequence version race answers `409 version_conflict`.
  `limits.*` stays read-only. Migration 0046 adds `config_versions`, the immutable
  settings store shared with Platforms (#436 Phase 3), and the replica heartbeat;
  `nest-controller config show --database` reports the source `database vN`. This
  release supports `config_db_settings` and `config_schema_console_v1` (written by
  the import) and refuses to start on any other requirement it does not support.

- **The Release Console derives its install ref (#424).** With
  `NEST_BUILD_CHANNEL=release` (set once in the Release deployment's environment),
  the *Connect* page installs `v` plus the package version when
  `NEST_CONSOLE_INSTALL_REF` and `install_ref` are unset, so no per-release pin is
  needed; a `.dev`, local or post version logs a warning and keeps the commit pin.
  An image built from exactly a `v*` tag (checkout or `NEST_BUILD_TAG` build
  argument) records that tag too. Main and untagged builds keep `main`; the file
  and the environment still win.
- **Platform administrators read the Worker log and Environment build log with
  any Project role** (#430), as the docs said, not only when they may also read
  the run's Output. Output stays with the submitter and Project admins (`403
  role`); a missing platform role is `403 platform_admin_required`; a
  non-member, platform administrator or not, still gets `404` and joins with
  support access. The run page says why a log tab is missing.
- **Worker protocol 7: the worker log no longer holds the call's error text.**
  A function that raises, calls `sys.exit("...")` or raises any other
  `BaseException` leaves only the exception's type in the job log; the message
  and traceback go to the Output and the error record. `sys.exit()` and other
  `BaseException`s are now recorded as the call raising them. A run of an
  earlier worker (protocol 6 or older, including `v0.1.0b1`'s) logged the whole
  exception, so its Worker log also needs permission to read the Output.
  Update a legacy `project/` checkout's `scripts/worker.sbatch` and Nest code
  together; a Controller with a worker bundle runs protocol 7 itself.

- **API tokens and the Usage API (#457).** *Account → API tokens* makes
  personal tokens a service uses to read GPU-hours from `GET /api/v1/usage`
  (grouped by user, Project, Platform, GPU type and day or month, filtered and
  paged). A token reads at most what its owner can at each call, within its
  scopes (`usage.read`; `users.read_identity` for names and emails;
  `admin.usage.read` for platform administrators, 90 days at most) and Projects;
  every token expires within a year and is shown once. *Platform → All API tokens* and
  a user's page list and revoke anyone's. Disabling or deleting a User, or
  revoking all their sessions, revokes their tokens. See *Read GPU usage from a
  service*.
- **CPU-hours beside the GPU-hours (#460).** Every figure of the GPU usage pages,
  their CSV exports and `GET /api/v1/usage` now also carries the CPU-hours of
  the same attempts: CPUs allocated × the time the allocation ran, for jobs with
  or without GPUs (`cpu_hours`, `cpu_seconds`, `cpu_attempts` and what is left
  out of them). It measures what was allocated, not what the job used; a job
  without `cpu=` in its record is left out as `incomplete`, never counted as
  zero. No migration, setting or reader change. See *CPU-hours* in the GPU usage
  docs. On **Platform → Usage** an owner with CPU-hours only, or with work left out
  of them only, is in the `pairs` of the JSON and in the CSV as well, and each
  `pairs` entry carries `cpu_uncounted`. Where either figure leaves an attempt
  out as incomplete, the Console shows the notice for the CPU-hours beside the
  one for the GPU-hours, since it knows only their counts.
- **GPU usage: mixed-type allocations map each type through the inventory**
  (#458 follow-up): accounting recorded from now on keeps each typed GRES's
  logical GPU type, so a job with H100s and A100s counts under the inventory's
  names, not Slurm's. Reads retry a serialization failure up to three times, and
  attempts not counted yet can be grouped by day or month.
- **Traditional Chinese in the Console, on by default (#466).** Every Console
  page is in English and 繁體中文; the account menu, the command palette and the
  sign-in page offer the choice, which is kept in the User's profile, and a
  first visit follows the browser's `Accept-Language`. Operators who want English
  only set `NEST_CONSOLE_LANGUAGES=en` (`languages = ["en"]` under `[console]`):
  the Console is then in English whatever the browser asks for and shows no
  choice. See *Console languages* in the Console docs.

## Interconnect preflight

- **Every GPU call records a preflight result, and `fail` refuses before anything
  runs.** The worker's read-only interconnect preflight now runs before the
  function or ranks start on every GPU call — single-process, single-node and
  multi-node — inside the call's own container, with the Platform's
  `INTERCONNECT_PREFLIGHT_TIMEOUT` (default 60 s, at most 600) as a separate time
  limit for each of the probe and its summary step (worst case about
  2 × (timeout + 10 s)). It records GPU visibility, model, driver and CUDA
  version, ECC/XID state where readable, NVLink state, `nvidia_peermem` (which
  matters only on a multi-node call), RDMA/HCA ports, NCCL/UCX/MPI versions and
  the names of `NCCL_*` variables — never their values, node hostnames, image
  paths, interface names or NVLink topology lines; nodes are numbered and only
  `image_sha256` is stored. Optional unavailable checks are recorded `UNSUPPORTED`
  (never as success) and CPU-only or `off` calls `SKIPPED`. The result uses
  `PASS`, `WARN`, `UNSUPPORTED`, `INCONCLUSIVE` or `SKIPPED`. XID errors are
  always information only and never decide the status, in `warn` and `fail`
  alike: kernel-log timestamps cannot be compared reliably with the job's start
  and the log covers the whole boot and every GPU on the node. ECC and NVLink
  decide the result only when `nvidia-smi` lists the job's own GPUs — it ignores
  `CUDA_VISIBLE_DEVICES`, so the node must list exactly as many GPUs as the job
  holds there and none may be in MIG mode. Otherwise they are information only,
  and a call that would pass records the `gpu_scope_unattributed` reason code:
  on a site that does not limit a job to its GPUs (for example with device
  cgroups), ECC and NVLink are information only for jobs that hold part of a
  node. `nvidia_peermem` counts only for multi-node calls and NVLink only when
  the job holds two or more of the node's GPUs and they are attributed to the
  job, so checks that do not apply to the call's shape do not make it fail or
  show a healthy single-GPU call as `WARN`. In
  `fail` mode a result other than `PASS` refuses single-node and multi-node GPU
  calls with `nest.interconnect.InterconnectPreflightError` before the function
  or ranks start; the message names the node number(s) and the constant phrase
  of the reason code; `warn` records and proceeds. The worker reuses the
  environment's real runtime image SHA-256 when it computes one for the runtime
  identity; when a GPU call has no project environment, it caches a digest for
  preflight provenance only, keyed by image file size, mtime and inode, while the
  runtime identity always hashes the image itself. The probe and summary steps
  each have their own timeout: on a summary timeout or failure `warn` proceeds and
  `fail` refuses. Database migration
  `0056_attempt_interconnect` stores the validated, bounded, sanitized report
  once per final attempt (including fail-mode refusals and failed runs), with
  `recorded_at` from the Controller's own collection clock rather than the
  worker's `finished_at`; older attempts keep no report and are never backfilled.
  The Controller bounds the report's size and JSON nesting depth before parsing
  and lets no collection exception change a run's outcome, logging only its
  type. Retained report text must fit one format table used both by report
  validation and stored reads (fixed lists for statuses, modes, port states,
  link layers, check names and library names; letters, digits, `_`, `-` and `.`
  for device, HCA and provider names, starting with a letter or digit, with `:`
  only in a PCI address; digits with fixed units or separators for rates and
  versions; letters, digits, spaces and `()._+-` for GPU models, starting with
  a letter or digit; no field allows `/`, `\`, `=`, `@`, quotes or line breaks
  except `Gb/sec` in a rate). A value that does not fit is dropped, the rest of
  the report stays, and `dropped_values` counts it without changing a status or
  a run's result; common GPU models (H100, H200, L40S, V100-SXM2, RTX 6000 Ada,
  MIG profiles) and HCA/provider names such as `mlx5_0`, `mlx5_bond_0`,
  `bnxt_re0` and `irdma0` are retained. The report is written inside the job's
  own container and the job's own code can change that file after the preflight.
  Its trust boundary is simple: the report is what the job says about its node; its author can write into it, so it is no proof. `GetExecution`
  (`ExecutionStatus.interconnect`), the SDK,
  `nest execution status` (text and `--json`), the Console run page (status badge
  expanding to per-node details labeled by node number, shape-checked before
  display) and the Platform administrator route
  `GET /api/admin/platforms/<platform>/interconnect` expose it (with
  `dropped_values` in the report); every role that may open the run, including
  a Viewer, sees only this sanitized metadata, never
  user output, log text, hostnames, image paths, interface names, NVLink
  topology lines or `NCCL_*` values. Reports and nodes carry a closed
  `reason_code` beside the constant reason phrase; the execution detail API
  keeps both (`reason` phrase and `reason_code` code), and the new administrator
  route uses `reason_code` for the same closed reason code (or `null`), with the
  same fallback through an older stored report's constant phrase. The Console
  localizes by closed code (resolving a legacy stored report's known constant
  phrase to its code) on the run page, per-node details and the Platform trend
  section, falling back to a generic localized sentence for an unknown reason,
  never the stored English phrase. The administrator route keeps its exact JSON keys and returns
  `attempt_id` as the decimal string of the registry's `bigint` attempt
  identity (never a fabricated UUID). Reports stored in an earlier shape are
  sanitized on read (no hostnames, interface names, NVLink topology lines,
  `NCCL_*` values or image paths reach APIs, the SDK, the CLI or the Console).
  **Upgrading:** an older Controller with this release's worker script does not
  pass arguments 9 to 11 for a single-process GPU call, so the script's defaults
  (`${9:-warn}`, 60 seconds) run: that single-process GPU call is checked and
  writes a preflight report even on a Platform configured `off`, until a current
  Controller submits it. On an older worker script, a GPU call on a `fail`
  Platform is refused with `WorkerProtocolError` before staging. See
  *Interconnect preflight* in the multinode docs.

## Database

- **Controller forward guard (#431, Phase 2b).** Database migration
  `0044_controller_requirements` adds the empty table `controller_requirements`.
  A Controller refuses to start (exit status 3) while it lists a requirement the
  Controller does not support, and `nest-db verify` and `nest-db status` report
  it. This release supports `config_db_settings` and
  `config_schema_console_v1`, written when the deployment `console` section is
  imported; other features' requirements (database-backed Platforms, agent
  transport) remain unsupported until they ship. See *Controller requirements*.
- **Runtime settings storage (#428 items 1 and 3).** Database migration
  `0046_config_versions` adds `config_versions` (immutable, numbered settings
  versions; storing one records `config_db_settings` and
  `config_schema_<section>_v<N>` in `controller_requirements`), and
  `controller_replicas` and `config_drift_reports` for each Controller's lease and
  drift report, written every 30 seconds. The Console's *Runtime settings* page
  imports and edits the deployment `console` section (see *Runtime
  settings* in the database docs). Importing fences every earlier Controller
  release: after the import, every earlier release refuses to start on this
  database, and going back then means restoring a backup taken before the import,
  so take a backup first. Manual SQL inserts into `config_versions` are validated on
  load but are not recorded by a database audit trigger yet.
- **Personal API tokens (#457).** Database migration `0051_api_tokens` adds
  `api_tokens` (salted HMAC-SHA256 per token, never the secret),
  `execution_attempt_accounting.observed_gpu_types` and three partial indexes for
  the GPU-hour reads. Additive; building the indexes reads the accounting table
  once. See *0051: Personal API tokens* in the database docs.
- **Console language (#466).** Database migration `0052_user_locale` adds the
  nullable `users.locale`, the Console language a User chose. Additive. See
  *0052: Console language* in the database docs.
- **Package downloads (#435).** Database migration `0053_package_downloads` adds five
  tables for Platforms whose compute nodes have no network. Additive, and empty until
  a Platform has a wheel store, which this release doesn't accept yet. See *0053:
  Package downloads* in the database docs.

## Environment builds

- **A node that can't run builds has its own exit status, 9 (#435).** The build ended
  with 1 before, like a failed installation. When Slurm's accounting reports 9, the
  Controller attributes the failure to the operator, as it does for a missing
  `apptainer` (4): it logs the reason and the node, suggests `ENV_BUILD_EXCLUDE`, and
  counts the build as `side="operator"`, so the `NestEnvBuildOperatorFailure` alert
  fires. Operator lines are filtered for members. The alert's text changed: render and
  provision the rules again. Deploy the `scripts/` (the worker bundle) and the
  Controller of the same commit. See *A node that can't run builds* in the deploy docs.

## File transfer

- **File transfer, part 1 (#527).** Nothing changes yet: file transfer is off by default
  (`NEST_FILES_BACKEND=none`). The settings of the S3 file store are read and checked:
  `NEST_FILES_LINK_SECONDS` (60 to 900 seconds, 900 by default), the `[files]` and `[files.s3]`
  sections of the config file, and the `NEST_FILES_S3_*` settings, which need a bucket
  and credentials of their own, not the run archive's: the bucket name must differ from
  the archive's, whatever the endpoint. With `NEST_FILES_BACKEND=s3` the Controller
  refuses to start until file transfer is complete, and no setting turns the refusal off.
  `s3` also needs `NEST_FILES_S3_ENCRYPTION_AT_REST=true`, the operator's statement that the
  storage service encrypts stored data at rest, which no API call can show. A client for the
  file store is new: it makes links for one file, signed for its key, its size and its sha256,
  that cannot overwrite an existing file, and it checks the store: Object Lock, versioning,
  the default encryption rule, and whether uploads through a link follow what the link
  signed (wrong bytes, a second upload of the file, a signed header left out, a changed
  signature and a body longer than the link was signed for). It removes the files the check
  wrote with all their versions, after reading every page of their listing. A check ends in
  `passed`, `refused` (a wrong or unsupported answer: 501, a redirect, an answer that cannot
  be read, or a store that accepts an upload a link did not sign) or `not reachable` (a
  connection error, a timeout or an answer of 500 or above). The loggers of the SDK's
  libraries are kept at `INFO` or stricter, as their DEBUG records hold a link's signature.
  The check is not run at the Controller's start yet, and with `NEST_FILES_BACKEND=s3` the
  Controller refuses to start until file transfer is complete; no setting turns the
  refusal off.
- **S3 endpoints (#527).** An endpoint that names a port which is not a number from 1 to
  65535 (`:0`, `:99999`, `:abc`), or a host in brackets that is not closed
  (`https://[::1`), is refused with a message, for the run archive and for the file store
  alike. Before, the port was not checked when the settings were read, and the host in
  brackets raised an error.
- **File transfer, part 2 (#527).** Nothing changes for users yet. The format of a
  file set is fixed in `nest.manifest` and documented: a manifest of JSON pages, each
  with at most 1,000 records and 1 MiB, for at most 100,000 files, 1,000 pages and
  128 MiB of pages together. A file of at most 64 MiB is one part; a larger file is
  cut into 64 MiB parts, and above 625 GiB the part grows so that no file has more
  than 10,000 parts. A file over 10,000 × 5 GiB is refused. Paths are relative, with
  `/` between names, and a symbolic link, a control character and a path that is
  also a directory are refused. Every hash is SHA-256; the hash of a manifest is
  taken over the raw 32 bytes of its page hashes. The Controller reads a page and
  refuses what is not of this exact form. No RPC, no CLI and no migration: the
  manifest is not sent or stored yet. See *File sets: the manifest, paths and
  hashes*.

- **File transfer, part 3a (#527).** Nothing changes for users yet: no command and no
  call of the SDK makes a file set before part 3b. The database learns what the Controller
  keeps about a file set (migration `0057_file_sets`): the days of retention a Project sets for
  itself, each file set with its state and its totals, and each page of a manifest the
  Controller accepted, by its hash. The database itself holds the moves of a state: every
  state but `deleted` can go to `deleting`, a sealed set keeps its hash and its totals,
  and an accepted page never changes. Nothing that names a user's files is stored: the
  pages that hold the paths stay in the file store. Two settings of the deployment are
  read: `NEST_FILES_PROJECT_BYTES` (500 GB, which is 500 × 10^9 bytes, by default) is the
  most the file sets of a Project hold together, counting the pages of their manifests,
  and `NEST_FILES_RETENTION_DAYS` (30 by default, from 1 to 90) is how many days a sealed
  file set that is not kept stays. Deleting a Project works as before; its file sets count
  as expired, and the sweep of PR 9 deletes them.

- **File transfer, part 3b (#527).** Nothing changes for users yet: no command and no
  call of the SDK reaches a file set before the next parts. The Controller now has a
  service, `nest.authz.FileSetService`, that decides who may make a file set, see it,
  read its list of files, send a page of its manifest, seal it, mark it kept, ask for its
  deletion and remove its names, and that records each allowed act in the security audit
  log: `file_set.created`, `file_set.sealed`, `file_set.keep_changed`,
  `file_set.delete_requested` and `file_set.names_removed`. The User who made a file set
  keeps the rights of its maker when their role changes; see *File sets* on the page of
  Projects. A User who is not a member of the Project gets the answer of a file set that
  does not exist. No migration: the rules of migration `0057_file_sets` are as before.
- **File transfer, part 4a-1 (#527).** Nothing changes for users yet: no command and no
  call of the SDK reaches a file set before the calls of the protocol come. The Controller
  now reads the bytes of a page: `nest.authz.FileSetService` takes a page as the page
  itself, writes it to the file store and then accepts it, gives upload links for a page
  the Controller accepted while the file set is `uploading`, and answers which files of
  such a page are not in the file store yet. Every member of a Project can list its file
  sets, 100 at a time; the label comes only with the right to read the names. A file is at
  most 64 MiB. One audit event is added, `file_set.links.issued`, for upload links; a
  listing of the sets of a Project and a question about missing files are not recorded. A
  file store that cannot be reached or that refuses gives "unavailable, try again" and
  nothing changes. The download of files, the check at a seal and the calls of the
  protocol, the SDK and the CLI come with the next parts. Migration
  `0058_file_set_activity` replaces the function of the trigger that counts a page: a
  page accepted now writes its time of last activity in the same way as a link of an
  upload does, so that a page accepted after a wait for a lock is not refused by the
  trigger. No table and no column change. See *0058: The time of activity of a page
  accepted* in the database docs.

- **File transfer, part 4a-2 (#527).** Nothing changes for users yet: no call of the
  protocol, the SDK or the CLI reaches these acts. `nest.authz.FileSetService` now
  answers the file list of a file set that is `ready`, one page of the manifest at a
  time, and gives download links for a page; each record holds the place of its file,
  its path, its size and its SHA-256. A seal checks the files in the file store
  against the manifest before the file set becomes `ready`: every page read must hash
  to the page the Controller accepted, and every file must be there with the size of
  its record. A check that fails changes nothing, and its error says how many files
  are wrong and the first of them by their place. If a page in the file store is not
  the page the Controller accepted or is no longer there, or the file store holds
  an object the manifest does not list, or a file is there with another size than
  its record, or an object of the set is under a key that is not a place of six
  digits, or the pages break a rule that holds over all of them together, the
  error says to delete the file set and to start a new one, and the Controller
  logs a warning with the ID of the set. Each of those is named before the files
  that are missing. One check runs in a
  Controller at a time, on the thread that serves the call: a second caller gets
  "try again later" at once, and a seal of a large set can hold one thread of the
  server for a while. A seal asked again with the same hash and the same mark of
  keeping answers the sealed set, also when the first seal of the set was still
  being checked. Two audit events are written: `file_set.listed`
  for each page of the file list that is read, and `file_set.links.issued` with the
  direction `download` for download links. No migration.
- **The days of a Project (#527).** Nothing changes for users yet: no call reaches
  the act. Through the service of the Controller, an Owner or an Admin of a Project
  sets how many days the file sets of their Project stay, from 1 to 90, or clears the
  number so that the days of the deployment apply. Each change is recorded once as
  `project.file_settings.updated`, with the days before and after; where the days
  of the deployment apply, the row holds the word `"default"`. Asking for the
  days the Project already has changes nothing. A lower number does not move the
  time of a file set that is sealed. A file set whose "kept" mark is taken away
  later gets its time from the days that apply then, counted from its seal, so it
  can expire at once. No migration.
- **File transfer, part 4b-1 (#527).** Nothing changes for users yet: no call of
  the SDK and no command of the CLI reaches a file set before the next parts.
  The Controller now serves six calls of its protocol on file sets:
  `CreateFileSet`, `GetFileSet`, `PutFileSetPage`, `GetFileSetUploadLinks`,
  `GetFileSetMissingFiles` and `SealFileSet`. They run
  `nest.authz.FileSetService`, so the rights, the limits and the audit events
  are those of the parts before, and each refusal sets `nest-error-kind`. When
  the files in the file store are not those of the manifest at a seal, the
  answer also carries, as three trailing metadata, the first places of the
  files, how many there are and whether sending them again can help. A file
  store that is off, cannot be reached or refuses answers "unavailable, try
  again". An answer of upload links is cut in pieces of at most 3 MiB. The
  row of an allowed act on a file set now says where its call came from, as
  the row of a refusal does: `grpc` over gRPC, with the ID of the request
  and the address of the client, and `controller` when the Controller does
  the act on its own. Before, it said `database`. The seven other calls,
  the SDK and the CLI come with the next parts. No migration.
- **File transfer, part 4b-1b (#527).** Nothing changes for users of the SDK
  or of the CLI yet: no call of the SDK and no command of the CLI reaches a
  file set before the next parts. The Controller now serves the seven other
  calls of its protocol on file sets, so a client that speaks gRPC can call
  them: `ListFileSets` (the file sets of a Project, newest first, 100 at a
  time, with what they hold together in bytes on the first page),
  `GetFileSetPages` (the hash of each page of the manifest),
  `GetFileSetFiles` (the file list of a set that is `ready`, one page of the
  manifest at a time), `GetFileSetDownloadLinks` (the download links of one
  page, cut when its links alone pass 3 MiB), `SetFileSetKept`, `GetProjectFileDays`
  (the days that apply to a file set of the Project, for every member) and
  `DeleteFileSet` (with or without the names of the set). They run
  `nest.authz.FileSetService` under the rights of the parts before, and each
  refusal sets `nest-error-kind`. As the six calls before them, the seven
  end with `FAILED_PRECONDITION` and the kind `file_sets_unavailable` on a
  Controller that has no database or has authentication off, and an error
  the Controller did not expect ends them with `INTERNAL` and one fixed
  sentence. `ListFileSets` and `GetProjectFileDays` write no row in the audit
  log when they are allowed, and `GetFileSetPages` writes none either, since
  its answer holds no name of a file; the other four write the rows the parts
  before named, with where the call came from, and their lines are written
  after the transaction of the act. No migration.
- **File transfer, part 4b-1b: a deletion asked again (#527).** `DeleteFileSet`
  on a file set whose deletion was asked answers the set as it stands and writes
  no row in the audit log, as nothing changed. With `remove_names`, when the
  names are still there on a file set that is `deleting` or `deleted`, the names
  are removed and `file_set.names_removed` is written alone. A file set that is
  `deleted` is not deleted again, unless the call removes names that are still
  there. The right is checked first in every case. No migration.
- **File transfer, part 4b-1b: a kept mark asked for again (#527).** A call
  of `SetFileSetKept` that asks for the mark the file set has already changes
  nothing: the file set is answered as it stands, its row does not change and
  no row is written in the audit log. The time of expiry is set from the days
  of the Project only when a kept file set stops being kept. No migration.
- **File transfer, part 4b-1b: the kind `file_store_off` (#527).** On a Controller
  that has the file store off, a call that needs the file store answers
  `UNAVAILABLE` with the kind `file_store_off` and the message "This Controller
  has the file store off. Ask the operator to turn it on." A file store that is
  set but cannot be reached or that refuses keeps the kind `file_store`, with
  "unavailable, try again". No migration.
- **File transfer, part 4b-2a (#527).** The SDK now reads the file sets of a
  Project: `nest.file_set(file_set_id)` answers one file set,
  `nest.file_sets()` answers them newest first, 100 at a time, and
  `nest.project_file_days()` answers how many days a file set that is not kept
  stays. Each needs a session of a User and names the Project of the call. A
  call on a file set that the Controller refuses raises one of nine classes
  under `nest.errors.FileSetError`, with the message of the Controller as it
  was sent; a link to a file is written to no log. On file sets the SDK sends
  20 calls at once, then 20 more at once every 5 seconds (4 calls a second on
  average), at one rate for the process. After the Controller refused a call
  for its rate, the SDK sends it again: at most 8 times with the kind
  `rate_limited`, at most 3 times with no kind, and each count is for one
  call alone. A call that changes a file set is sent again only after a
  refusal with the kind `rate_limited`; when such a call ends and its answer
  does not say whether it ran, `nest.errors.FileSetUnknownError` is raised.
  The message of the Controller comes through only with a kind it names on a
  call on file sets; with none, or with any other kind, the error has a text
  Nest writes itself, and nothing of the call that ended is chained to an error.
  A seal has a deadline of 300 seconds and is asked again for at most 20
  minutes, and no call of it is sent or ends after them. Still no file goes
  through a link, so a folder cannot be sent from end to end before the next
  parts. See *File sets* on the pages of the SDK and of the errors. No migration.
- **File transfer, part 4b-2b (#527).** The SDK now sends a folder from end to
  end. `nest.send_files(directory, *, label="", file_set_id=None, jobs=4,
  exclude=())` walks the folder, makes a file set, puts the pages of its
  manifest, sends each file through its link and seals the set, and answers the
  file set in the state `ready`. With `file_set_id` it takes up again a set
  that was not sealed and sends only the pages the set did not accept and the
  files it has not got; a folder that is no longer the one of the set raises
  `FileChangedError` and sends nothing. Files are sent at most `jobs` at a
  time (from 1 to 16). `exclude=` takes patterns on the paths of the files and
  leaves the matching files out. One line on stderr says how many files and
  bytes are sent, before the first call. A link the file store refused is asked
  for again, three times in all. Three errors made on the machine of the user
  are added: `InvalidManifestError`, `FileChangedError` and `FileTransferError`.
  No command of the command line sends a folder before the next parts. No
  migration. See *Send a folder* on the page of the SDK and *Errors made on
  your machine* on the page of the errors.
- **File transfer, part 4b-2b: the wait for a new file (#527).** Before a file
  is hashed, the SDK now waits until it is two seconds old, at most three
  seconds for one file and none for an older file, so that a rewrite of the
  same size inside the second of its last change is seen on a file system that
  keeps whole seconds. A file that is still too new then ends the send with
  `InvalidManifestError`. The wait does not close every case: see *A file
  changed just before the send* on the page of the SDK. No migration.
- **File transfer, part 4b-2d: a file is tried again (#527).** When the file
  store cannot be reached, a try times out (also while a TLS connection is
  made), the connection breaks in the middle, the store answers 429, 500,
  502, 503 or 504, or a download is shorter than the size of the file,
  `nest.send_files()` and `nest.download_files()` now make the try again
  through the same link and from the start of the file, three times in all,
  after pauses of about a second and then of about four seconds. Ctrl+C, or
  the failure of another file, ends a pause at once. Nothing else is tried
  again: a refused link goes on as before, with a new link, and any other
  failure ends the file with its error of before; only the error after the
  third failed try says how many tries were made. A link that no request can
  be made for, as one with no host, a port that is no number or a space or a
  character of control, and a file that cannot be read, end the file at once
  with an error that says so. No setting and no migration. See *A file tried
  again* on the page of the SDK.
- **File transfer, part 4b-3a: file sets on the command line (#527).**
  `nest files upload DIR` sends a folder, with repeatable `--exclude` patterns
  and `--resume ID` to take an upload up again; `nest files download ID DIR`
  reads one back and reports files written and already present. `nest files
  list` and `nest files show ID` report state, file and byte counts, the
  manifest hash, kept state and expiry, one page at a time. Each command takes
  `--json`; results go to stdout, diagnostics to stderr, and no signed link is
  printed. Continuations name the CLI command and repeat every exclude. The
  `FileSet` response and SDK model now carry optional manifest hash, kept and
  expiry fields; an older Controller leaves them unknown. Listing individual
  files, `keep`, `delete` and `days` are not in this part. No migration.
- **File transfer, part 4b-3b: inspect, keep and delete file sets (#527).**
  `nest files files ID [--page N]` lists one manifest page, `nest files keep ID
  [--off]` changes the kept mark, `nest files delete ID [--remove-names]
  [--yes]` asks for deletion, and `nest files days` reports retention. Files
  and days have JSON output; keep and delete do not. Deletion validates its ID
  locally and otherwise requires an interactive trimmed `y`/`yes`, with no
  request after refusal, EOF, nonterminal wrong use or a prompt interrupted by
  Ctrl+C. Retry advice now
  follows structured transient errors, including timeouts and no-room errors;
  permanent refusals and TLS certificate failures get none. Resume counts
  explicitly describe the whole folder, not necessarily files sent again.
  No protocol or migration change.

## Run archive

- **Run archive, Phase 1 (#392, #431).** Do not enable it on a deployment yet:
  the Controller refuses to start with an archive unless
  `NEST_ARCHIVE_ALLOW_UNSAFE=1` (development and tests only). Off by default: with
  `NEST_ARCHIVE_BACKEND=none` nothing changes. With `local` (development and
  tests only), a background archiver copies each finished Mode A run's output,
  worker and build logs, result and source archive (never `input.pkl`) into
  `NEST_ARCHIVE_LOCAL_DIR`, verified by size and sha256, with a manifest per log
  stream (256 MiB per stream: head and tail, gap recorded), and keeps a masked
  excerpt of at most 64 KiB per stream in the database. Reads fall back to the
  archive, then the excerpt, only when the cluster file is missing, under the
  same access rules. `run.read` audit events gain `source` (`cluster`, `archive`
  or `excerpt`), and so do `GetExecutionLog` (field 11), the SDK's
  `ExecutionLog.source`, `nest execution logs` (a note on stderr, `source` in
  `--json`) and the Console's log routes. Nothing is deleted from the cluster and nothing in the archive
  expires. Database migration `0045_run_archive` adds four tables, empty while
  the archive is off. See *For operators: run archive*.
- **Run archive gates, Phase 2 (#431).** Every fenced archive write also checks
  that its lease has not run out, so an archiver whose lease expired writes
  nothing even before another claims the run. A file is identified by device,
  inode and its modification and change times to the nanosecond, at every read
  and once more after the last, so a same-size rewrite is refused, and so is a
  file the login node cannot identify. Worker and build jobs submitted through
  the Execution Registry now write their Slurm output into the attempt's own
  directory (`jobs/<execution ID>/attempts/<n>/worker-<job>.out`, `env-<job>.out`)
  through `sbatch --output`, so a reused Slurm job ID can never make the archive
  keep another Project's log; reads of those logs go there too. A worker or
  build log written before this release is refused by the archive
  (`provenance_mismatch`), without being read, and the run is never changed.
  The gates are necessary but not sufficient: enabling the archive still needs
  `NEST_ARCHIVE_ALLOW_UNSAFE=1` until the durable backend and the verified sweep
  land, and `local` always needs it. Database migration
  `0047_attempt_log_paths` adds `execution_attempts.worker_log_in_attempt` and
  `build_log_in_attempt` (both `false` for existing attempts).
- **S3 backend and verified sweep, Phase 2 (#431).** `NEST_ARCHIVE_BACKEND=s3`
  archives into an S3-compatible bucket (`NEST_ARCHIVE_S3_BUCKET`, `_REGION`,
  `_ENDPOINT`, `_PATH_STYLE`, `_PREFIX`, `_ACCESS_KEY_ID` and
  `_SECRET_ACCESS_KEY[_FILE]`). It needs the new optional `s3` extra
  (`cerulean-nest[s3]`, boto3), which the Controller image installs; nothing
  imports it otherwise. Each object is sent with its sha256 and
  `If-None-Match: *`, then verified by reading it back. `s3` starts without
  `NEST_ARCHIVE_ALLOW_UNSAFE`; `local` still needs it. The verified sweep
  (`NEST_ARCHIVE_SWEEP`, off by default) deletes a run's cluster copies of
  files the archive holds whole, `NEST_RETENTION_DAYS` after the run ended and
  was archived, only once the archived bytes and the cluster file both match
  the recorded size and sha256; any mismatch keeps the run's remaining files
  for good. A sweep that stops between making its private directory and
  moving the file into it no longer makes the next one refuse the run for
  good: the empty directory it leaves beside the file is not a quarantine
  and stays there, so the next goes on. A directory beside the file that
  holds something still refuses the run. A sweep that finds the cluster file
  gone and one directory of the quarantine's shape beside it answers
  `missing` and leaves that directory as it is: it removes neither a file
  named `t` in it nor the directory when it is empty, because nothing says
  that Nest made them. An operator looks at what such a directory holds and
  removes it by hand when nothing there is needed. A file `t` in
  such a directory counts as Nest's mark only when it is an empty regular
  file that is not a link and has a link count of exactly 1, read without
  following links; when it is there and is not, the sweep refuses the run and
  touches nothing in the directory. A sweep stopped while it removes an
  emptied file and its mark can leave the directory with that mark alone,
  empty; the next sweep answers `missing` for the file, and the leftover is
  safe to remove. When the sweep makes its mark, a `t` that it finds is
  taken as the mark without another check; `set -C` refuses only a regular
  file or a dangling link under that name, and the sweep stops then. Anything
  else put there in that moment falls under the same window: it can leave no
  mark, or block the sweep until its timeout. The name windows of the two
  names it removes by name, `f` and `t`, at three points (the emptied file
  and its mark after a truncation and in the recovery of an emptied
  quarantine, and the quarantined name in a restore) are accepted as a
  limit: a file put under one of those names inside the private directory,
  between the last check and the removal, is removed unverified. Only a
  process running as the HPC identity can put a file there. A hard link
  made between the last read of the link count and the truncation is
  emptied with the checked file, and the audit does not show it; the
  archived bytes are destroyed only through the checked descriptor. It is
  not yet safe to enable: a Controller with the sweep on refuses to start
  unless `NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE=true` (development and test only)
  until its enablement gates, listed in the run archive
  documentation, are resolved. `NEST_RETENTION_DAYS` is no longer reserved: it is required by the
  sweep and has no effect without it. `NEST_SLURM_WORKDIR`
  (`NEST_PLATFORM_<ID>_WORKDIR`) is now checked at startup for the characters an
  `sbatch --output` path allows. Database migration `0048_run_archive_sweep`
  adds the sweep's outcome to `run_archive_jobs`.
- **Scratch maintenance and storage reporting, Phase 2 (#431).** Three
  Controller tasks, each off by default and needing the Execution Registry:
  `NEST_INPUT_DELETE_AT_TERMINAL=true` deletes each final attempt's
  `input.pkl` (only that file, only in the attempt's own directory, never a
  live attempt's; only once Slurm accounting settles its job in a listed final
  state, and after its archive when the archive is on);
  `NEST_ENV_GC_DAYS` removes environments unused for that many days and stale
  runtimes, only when the database knows the environment, no live execution
  asks for it, and its use mark on the login node (renewed by every cache hit
  under a shared lock) is as old; `NEST_DISK_CHECK` reports how full the work
  file systems are against `NEST_DISK_HIGH_PERCENT` and
  `NEST_DISK_CRITICAL_PERCENT`. The run archive, the sweep and these tasks now
  write bounded `nest.signal` lines that `scripts/nest-monitor.py` counts
  (`nest_run_archive_total`, `nest_run_sweep_total`,
  `nest_input_deletions_total`, `nest_env_gc_total`, `nest_disk_checks_total`),
  and `GET /api/admin/platforms/<platform>/storage` gives platform
  administrators the counts and the latest disk level. With
  `NEST_ENV_GC_DAYS` set, cache hits renew `environments/<id>/.last-used`
  under a shared lock and so need write access to `environments/`; without it
  a cache hit only reads, as before. Input deletion and environment GC are not
  yet safe to enable on a deployment (Slurm can requeue a job after it is
  recorded final), so the Controller refuses either unless
  `NEST_MAINTENANCE_ALLOW_UNSAFE=true` is set, for development and test only.
  Database migration
  `0049_scratch_maintenance` adds `attempt_input_deletions` and
  `platform_disk_reports`.

- **Scratch maintenance review findings (#454).** No setting changes; both
  tasks stay off and behind `NEST_MAINTENANCE_ALLOW_UNSAFE`.
  - Input deletion: the walk that decides whether an absent attempt directory
    is `missing` stops at the work directory, so it cannot run without end
    when the work directory has disappeared. The removal of `input.pkl` keeps
    an accepted limit: between the check that it is a regular file and its
    removal, another writer of the attempt's directory can change what has
    that name. The removal never follows a link and never leaves the attempt's
    directory.
  - Environment GC records (signals and the audit count) what each command
    removed as soon as its answer arrives, so a later command that fails does
    not lose the record of what was removed before it. One command now removes
    at most 16 stale runtimes of an environment and leaves the rest for a later
    pass, so its answer cannot overflow on runtime lines, where it overflowed
    before when an environment had more. When a command fails or times out,
    the removals whose lines arrived whole are still recorded.
  - Stated limits, to be fixed in later changes: removals whose lines never
    reached the Controller cannot be audited; the listing of environments
    stops at 20,000 names without saying so; and `environments/.gc-trash` can
    be replaced after its check.
- **The S3 settings are handled like the other credentials.** No setting changes.
- **Nest's messages about a secret's file name the setting, not its value.** That covers a
  setting that names the file of a password, private key, client secret or the certificate
  of the Controller or of its database client, such as `NEST_DATABASE_PASSWORD_FILE`. `nest-controller config show` shows the path only if
  that file exists, otherwise `<set, but no such file>` or `<set, but not an absolute
  path>`. No setting changes.
- **The Controller warns at startup about a secret of fewer than 8 characters,** which
  can't be masked in its logs. The warning names the setting, not the secret or its length.

- **Environment GC looks twice (#435).** This changes `NEST_ENV_GC_DAYS` on
  every Platform; it stays off by default and behind
  `NEST_MAINTENANCE_ALLOW_UNSAFE`. After an environment or a runtime is moved
  away, its use mark is read again, and it is put back if a run renewed the mark
  since the first look. The database is read again before each login-node command
  (at most 400 environments) instead of once for the whole pass. If a directory
  can't be put back, the command fails, deletes nothing and records it as stranded
  (a count in `environment.collected`, and `nest_env_gc_total{outcome="stranded"}`).
  GC only renames, never copies: it moves nothing when `.gc-trash` is on another file
  system, keeps an environment whose `runtimes` is, stops when a move turns out to
  be a copy, and never deletes what is on another file system.
- **Environment GC keeps what can't be built again (#435).** Only on Platforms
  with a package store, which can't be turned on yet. There it removes an
  environment only if a check found that its lock has a wheel that fits for every
  package and that the store's size limits allow them, for every architecture it
  was used on. Without an inventory it removes none there. It has up to 50 unknown
  ones checked in the background after each pass. A run whose ready environment is
  removed before it is admitted now waits once more and builds it, instead of
  failing.

## Platforms

- **SingularityCE (#485).** A new per-Platform setting,
  `NEST_PLATFORM_<ID>_CONTAINER_EXECUTABLE` (`NEST_SLURM_CONTAINER_EXECUTABLE`),
  names the container program every job runs: `apptainer` (the default),
  `singularity` (SingularityCE 4 or later), or an absolute path to either; anything
  else is refused at startup, and no caller can set it. SingularityCE runs with
  `--no-oci` and the same options as Apptainer, and reads only the
  `SINGULARITY*` host variables, a subset of what Apptainer reads.
  `ENV_BUILD_APPTAINER` keeps working and overrides it for environment builds only
  (it is now unset by default, which means "run `CONTAINER_EXECUTABLE`"). A missing
  program fails the job naming itself and the setting. With the setting unset,
  submissions, script arguments and container commands are unchanged and no
  environment is rebuilt; the new Controller version stages its new worker bundle
  once, as every version does. A legacy checkout whose `worker.sbatch` predates the
  setting refuses calls on a Platform that sets it, before anything is built.

- **CPU-only Platforms (#460).** A new per-Platform setting,
  `NEST_PLATFORM_<ID>_GPU=available|none` (`NEST_SLURM_GPU` in the single-Platform
  form), defaults to `available`, so existing Platforms are unchanged. On `none`,
  startup requires `PARTITION`, `ACCOUNT` and `MEMORY_PER_CPU` and refuses every
  GPU-only setting (`MEMORY_PER_GPU`, `MAX_GPUS`, the GPU type inventory and so
  `partition="auto"`, `CPU_PARTITION`, `CPU_ONLY_ON_GPU_PARTITION`, `ENV_BUILD_GPUS`
  above 0). Worker jobs, distributed or not, carry no GPU directive at all: they
  run a copy of `worker.sbatch` without its `#SBATCH` GPU default and get no GPU
  flag. A call with `gpu` above 0 is refused with `FAILED_PRECONDITION`
  (`platform_has_no_gpu`) before anything is registered or submitted, and GPU
  limits and per-type caps are not evaluated there. A `SubmitJob` script whose
  `#SBATCH` (or legacy `#SLURM`) directives ask for GPUs (`--gres=gpu:2`, `--gres gpu:1`, `--gpus*`,
  `-G 1`, `--gres=tmp:1,gpu:1`, and GPU shares: `--gres=shard:1`,
  `--gres=mps:50`, `--tres-per-task=gres/gpu=1`) is refused the same way before it is
  registered, even with `gpu=0`. A script with `#PBS` or `#BSUB` lines, which
  `sbatch` would translate, is refused (`unsupported_batch_directive`), and every
  job there is submitted with `--ignore-pbs`. A script with `\r` (DOS line ends),
  `\v`, `\f` or NUL is refused (`unsupported_batch_characters`), and so is one
  whose `#SBATCH` lines leave a strict grammar (plain `-x`, `-x value`, `--name`,
  `--name=value` or `--name value` tokens; no quotes, escapes, `$`, `` ` `` or `#`
  comments; `unsupported_batch_directive`, naming the line), and so is any
  directive option outside a closed allowlist matched exactly
  (`-J`/`--job-name`, `-N`, `-n`, `--ntasks-per-node`, `-c`, `--mem`,
  `--mem-per-cpu`, `-t`, `-o`, `-e`, `-a`, `-d`, `--open-mode`, `--mail-type`,
  `--mail-user`, `--comment`, `--signal`, `--requeue`, `--no-requeue`, `-D`,
  `--export`; `unsupported_batch_option`, naming the line and option): partition,
  account, exclusivity, node selection, reservations and every other GRES and TRES
  option, and an `--export` item naming an `SBATCH_*`, `SLURM_*`, `SALLOC_*` or
  `SRUN_*` variable. The allowlist is widened only through an issue. These checks are a guard, not the security boundary: a trusted script's
  own commands can still call `sbatch` or `srun`. The definitive Nest guard,
  a command-line GPU override after a site dry-run, is tracked in #468. Any other script is submitted as
  exactly the bytes checked. Every `sbatch` there first unsets the login shell's
  `SBATCH_*`, `SLURM_*` (except `SLURM_CONF`), `SALLOC_*` and `SRUN_*` variables,
  and runs every command of the submission, `sbatch` included, through `command`
  after removing every alias and the functions named as them; nothing is submitted
  if any step fails. The account's rc files are
  outside Nest's trust boundary: set its login shell to `/bin/sh`, or keep them
  unwritable by jobs. **Before enabling a GPU-less
  Platform**, the operator's live check must confirm that its Slurm account(s) and
  QoS reach no GPU partition or GPU GRES, that the submission environment passes
  no such variables, and that a `--test-only` GPU request with that account is
  rejected by the site; otherwise the Platform stays disabled or is marked
  GPU-capable (see
  [Enabling a CPU-only Platform](../source/configuration.md#enabling-a-cpu-only-platform)). A Slurm profile whose exclusive nodes declare GPUs refuses
  startup. `memory=` above CPUs times
  `MEMORY_PER_CPU` is refused (`shape_memory_per_cpu`), and a job `sbatch` refuses
  fails with `slurm_submission_refused` and Slurm's sanitized reason. Database
  migration `0050_platform_gpu` adds `hpc_platforms.gpu` (`available` for every
  existing row); the Platforms API, `nest platforms` and the Console show "CPU
  only". GPU Platforms submit exactly as before.

- **Platforms whose compute nodes have no network (#435, Phase 1).** A new
  per-Platform setting, `NEST_PLATFORM_<ID>_COMPUTE_NETWORK=full|none`
  (`NEST_SLURM_COMPUTE_NETWORK` in the single-Platform form), defaults to `full`,
  so existing Platforms are unchanged. It is validated at startup and recorded with
  the Platform: database migration `0043_platform_compute_network` adds
  `hpc_platforms.compute_network` (`full` for every existing row). On `none`, the
  Console's *Connect* and run pages say the compute nodes have no internet access,
  the Platforms API and `nest platforms` report it, the SDK warns once per session,
  environment builds run `uv sync` offline and fail fast when it fails (exit status
  5, reserved to that branch and read from Slurm accounting), and a recognised network error gets a
  hint from its recorded exception type. The build script takes a fifth argument,
  so deploy `scripts/` (the worker bundle) of the same commit. See *Run where
  compute nodes have no network*.
- **The Slurm benchmark harness starts each job from a structured runner and
  proves the runtime it used, inside the job (#167).** The matrix's `runner` is an
  object (`nest.bench.matrix/v2`), no longer a command line: the Platform's
  container program (`apptainer`, `singularity` or an absolute path to either),
  the image file and the environment lock by absolute path and SHA-256, the
  SHA-256 of the image's Python interpreter, the options `--nv` and `--no-oci`,
  and the interpreter uv starts in the lock's project, isolated (`-I`) in a
  container with a clean environment and a fixed list of variables, passed
  under the container program's own `APPTAINERENV_` or `SINGULARITYENV_` prefix
  and never with `--env`. Before the
  first workload step, every rank hashes, from inside its container, the image
  file the container runtime reports it started, the approved lock and the real
  file behind `sys.executable`, checks that the process imports only from the
  interpreter's own library and the environment's site directories, where
  every file is one an installed distribution's `RECORD` lists, checks that
  the interpreter's Python version, machine and system are those the runner's
  `target` names, and checks that its environment is the lock's project
  environment and holds exactly the packages the plan names for the job's
  platform. The lock's SHA-256 is compared with the matrix's before and after
  planning. Planning asks uv, in two steps, which packages the lock installs
  for the platform and Python version the runner's `target` names (its default
  groups and no extra, as `uv sync` installs them); the plan holds that list
  (`runner.packages`), the approval covers it and the approval's reader holds
  each job's proof to it. A rank
  that cannot prove each of them ends the job before any workload, and the
  submission ledger names the reason. Before each workload step, the step's
  process compares the runtime it finds with its rank's proof: the image file,
  the lock and the environment, then the interpreter's file, its import path
  and the packages its environment holds, read again; when they differ
  the step writes no measurements and its records say `unavailable`, and the
  job ends `FAILED`. A step records the versions of its environment, which
  imports `torch` and `numpy`, only after its proof holds; a refused step
  imports nothing and its record has `versions` null. A reader of a proof record or of a workload record refuses
  one of another shape by name. The report (`nest.bench.report/v3`) carries
  the proof under `proof` (what was approved and what each job's ranks
  established) and refuses a run whose proof differs; the plan is
  `nest.bench.plan/v3` and the accounting record `nest.bench.accounting/v2`.
  **Compatibility:** a plan or accounting record made with the earlier schemas
  is refused, so a plan made before this change needs a new plan, approval and GO
  before any live batch. No live job was run or authorised by this change. Docs:
  *Benchmark Slurm launch settings for performance profiles*.

## Offline packages

- **The lock-reading child is confined with Landlock where the kernel supports it
  (#500).** For Platforms without a compute network, the Controller reads a user's
  `uv.lock` in a separate child process. On Linux 5.13 or later with Landlock enabled
  and its syscalls allowed by the container, that child and `uv` can open only the
  selection's temporary directory, the `uv` binary, the Python runtime and the
  system libraries; other files, `/proc` included, are refused. Kernels without
  Landlock keep the earlier behavior and log one fixed warning per Controller
  process; if the kernel supports it but the restriction can't be applied, the
  selection fails closed. No new dependency or privilege, and no image change. See
  *Reading lockfiles for offline packages* in the security docs.
