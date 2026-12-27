#!/usr/bin/env python3
"""
The Nest hosted-pilot alert rules (R10), defined once and rendered two ways.

    python3 deploy/monitoring/nest_alerts.py prometheus > nest-alerts.rules.yml
    python3 deploy/monitoring/nest_alerts.py grafana \\
        --datasource-uid UID --contact-point NAME > nest-alerts.json
    python3 deploy/monitoring/nest_alerts.py dashboard --datasource-uid UID > nest-dashboard.json

`prometheus` prints a Prometheus rule file. The repository's copy,
deploy/monitoring/prometheus/nest-alerts.rules.yml, is checked and unit-tested with
`promtool` (nest-alerts.test.yml beside it) against synthetic series.

`grafana` prints a Grafana alerting provisioning file of Grafana-managed rules in a
`Nest` folder, querying the Prometheus data source `--datasource-uid`, each routed
straight to the existing contact point `--contact-point` (a rule's notification
settings): it neither defines nor replaces a notification policy or contact point,
so the default contact point and every other route stay as they are. `--paused`
provisions every rule paused, to check the queries before anything can notify. Each Grafana
rule's query is the Prometheus expression wrapped as `count(EXPR) or vector(0)`, so
a healthy deployment answers 0 (not "no data") and the condition is "above 0".

Every expression reads only the `nest_*` series of scripts/nest-monitor.py, and each
selector is limited to the Nest scrape job (`--job`, default `nest`): once
node_exporter reads the textfile directory, its existing job serves the same series,
and counting both would double every count and hide a missing collector. The rules
hold no address, token or ID. Annotations are fixed
text without templates: a notification carries the rule name, never a log line.

Several deployments on one host (#118): `--environment NAME` (such as `main` or
`release`, as the collectors' `--environment` labels their series) also limits
every selector to `environment="NAME"`, and gives the group, rule UIDs, titles,
labels and summaries that name, so each deployment's rules are provisioned side by
side and never read the other's series. Without it the output is unchanged.

`dashboard` prints a Grafana dashboard of the same series, every query scoped the
same way, for import or file provisioning (deploy/monitoring/grafana/
nest-dashboard.example.json is rendered with a placeholder data source UID).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass

GROUP = "nest-hosted-pilot"
FOLDER = "Nest"
INTERVAL = "1m"
RUNBOOK = "https://github.com/cerulean-works/nest/blob/main/docs/source/monitoring.md"

# Thresholds (docs/source/monitoring.md#alerts explains each choice).
CERTIFICATE_DAYS = 14
PROBE_STALE_SECONDS = 26 * 3600  # a daily probe, with two hours of slack
COLLECTOR_STALE_SECONDS = 900  # collect runs every minute
RATE_WINDOW = "15m"
EXHAUSTED_RATIO = 0.2
MIN_REQUESTS = 20  # no ratio alert below this many requests in the window
UPSTREAM_FAILURES = 3
RATE_LIMITED_WARNINGS = 10
MIGRATION_GRACE_SECONDS = 900
SERVICE_DOWN_FOR = "3m"
# Far beyond a normal start: the healthchecks' start periods are 10 s and 30 s.
STARTING_FOR = "10m"
RESTART_WINDOW = "30m"
RESTARTS = 2
# Sign-in refusals only the operator can fix (Google unreachable or refusing the
# exchange, a token that does not verify, sign-ins over capacity); `other` is a reason
# newer than this file. The User's own (cancelled, unverified email, disabled) are not.
OPERATOR_SIGN_IN_REASONS = "busy|exchange_failed|provider_unavailable|invalid_token|other"
SIGN_IN_WINDOW = "30m"
OPERATOR_SIGN_IN_FAILURES = 3
SIGN_IN_RATIO_WINDOW = "1h"
SIGN_IN_FAILED_RATIO = 0.5
MIN_SIGN_INS = 6
STORAGE_WINDOW = "1h"
ENV_GC_WINDOW = "26h"  # environment GC runs at most daily
DISK_WINDOW = "30m"  # a disk check every scratch pass (10 min by default)
# The batched Slurm observation (NEST_OBSERVE_INTERVAL, off by default) writes one
# line per pass. Counted, not a ratio: with no live attempt a pass observes nothing.
OBSERVE_WINDOW = "1h"
OBSERVE_FAILURES = 3
REMOTE_CALL_WINDOW = "1h"
REMOTE_CALL_PLATFORM_RATIO = 0.25
MIN_REMOTE_CALLS = 4
ENV_BUILD_WINDOW = "1h"

LOG_COLLECTORS = "gateway|controller|migration|health"
ALL_COLLECTORS = "probe|gateway|controller|migration|health"
COLLECTOR_COUNT = 5


@dataclass(frozen=True)
class Rule:
    name: str
    expr: str
    duration: str
    severity: str
    summary: str
    description: str
    anchor: str

    @property
    def uid(self) -> str:
        return "nest-" + re.sub(r"(?<!^)(?=[A-Z])", "-", self.name.removeprefix("Nest")).lower()


RULES = (
    Rule(
        "NestServiceDown",
        'max by (component) (nest_container_health{status=~"not_running|unhealthy"}) == 1',
        SERVICE_DOWN_FOR,
        "critical",
        "The Controller or the gateway is not running or is unhealthy",
        "For 3 minutes, the service's container is not running (or more than one runs), "
        "or Docker reports its healthcheck failing. nest_container_health's component label tells which. "
        "Run nest-deploy-doctor.py preflight; nothing restarts it automatically.",
        "service-health",
    ),
    Rule(
        "NestServiceStuckStarting",
        'max by (component) (nest_container_health{status="starting"}) == 1',
        STARTING_FOR,
        "critical",
        "The Controller or the gateway has not finished starting",
        "For 10 minutes, Docker has reported the service's healthcheck as starting: it "
        "never passed since the container started. nest_container_health's component "
        "label tells which. Read its log; nothing restarts it automatically.",
        "service-health",
    ),
    Rule(
        "NestServiceRestarting",
        f"max by (component) (increase(nest_container_restarts_total[{RESTART_WINDOW}])) "
        f">= {RESTARTS}",
        "0m",
        "warning",
        "The Controller or the gateway keeps restarting",
        "Docker restarted the service's containers at least twice in 30 minutes, counted "
        "across container replacements. Read its log for the exit reason first.",
        "service-health",
    ),
    Rule(
        "NestSignInOperatorFailures",
        f'sum(increase(nest_sign_in_total{{outcome="failed",reason=~"{OPERATOR_SIGN_IN_REASONS}"}}'
        f"[{SIGN_IN_WINDOW}])) >= {OPERATOR_SIGN_IN_FAILURES}",
        "5m",
        "warning",
        "Sign-ins are failing for reasons only the operator can fix",
        "At least 3 Google sign-ins in 30 minutes failed because Google could not be "
        "reached or refused the exchange, its token did not verify, or sign-ins were "
        "over capacity. nest_sign_in_total's reason label tells which.",
        "sign-in-and-pilot-approval",
    ),
    Rule(
        "NestSignInFailureRatioHigh",
        f'(sum(increase(nest_sign_in_total{{outcome="failed"}}[{SIGN_IN_RATIO_WINDOW}])) / '
        f"sum(increase(nest_sign_in_total[{SIGN_IN_RATIO_WINDOW}])) > {SIGN_IN_FAILED_RATIO}) "
        f"and on() (sum(increase(nest_sign_in_total[{SIGN_IN_RATIO_WINDOW}])) >= {MIN_SIGN_INS})",
        "10m",
        "warning",
        "Most sign-ins are failing",
        "Over half of at least 6 Google sign-ins in an hour failed, for 10 minutes, "
        "whatever the reason: a wrong redirect URL or cookie origin fails everyone with "
        "invalid_state.",
        "sign-in-and-pilot-approval",
    ),
    Rule(
        "NestPilotApprovalUnavailable",
        'sum(increase(nest_pilot_approval_checks_total{result="unavailable"}[15m])) > 0',
        "0m",
        "warning",
        "The hosted pilot approval check is failing",
        "The Console could not read a User's hosted pilot approval because the database "
        "did not answer, so it offered them no pilot profile.",
        "sign-in-and-pilot-approval",
    ),
    Rule(
        "NestRemoteCallPlatformFailuresHigh",
        f'(sum(increase(nest_remote_calls_total{{outcome="failed",cause=~"platform|other"}}'
        f"[{REMOTE_CALL_WINDOW}])) / "
        f'sum(increase(nest_remote_calls_total{{outcome=~"succeeded|failed"}}'
        f"[{REMOTE_CALL_WINDOW}])) > {REMOTE_CALL_PLATFORM_RATIO}) and on() "
        f'(sum(increase(nest_remote_calls_total{{outcome=~"succeeded|failed"}}'
        f"[{REMOTE_CALL_WINDOW}])) >= {MIN_REMOTE_CALLS})",
        "15m",
        "warning",
        "Over a quarter of remote calls fail for platform reasons",
        "Over 25% of at least 4 execution attempts finished in an hour failed for a "
        "reason other than the function raising or its environment build failing "
        "(Slurm, the worker, the Controller, a timeout), for 15 minutes.",
        "remote-calls",
    ),
    Rule(
        "NestEnvBuildOperatorFailure",
        f'sum(increase(nest_env_builds_total{{outcome="failed",side="operator"}}'
        f"[{ENV_BUILD_WINDOW}])) > 0",
        "0m",
        "warning",
        "An environment build failed for an operator-side reason",
        "The Controller attributed a build failure to the operator from Slurm's exit "
        "status (no apptainer on the build node, or a node that can't run builds). Members "
        "were told to contact the operator; the admin build log names the node.",
        "environment-builds",
    ),
    Rule(
        "NestRunArchiveFailed",
        f'sum(increase(nest_run_archive_total{{outcome=~"failed|refused"}}[{STORAGE_WINDOW}])) > 0',
        "0m",
        "warning",
        "A run was not archived",
        "The run archive stopped retrying a run (archive_failed) or refused it for its "
        "logs' provenance (archive_refused). Its cluster files are kept; the Controller "
        "log names the run.",
        "storage-signals",
    ),
    Rule(
        "NestScratchRefused",
        f'sum(increase(nest_run_sweep_total{{outcome="refused"}}[{STORAGE_WINDOW}])) '
        f'+ sum(increase(nest_input_deletions_total{{outcome="refused"}}[{STORAGE_WINDOW}])) '
        "> 0",
        "0m",
        "warning",
        "The sweep or input.pkl deletion refused a run's files",
        "A cluster copy did not match its archive (sweep_refused), or something other "
        "than a plain file had the name input.pkl. Nothing more of that run is deleted; "
        "an operator should look at its directory.",
        "storage-signals",
    ),
    Rule(
        "NestEnvGcFailed",
        f'sum(increase(nest_env_gc_total{{outcome="failed"}}[{ENV_GC_WINDOW}])) > 0',
        "0m",
        "warning",
        "An environment GC pass failed",
        "The daily environment GC pass did not finish (the login node, the lock or the "
        "database). Nothing more was removed; unused environments keep their space.",
        "storage-signals",
    ),
    Rule(
        "NestDiskHigh",
        f'sum(increase(nest_disk_checks_total{{level=~"high|critical"}}[{DISK_WINDOW}])) > 0',
        "0m",
        "warning",
        "A work file system is filling up",
        "A disk check found a work file system at least NEST_DISK_HIGH_PERCENT full.",
        "storage-signals",
    ),
    Rule(
        "NestDiskCritical",
        f'sum(increase(nest_disk_checks_total{{level="critical"}}[{DISK_WINDOW}])) > 0',
        "0m",
        "critical",
        "A work file system is nearly full",
        "A disk check found a work file system at least NEST_DISK_CRITICAL_PERCENT full: "
        "new runs may fail to stage. Free space or enable environment GC.",
        "storage-signals",
    ),
    Rule(
        "NestSlurmObservationFailing",
        f'sum(increase(nest_slurm_observes_total{{outcome="failed"}}[{OBSERVE_WINDOW}])) '
        f">= {OBSERVE_FAILURES}",
        "0m",
        "warning",
        "The batched Slurm observation keeps failing",
        "At least 3 observation passes in an hour had an squeue or sacct command that "
        "failed (a login node or Slurm that did not answer) or an answer that could not "
        "be read. Live attempts keep their last recorded state until a pass or a "
        "status query succeeds; nest_slurm_commands_total's command label tells which "
        "command failed.",
        "slurm-observation",
    ),
    Rule(
        "NestControllerSignalUnparsed",
        "sum(increase(nest_controller_signal_unparsed_total[1h])) > 0",
        "0m",
        "warning",
        "The Controller writes signals the monitor does not know",
        "Sign-in, approval, remote-call or build counters may be incomplete: the "
        "Controller is newer than scripts/nest-monitor.py. Update the monitor's checkout.",
        "collectors",
    ),
    Rule(
        "NestPublicProbeFailed",
        "max(nest_public_probe_success) == 0",
        "1m",
        "critical",
        "The daily public gRPC probe failed",
        "The credential-free verify-public-grpc.py run failed at least one check "
        "(TLS, name, ALPN, unauthenticated refusal, path refusal or origin exposure).",
        "public-probe",
    ),
    Rule(
        "NestPublicProbeStale",
        f"time() - max(nest_public_probe_last_success_timestamp_seconds) > {PROBE_STALE_SECONDS}",
        "10m",
        "warning",
        "The public gRPC probe has not passed for over 26 hours",
        "No passing credential-free probe in 26 hours: the daily timer is not running, "
        "or every run since has failed.",
        "public-probe",
    ),
    Rule(
        "NestCertificateExpiringSoon",
        f"min(nest_public_tls_certificate_days_left) < {CERTIFICATE_DAYS}",
        "1m",
        "warning",
        "The public gRPC certificate expires in under 14 days",
        "Renewal normally happens 30 days before expiry; check the grpc-certificates "
        "container and its last renewal.",
        "public-probe",
    ),
    Rule(
        "NestGatewayResourceExhaustedHigh",
        f"(sum(increase(nest_gateway_resource_exhausted_total[{RATE_WINDOW}])) / "
        f"sum(increase(nest_gateway_requests_total[{RATE_WINDOW}])) > {EXHAUSTED_RATIO}) "
        f"and on() (sum(increase(nest_gateway_requests_total[{RATE_WINDOW}])) >= {MIN_REQUESTS})",
        "10m",
        "warning",
        "Over 20% of gateway requests are RESOURCE_EXHAUSTED",
        "Sustained for 10 minutes over at least 20 requests in 15 minutes. "
        "nest_gateway_resource_exhausted_total tells the gateway's rate limit from the "
        "Controller's quotas.",
        "gateway",
    ),
    Rule(
        "NestGatewayUpstreamFailures",
        f'sum(increase(nest_gateway_response_flags_total{{flag=~"UH|UF"}}[{RATE_WINDOW}])) '
        f">= {UPSTREAM_FAILURES}",
        "5m",
        "critical",
        "The gateway cannot reach the Controller (UH/UF)",
        "Envoy logged at least 3 requests with no healthy upstream or an upstream "
        "connection failure in 15 minutes; run nest-deploy-doctor.py gateway-runtime.",
        "gateway",
    ),
    Rule(
        "NestGatewayAccessLogUnparsed",
        "sum(increase(nest_gateway_access_log_unparsed_total[1h])) > 0",
        "0m",
        "warning",
        "The gateway access log no longer matches the monitor's format",
        "Gateway counters may be incomplete: the Envoy access-log format changed "
        "without scripts/nest-monitor.py.",
        "gateway",
    ),
    Rule(
        "NestControllerRpcRefused",
        f"sum(increase(nest_controller_rpc_refused_total[{RATE_WINDOW}])) >= 1",
        "0m",
        "warning",
        "The Controller refused calls from outside its allowed peers",
        "A call reached the Controller from an address outside NEST_GRPC_ALLOWED_PEERS: "
        "a network path that bypasses the gateway, or a changed gateway address.",
        "controller",
    ),
    Rule(
        "NestControllerRateLimitedSustained",
        f"sum(increase(nest_controller_rpc_rate_limited_total[{RATE_WINDOW}])) "
        f">= {RATE_LIMITED_WARNINGS}",
        "10m",
        "warning",
        "The Controller is rate-limiting calls persistently",
        "At least 10 per-User or per-address rate-limit warnings in 15 minutes, for 10 "
        "minutes. A single quota rejection is expected and does not alert.",
        "controller",
    ),
    Rule(
        "NestMigrationNotCompleted",
        'max(nest_migration_status{status!="completed"}) == 1 and on() '
        f"(time() - max(nest_migration_deploy_timestamp_seconds) > {MIGRATION_GRACE_SECONDS})",
        "5m",
        "critical",
        "The deployment's migration is not known to have completed",
        "15 minutes after the Controller container was created, the migration is failed, "
        "stuck, still running, absent, stale or unknown. Run nest-deploy-doctor.py "
        "migrate-status; do not remove containers or volumes to clear this.",
        "migration-status",
    ),
    Rule(
        "NestMonitorCollectorFailing",
        f"time() - max by (collector) "
        f'(nest_monitor_last_success_timestamp_seconds{{collector=~"{LOG_COLLECTORS}"}}) '
        f"> {COLLECTOR_STALE_SECONDS}",
        "5m",
        "warning",
        "A Nest monitoring collector has not succeeded for 15 minutes",
        "Its signals are stale: the container it reads is missing or not running, or "
        "Docker cannot be queried. See the collector's journal. The health collector "
        "reports a stopped container as a result, not a failure (NestServiceDown).",
        "collectors",
    ),
    Rule(
        "NestMonitorCollectorMissing",
        f'(count(nest_monitor_last_run_timestamp_seconds{{collector=~"{ALL_COLLECTORS}"}}) '
        f"< {COLLECTOR_COUNT}) "
        f'or absent(nest_monitor_last_run_timestamp_seconds{{collector=~"{ALL_COLLECTORS}"}})',
        "30m",
        "warning",
        "Nest monitoring series are missing",
        "At least one collector's text file is not being scraped: the timer never ran, "
        "the textfile directory is not mounted, or the scrape job is down.",
        "collectors",
    ),
)


DEFAULT_JOB = "nest"
_JOB = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
# One deployment's name when several share a host (#118), such as `main` or
# `release`: the collectors' `--environment` label. Short, so rule UIDs stay within
# Grafana's 40 characters.
_ENVIRONMENT = re.compile(r"^[a-z][a-z0-9]{0,7}$")
_SELECTOR = re.compile(r"\b(nest_[a-z_]+)(\{)?")


def check_environment(environment: str | None) -> None:
    if environment is not None and not _ENVIRONMENT.match(environment):
        raise ValueError("the environment is 1-8 lower-case letters or digits, such as main")


def scoped(expr: str, job: str = DEFAULT_JOB, environment: str | None = None) -> str:
    """`expr` with every `nest_*` selector limited to the `nest` scrape job. With the
    textfile directory enabled, the existing node_exporter job serves the same files,
    so unscoped selectors would see each series twice (doubling counts and hiding a
    missing collector). With `environment`, also limited to that deployment's
    `environment` label (#118), so one deployment's series never count for another."""
    if not _JOB.match(job):
        raise ValueError("the job name has 1-64 letters, digits, '_', '.', ':' or '-'")
    check_environment(environment)
    matchers = f'job="{job}"' + (f',environment="{environment}"' if environment else "")

    def add(match: re.Match) -> str:
        name, brace = match.group(1), match.group(2)
        return f"{name}{{{matchers}," if brace else f"{name}{{{matchers}}}"

    return _SELECTOR.sub(add, expr)


def _labels(rule: Rule, environment: str | None = None) -> dict[str, str]:
    labels = {"service": "nest", "severity": rule.severity}
    if environment:
        labels["environment"] = environment
    return labels


def _annotations(rule: Rule, environment: str | None = None) -> dict[str, str]:
    return {
        "summary": f"[{environment}] {rule.summary}" if environment else rule.summary,
        "description": rule.description,
        "runbook_url": f"{RUNBOOK}#{rule.anchor}",
    }


def _group(environment: str | None) -> str:
    return f"{GROUP}-{environment}" if environment else GROUP


def _uid(rule: Rule, environment: str | None) -> str:
    if not environment:
        return rule.uid
    return f"{rule.uid[: 39 - len(environment)].rstrip('-')}-{environment}"


def prometheus(job: str = DEFAULT_JOB, environment: str | None = None) -> str:
    # JSON strings are valid YAML double-quoted scalars.
    q = json.dumps
    check_environment(environment)
    lines = [
        "# Generated by deploy/monitoring/nest_alerts.py; edit that file, not this one.",
        "groups:",
        f"  - name: {_group(environment)}",
        f"    interval: {INTERVAL}",
        "    rules:",
    ]
    for rule in RULES:
        lines += [
            f"      - alert: {rule.name}",
            f"        expr: {q(scoped(rule.expr, job, environment))}",
            f"        for: {rule.duration}",
            "        labels:",
            *(f"          {k}: {q(v)}" for k, v in _labels(rule, environment).items()),
            "        annotations:",
            *(f"          {k}: {q(v)}" for k, v in _annotations(rule, environment).items()),
        ]
    return "\n".join(lines) + "\n"


_UID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def grafana(
    datasource_uid: str,
    contact_point: str,
    paused: bool = False,
    job: str = DEFAULT_JOB,
    environment: str | None = None,
) -> dict:
    if not _UID.match(datasource_uid):
        raise ValueError("the data source UID has 1-40 letters, digits, '-' or '_'")
    if not contact_point.strip() or any(ord(c) < 32 or c in "${}" for c in contact_point):
        raise ValueError("name an existing contact point (no control characters, $ or braces)")
    check_environment(environment)
    rules = []
    for rule in RULES:
        rules.append(
            {
                "uid": _uid(rule, environment),
                "title": f"{rule.name} ({environment})" if environment else rule.name,
                "condition": "C",
                "data": [
                    {
                        "refId": "A",
                        "relativeTimeRange": {"from": 900, "to": 0},
                        "datasourceUid": datasource_uid,
                        "model": {
                            "refId": "A",
                            "expr": f"count({scoped(rule.expr, job, environment)}) or vector(0)",
                            "instant": True,
                            "range": False,
                            "intervalMs": 60000,
                            "maxDataPoints": 43200,
                        },
                    },
                    {
                        "refId": "C",
                        "relativeTimeRange": {"from": 0, "to": 0},
                        "datasourceUid": "__expr__",
                        "model": {
                            "refId": "C",
                            "type": "threshold",
                            "expression": "A",
                            "conditions": [{"evaluator": {"type": "gt", "params": [0]}}],
                        },
                    },
                ],
                # The query always answers (`or vector(0)`): no data means Prometheus
                # or the data source itself is failing, which must not look healthy.
                "noDataState": "Alerting",
                "execErrState": "Error",
                "for": rule.duration,
                "labels": _labels(rule, environment),
                "annotations": _annotations(rule, environment),
                "isPaused": paused,
                "notification_settings": {"receiver": contact_point},
            }
        )
    if len({r["uid"] for r in rules}) != len(rules):
        raise ValueError("rule UIDs would collide for this environment")
    return {
        "apiVersion": 1,
        "groups": [
            {
                "orgId": 1,
                "name": _group(environment),
                "folder": FOLDER,
                "interval": INTERVAL,
                "rules": rules,
            }
        ],
    }


@dataclass(frozen=True)
class Panel:
    title: str
    expr: str
    legend: str
    unit: str = "short"


# The dashboard's panels, pilot signals first (docs/source/monitoring.md#dashboard).
PANELS = (
    Panel(
        "Service state",
        "max by (component, status) (nest_container_health) == 1",
        "{{component}} {{status}}",
    ),
    Panel(
        "Container restarts (30 min)",
        "max by (component) (increase(nest_container_restarts_total[30m]))",
        "{{component}}",
    ),
    Panel(
        "Sign-ins by outcome and reason (1 h)",
        "sum by (outcome, reason) (increase(nest_sign_in_total[1h]))",
        "{{outcome}} {{reason}}",
    ),
    Panel(
        "nest login approvals (1 h)",
        "sum by (outcome, reason) (increase(nest_cli_approval_total[1h]))",
        "{{outcome}} {{reason}}",
    ),
    Panel(
        "Hosted pilot approval checks (1 h)",
        "sum by (result) (increase(nest_pilot_approval_checks_total[1h]))",
        "{{result}}",
    ),
    Panel(
        "Remote calls by outcome and cause (1 h)",
        "sum by (outcome, cause) (increase(nest_remote_calls_total[1h]))",
        "{{outcome}} {{cause}}",
    ),
    Panel(
        "Remote-call platform failure share (1 h)",
        'sum(increase(nest_remote_calls_total{outcome="failed",cause=~"platform|other"}[1h])) / '
        'sum(increase(nest_remote_calls_total{outcome=~"succeeded|failed"}[1h]))',
        "platform failures",
        "percentunit",
    ),
    Panel(
        "Environment builds by outcome and side (6 h)",
        "sum by (outcome, side) (increase(nest_env_builds_total[6h]))",
        "{{outcome}} {{side}}",
    ),
    Panel(
        "Run archive, sweep and input.pkl outcomes (6 h)",
        " or ".join(
            f'label_replace(sum by (outcome) (increase({metric}[6h])), "task", "{task}", "", "")'
            for task, metric in (
                ("archive", "nest_run_archive_total"),
                ("sweep", "nest_run_sweep_total"),
                ("input", "nest_input_deletions_total"),
            )
        ),
        "{{task}} {{outcome}}",
    ),
    Panel(
        "Disk checks by level (1 h)",
        "sum by (level) (increase(nest_disk_checks_total[1h]))",
        "{{level}}",
    ),
    Panel(
        "Slurm observation passes (1 h)",
        "sum by (outcome) (increase(nest_slurm_observes_total[1h]))",
        "{{outcome}}",
    ),
    Panel(
        "Slurm observation commands (1 h)",
        "sum by (command) (increase(nest_slurm_commands_total[1h]))",
        "{{command}}",
    ),
    Panel(
        "Gateway requests per minute by code",
        "sum by (code) (rate(nest_gateway_requests_total[5m])) * 60",
        "{{code}}",
    ),
    Panel(
        "RESOURCE_EXHAUSTED by source (15 min)",
        "sum by (source) (increase(nest_gateway_resource_exhausted_total[15m]))",
        "{{source}}",
    ),
    Panel(
        "Gateway response flags (15 min)",
        "sum by (flag) (increase(nest_gateway_response_flags_total[15m]))",
        "{{flag}}",
    ),
    Panel(
        "Controller refused and rate-limited (15 min)",
        "sum(increase(nest_controller_rpc_refused_total[15m])) or "
        "sum by (scope) (increase(nest_controller_rpc_rate_limited_total[15m]))",
        "{{scope}}",
    ),
    Panel(
        "Certificate days left",
        "min(nest_public_tls_certificate_days_left)",
        "days left",
        "d",
    ),
    Panel(
        "Hours since a passing public probe",
        "(time() - max(nest_public_probe_last_success_timestamp_seconds)) / 3600",
        "hours",
        "h",
    ),
    Panel(
        "Migration status",
        "max by (status) (nest_migration_status) == 1",
        "{{status}}",
    ),
    Panel(
        "Seconds since each collector succeeded",
        "time() - max by (collector) (nest_monitor_last_success_timestamp_seconds)",
        "{{collector}}",
        "s",
    ),
)


def dashboard(datasource_uid: str, job: str = DEFAULT_JOB, environment: str | None = None) -> dict:
    """A Grafana dashboard of [`PANELS`], two per row, each query scoped like the
    rules. It names the data source by UID only: no credential, host or address."""
    if not _UID.match(datasource_uid):
        raise ValueError("the data source UID has 1-40 letters, digits, '-' or '_'")
    check_environment(environment)
    datasource = {"type": "prometheus", "uid": datasource_uid}
    panels = []
    for index, panel in enumerate(PANELS):
        panels.append(
            {
                "id": index + 1,
                "type": "timeseries",
                "title": panel.title,
                "datasource": datasource,
                "gridPos": {"h": 8, "w": 12, "x": 12 * (index % 2), "y": 8 * (index // 2)},
                "fieldConfig": {"defaults": {"unit": panel.unit}, "overrides": []},
                "targets": [
                    {
                        "refId": "A",
                        "datasource": datasource,
                        "expr": scoped(panel.expr, job, environment),
                        "legendFormat": panel.legend,
                    }
                ],
            }
        )
    suffix = f" ({environment})" if environment else ""
    return {
        "uid": f"nest-pilot-{environment}" if environment else "nest-pilot",
        "title": f"Nest hosted pilot{suffix}",
        "tags": ["nest"],
        "timezone": "utc",
        "schemaVersion": 39,
        "editable": True,
        "time": {"from": "now-24h", "to": "now"},
        "refresh": "1m",
        "panels": panels,
    }


def main(argv: list[str] | None = None) -> int:
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    commands = top.add_subparsers(dest="command", required=True)
    job = argparse.ArgumentParser(add_help=False)
    job.add_argument(
        "--job", default=DEFAULT_JOB, help="the Nest scrape job's name (default: %(default)s)"
    )
    job.add_argument(
        "--environment",
        help="one deployment of several on a host (#118), as the collectors label it",
    )
    commands.add_parser("prometheus", parents=[job])
    board = commands.add_parser("dashboard", parents=[job])
    board.add_argument("--datasource-uid", required=True)
    render = commands.add_parser("grafana", parents=[job])
    render.add_argument("--datasource-uid", required=True)
    render.add_argument("--contact-point", required=True)
    render.add_argument(
        "--paused", action="store_true", help="provision the rules paused (a first rollout)"
    )
    args = top.parse_args(argv)
    try:
        if args.command == "prometheus":
            sys.stdout.write(prometheus(args.job, args.environment))
            return 0
        if args.command == "dashboard":
            board = dashboard(args.datasource_uid, args.job, args.environment)
            sys.stdout.write(json.dumps(board, indent=2) + "\n")
            return 0
        provisioned = grafana(
            args.datasource_uid, args.contact_point, args.paused, args.job, args.environment
        )
        sys.stdout.write(json.dumps(provisioned, indent=2))
    except ValueError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
