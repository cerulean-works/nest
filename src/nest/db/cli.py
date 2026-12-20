"""
`nest-db`: apply and verify the Controller's PostgreSQL schema.

Usage:

    nest-db upgrade   # apply pending migrations (advisory-locked, transactional)
    nest-db verify    # exit 0 only if the schema matches this Nest version
    nest-db status    # list applied and pending migrations
    nest-db tls-status  # exit 0 only for an encrypted, verify-full connection

    # Platform administrator recovery (see "Recover platform administration"):
    nest-db admin status
    nest-db admin find-user --email ADDRESS
    nest-db admin grant  --user-id UUID --operator NAME --reason TEXT
    nest-db admin revoke --user-id UUID --operator NAME --reason TEXT
    nest-db admin audit  [--user-id UUID] [--limit N]

    # Browser and CLI sessions (see "Revoke sessions"):
    nest-db sessions list   --user-id UUID
    nest-db sessions revoke --user-id UUID | --session-id UUID

    # The HPC Platform Catalog and Login-Node Registry (see "HPC Platforms"):
    nest-db platform list
    nest-db platform show     PLATFORM
    nest-db platform create   --slug SLUG --name NAME [--operated-by NAME] [--default]
    nest-db platform update   PLATFORM [--name NAME] [--operated-by NAME | --clear-operated-by]
    nest-db platform disable | enable PLATFORM
    nest-db platform set-default PLATFORM | --none
    nest-db platform add-node PLATFORM --host HOST [--port N] --modes A,B
                              [--priority N] [--host-key-pin REF]
    nest-db platform update-node NODE_ID [--modes A,B] [--priority N] [--port N]
                              [--host-key-pin REF] [--status active|disabled]
    nest-db platform remove-node NODE_ID
    nest-db platform grant | revoke PLATFORM --project-id UUID
    (every change also takes --operator NAME --reason TEXT)

    # The Platform-scoped Slurm Account Registry (see "Slurm accounts"):
    nest-db account list     PLATFORM
    nest-db account show     PLATFORM --project-id UUID
    nest-db account register PLATFORM NAME [--kind standard|chargeback] [--description TEXT]
    nest-db account disable | enable PLATFORM NAME
    nest-db account set-mode-a-default PLATFORM NAME | --none
    nest-db account link     PLATFORM NAME --project-id UUID --modes A,B [--default]
    nest-db account unlink   PLATFORM NAME --project-id UUID
    nest-db account clear-default  PLATFORM --project-id UUID
    nest-db account native-default PLATFORM --project-id UUID --allow | --forbid
    nest-db account allow-partition | forbid-partition PLATFORM NAME PARTITION
                             --project-id UUID
    nest-db account allow-gpu-type | forbid-gpu-type PLATFORM NAME PARTITION GPU_TYPE
                             --project-id UUID
    nest-db account allow-slurm-grant | forbid-slurm-grant PLATFORM NAME
                             qos QOS | exclusive | profile PROFILE --project-id UUID
    nest-db account slurm-defaults PLATFORM --project-id UUID --set JSON | --clear
    (every change also takes --operator NAME --reason TEXT)

    # Execution authority policies and HPC account bindings (see "HPC access"):
    nest-db hpc-access show    PLATFORM [--project-id UUID]
    nest-db hpc-access set-platform-policy PLATFORM --authorities LIST
    nest-db hpc-access set-project-policy  PLATFORM --project-id UUID --authorities LIST
    nest-db hpc-access bindings PLATFORM [--user-id UUID]
    nest-db hpc-access attest  PLATFORM --user-id UUID --unix-user NAME
                               --method operator_attestation|nchc_attestation
                               --evidence-ref REF [--unix-uid N]
    nest-db hpc-access revoke  BINDING_ID --revoked-reason CODE
    (every change also takes --operator NAME --reason TEXT; LIST is
    controller_owned, user_owned, both comma-separated, or none)

    # Durable Provider approvals (see "Onboard a Project"):
    nest-db provider list    [--provider PROVIDER] [--project-id UUID] [--status S]
    nest-db provider approve | revoke PROVIDER --project-id UUID
    nest-db provider import  PROVIDER --project-ids ID,ID [--dry-run]
    nest-db provider export  PROVIDER   # approved IDs, for a rollback list
    (every change also takes --operator NAME --reason TEXT)

    # Hosted pilot visibility in the Console (see "Move the sign-in origin"):
    nest-db pilot list    [--status approved|revoked]
    nest-db pilot approve | revoke --user-id UUID
    (every change also takes --operator NAME --reason TEXT)

    # Projects (see "Onboard a Project"):
    nest-db project create --name NAME --owner-user-id UUID [--organization-id UUID]
                           --operator NAME --reason TEXT

    # Execution Registry recovery (see "Execution Registry"):
    nest-db execution list [--platform PLATFORM]
    nest-db execution reconcile ATTEMPT_ID --slurm-job-id N | --not-submitted
                              --operator NAME --reason EVIDENCE

    # CI service principals (see "CI workload identity"):
    nest-db service-principal list | show PRINCIPAL | create NAME
    nest-db service-principal trust PRINCIPAL --audience AUD --repository OWNER/NAME
                              --repository-id N --repository-owner-id N
                              --ref REF --workflow PATH [--environment NAME]
    nest-db service-principal grant PRINCIPAL --project-id UUID --capabilities CAP,CAP
                              [--platform PLATFORM]
    nest-db service-principal revoke PRINCIPAL | revoke-policy ID | revoke-grant ID
                              | revoke-session ID | prune
    (every change also takes --operator NAME --reason TEXT)

    # The security audit log (see "Security audit log"):
    nest-db audit list   [--user-id UUID] [--project-id UUID] [--event NAME] [--limit N]
    nest-db audit verify # seal new records, then check the hash chain

Reads the same `NEST_DATABASE_*` settings as the Controller. Exit status: 0 on
success, 1 when the schema is not current, a migration failed or an admin change
or revocation or Platform or Slurm account change was not made or the audit chain
is broken, 2 for invalid configuration or arguments, 3 when the database is
unreachable.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any
from uuid import UUID

import psycopg
from psycopg.conninfo import conninfo_to_dict

from .._logging import configure_logging
from ..audit import AuditLog
from ..config import ConfigError, load_database_config
from ..config_file import resolve as resolve_config_file
from ..errors import DatabaseUnavailableError
from . import service_cli
from ._transaction import audit_context, transaction
from .accounting import AccountingQueue
from .accounts import SLURM_GRANT_OPTIONS, ProjectAccountLink, SlurmAccount, SlurmAccountStore
from .approvals import ProviderApprovalStore, parse_project_ids
from .bootstrap import audit_events, bootstrap_state
from .connection import Database, DatabaseError
from .executions import Attempt, ExecutionRegistry, ExecutionRegistryError
from .hpc_access import VERIFICATION_METHODS, HPCAccessError, HPCAccessStore, HPCBinding
from .identity import IdentityStore, UserNotActiveError
from .migrate import MigrationError, schema_status, upgrade, verify
from .pilot import PILOT_STATUSES, HostedPilotStore
from .platforms import (
    LoginNodeNotFoundError,
    Platform,
    PlatformError,
    PlatformLoginNode,
    PlatformNotFoundError,
    PlatformStore,
)
from .projects import ProjectNotFoundError, ProjectStore, UserNotFoundError
from .sessions import SessionStore


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nest-db",
        description="Apply and verify the Nest Controller's PostgreSQL schema.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("upgrade", help="apply pending migrations")
    up.add_argument(
        "--lock-timeout",
        type=float,
        default=60.0,
        metavar="SECONDS",
        help="how long to wait for a concurrent upgrade (default: 60)",
    )
    commands.add_parser("verify", help="check that the schema is current and unmodified")
    commands.add_parser("status", help="list applied and pending migrations")
    commands.add_parser(
        "tls-status",
        help="report whether this connection is encrypted and verified",
        description=(
            "Connects with the NEST_DATABASE_* settings and prints the client's TLS "
            "settings and the server's own pg_stat_ssl view of the connection. Prints "
            "no password, URL query value or key material. Exits 0 only for an "
            "encrypted connection with sslmode=verify-full."
        ),
    )

    admin = commands.add_parser(
        "admin",
        help="inspect and recover platform administration",
        description=(
            "Operator recovery for platform_admin. Authenticated by the database "
            "credentials in NEST_DATABASE_*; every change is audited with the "
            "operator name and the PostgreSQL role."
        ),
    )
    actions = admin.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="show the bootstrap and the current administrators")
    find = actions.add_parser("find-user", help="list Users whose sign-in reported an address")
    find.add_argument("--email", required=True)
    for name, verb in (("grant", "grant platform_admin to"), ("revoke", "revoke it from")):
        change = actions.add_parser(name, help=f"{verb} a User")
        change.add_argument("--user-id", required=True, type=UUID, metavar="UUID")
        change.add_argument(
            "--operator", required=True, help="who is making the change, for the audit log"
        )
        change.add_argument("--reason", required=True, help="why, for the audit log")
    audit = actions.add_parser("audit", help="show the platform audit log, newest first")
    audit.add_argument("--user-id", type=UUID, metavar="UUID", help="only entries about this User")
    audit.add_argument("--limit", type=int, default=50)

    sessions = commands.add_parser(
        "sessions",
        help="list and revoke Users' sessions",
        description=(
            "Administrative session revocation. Authenticated by the database "
            "credentials in NEST_DATABASE_*. Revocation takes effect at once: the "
            "session's access tokens and refresh secret are refused from then on."
        ),
    )
    session_actions = sessions.add_subparsers(dest="action", required=True)
    listing = session_actions.add_parser("list", help="list a User's active sessions")
    listing.add_argument("--user-id", required=True, type=UUID, metavar="UUID")
    revoke = session_actions.add_parser("revoke", help="revoke one session or all of a User's")
    target = revoke.add_mutually_exclusive_group(required=True)
    target.add_argument("--user-id", type=UUID, metavar="UUID", help="every session of this User")
    target.add_argument(
        "--session-id",
        type=UUID,
        metavar="UUID",
        help="this session and every session rotated from the same sign-in",
    )

    _platform_parser(commands)
    _account_parser(commands)
    _hpc_access_parser(commands)
    _execution_parser(commands)
    _provider_parser(commands)
    _pilot_parser(commands)
    _project_parser(commands)
    service_cli.add_parser(commands, _change_parent())

    security = commands.add_parser(
        "audit",
        help="read and verify the security audit log",
        description=(
            "The append-only security audit log (security_audit_events). Records never "
            "contain tokens, codes, email addresses or credentials."
        ),
    )
    audit_actions = security.add_subparsers(dest="action", required=True)
    events = audit_actions.add_parser("list", help="show security audit records, newest first")
    events.add_argument("--user-id", type=UUID, metavar="UUID", help="only this actor's records")
    events.add_argument("--project-id", type=UUID, metavar="UUID", help="only this Project's")
    events.add_argument("--event", help="only this event, such as run.submit")
    events.add_argument("--limit", type=int, default=50)
    audit_actions.add_parser("verify", help="seal new records, then check the hash chain")
    return parser


def _change_parent() -> argparse.ArgumentParser:
    change = argparse.ArgumentParser(add_help=False)
    change.add_argument(
        "--operator", required=True, help="who is making the change, for the audit log"
    )
    change.add_argument("--reason", required=True, help="why, for the audit log")
    return change


def _provider_parser(commands) -> None:
    provider = commands.add_parser(
        "provider",
        help="manage durable Provider approvals of Projects",
        description=(
            "Provider approvals read by Controllers with NEST_PROVIDER_APPROVALS=database "
            "at every submission. PROVIDER is the Controller's Platform Profile ID (such as "
            "default), or local. Authenticated by the database credentials in NEST_DATABASE_*; "
            "every change is audited with the operator name, the reason and the PostgreSQL role."
        ),
    )
    actions = provider.add_subparsers(dest="action", required=True)
    change = _change_parent()
    listing = actions.add_parser("list", help="list approval records")
    listing.add_argument("--provider")
    listing.add_argument("--project-id", type=UUID, metavar="UUID")
    listing.add_argument("--status", choices=("approved", "revoked"))
    for name, verb in (("approve", "approve"), ("revoke", "revoke the approval of")):
        item = actions.add_parser(name, parents=[change], help=f"{verb} a Project")
        item.add_argument("provider", metavar="PROVIDER")
        item.add_argument("--project-id", required=True, type=UUID, metavar="UUID")
    imported = actions.add_parser(
        "import",
        parents=[change],
        help="approve explicit Project IDs, such as NEST_PROVIDER_ALLOWED_PROJECTS",
    )
    imported.add_argument("provider", metavar="PROVIDER")
    imported.add_argument(
        "--project-ids",
        required=True,
        metavar="ID,ID",
        help="comma-separated Project IDs; '*' is refused",
    )
    imported.add_argument(
        "--dry-run", action="store_true", help="show what would change and write nothing"
    )
    exported = actions.add_parser(
        "export",
        help="print the currently approved Project IDs, comma-separated, for a rollback "
        "NEST_PROVIDER_ALLOWED_PROJECTS",
    )
    exported.add_argument("provider", metavar="PROVIDER")


def _provider(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db provider` action on an open, verified database."""
    store = ProviderApprovalStore(database)
    try:
        if args.action == "list":
            after = None
            while True:
                page = store.list_approvals(
                    provider=args.provider,
                    project_id=args.project_id,
                    status=args.status,
                    limit=500,
                    after=after,
                )
                for approval in page:
                    print(
                        f"{approval.provider} project={approval.project_id} "
                        f"status={approval.status} since={approval.updated_at.isoformat()}"
                    )
                if len(page) < 500:
                    return 0
                after = (page[-1].provider, page[-1].project_id)
        if args.action == "export":
            ids = store.export_approved(args.provider)
            print(",".join(str(pid) for pid in ids))
            print(
                f"{len(ids)} approved Project(s); revoked and deleted Projects are excluded",
                file=sys.stderr,
            )
            return 0
        if args.action == "import":
            ids = parse_project_ids([args.project_ids])
            result = store.import_projects(
                args.provider, ids, operator=args.operator, reason=args.reason, dry_run=args.dry_run
            )
            verb = "would approve" if result.dry_run else "approved"
            for pid in result.approved:
                print(f"{verb} {pid}")
            for pid in result.unchanged:
                print(f"already approved {pid}")
            for pid in result.revoked:
                print(f"left revoked {pid} (approve it explicitly if intended)")
            print(
                f"{len(result.approved)} {verb}, {len(result.unchanged)} already approved, "
                f"{len(result.revoked)} left revoked"
                + (" (dry run: nothing written)" if result.dry_run else "")
            )
            return 0
        change = store.approve if args.action == "approve" else store.revoke
        if not change(args.provider, args.project_id, operator=args.operator, reason=args.reason):
            print(
                "No change: the Project "
                + (
                    "is already approved"
                    if args.action == "approve"
                    else "already has a recorded revocation"
                ),
                file=sys.stderr,
            )
            return 1
        print(
            f"Project {args.project_id} "
            + ("approved for" if args.action == "approve" else "no longer approved for")
            + f" Provider {args.provider}"
        )
        return 0
    except ProjectNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2


def _pilot_parser(commands) -> None:
    pilot = commands.add_parser(
        "pilot",
        help="manage which Users the Console shows the hosted pilot profile",
        description=(
            "Per-User hosted pilot visibility, read by the Console's Connect panel on every "
            "request while NEST_CONSOLE_HOSTED_PROFILE=pilot. Visibility only: it grants no "
            "Project, Platform or execution authority. Every change is audited with the "
            "operator name, the reason and the PostgreSQL role."
        ),
    )
    actions = pilot.add_subparsers(dest="action", required=True)
    change = _change_parent()
    listing = actions.add_parser("list", help="list pilot records, most recent first")
    listing.add_argument("--status", choices=PILOT_STATUSES)
    listing.add_argument("--limit", type=int, default=100)
    for name, verb in (("approve", "approve"), ("revoke", "revoke the approval of")):
        item = actions.add_parser(name, parents=[change], help=f"{verb} a User")
        item.add_argument("--user-id", required=True, type=UUID, metavar="UUID")


def _pilot(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db pilot` action on an open, verified database."""
    store = HostedPilotStore(database)
    try:
        if args.action == "list":
            for access in store.list_access(status=args.status, limit=args.limit):
                print(
                    f"user={access.user_id} status={access.status} "
                    f"since={access.updated_at.isoformat()}"
                )
            return 0
        change = store.approve if args.action == "approve" else store.revoke
        if not change(args.user_id, operator=args.operator, reason=args.reason):
            print(
                "No change: the User "
                + ("is already approved" if args.action == "approve" else "is already revoked"),
                file=sys.stderr,
            )
            return 1
        print(
            f"User {args.user_id} "
            + (
                "may now see the hosted pilot profile"
                if args.action == "approve"
                else "no longer sees the hosted pilot profile"
            )
        )
        return 0
    except UserNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2


def _project_parser(commands) -> None:
    project = commands.add_parser(
        "project",
        help="create Projects as an operator",
        description=(
            "Operator Project creation. The Owner must be an active User (they sign in once "
            "first). Authenticated by the database credentials in NEST_DATABASE_*; the "
            "creation is audited with the operator name, the reason and the PostgreSQL role."
        ),
    )
    actions = project.add_subparsers(dest="action", required=True)
    create = actions.add_parser(
        "create", parents=[_change_parent()], help="create a Project with its Owner"
    )
    create.add_argument("--name", required=True)
    create.add_argument("--owner-user-id", required=True, type=UUID, metavar="UUID")
    create.add_argument("--organization-id", type=UUID, metavar="UUID")


def _project(database: Database, args: argparse.Namespace) -> int:
    """Runs `nest-db project create` on an open, verified database."""
    owner = args.owner_user_id
    try:
        with (
            database.connection() as conn,
            transaction(database, conn, "create a Project") as cursor,
        ):
            active = cursor.execute(
                "SELECT 1 FROM users WHERE id = %s AND status = 'active' FOR SHARE", (owner,)
            ).fetchone()
            if active is None:
                raise UserNotFoundError(
                    "The Owner is not an active Nest User; ask them to sign in first"
                )
            with audit_context(cursor, operator=args.operator, reason=args.reason):
                project = ProjectStore(database).create_project(
                    args.name,
                    created_by_user_id=owner,
                    organization_id=args.organization_id,
                    conn=conn,
                )
    except UserNotFoundError as exc:
        print(exc, file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    print(f"project_id={project.id} owner={owner}")
    return 0


def _execution_parser(commands) -> None:
    execution = commands.add_parser(
        "execution",
        help="list in-flight execution attempts and reconcile unknown outcomes",
        description=(
            "Execution Registry recovery. An attempt is 'unknown' when sbatch may have run "
            "but no Slurm job ID arrived; Nest never resubmits it until an operator has "
            "checked the cluster and reconciled it here with the evidence, which is kept "
            "in the security audit log."
        ),
    )
    actions = execution.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="list attempts still in flight, oldest first")
    listing.add_argument("--platform", metavar="PLATFORM", help="only this Platform's")
    reconcile = actions.add_parser("reconcile", help="resolve an unknown attempt from evidence")
    reconcile.add_argument("attempt_id", type=int, metavar="ATTEMPT_ID")
    outcome = reconcile.add_mutually_exclusive_group(required=True)
    outcome.add_argument(
        "--slurm-job-id", type=int, metavar="N", help="the job Slurm accepted for the attempt"
    )
    outcome.add_argument(
        "--not-submitted",
        action="store_true",
        help="Slurm has no job for the attempt; the execution may be retried",
    )
    reconcile.add_argument(
        "--operator", required=True, help="who checked the cluster, for the audit log"
    )
    reconcile.add_argument(
        "--reason", required=True, help="the evidence checked, such as an sacct query"
    )
    accounting = actions.add_parser(
        "accounting", help="show an execution's stored Slurm accounting, with raw sacct records"
    )
    accounting.add_argument("execution_id", metavar="EXECUTION_ID")


def _print_attempt(attempt: Attempt) -> None:
    print(
        f"attempt {attempt.id} execution={attempt.execution_id} "
        f"number={attempt.attempt_number} platform={attempt.endpoint.platform_slug} "
        f"status={attempt.status} slurm_job_id={attempt.slurm_job_id or '-'} "
        f"account={attempt.slurm_account or '-'} error_kind={attempt.error_kind or '-'} "
        f"updated_at={attempt.updated_at.isoformat()}"
    )


def _execution(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db execution` action on an open, verified database."""
    registry = ExecutionRegistry(database)
    if args.action == "list":
        platform_id = None
        if args.platform is not None:
            platform = PlatformStore(database).get_platform(args.platform)
            if platform is None:
                print("No such Platform", file=sys.stderr)
                return 1
            platform_id = platform.id
        for attempt in registry.live_attempts(platform_id):
            _print_attempt(attempt)
        return 0
    if args.action == "accounting":
        return _print_accounting(database, args.execution_id)
    if args.slurm_job_id is not None and args.slurm_job_id <= 0:
        print("--slurm-job-id must be positive", file=sys.stderr)
        return 2
    try:
        attempt = registry.reconcile(
            args.attempt_id,
            evidence=args.reason,
            slurm_job_id=args.slurm_job_id,
            not_submitted=args.not_submitted,
        )
    except ExecutionRegistryError as exc:
        print(exc, file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        _record_reconciliation(database, registry, attempt, args)
    except DatabaseUnavailableError as exc:
        print(f"Reconciled, but the audit record was not written: {exc}", file=sys.stderr)
        return 3
    _print_attempt(attempt)
    return 0


def _print_accounting(database: Database, execution_id: str) -> int:
    """Prints every attempt's stored Slurm accounting of one execution, raw record too."""
    stored = AccountingQueue(database).for_execution(execution_id)
    if not stored:
        print("No Slurm accounting is stored or queued for that execution", file=sys.stderr)
        return 1
    for number, record in sorted(stored.items()):
        print(
            f"attempt {number} status={record.status} tries={record.tries} "
            f"enqueued_at={record.enqueued_at.isoformat()} "
            f"settled_at={record.settled_at.isoformat() if record.settled_at else '-'} "
            f"last_error={record.last_error or '-'}"
        )
        if record.raw_record:
            print(record.raw_record)
    return 0


def _record_reconciliation(
    database: Database, registry: ExecutionRegistry, attempt: Attempt, args: argparse.Namespace
) -> None:
    AuditLog(database).record(
        "execution.reconciled",
        "succeeded",
        project_id=registry.project_of(attempt.execution_id),
        resource_type="execution_attempt",
        resource_id=str(attempt.id),
        interface="cli",
        details={
            "via": "manual",
            "operator": args.operator.strip()[:200],
            "evidence": args.reason.strip()[:500],
            "execution_id": attempt.execution_id,
            "platform_id": str(attempt.platform_id),
            "outcome": attempt.status,
            "slurm_job_id": attempt.slurm_job_id,
        },
        required=True,
    )


def _platform_parser(commands) -> None:
    platform = commands.add_parser(
        "platform",
        help="manage HPC Platforms, their login nodes and Project grants",
        description=(
            "The HPC Platform Catalog and Login-Node Registry. Authenticated by the "
            "database credentials in NEST_DATABASE_*; every change is audited with the "
            "operator name, the reason and the PostgreSQL role. PLATFORM is a slug or ID."
        ),
    )
    actions = platform.add_subparsers(dest="action", required=True)
    change = argparse.ArgumentParser(add_help=False)
    change.add_argument(
        "--operator", required=True, help="who is making the change, for the audit log"
    )
    change.add_argument("--reason", required=True, help="why, for the audit log")
    actions.add_parser("list", help="list every Platform")
    show = actions.add_parser("show", help="show a Platform, its login nodes and grants")
    show.add_argument("platform", metavar="PLATFORM")
    create = actions.add_parser("create", parents=[change], help="register a Platform")
    create.add_argument("--slug", required=True, help="unique, permanent name such as nano4")
    create.add_argument("--name", required=True, help="display name")
    create.add_argument("--operated-by", metavar="NAME", help="operator metadata, such as NCHC")
    create.add_argument("--default", action="store_true", help="make it the default Platform")
    update = actions.add_parser("update", parents=[change], help="change a Platform's metadata")
    update.add_argument("platform", metavar="PLATFORM")
    update.add_argument("--name", help="display name")
    operated = update.add_mutually_exclusive_group()
    operated.add_argument("--operated-by", metavar="NAME", help="operator metadata")
    operated.add_argument("--clear-operated-by", action="store_true")
    for name, verb in (("disable", "disable"), ("enable", "re-enable")):
        status = actions.add_parser(name, parents=[change], help=f"{verb} a Platform")
        status.add_argument("platform", metavar="PLATFORM")
    default = actions.add_parser(
        "set-default", parents=[change], help="set or clear the default Platform"
    )
    target = default.add_mutually_exclusive_group(required=True)
    target.add_argument("platform", metavar="PLATFORM", nargs="?")
    target.add_argument("--none", action="store_true", help="clear the default")
    node = actions.add_parser("add-node", parents=[change], help="approve a login node")
    node.add_argument("platform", metavar="PLATFORM")
    node.add_argument("--host", required=True)
    node.add_argument("--port", type=int)
    node.add_argument("--modes", required=True, help="approved transport modes: A, B or A,B")
    node.add_argument("--priority", type=int, default=100, help="lower is tried first")
    node.add_argument(
        "--host-key-pin", metavar="REF", help="vetted host-key reference; required for Mode B"
    )
    edit = actions.add_parser("update-node", parents=[change], help="change a login node")
    edit.add_argument("node_id", type=int, metavar="NODE_ID")
    edit.add_argument("--modes")
    edit.add_argument("--priority", type=int)
    edit.add_argument("--port", type=int)
    edit.add_argument("--host-key-pin", metavar="REF")
    edit.add_argument("--status", choices=("active", "disabled"))
    remove = actions.add_parser("remove-node", parents=[change], help="remove a login node")
    remove.add_argument("node_id", type=int, metavar="NODE_ID")
    for name, verb in (("grant", "let a Project use"), ("revoke", "stop a Project using")):
        grant = actions.add_parser(name, parents=[change], help=f"{verb} a Platform")
        grant.add_argument("platform", metavar="PLATFORM")
        grant.add_argument("--project-id", required=True, type=UUID, metavar="UUID")


def _hpc_access_parser(commands) -> None:
    access = commands.add_parser(
        "hpc-access",
        help="manage execution authority policies and verified HPC account bindings",
        description=(
            "Which execution authorities (controller_owned: Controller SSH; user_owned: "
            "the User's own HPC account) a Platform and a Project on it permit, and the "
            "per-User HPC account bindings. A binding is verified only by recording an "
            "independent attestation; a User's typed username is never evidence. Nothing "
            "here stores a password, OTP, SSH key or session. Every change is audited "
            "with the operator name, the reason and the PostgreSQL role. PLATFORM is a "
            "slug or ID."
        ),
    )
    actions = access.add_subparsers(dest="action", required=True)
    change = argparse.ArgumentParser(add_help=False)
    change.add_argument(
        "--operator", required=True, help="who is making the change, for the audit log"
    )
    change.add_argument("--reason", required=True, help="why, for the audit log")
    show = actions.add_parser("show", help="show the authority policies in force")
    show.add_argument("platform", metavar="PLATFORM")
    show.add_argument("--project-id", type=UUID, metavar="UUID")
    authorities = argparse.ArgumentParser(add_help=False)
    authorities.add_argument(
        "--authorities",
        required=True,
        metavar="LIST",
        help="controller_owned, user_owned, both comma-separated, or none",
    )
    platform_policy = actions.add_parser(
        "set-platform-policy",
        parents=[change, authorities],
        help="append the Platform's next authority policy version",
    )
    platform_policy.add_argument("platform", metavar="PLATFORM")
    project_policy = actions.add_parser(
        "set-project-policy",
        parents=[change, authorities],
        help="append a Project's next authority policy version on the Platform",
    )
    project_policy.add_argument("platform", metavar="PLATFORM")
    project_policy.add_argument("--project-id", required=True, type=UUID, metavar="UUID")
    listing = actions.add_parser("bindings", help="list HPC account binding versions")
    listing.add_argument("platform", metavar="PLATFORM")
    listing.add_argument("--user-id", type=UUID, metavar="UUID")
    attest = actions.add_parser(
        "attest",
        parents=[change],
        help="record an independent attestation as a User's verified binding",
    )
    attest.add_argument("platform", metavar="PLATFORM")
    attest.add_argument("--user-id", required=True, type=UUID, metavar="UUID")
    attest.add_argument("--unix-user", required=True, metavar="NAME")
    attest.add_argument("--unix-uid", type=int, metavar="N")
    attest.add_argument("--method", required=True, choices=VERIFICATION_METHODS)
    attest.add_argument(
        "--evidence-ref",
        required=True,
        metavar="REF",
        help="reference to the attestation, such as a ticket ID; never the evidence itself",
    )
    revoke = actions.add_parser("revoke", parents=[change], help="revoke a current binding")
    revoke.add_argument("binding_id", type=UUID, metavar="BINDING_ID")
    revoke.add_argument(
        "--revoked-reason", required=True, metavar="CODE", help="such as left_project"
    )


def _print_binding(binding: HPCBinding) -> None:
    print(
        f"binding {binding.id} user={binding.user_id} platform={binding.platform_id} "
        f"version={binding.version} unix_user={binding.unix_user} "
        f"uid={binding.unix_uid if binding.unix_uid is not None else '-'} "
        f"status={binding.status} source={binding.claim_source}"
        + (
            f" method={binding.verification_method} evidence={binding.verification_evidence_ref}"
            f" verified_by={json.dumps(binding.verified_by)}"
            if binding.verified_at
            else ""
        )
        + (f" revoked_reason={binding.revoked_reason}" if binding.revoked_reason else "")
    )


def _hpc_access(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db hpc-access` action on an open, verified database."""
    store = HPCAccessStore(database)
    audit: dict[str, Any] = {
        "operator": getattr(args, "operator", None),
        "reason": getattr(args, "reason", None),
    }

    def authorities() -> list[str]:
        raw = args.authorities.strip()
        return [] if raw == "none" else [a for a in raw.split(",") if a.strip()]

    try:
        if args.action == "show":
            platform = PlatformStore(database).get_platform(args.platform)
            if platform is None:
                raise PlatformNotFoundError("No such Platform")
            for row in store.policy_history(platform.id):
                scope = f"project={row['project_id']}" if row["project_id"] else "platform"
                print(
                    f"{scope} version={row['version']} "
                    f"authorities={','.join(row['authorities']) or 'none'} "
                    f"at={row['created_at'].isoformat()}"
                )
            if args.project_id is not None:
                policy = store.effective_policy(args.project_id, platform.id)
                print(
                    f"in force for project={args.project_id}: "
                    f"{','.join(policy.authorities) or 'none'} "
                    f"(platform v{policy.platform_version}, project v{policy.project_version}; "
                    "the Controller's NEST_EXECUTION_AUTHORITIES also applies)"
                )
        elif args.action == "set-platform-policy":
            version = store.set_platform_policy(args.platform, authorities(), **audit)
            print(f"Platform {args.platform} authority policy is now version {version}")
        elif args.action == "set-project-policy":
            version = store.set_project_policy(
                args.project_id, args.platform, authorities(), **audit
            )
            print(
                f"Project {args.project_id} authority policy on {args.platform} is now "
                f"version {version}"
            )
        elif args.action == "bindings":
            for binding in store.bindings(user_id=args.user_id, platform=args.platform):
                _print_binding(binding)
        elif args.action == "attest":
            _print_binding(
                store.attest(
                    args.user_id,
                    args.platform,
                    args.unix_user,
                    method=args.method,
                    evidence_ref=args.evidence_ref,
                    unix_uid=args.unix_uid,
                    **audit,
                )
            )
        else:
            _print_binding(
                store.revoke(
                    args.binding_id,
                    reason=args.revoked_reason,
                    operator=audit["operator"],
                    note=audit["reason"],
                )
            )
        return 0
    except (PlatformError, ProjectNotFoundError, HPCAccessError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2


def _account_parser(commands) -> None:
    account = commands.add_parser(
        "account",
        help="manage Platform-scoped Slurm accounts and their Project links",
        description=(
            "The Slurm Account Registry. An account belongs to one Platform: the same name "
            "on two Platforms is two accounts. Every change is audited with the operator "
            "name, the reason and the PostgreSQL role. PLATFORM is a slug or ID."
        ),
    )
    actions = account.add_subparsers(dest="action", required=True)
    change = argparse.ArgumentParser(add_help=False)
    change.add_argument(
        "--operator", required=True, help="who is making the change, for the audit log"
    )
    change.add_argument("--reason", required=True, help="why, for the audit log")
    project = argparse.ArgumentParser(add_help=False)
    project.add_argument("--project-id", required=True, type=UUID, metavar="UUID")
    listing = actions.add_parser("list", help="list a Platform's Slurm accounts")
    listing.add_argument("platform", metavar="PLATFORM")
    show = actions.add_parser(
        "show", parents=[project], help="show a Project's accounts and policy on a Platform"
    )
    show.add_argument("platform", metavar="PLATFORM")
    register = actions.add_parser("register", parents=[change], help="register an account")
    register.add_argument("platform", metavar="PLATFORM")
    register.add_argument("name", metavar="NAME")
    register.add_argument("--kind", choices=("standard", "chargeback"), default="standard")
    register.add_argument("--description")
    for name, verb in (("disable", "disable"), ("enable", "re-enable")):
        status = actions.add_parser(name, parents=[change], help=f"{verb} an account")
        status.add_argument("platform", metavar="PLATFORM")
        status.add_argument("name", metavar="NAME")
    default = actions.add_parser(
        "set-mode-a-default", parents=[change], help="set or clear the Mode A operator default"
    )
    default.add_argument("platform", metavar="PLATFORM")
    target = default.add_mutually_exclusive_group(required=True)
    target.add_argument("name", metavar="NAME", nargs="?")
    target.add_argument("--none", action="store_true", help="clear the default")
    link = actions.add_parser(
        "link", parents=[change, project], help="let a Project charge an account"
    )
    link.add_argument("platform", metavar="PLATFORM")
    link.add_argument("name", metavar="NAME")
    link.add_argument("--modes", required=True, help="permitted modes: A, B or A,B")
    link.add_argument("--default", action="store_true", help="make it the Project default")
    unlink = actions.add_parser(
        "unlink", parents=[change, project], help="stop a Project charging an account"
    )
    unlink.add_argument("platform", metavar="PLATFORM")
    unlink.add_argument("name", metavar="NAME")
    clear = actions.add_parser(
        "clear-default", parents=[change, project], help="clear a Project's default account"
    )
    clear.add_argument("platform", metavar="PLATFORM")
    native = actions.add_parser(
        "native-default",
        parents=[change, project],
        help="allow or forbid Mode B jobs to use the User's native Slurm default",
    )
    native.add_argument("platform", metavar="PLATFORM")
    choice = native.add_mutually_exclusive_group(required=True)
    choice.add_argument("--allow", action="store_true")
    choice.add_argument("--forbid", action="store_true")
    for name, verb in (
        ("allow-partition", "let calls charging an account select a partition"),
        ("forbid-partition", "stop calls charging an account selecting a partition"),
    ):
        entitlement = actions.add_parser(name, parents=[change, project], help=verb)
        entitlement.add_argument("platform", metavar="PLATFORM")
        entitlement.add_argument("name", metavar="NAME")
        entitlement.add_argument(
            "partition",
            metavar="PARTITION",
            help="a partition the Platform also lists in its PARTITIONS setting",
        )
    for name, verb in (
        ("allow-gpu-type", "let calls charging an account require a GPU type on a partition"),
        ("forbid-gpu-type", "stop calls charging an account requiring a GPU type"),
    ):
        entitlement = actions.add_parser(name, parents=[change, project], help=verb)
        entitlement.add_argument("platform", metavar="PLATFORM")
        entitlement.add_argument("name", metavar="NAME")
        entitlement.add_argument(
            "partition",
            metavar="PARTITION",
            help="the partition, the Platform's default included, the type is granted on",
        )
        entitlement.add_argument(
            "gpu_type",
            metavar="GPU_TYPE",
            help="a GPU type the Platform's GPU_TYPES inventory offers on that partition",
        )
    for name, verb in (
        (
            "allow-slurm-grant",
            (
                "let calls charging an account use a QoS, exclusive nodes, a restricted "
                "profile or automatic partition placement (partition_auto)"
            ),
        ),
        ("forbid-slurm-grant", "remove a Slurm grant of an account"),
    ):
        grant = actions.add_parser(name, parents=[change, project], help=verb)
        grant.add_argument("platform", metavar="PLATFORM")
        grant.add_argument("name", metavar="NAME")
        grant.add_argument("option", choices=SLURM_GRANT_OPTIONS)
        grant.add_argument(
            "value",
            metavar="VALUE",
            nargs="?",
            default="",
            help="the QoS name or profile ID (none for exclusive or partition_auto)",
        )
    defaults = actions.add_parser(
        "slurm-defaults",
        parents=[change, project],
        help="set or clear the Project's default Slurm options on a Platform",
    )
    defaults.add_argument("platform", metavar="PLATFORM")
    choice = defaults.add_mutually_exclusive_group(required=True)
    choice.add_argument(
        "--set",
        metavar="JSON",
        help='options such as \'{"srun": {"cpu_bind": "cores"}}\', validated on every call',
    )
    choice.add_argument("--clear", action="store_true")


def _print_account(account: SlurmAccount) -> None:
    print(
        f"{account.account_name} id={account.id} platform={account.platform_id} "
        f"kind={account.kind} status={account.status} "
        f"mode_a_default={'yes' if account.is_mode_a_default else 'no'}"
        + (f" description={json.dumps(account.description)}" if account.description else "")
    )


def _print_link(link: ProjectAccountLink) -> None:
    print(
        f"  link {link.account.account_name} id={link.account.id} "
        f"modes={','.join(link.modes)} default={'yes' if link.is_default else 'no'} "
        f"status={link.account.status} kind={link.account.kind}"
        f" partitions={','.join(link.partitions) or '-'}"
        f" gpu_types={','.join(f'{p}:{t}' for p, t in link.gpu_types) or '-'}"
        f" slurm_grants={','.join(f'{o}:{v}' for o, v in link.slurm_grants) or '-'}"
    )


def _account(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db account` action on an open, verified database."""
    store = SlurmAccountStore(database)
    audit: dict[str, Any] = {
        "operator": getattr(args, "operator", None),
        "reason": getattr(args, "reason", None),
    }
    try:
        if args.action == "list":
            for account in store.list_accounts(args.platform):
                _print_account(account)
        elif args.action == "show":
            mapping = store.mapping(args.project_id, args.platform)
            print(
                f"project={mapping.project_id} platform={mapping.platform.slug} "
                f"granted={'yes' if mapping.granted else 'no'} "
                f"native_default={'allowed' if mapping.allow_native_default else 'forbidden'}"
            )
            for link in mapping.links:
                _print_link(link)
            if mapping.slurm_defaults:
                print(f"  slurm_defaults {json.dumps(mapping.slurm_defaults, sort_keys=True)}")
        elif args.action == "register":
            _print_account(
                store.register_account(
                    args.platform,
                    args.name,
                    kind=args.kind,
                    description=args.description,
                    **audit,
                )
            )
        elif args.action in ("disable", "enable"):
            status = "disabled" if args.action == "disable" else "active"
            _print_account(store.update_account(args.platform, args.name, status=status, **audit))
        elif args.action == "set-mode-a-default":
            account = store.set_mode_a_default(
                args.platform, None if args.none else args.name, **audit
            )
            if account is None:
                print("No Mode A default account")
            else:
                _print_account(account)
        elif args.action == "link":
            _print_link(
                store.link_project(
                    args.project_id,
                    args.platform,
                    args.name,
                    modes=args.modes.split(","),
                    default=args.default,
                    **audit,
                )
            )
        elif args.action == "unlink":
            store.unlink_project(args.project_id, args.platform, args.name, **audit)
            print(f"Project {args.project_id} no longer charges {args.name} on {args.platform}")
        elif args.action == "clear-default":
            if not store.clear_project_default(args.project_id, args.platform, **audit):
                print("No change: the Project has no default account", file=sys.stderr)
                return 1
            print(f"Project {args.project_id} has no default account on {args.platform}")
        elif args.action in ("allow-partition", "forbid-partition"):
            allow = args.action == "allow-partition"
            change = store.allow_partition if allow else store.forbid_partition
            if not change(args.project_id, args.platform, args.name, args.partition, **audit):
                print(
                    f"No change: {args.name} was {'already' if allow else 'not'} entitled to "
                    f"partition {args.partition}",
                    file=sys.stderr,
                )
                return 1
            print(
                f"Calls of Project {args.project_id} charging {args.name} on {args.platform} "
                f"{'may now' if allow else 'may no longer'} select partition {args.partition}"
            )
        elif args.action in ("allow-gpu-type", "forbid-gpu-type"):
            allow = args.action == "allow-gpu-type"
            change = store.allow_gpu_type if allow else store.forbid_gpu_type
            if not change(
                args.project_id, args.platform, args.name, args.partition, args.gpu_type, **audit
            ):
                print(
                    f"No change: {args.name} was {'already' if allow else 'not'} entitled to "
                    f"GPU type {args.gpu_type} on partition {args.partition}",
                    file=sys.stderr,
                )
                return 1
            print(
                f"Calls of Project {args.project_id} charging {args.name} on {args.platform} "
                f"{'may now' if allow else 'may no longer'} require GPU type {args.gpu_type} "
                f"on partition {args.partition}"
            )
        elif args.action in ("allow-slurm-grant", "forbid-slurm-grant"):
            allow = args.action == "allow-slurm-grant"
            change = store.allow_slurm_grant if allow else store.forbid_slurm_grant
            label = args.option if args.option == "exclusive" else f"{args.option} {args.value}"
            if not change(
                args.project_id, args.platform, args.name, args.option, args.value, **audit
            ):
                print(
                    f"No change: {args.name} {'already had' if allow else 'did not have'} the "
                    f"Slurm grant {label}",
                    file=sys.stderr,
                )
                return 1
            print(
                f"Calls of Project {args.project_id} charging {args.name} on {args.platform} "
                f"{'may now' if allow else 'may no longer'} use {label}"
            )
        elif args.action == "slurm-defaults":
            if args.clear:
                if not store.clear_slurm_defaults(args.project_id, args.platform, **audit):
                    print("No change: the Project has no default Slurm options", file=sys.stderr)
                    return 1
                print(f"Project {args.project_id} has no default Slurm options on {args.platform}")
            else:
                try:
                    options = json.loads(args.set)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"--set is not valid JSON: {exc}") from None
                store.set_slurm_defaults(args.project_id, args.platform, options, **audit)
                print(f"Project {args.project_id} default Slurm options on {args.platform} set")
        else:
            store.set_native_default(args.project_id, args.platform, args.allow, **audit)
            print(
                f"Native Slurm default {'allowed' if args.allow else 'forbidden'} for Mode B "
                f"jobs of Project {args.project_id} on {args.platform}"
            )
        return 0
    except PlatformError as exc:
        print(exc, file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2


def _print_platform(platform: Platform) -> None:
    print(
        f"{platform.slug} id={platform.id} status={platform.status} source={platform.source}"
        f" default={'yes' if platform.is_default else 'no'}"
        f" operated_by={json.dumps(platform.operator_name) if platform.operator_name else '-'}"
        f" name={json.dumps(platform.display_name)}"
    )


def _print_node(node: PlatformLoginNode) -> None:
    print(
        f"  node {node.id} {node} modes={','.join(node.transport_modes)} "
        f"priority={node.priority} status={node.status} health={node.health} "
        f"host_key_pin={node.host_key_pin_ref or '-'}"
    )


def _platform(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db platform` action on an open, verified database."""
    store = PlatformStore(database)
    audit: dict[str, Any] = {
        "operator": getattr(args, "operator", None),
        "reason": getattr(args, "reason", None),
    }
    try:
        if args.action == "list":
            for platform in store.list_platforms():
                _print_platform(platform)
            return 0
        if args.action == "show":
            platform = store.get_platform(args.platform)
            if platform is None:
                print("No such Platform", file=sys.stderr)
                return 1
            _print_platform(platform)
            for node in store.login_nodes(platform.id):
                _print_node(node)
            for project_id in store.granted_projects(platform.id):
                print(f"  grant project={project_id}")
            return 0
        if args.action == "create":
            _print_platform(
                store.create_platform(
                    args.slug,
                    args.name,
                    operator_name=args.operated_by,
                    default=args.default,
                    **audit,
                )
            )
        elif args.action == "update":
            options: dict[str, Any] = {}
            if args.operated_by is not None or args.clear_operated_by:
                options["operator_name"] = args.operated_by
            _print_platform(
                store.update_platform(args.platform, display_name=args.name, **options, **audit)
            )
        elif args.action in ("disable", "enable"):
            status = "disabled" if args.action == "disable" else "active"
            _print_platform(store.set_status(args.platform, status, **audit))
        elif args.action == "set-default":
            platform = store.set_default(None if args.none else args.platform, **audit)
            if platform is None:
                print("No default Platform")
            else:
                _print_platform(platform)
        elif args.action == "add-node":
            _print_node(
                store.add_login_node(
                    args.platform,
                    args.host,
                    port=args.port,
                    transport_modes=args.modes.split(","),
                    priority=args.priority,
                    host_key_pin_ref=args.host_key_pin,
                    **audit,
                )
            )
        elif args.action == "update-node":
            options = {}
            if args.port is not None:
                options["port"] = args.port
            if args.host_key_pin is not None:
                options["host_key_pin_ref"] = args.host_key_pin
            _print_node(
                store.update_login_node(
                    args.node_id,
                    transport_modes=args.modes.split(",") if args.modes else None,
                    priority=args.priority,
                    status=args.status,
                    **options,
                    **audit,
                )
            )
        elif args.action == "remove-node":
            store.remove_login_node(args.node_id, **audit)
            print(f"Removed login node {args.node_id}")
        else:
            change = store.grant_project if args.action == "grant" else store.revoke_project
            if not change(args.platform, args.project_id, **audit):
                print(
                    "No change: the Project "
                    + ("is already granted" if args.action == "grant" else "has no grant"),
                    file=sys.stderr,
                )
                return 1
            print(
                f"Project {args.project_id} "
                + ("granted" if args.action == "grant" else "no longer granted")
                + f" Platform {args.platform}"
            )
        return 0
    except (PlatformNotFoundError, LoginNodeNotFoundError, ProjectNotFoundError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except PlatformError as exc:
        print(exc, file=sys.stderr)
        return 1
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2


def _audit(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db audit` action on an open, verified database."""
    log = AuditLog(database)
    if args.action == "verify":
        log.seal()
        status = log.verify()
        if not status.intact:
            print(
                f"Audit chain BROKEN at chain_seq={status.first_broken}: a sealed record was "
                f"changed, removed or reordered ({status.sealed} sealed records checked)",
                file=sys.stderr,
            )
            return 1
        print(
            f"Audit chain intact: {status.sealed} sealed records"
            + (f", {status.unsealed} not sealed yet" if status.unsealed else "")
        )
        return 0
    if not 1 <= args.limit <= 1000:
        print("--limit must be between 1 and 1000", file=sys.stderr)
        return 2
    for event in log.events(
        limit=args.limit,
        event=args.event,
        actor_user_id=args.user_id,
        project_id=args.project_id,
    ):
        fields = {
            "outcome": event.outcome,
            "interface": event.interface,
            "actor": event.actor_user_id or event.actor_operator,
            "session": event.session_id,
            "project": event.project_id,
            "target": event.target_user_id,
            "resource": (
                f"{event.resource_type}:{event.resource_id}" if event.resource_type else None
            ),
            "reason": event.reason,
            "request_id": event.request_id,
            "db_role": event.database_role,
        }
        print(
            f"{event.occurred_at.isoformat()} {event.event} "
            + " ".join(f"{key}={value}" for key, value in fields.items() if value is not None)
            + (f" note={json.dumps(event.note)}" if event.note else "")
            + (f" details={json.dumps(event.details, sort_keys=True)}" if event.details else "")
        )
    return 0


def _sessions(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db sessions` action on an open, verified database."""
    if args.action == "list":
        for session in SessionStore(database).active_sessions(args.user_id):
            print(
                f"{session.id} kind={session.kind} family={session.family_id} "
                f"created={session.created_at.isoformat()} "
                f"expires={session.expires_at.isoformat()} "
                f"family_expires={session.family_expires_at.isoformat()}"
            )
        return 0
    identities = IdentityStore(database)
    if args.session_id is not None:
        if not identities.revoke_session(args.session_id, reason="admin_revoked"):
            print("No change: no active session in that session's family", file=sys.stderr)
            return 1
        print(f"Revoked the session family of {args.session_id}")
        return 0
    count = identities.revoke_user_sessions(args.user_id, reason="admin_revoked")
    if not count:
        print("No change: the User has no active session", file=sys.stderr)
        return 1
    print(f"Revoked {count} session(s) of {args.user_id}")
    return 0


def _admin(database: Database, args: argparse.Namespace) -> int:
    """Runs one `nest-db admin` action on an open, verified database."""
    identities = IdentityStore(database)
    if args.action == "status":
        state = bootstrap_state(database)
        if state is None:
            print("bootstrap: open (no platform_admin has ever been granted)")
        else:
            print(
                f"bootstrap: completed {state.completed_at.isoformat()} "
                f"method={state.method} user_id={state.user_id}"
            )
        admins = identities.platform_admins()
        print(f"platform_admin: {len(admins)}")
        for user_id, granted_at in admins:
            user = identities.get_user(user_id)
            status = user.status if user else "missing"
            print(f"  {user_id} granted={granted_at.isoformat()} status={status}")
        return 0
    if args.action == "find-user":
        matches = identities.find_users_by_email(args.email)
        if not matches:
            print("No User has signed in with that address", file=sys.stderr)
            return 1
        for user, identity in matches:
            print(
                f"{user.id} status={user.status} issuer={identity.issuer} "
                f"subject={identity.subject} email_verified={identity.email_verified} "
                f"last_login={identity.last_login_at.isoformat() if identity.last_login_at else '-'}"
            )
        return 0
    if args.action in ("grant", "revoke"):
        try:
            if args.action == "grant":
                changed = identities.grant_platform_role(
                    args.user_id, operator=args.operator, reason=args.reason
                )
            else:
                changed = identities.revoke_platform_role(
                    args.user_id, operator=args.operator, reason=args.reason
                )
        except (LookupError, UserNotActiveError) as exc:
            print(exc, file=sys.stderr)
            return 1
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        if not changed:
            print(
                f"No change: the User {'already has' if args.action == 'grant' else 'does not have'}"
                " platform_admin",
                file=sys.stderr,
            )
            return 1
        print(
            f"platform_admin {'granted to' if args.action == 'grant' else 'revoked from'} "
            f"{args.user_id}"
        )
        return 0
    if args.limit < 1:
        print("--limit must be at least 1", file=sys.stderr)
        return 2
    for event in reversed(audit_events(database, target_user_id=args.user_id, limit=args.limit)):
        actor = event.actor_operator or (str(event.actor_user_id) if event.actor_user_id else "-")
        print(
            f"{event.occurred_at.isoformat()} {event.event} target={event.target_user_id or '-'} "
            f"actor={actor} db_role={event.database_role}"
            + (f" reason={json.dumps(event.reason)}" if event.reason else "")
            + (f" details={json.dumps(event.details, sort_keys=True)}" if event.details else "")
        )
    return 0


def _tls_status(database: Database, conn: psycopg.Connection) -> int:
    """Prints credential-safe TLS evidence for one connection (#127)."""
    config = database.config
    transport = database.transport(conn)
    ssl = conn.execute("SHOW ssl").fetchone()
    root = "inline" if config.sslrootcert_data else config.sslrootcert
    if root is None and "sslrootcert" in conninfo_to_dict(config.url.reveal()):
        root = "url"
    verified = (
        transport.encrypted is True
        and bool(conn.pgconn.ssl_in_use)
        and config.effective_sslmode == "verify-full"
    )
    for key, value in (
        ("database", database.describe()),
        ("sslmode", config.effective_sslmode or "prefer (libpq default)"),
        ("sslrootcert", root or "none"),
        ("tls_required", str(config.tls_required).lower()),
        ("server_ssl", ssl[0] if ssl else "unknown"),
        ("client_ssl_in_use", str(bool(conn.pgconn.ssl_in_use)).lower()),
        (
            "encrypted",
            "unknown" if transport.encrypted is None else str(transport.encrypted).lower(),
        ),
        ("protocol", transport.version or "-"),
        ("cipher", transport.cipher or "-"),
        ("bits", transport.bits if transport.bits is not None else "-"),
        ("verified", str(verified).lower()),
    ):
        print(f"{key}: {value}")
    if not verified:
        print(
            "The connection is not both encrypted and verified (sslmode=verify-full); see "
            "docs/source/database-tls.md",
            file=sys.stderr,
        )
    return 0 if verified else 1


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    configure_logging()
    try:
        # The Controller's configuration file supplies the [database] options too.
        settings = resolve_config_file()
        try:
            config = load_database_config(settings.environ)
        except ConfigError as exc:
            raise ConfigError(settings.annotate(exc.problems)) from None
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    database = Database(config, application_name="nest-db")
    if args.command in (
        "admin",
        "sessions",
        "audit",
        "platform",
        "account",
        "hpc-access",
        "execution",
        "provider",
        "pilot",
        "project",
        "service-principal",
    ):
        try:
            database.open()
        except DatabaseError as exc:
            print(exc, file=sys.stderr)
            return 3
        try:
            with database.connection() as conn:
                verify(conn)
            action = {
                "admin": _admin,
                "sessions": _sessions,
                "audit": _audit,
                "platform": _platform,
                "account": _account,
                "hpc-access": _hpc_access,
                "execution": _execution,
                "provider": _provider,
                "pilot": _pilot,
                "project": _project,
                "service-principal": service_cli.run,
            }[args.command]
            return action(database, args)
        except MigrationError as exc:
            print(f"{exc}; run nest-db upgrade first", file=sys.stderr)
            return 1
        except DatabaseError as exc:
            print(exc, file=sys.stderr)
            return 3
        except psycopg.Error as exc:
            print(f"Database error: {database.scrub(str(exc))}", file=sys.stderr)
            return 3
        finally:
            database.close()
    try:
        conn = database.connect()
    except DatabaseError as exc:
        print(exc, file=sys.stderr)
        return 3
    with conn:
        try:
            if args.command == "tls-status":
                return _tls_status(database, conn)
            if args.command == "upgrade":
                applied = upgrade(conn, lock_timeout=args.lock_timeout)
                status = schema_status(conn)
                for migration in applied:
                    print(f"applied {migration.label}")
                print(
                    f"Schema is at version {status.current_version} on {database.describe()}"
                    + ("" if applied else " (already current)")
                )
                return 0
            status = schema_status(conn)
            if args.command == "status":
                for migration in status.migrations:
                    state = "applied" if migration.version in status.applied else "pending"
                    if migration in status.modified:
                        state = "MODIFIED"
                    elif migration in status.renamed:
                        state = "RENAMED"
                    print(f"{state:8} {migration.label}")
                for unknown in status.unknown:
                    print(f"{'UNKNOWN':8} {unknown.version:04d}_{unknown.name}")
                for requirement in sorted(status.requirements):
                    state = "required" if requirement in status.supported else "UNKNOWN"
                    print(f"{state:8} requirement {requirement}")
            for problem in status.problems:
                print(problem, file=sys.stderr)
            if status.ok and args.command == "verify":
                print(
                    f"Schema is current at version {status.current_version} on "
                    f"{database.describe()}"
                )
            return 0 if status.ok else 1
        except MigrationError as exc:
            print(exc, file=sys.stderr)
            return 1
        except DatabaseError as exc:
            print(exc, file=sys.stderr)
            return 3
        except psycopg.Error as exc:
            print(f"Database error: {database.scrub(str(exc))}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
