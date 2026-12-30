# Monitor the hosted pilot

This page is for operators of the public gRPC gateway. It sets up alerts for the
hosted pilot: whether the Controller and the gateway are up, sign-in and pilot
approval failures, the remote-call failure rate, environment builds that failed for
an operator-side reason, the gateway, the Controller's refusals and each
deployment's migration, using the existing Prometheus and Grafana, as the [monitoring step of the hosted rollout](hosted-rollout#r10-monitoring)
requires. It is opt-in and changes nothing until an operator installs it. Nothing
here deploys a service, edits the vLLM job or its file discovery, changes the
default contact point, or makes the hosted profile the SDK's default.

The repository ships the collectors, rules and examples; CI tests them against
synthetic series only. Before you rely on the alerts, check each item of the
[Live acceptance checklist](#live-acceptance-checklist) on the live deployment.

**One deployment per host by default.** As shipped, the collector file names,
state directories, units, `job="nest"` selector and Grafana rule UIDs identify a
single deployment. Do not install these examples twice unchanged. To watch Main and
Release side by side, give each deployment its own `--environment` (collectors and
`nest_alerts.py`), state directory and units, as
[Run Main and Release side by side](multi-environment#monitoring) describes.

## How it fits together

```text
Docker host                                    monitoring stack (separately owned)
┌──────────────────────────────────────────┐   ┌──────────────────────────────────┐
│ systemd timers                           │   │ node_exporter                    │
│  nest-monitor.timer (every minute)       │   │  --collector.textfile.directory  │
│   docker ps / inspect / logs (read-only) │   │  ← read-only mount of the dir    │
│  nest-monitor-probe.timer (daily)        │   │ Prometheus job `nest`            │
│   verify-public-grpc.py, no credential   │   │ Grafana-managed rules → one      │
│  → /var/lib/node_exporter/textfile/nest  │──▶│   named contact point            │
└──────────────────────────────────────────┘   └──────────────────────────────────┘
```

`scripts/nest-monitor.py` turns each signal into a few bounded counters and gauges
and writes them as Prometheus text files. node_exporter, which already runs, serves
them. No exporter is added, no port is opened, Envoy's admin interface stays on its
loopback address inside the gateway container, and no container gets the Docker
socket.

| Signal | Collector | Series |
| --- | --- | --- |
| Controller and gateway running, Docker health, restarts | `health` | `nest_container_*` |
| Sign-ins, `nest login` starts and approvals, hosted pilot approval checks | `controller` | `nest_sign_in_total`, `nest_cli_start_total`, `nest_cli_approval_total`, `nest_pilot_approval_checks_total` |
| Remote-call outcomes | `controller` | `nest_remote_calls_total` |
| Environment builds, operator-side or user-side | `controller` | `nest_env_builds_total` |
| Run archive, sweep, input.pkl deletion, environment GC, disk checks | `controller` | `nest_run_archive_total`, `nest_run_sweep_total`, `nest_input_deletions_total`, `nest_env_gc_total`, `nest_disk_checks_total` |
| Batched Slurm observation of live attempts | `controller` | `nest_slurm_observes_total`, `nest_slurm_commands_total` |
| Certificate days left, public probe | `probe` (daily) | `nest_public_probe_*`, `nest_public_tls_certificate_days_left` |
| Envoy requests, `RESOURCE_EXHAUSTED`, `UH`/`UF` | `gateway` | `nest_gateway_*` |
| Controller `RPC refused` / `RPC rate-limited` | `controller` | `nest_controller_*` |
| Migration status after a deploy | `migration` | `nest_migration_*` |
| Each collector's own health | all | `nest_monitor_*{collector=...}` |

## Service health

`nest-monitor.py health` reads `docker ps` and `docker container inspect` for the
Controller and the gateway (`grpc-gateway`) of the project, and writes, with
`component` `controller` or `gateway`:

- `nest_container_health{component, status}`: 1 for the current state, 0 for the
  others. `status` is Docker's health (`healthy`, `unhealthy`, `starting`), `none`
  for a container without a healthcheck, or `not_running` unless exactly one
  container of the service runs. The Controller image's healthcheck
  (`python -m nest.healthcheck`) checks that its gRPC listener answers; the
  gateway's checks that the edge proxy peer Envoy enforces is still current.
- `nest_container_restarts_total{component}`: Docker restarts of the service since
  the collector first saw it. Docker's own count belongs to one container and starts
  again in a replacement, which may restart as often as the old one before the next
  run, so the collector keeps the running total in its state directory: it adds the
  growth of the same container's count, and the whole count of a replacement. The
  container ID stays in that private file; no series holds it. Restarts before the
  first run are not counted, and the total is kept while no container runs.
- `nest_container_started_timestamp_seconds{component}`: when the running container
  last started; left out while none runs.

A stopped or unhealthy service is a result, not a collector failure: the collector
fails only when Docker does not answer. It never starts, restarts or removes a
container. The label is `component`, not `service`, because every alert already
carries `service="nest"`.

## Sign-in and pilot approval

The Controller writes one `INFO` line from the `nest.signal` logger for each event
below (`src/nest/signals.py`), whatever `NEST_LOG_LEVEL` is. Every value comes from a
fixed list; anything else is written as `other`. The signal's fields hold no
email, token, code, address, or User, Project, request or execution ID. Like every
Controller line, a signal line starts with the log format's `request_id=`, which
the monitor drops. `nest-monitor.py
controller` counts the lines it reads from the Controller's log, matched only at the
start of a line from that logger:

- `nest_sign_in_total{outcome, reason}`: each Google sign-in callback, and each start
  that was refused, `ok` or `failed` with the refusal reason (`provider_denied`,
  `invalid_state`, `expired`, `busy`, `exchange_failed`, `provider_unavailable`, `invalid_token`,
  `unverified_email`, `user_disabled`, `user_deleted`). Only `busy`,
  `exchange_failed`, `provider_unavailable` and `invalid_token` are the operator's
  to fix; the others are the User's own.
- `nest_cli_start_total{outcome}`: `nest login` starts at the limit of waiting ones:
  `replaced` when the oldest waiting request made room, `busy` when the start was
  refused. An ordinary start is not counted.
- `nest_cli_approval_total{outcome, reason}`: the `nest login` approval page,
  `approved`, `denied` (the User's choice) or `failed` (`not_signed_in`,
  `unknown_code`, `csrf`, `session_ended`, `not_waiting`).
- `nest_pilot_approval_checks_total{result}`: each hosted pilot approval check
  behind the Console's Connect page, while the hosted profile is `pilot`:
  `approved`, `not_approved`, or `unavailable` when the database did not answer and
  the Console offered nothing (fail closed).

Every failure series, including reason or cause `other`, is written as 0 before its
first failure, so the first one is an increase Prometheus can see. A line from `nest.signal` that is not in the
monitor's lists (a Controller newer than the monitor) is counted in
`nest_controller_signal_unparsed_total`.

## Remote calls

`nest_remote_calls_total{outcome, cause}` counts execution attempts reaching a final
status, from the same signal lines. `outcome` is `succeeded`, `failed` or
`cancelled`; `cause` of a failure is:

| `cause` | Meaning |
| --- | --- |
| `application` | the remote function raised (`remote_application_error`): the caller's code |
| `environment_build` | the attempt's recorded environment build failed; [Environment builds](#environment-builds) says whose side |
| `platform` | anything else: Slurm, the worker, its outcome record, the Controller, a timeout |

It counts attempts, so a retried call counts once per attempt. An execution settled
as abandoned before any attempt was recorded is not counted.

## Environment builds

`nest_env_builds_total{outcome, side}` counts environment builds reaching a final
state. `side` of a failure is `operator` when the Controller recorded the failure
reason as operator-side (#427): it attributes that from Slurm's exit status (the
build script exits 4 when the node has no `apptainer` and 9 when the node can't run
builds, and the build's own code can make neither), never from the build log alone, which
the User's dependencies can write.
Every other failure is `user`, for example `uv sync` failing on the User's
dependencies. Members see an operator-side failure only as "contact the operator";
the admin build log names the node.

## Storage signals

The run archive, the verified sweep and scratch maintenance (see
[Run archive](console-executions#for-operators-run-archive) and
[Scratch maintenance](console-executions#for-operators-scratch-maintenance))
each write one bounded signal per outcome, counted with no run, path or host:

- `nest_run_archive_total{outcome}`: `archived`, `retry` (a try that will be
  retried), `failed` (stopped after its last try, `archive_failed`) or `refused`
  (`archive_refused`, the logs' provenance).
- `nest_run_sweep_total{outcome}`: `swept`, `refused` (`sweep_refused`, a copy
  did not match) or `retry`.
- `nest_input_deletions_total{outcome}`: `deleted`, `missing`, `refused` (not a
  plain file in the attempt's own directory) or `retry`.
- `nest_env_gc_total{outcome}`: `removed` and `runtime_removed` per environment
  or runtime, `stranded` per environment or runtime that was moved away and could not
  be put back (a run may have wanted it), `failed` per pass that did not finish.
- `nest_wheel_store_gc_total{outcome}`, one per pass and outcome of the package store's
  cleanup: `removed`, `put_back` (a run needed a file again), `kept` (a file could neither
  be deleted nor put back) or `failed`.
- `nest_disk_checks_total{level}`: `ok`, `high`, `critical` or `unknown`, one per
  check of the fullest work file system.

Each counts only while its feature is on. Platform administrators read the same
totals per Platform from `GET /api/admin/platforms/<platform>/storage`.

## Slurm observation

With `NEST_OBSERVE_INTERVAL` set (off by default), the Controller asks Slurm for
the state of every live attempt of its Platform in one batched pass per interval,
so a finished run is recorded within one interval even when nobody asks for its
status (see [Observation of live attempts](configuration#observation-of-live-attempts)).
Each pass writes two kinds of signal, with no job, run or Platform ID:

- `nest_slurm_observes_total{outcome,observed,changed}`: one line per pass.
  `outcome` is `ok`, or `failed` when a command did not answer or its answer could
  not be read, or when the pass gave up its turn to another Controller before it
  ended; it then applies nothing more of what it had read. `observed` is how many
  attempts Slurm reported a state for (`none`, `few` for 1 to 9, `many` for 10 or
  more); `changed` is `some` when at least one of them moved to another status (or
  was first marked `remote_outcome_pending`), else `none`.
- `nest_slurm_commands_total{command}`: one line per Slurm command the pass ran:
  `squeue` or `sacct` when it answered, `squeue_failed` or `sacct_failed` when it
  did not. A Platform with more live attempts than one command names runs one
  command per chunk.

The rate of `nest_slurm_observes_total` is the pass rate of the deployment (one
per interval over all replicas), and `nest_slurm_commands_total` next to it is the
rate of the `squeue` and `sacct` queries: compare both with what the site allows.
Not counted there are the reads of the outcome records of completed `execution`
attempts, which are plain file reads on the login node and not Slurm queries: up
to 20 per pass, one SSH command each. Nothing is written while the setting is
off.

## Public probe

`nest-monitor.py probe` runs `scripts/verify-public-grpc.py` against the gateway,
without credentials: TLS and the certificate for the name, wrong name refused,
HTTP/1.1-only refused, `UNAUTHENTICATED` without a session, the health path refused,
and each `--origin` unreachable. It refuses `--signed-in` and `--execute`, and removes
every `NEST_` setting from the verifier's environment, so no session is read and no
job is submitted. It requires `--ca-file` (the staging CA that issued the gateway's
certificate, so a certificate from another CA fails) or `--system-roots` (a
production certificate from a public CA).

It writes `nest_public_probe_success` (1 when every check passed), one
`nest_public_probe_check_success{check=...}` per check (`origin_unreachable_<address>`
becomes `origin_unreachable`: no address is a label), the certificate's
`nest_public_tls_certificate_days_left`, and the times of the last run and the last
pass. A run that fails keeps the time of the last pass, so a run of failures shows
as stale as well as failed.

## Gateway

Envoy's stats would need its admin port, which listens only on `127.0.0.1` inside
the gateway container, and they do not say who answered `RESOURCE_EXHAUSTED`. The
access log does: the template writes one line per request with the path, gRPC
status, HTTP status and response flags, and never a header or body.

`nest-monitor.py gateway` reads the gateway's new log lines (`docker logs --since`,
from where the previous run stopped) and counts:

- `nest_gateway_requests_total{route, code}`: `route` is `service` for
  `/nest.ExecutionService/*` and `other` for anything else; `code` is one of the 17
  gRPC codes, `UNSET` or `OTHER`. The method and the rest of the path are dropped.
- `nest_gateway_resource_exhausted_total{source}`: `gateway` when Envoy's own rate
  limit answered (flag `RL`), `controller` when the Controller's answer was passed
  through.
- `nest_gateway_response_flags_total{flag}`: `UH`, `UF`, `UO`, `URX`, `UT`, `UC`,
  `UR`, `LR`, `DC`, `DT`, `SI`, `RL`, `NR`, `DPE`, `UPE`, `OM`, else `other`.
- `nest_gateway_access_log_unparsed_total`: lines that look like access-log lines
  but do not match, so a format change cannot silently stop the counts.

Connections Envoy closes before HTTP (RBAC on the edge address, another SNI name, the
connection limit) write no access-log line and are not counted. The first run starts
at the current time instead of replaying the log; a recreated gateway container is
read from its start. Counters live in the state directory and only grow.

## Controller

`nest-monitor.py controller` counts the Controller's warnings, matched only at the
start of a line in the Controller's log format and only from the `nest.rpc_guard`
logger, so text inside another message cannot pose as one:

- `nest_controller_rpc_refused_total{reason="origin"}`: `RPC refused: connection
  from outside NEST_GRPC_ALLOWED_PEERS`.
- `nest_controller_rpc_rate_limited_total{scope}`: `RPC rate-limited scope=user` or
  `scope=address`.

The `client=` address, the request ID and everything else on the line are dropped.
The same collector counts the Controller's signal lines
([Sign-in and pilot approval](#sign-in-and-pilot-approval)). This needs no log
store; Loki is not assumed.

## Migration status

`nest-monitor.py migration` classifies the current deployment's migration, using
`nest-deploy-doctor.py`'s own classification and only `docker ps` and
`docker container inspect`:

| Status | Meaning |
| --- | --- |
| `completed` | the newest `migrate` container exited 0 for this deploy, or that was recorded for the current Controller container |
| `failed` | it exited non-zero |
| `stuck` | a `migrate` container never started (see [recovery](deployment-recovery)) |
| `in_progress` | running, waiting for PostgreSQL, or just created |
| `stale` | the newest `migrate` container last finished (or started) over 10 minutes before the Controller container was created: it belongs to an earlier deploy. A deploy that recreates only the Controller starts the existing `migrate` container again; it then counts by when it ran, not when it was created |
| `absent` | no `migrate` container, and no completion recorded for this Controller container |
| `unknown` | Docker could not be queried, or there is no Controller container |

**Completion evidence.** A `migrate` container is one-shot, and it can disappear
after it finished (a cleanup, a prune, a deploy that drops the `migrate` profile).
Each time the collector sees a completed, current one, it records the `migrate`
container, its finish time and the Controller container's ID. While that Controller
container is the running one (restarts keep its ID), the recorded evidence keeps the
status `completed`, with `nest_migration_evidence_recorded 1`. Evidence belongs to
the latest observed attempt only: once a newer `migrate` container is seen failed,
stuck, running or stale, the earlier completion is dropped, so removing that
container afterwards shows `absent`, never the old success. A new deploy recreates
the Controller, so the old evidence stops counting, and the status is `absent` or
`stale` until the new migration is seen. So that evidence is captured, keep the
collector timer running, and right after each deploy run:

```bash
python3 scripts/nest-deploy-doctor.py wait-migrate --project <appName> --timeout 300
sudo systemctl start nest-monitor.service
```

`absent` right after a deploy usually means `COMPOSE_PROFILES` has no `migrate`: the
deploy ran no migration at all. A current schema is a separate question: keep
checking it read-only with `nest-db verify` as in the
[Dokploy guide](dokploy). The collector never upgrades, recovers, restarts or
removes anything.

`nest_migration_deploy_timestamp_seconds` is when the current Controller container
was created; the alert waits 15 minutes after it.

## Collectors

Every collector writes `nest_monitor_last_run_timestamp_seconds`,
`nest_monitor_last_success_timestamp_seconds` and `nest_monitor_collector_success`
with its `collector` label. A collector fails (exit 1, success 0, last success
unchanged) when it cannot do its job: the container it reads is missing or not
running, Docker does not answer, or the verifier cannot run. Its counters are kept.
A migration status other than `completed`, or a failing probe, is a result, not a
collector failure.

Nothing written holds a log line, a header, a token, a client address, or a request,
User, Project or execution ID: every label value comes from the fixed lists above
and is checked again before it is written. The terminal output is one summary line
per collector.

## Alerts

The rules are defined once in `deploy/monitoring/nest_alerts.py`, which renders
`deploy/monitoring/prometheus/nest-alerts.rules.yml` (checked and unit-tested with
`promtool` in CI) and the Grafana provisioning file. Each fires only on its own
`nest_*` series.

| Alert | Fires when | For | Severity |
| --- | --- | --- | --- |
| `NestServiceDown` | the Controller or the gateway is `not_running` or `unhealthy` | 3m | critical |
| `NestServiceStuckStarting` | the Controller or the gateway has been `starting` (its healthcheck never passed) | 10m | critical |
| `NestServiceRestarting` | Docker restarted it at least 2 times in 30 min, across container replacements | 0m | warning |
| `NestSignInOperatorFailures` | at least 3 sign-ins in 30 min failed `busy`, `exchange_failed`, `provider_unavailable`, `invalid_token` or `other` | 5m | warning |
| `NestSignInFailureRatioHigh` | over 50% of sign-ins in 1 h failed, for any reason, and there were at least 6 | 10m | warning |
| `NestPilotApprovalUnavailable` | any pilot approval check was `unavailable` in 15 min | 0m | warning |
| `NestRemoteCallPlatformFailuresHigh` | over 25% of attempts finished in 1 h failed with cause `platform` (or `other`), and there were at least 4 succeeded or failed | 15m | warning |
| `NestEnvBuildOperatorFailure` | any environment build failed with side `operator` in 1 h | 0m | warning |
| `NestRunArchiveFailed` | any run archive `failed` or `refused` in 1 h | 0m | warning |
| `NestScratchRefused` | any sweep or input.pkl deletion `refused` in 1 h | 0m | warning |
| `NestEnvGcFailed` | any environment GC pass `failed` in 26 h | 0m | warning |
| `NestDiskHigh` | any disk check `high` or `critical` in 30 min | 0m | warning |
| `NestDiskCritical` | any disk check `critical` in 30 min | 0m | critical |
| `NestSlurmObservationFailing` | at least 3 observation passes `failed` in 1 h | 0m | warning |
| `NestControllerSignalUnparsed` | any unknown `nest.signal` line in 1 h | 0m | warning |
| `NestPublicProbeFailed` | the last probe failed any check | 1m | critical |
| `NestPublicProbeStale` | no passing probe for 26 h | 10m | warning |
| `NestCertificateExpiringSoon` | `days_left` under 14 | 1m | warning |
| `NestGatewayResourceExhaustedHigh` | over 20% of requests in 15 min were `RESOURCE_EXHAUSTED`, and there were at least 20 | 10m | warning |
| `NestGatewayUpstreamFailures` | at least 3 `UH` or `UF` lines in 15 min | 5m | critical |
| `NestGatewayAccessLogUnparsed` | any unparsed access-log line in 1 h | 0m | warning |
| `NestControllerRpcRefused` | any `RPC refused` in 15 min | 0m | warning |
| `NestControllerRateLimitedSustained` | at least 10 `RPC rate-limited` in 15 min | 10m | warning |
| `NestMigrationNotCompleted` | the status is not `completed` 15 min after the Controller container was created | 5m | critical |
| `NestMonitorCollectorFailing` | a gateway, controller, migration or health collector has not succeeded for 15 min | 5m | warning |
| `NestMonitorCollectorMissing` | fewer than the 5 collectors' series are scraped | 30m | warning |

Why these bounds:

- **Rate window and floor.** The pilot's quotas are expected to reject some calls.
  One rejection, or many among a handful of requests, does not alert: the ratio
  needs at least 20 requests in the 15-minute window and must hold for 10 minutes.
  `nest_gateway_resource_exhausted_total{source}` then says whether the gateway's
  overall limit or the Controller's quotas answered.
- **No data.** With no traffic the ratio is undefined and does not alert. Missing
  series are not healthy: if a collector stops, `NestMonitorCollectorFailing` or
  `NestMonitorCollectorMissing` fires, and a probe that stops passing makes
  `NestPublicProbeStale` fire after 26 hours. A certificate whose days left cannot be
  read is a failed probe.
- **`RPC refused`** should never happen once the gateway is the only path, so one is
  enough. Rate-limit warnings alert only when sustained.
- **Service health.** Docker's healthcheck needs several failures before
  `unhealthy`, and a restart passes through `starting`; 3 minutes more rides out a
  single restart. A container that keeps crashing and coming back is
  `NestServiceRestarting`, whose count carries across container replacements, so a
  replacement that already restarted as often as the old one still counts. A
  container whose healthcheck never passes stays `starting`, not `unhealthy`, while
  its checks fail within the start period or hang; the healthchecks' start periods
  are 10 and 30 seconds, so 10 minutes of `starting` is `NestServiceStuckStarting`. With no series (the health collector stopped),
  `NestMonitorCollectorFailing` or `NestMonitorCollectorMissing` fires instead.
- **Sign-in.** A pilot has few sign-ins, so the operator-side alert counts, not a
  ratio: 3 in 30 minutes, held for 5 minutes. The User's own refusals (a cancelled
  Google prompt, an unverified email, a disabled account) never fire it. The ratio
  alert catches a configuration fault that fails everyone with a User-looking
  reason (a wrong redirect URL or cookie origin gives `invalid_state`), with a floor
  of 6 sign-ins an hour. No sign-ins is no data and does not alert.
- **Pilot approval.** `unavailable` means a pilot User was turned away because the
  database did not answer; that is never expected, so one fires. `not_approved` is
  normal and is only on the dashboard. `nest login` approval failures are mostly the
  User's (an expired code), so they are only on the dashboard too.
- **Remote calls.** The function raising (`application`) is the caller's code, and a
  failed environment build has its own signal, so neither counts. The ratio needs at
  least 4 succeeded or failed attempts in the hour and must hold 15 minutes:
  one failure among a handful of calls does not alert. Cancelled attempts are not in
  the ratio. No calls is no data and does not alert.
- **Environment builds.** An operator-side failure always needs the operator (a
  build node without `apptainer`, or one that can't run builds), so one fires. User-side failures are the User's
  dependencies and are only on the dashboard.

- **Storage.** A run the archive gave up on, a refused sweep or input.pkl
  deletion, and a failed GC pass all need an operator and never resolve on their
  own, so one fires. Retries are normal and only on the dashboard. GC runs at
  most daily, so its window is 26 hours. A disk check runs every scratch pass
  (10 minutes by default); the 30-minute window holds the last few checks, so a
  level that clears stops the alert within half an hour.
- **Slurm observation.** A pass only runs with `NEST_OBSERVE_INTERVAL` set, and
  an attempt keeps its last recorded state until a later pass or a status query
  succeeds, so one failed pass (a login node that did not answer once) does not
  alert: three in an hour do. The count does not depend on the interval, but with
  a long one the third failure takes longer to arrive; the alert then stays for
  an hour after it. No pass is no data and does not alert.

Notifications carry the fixed summary and description of each rule and a link to
this page: no templated value, label from a log, or address.

## Privileges

| Unit | User | Needs |
| --- | --- | --- |
| `nest-monitor.service` | `nest-monitor`, groups `docker`, `nest-textfile` | `docker ps`, `docker container inspect`, `docker logs` |
| `nest-monitor-probe.service` | `nest-monitor-probe`, group `nest-textfile` | outbound HTTPS to the gateway; no Docker |

Membership of `docker` is equivalent to root on the host: the collector runs only the
three read-only commands above (the tests fail if it runs any other), but the group
itself does not enforce that. If that is not acceptable, the alternatives are:

- a root-owned wrapper that runs exactly those commands for this project, allowed by
  one `sudoers` line for `nest-monitor`;
- running only the probe (no Docker at all) and accepting that the gateway, Controller
  and migration signals are checked by hand with `nest-deploy-doctor.py`;
- a log shipper that already runs on the host, if one is approved later; Loki is
  disabled today.

**Who may read the results.** The series are aggregate and hold no identity, but
even counts show when the small pilot cohort signs in and runs calls. Keep
Prometheus, Grafana, the Nest dashboard and the contact point's channel to the
operators, as for the rest of the monitoring stack.

Do not give an exporter container the Docker socket, publish Envoy's admin port, or
attach the monitoring stack to the gateway's networks to collect these signals.

## Install the collectors

From a separate, read-only checkout of the reviewed commit, not the Dokploy checkout:

```bash
sudo git clone https://github.com/cerulean-works/nest.git /opt/nest-monitor
sudo git -C /opt/nest-monitor checkout <reviewed commit>
sudo useradd --system --no-create-home nest-monitor
sudo useradd --system --no-create-home nest-monitor-probe
sudo groupadd --system nest-textfile
sudo usermod -aG docker,nest-textfile nest-monitor
sudo usermod -aG nest-textfile nest-monitor-probe
sudo install -d -m 2775 -g nest-textfile /var/lib/node_exporter/textfile/nest
sudo install -d /etc/nest-monitor
sudo install -m 0644 /opt/nest-monitor/deploy/monitoring/systemd/nest-monitor.env.example \
    /etc/nest-monitor/nest-monitor.env   # then edit: project, address
sudo install -m 0644 <staging CA PEM> /etc/nest-monitor/staging-ca.pem
sudo cp /opt/nest-monitor/deploy/monitoring/systemd/nest-monitor*.{service,timer} /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/nest-monitor*.service
sudo systemctl daemon-reload
```

These steps install **one** unnamed set, for a host with a single deployment. For
Main and Release on one host, run only the shared preparation above (the clone,
users, group, textfile directory, `/etc/nest-monitor` and the CA). Skip the unnamed
env-file `install`, the `cp` of the units and their `verify` and `daemon-reload`,
and continue with [One set per deployment](#one-set-per-deployment).

The probe runs the verifier with `uv` (`/usr/local/bin/uv` in the unit; adjust the
path). Its virtual environment and cache are under `/var/cache/nest-monitor-probe`,
so the checkout stays unchanged.

Run each once by hand and read what it would publish before anything scrapes it:

```bash
sudo systemctl start nest-monitor.service nest-monitor-probe.service
journalctl -u nest-monitor.service -u nest-monitor-probe.service -n 20
cat /var/lib/node_exporter/textfile/nest/*.prom
```

Expected: `migration: completed` (or the status you know to be true), probe `pass`,
and `nest_public_tls_certificate_days_left` matching the verifier's output from
[rollout step R4](hosted-rollout#r4-outside-the-tailnet-no-credential). Then enable the timers:

```bash
sudo systemctl enable --now nest-monitor.timer nest-monitor-probe.timer
```

## Expose the text files

This is a change to the separately owned monitoring stack: open it there as a
reviewed proposal and apply it through its own deploy, not by editing its live
checkout.

1. node_exporter: add `--collector.textfile.directory=/textfile` and a read-only
   bind mount `/var/lib/node_exporter/textfile/nest:/textfile:ro`. If node_exporter
   already reads a textfile directory, point the units' `--textfile-dir` there
   instead.
2. Prometheus: add the separate `nest` job of
   `deploy/monitoring/prometheus/nest-scrape.yml.example`. It asks node_exporter for
   its textfile collector only and keeps only `nest_*` and the textfile collector's
   error and mtime series. Check the result with `promtool check config` before the
   reload. Once the directory is enabled, the existing node_exporter job serves the
   same `nest_*` series too; every rule and dashboard query selects `job="nest"`, so
   that copy is never counted. If the job gets another name, render the rules with
   `--job <name>`. Optionally drop the copy from the node_exporter job with
   `metric_relabel_configs: [{source_labels: [__name__], regex: "nest_.*", action: drop}]`.
3. In Prometheus, check that the series arrive
   (`nest_monitor_collector_success{job="nest"}`: five collectors, all 1, per
   deployment; with one set per deployment, five series for each `environment`
   label, ten for Main and Release) and that `node_textfile_scrape_error` is 0.

## Provision the alerts

1. The operator chooses and creates the contact point (the approved channel and its
   credentials stay in Grafana; none is in this repository). Use Grafana's **Test**
   button on it once.
2. Render the provisioning file with the Prometheus data source UID (Connections →
   Data sources → the Prometheus one; the UID is in its URL) and that contact point,
   paused for the first rollout:

   ```bash
   python3 deploy/monitoring/nest_alerts.py grafana \
       --datasource-uid <uid> --contact-point <contact point> --paused > nest-alerts.json
   ```

3. Add it to Grafana's alerting provisioning directory through the monitoring stack's
   reviewed change, and restart or reload Grafana. The rules appear in a `Nest`
   folder, each sending only to that contact point; the notification policy tree and
   the default contact point are unchanged.
4. With the rules paused, open each rule's query and check that it answers 0. Then
   render again without `--paused` and deploy that.

   On a deployment whose `migrate` container is already gone, the migration status is `absent` and `NestMigrationNotCompleted`'s
   query answers 1: that is correct, since no completion was ever observed for the
   running Controller container. Unpause every other rule, and keep only that one
   paused (edit the rendered file's `isPaused` for its UID, `nest-migration-not-completed`)
   until the next approved deploy, after which `migrate-status` and the collector
   show `completed`; then unpause it and check the migration item of the
   [Live acceptance checklist](#live-acceptance-checklist).

Prometheus can evaluate the same rules instead (`rule_files:` with
`nest-alerts.rules.yml`), but Prometheus has no Alertmanager here, so Grafana-managed
rules are the delivery path.

Every rule's query in Grafana is `count(<expression>) or vector(0)` with the
condition "above 0", so a healthy deployment answers 0, not "no data". No data
(the data source itself failing) alerts.

### Dashboard

`deploy/monitoring/grafana/nest-dashboard.example.json` is a dashboard of the
queries below, pilot signals first, with the placeholder data source UID
`PROMETHEUS_DATASOURCE_UID`. Render it for the real data source (and the same
`--job` and `--environment` as the rules) and import it, or add it through the
monitoring stack's reviewed dashboard provisioning:

```bash
python3 deploy/monitoring/nest_alerts.py dashboard --datasource-uid <uid> > nest-dashboard.json
```

Every query selects `job="nest"`: the existing node_exporter job serves the same
series from the textfile directory, and counting both doubles them.

| Panel | Query |
| --- | --- |
| Service state | `max by (component, status) (nest_container_health{job="nest"}) == 1` |
| Container restarts | `max by (component) (increase(nest_container_restarts_total{job="nest"}[30m]))` |
| Sign-ins | `sum by (outcome, reason) (increase(nest_sign_in_total{job="nest"}[1h]))` |
| `nest login` approvals | `sum by (outcome, reason) (increase(nest_cli_approval_total{job="nest"}[1h]))` |
| Pilot approval checks | `sum by (result) (increase(nest_pilot_approval_checks_total{job="nest"}[1h]))` |
| Remote calls | `sum by (outcome, cause) (increase(nest_remote_calls_total{job="nest"}[1h]))` |
| Environment builds | `sum by (outcome, side) (increase(nest_env_builds_total{job="nest"}[6h]))` |
| Run archive, sweep and input.pkl outcomes | `sum by (outcome) (increase(nest_run_archive_total{job="nest"}[6h]))`, and the same for `nest_run_sweep_total` and `nest_input_deletions_total` |
| Disk checks | `sum by (level) (increase(nest_disk_checks_total{job="nest"}[1h]))` |
| Slurm observation passes | `sum by (outcome) (increase(nest_slurm_observes_total{job="nest"}[1h]))` |
| Slurm observation commands | `sum by (command) (increase(nest_slurm_commands_total{job="nest"}[1h]))` |
| Certificate days left | `nest_public_tls_certificate_days_left{job="nest"}` |
| Hours since a passing probe | `(time() - nest_public_probe_last_success_timestamp_seconds{job="nest"}) / 3600` |
| Requests per minute by code | `sum by (code) (rate(nest_gateway_requests_total{job="nest"}[5m])) * 60` |
| `RESOURCE_EXHAUSTED` share | `sum(increase(nest_gateway_resource_exhausted_total{job="nest"}[15m])) / sum(increase(nest_gateway_requests_total{job="nest"}[15m]))` |
| Rejections by source | `sum by (source) (increase(nest_gateway_resource_exhausted_total{job="nest"}[15m]))` |
| Response flags | `sum by (flag) (increase(nest_gateway_response_flags_total{job="nest"}[15m]))` |
| Controller warnings | `sum(increase(nest_controller_rpc_refused_total{job="nest"}[15m]))`, `sum by (scope) (increase(nest_controller_rpc_rate_limited_total{job="nest"}[15m]))` |
| Migration status | `nest_migration_status{job="nest"} == 1` |
| Collector health | `nest_monitor_collector_success{job="nest"}`, `time() - nest_monitor_last_success_timestamp_seconds{job="nest"}` |

## Test the alerts safely

None of these generates load, signs in, submits a job or changes a route:

- **Probe failure and recovery.** Run the probe once with a CA that did not issue the
  certificate, for example a freshly generated one, then once with the right one:

  ```bash
  openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=drill -days 1 \
      -keyout /tmp/drill.key -out /tmp/drill-ca.pem
  sudo -u nest-monitor-probe python3 /opt/nest-monitor/scripts/nest-monitor.py probe \
      <gateway>:443 --ca-file /tmp/drill-ca.pem \
      --runner "/usr/local/bin/uv run --frozen python" \
      --textfile-dir /var/lib/node_exporter/textfile/nest --state-dir /var/lib/nest-monitor-probe
  # NestPublicProbeFailed fires and notifies; then:
  sudo systemctl start nest-monitor-probe.service   # passes; the alert resolves
  ```

- **Collector failure.** `sudo systemctl stop nest-monitor.timer` for 25 minutes:
  `NestMonitorCollectorFailing` fires. Start the timer again; it resolves.
- **Pilot signals move with ordinary use.** After the operator's own sign-in to the
  Console, `nest_sign_in_total{outcome="ok"}` rises by one; opening the Connect page
  with the hosted profile `pilot` adds a `nest_pilot_approval_checks_total` count.
  Do not stop the Controller or the gateway, break sign-in or submit failing jobs to
  test `NestServiceDown`, the sign-in, remote-call or build alerts: their thresholds
  are exercised by `promtool` in CI.
- **Certificate, migration and pilot thresholds** are exercised by `promtool` against
  synthetic series in CI (`tests/test_monitoring.py`), including the boundaries
  (14 days does not fire, 13 does; the 15-minute grace; a 2-minute unhealthy blip,
  one restart, User-side sign-in and build failures and the traffic floors do not
  fire), so no real expiry, outage or failed migration is needed.

For each drill, check that the notification arrives and that the alert resolves.

## Roll back

Each step is independent and leaves the deployment untouched:

1. `sudo systemctl disable --now nest-monitor.timer nest-monitor-probe.timer`, then
   remove `/var/lib/node_exporter/textfile/nest/nest_*.prom`. The series disappear
   (and `NestMonitorCollectorMissing` fires if the rules remain).
2. Remove the Grafana provisioning file through the monitoring stack's change, and
   delete the `Nest` folder's rules (provisioned rules are not removed just by
   deleting the file; add a `deleteRules` entry for each UID, or delete the folder).
3. Remove the `nest` scrape job and the textfile mount.

The Controller's `nest.signal` lines are ordinary log lines and need no rollback;
without the collector nothing reads them.

### One set per deployment

The shipped units pass no `--environment` and use fixed state directories, so
install a renamed copy per deployment.

1. **Shared preparation, once per host.** From
   [Install the collectors](#install-the-collectors), run the clone and checkout,
   the `useradd`, `groupadd` and `usermod` lines, the `2775` textfile directory,
   `/etc/nest-monitor`, and the staging CA if a probe needs one. Do **not** run the
   unnamed env-file `install`, the `cp` of the units, or their `verify` and
   `daemon-reload`: the steps below replace them.
2. **Per deployment.** For each `<env>` (`main`, `release`; a lower-case letter,
   then up to 7 lower-case letters or digits), install its env file and renamed
   units, then edit `/etc/nest-monitor/nest-monitor-<env>.env` (that deployment's
   `NEST_MONITOR_PROJECT` appName, `NEST_MONITOR_PROBE_ADDRESS` and, for a staging
   certificate, `NEST_MONITOR_PROBE_CA_FILE`):

```bash
env=release   # then again with env=main
sudo install -m 0644 /opt/nest-monitor/deploy/monitoring/systemd/nest-monitor.env.example \
    /etc/nest-monitor/nest-monitor-$env.env   # this deployment's appName and public name
for unit in nest-monitor nest-monitor-probe; do
  sed -e "s#/etc/nest-monitor/nest-monitor.env#/etc/nest-monitor/nest-monitor-$env.env#" \
      -e "s#/var/\(lib\|cache\)/$unit\([/ ]\|\$\)#/var/\1/$unit-$env\2#g" \
      -e "s#\(Directory=\)$unit\$#\1$unit-$env#" \
      -e "s#\(--state-dir /var/lib/$unit-$env\)#\1 --environment $env#" \
      /opt/nest-monitor/deploy/monitoring/systemd/$unit.service \
    | sudo tee /etc/systemd/system/$unit-$env.service >/dev/null
  sudo cp /opt/nest-monitor/deploy/monitoring/systemd/$unit.timer /etc/systemd/system/$unit-$env.timer
done
sudo systemd-analyze verify /etc/systemd/system/nest-monitor*-$env.service
```

3. **Start each deployment's set**, reviewing its first output before enabling the
   timers:

```bash
sudo systemctl daemon-reload
for env in main release; do
  sudo systemctl start nest-monitor-$env.service nest-monitor-probe-$env.service
  journalctl -u nest-monitor-$env.service -u nest-monitor-probe-$env.service -n 20
  cat /var/lib/node_exporter/textfile/nest/nest_${env}_*.prom
done
```

Expected for each `<env>`: the same as for a single set, and every series carries
`environment="<env>"`. Then enable the renamed timers:

```bash
sudo systemctl enable --now nest-monitor-main.timer nest-monitor-probe-main.timer \
    nest-monitor-release.timer nest-monitor-probe-release.timer
```

Check each copied unit by eye: its `EnvironmentFile`, `StateDirectory`, the
probe's `CacheDirectory` and uv paths, `ReadWritePaths`, `--state-dir` and
`--environment` must all name `<env>`, and the renamed timer starts the
same-named service. The shipped probe unit trusts
`--ca-file ${NEST_MONITOR_PROBE_CA_FILE}`, which suits a staging certificate. For a
name with a publicly trusted certificate, such as Release's, replace
`--ca-file ${NEST_MONITOR_PROBE_CA_FILE}` with `--system-roots` in that copy. Do not
install the unnamed units on the same host. Render the alert rules once per
deployment with the same `--environment` (see
[Run Main and Release side by side](multi-environment#monitoring)).

## Live acceptance checklist

Check each item on the live deployment before you rely on the alerts. Check it
per deployment: the `environment="<name>"` label of its series and alerts (`main`,
`release`), or *unlabeled, single deployment*. A pass on one deployment does not
cover the other.

- [ ] Collectors installed from a reviewed commit, one set per deployment on a
      shared host, each with its own `--environment`, state directory and units;
      first manual run output reviewed (no address, token or ID in any `.prom`
      file; every series carries the expected `environment` label).
- [ ] Monitoring-stack change reviewed by its owner: textfile mount, `nest` job,
      `node_textfile_scrape_error` 0, five collectors reporting 1 per
      `environment` label (ten series for Main and Release on one host).
- [ ] Health series show the Controller and the gateway `healthy` (or `none` if a
      deployment's image has no healthcheck) on a Controller revision that writes
      `nest.signal` lines.
- [ ] Sign-in and pilot approval counters move with the operator's own Console
      sign-in and Connect page (no extra users or load), and
      `nest_controller_signal_unparsed_total` stays 0.
- [ ] Remote-call and environment-build counters move with the R5 to R9 rollout
      calls already approved (no extra jobs).
- [ ] Probe series match the verifier output of rollout step R4 (`days_left`,
      every check passing).
- [ ] Gateway and Controller counters move with the normal R4 to R9 rollout
      traffic (no extra load).
- [ ] Migration status `completed` after the next deploy, and the recorded
      evidence survives the `migrate` container's removal, if it is removed.
- [ ] Contact point approved by the operator, its **Test** delivered, rules
      provisioned paused, queries answering 0, then unpaused.
- [ ] Probe-failure and collector-failure drills: notification received and
      resolved.
