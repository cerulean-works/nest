"""
The Platform-scoped Slurm Account Registry and Project mapping (D08).

A Slurm account lives in exactly one HPC Platform's namespace (see
[`db.PlatformStore`]): the account `chem` on `nano4` and the account `chem` on
`f1` are two records with their own IDs, links and usage. A Nest Project is never
identified, renamed or merged by an account name; it is only *linked* to accounts
of Platforms it is granted. The schema (migration `0013`) refuses a link to an
account of another Platform, and removes a Project's links on a Platform when its
grant is revoked.

Everything here is operator managed and audited, like the Platform Catalog.
[`db.SlurmAccountStore`] is the operator API (`nest-db account`); the server-side
choice of the account a job charges is [`authz.AccountResolver`].
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from .._logging import get_logger
from ..config import check_call_partition
from ..gpu_types import parse_gpu_type
from ..slurm_options import SBATCH, SPECS, SlurmOptionError, SlurmOptions
from ._transaction import as_uuid, audit_context, transaction
from .connection import Database
from .platforms import Platform, PlatformError, PlatformStore

logger = get_logger("nest.db.accounts")

ACCOUNT_KINDS = ("standard", "chargeback")
"""Kinds of Slurm account: `standard`, or `chargeback` (Mode A only)."""

ACCOUNT_MODES = ("A", "B")
"""Modes an account may be charged under: `A` (the Controller's operator HPC
identity) and `B` (the User's own HPC identity)."""

ACCOUNT_ORIGINS = (
    "explicit",
    "project_default",
    "mode_a_operator_default",
    "mode_b_user_default",
    "native_default",
)
"""Where a job's account came from, in order of precedence."""

_ACCOUNT_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_ACCOUNT_COLUMNS = (
    "id, platform_id, account_name, kind, description, status, is_mode_a_default, "
    "created_at, updated_at, disabled_at"
)
_A_ACCOUNT_COLUMNS = (
    "a.id, a.platform_id, a.account_name, a.kind, a.description, a.status, "
    "a.is_mode_a_default, a.created_at, a.updated_at, a.disabled_at"
)
_UNSET: Any = object()


class SlurmAccountError(PlatformError):
    """A Slurm Account Registry change was refused. Nothing was changed."""


class SlurmAccountNotFoundError(SlurmAccountError, LookupError):
    """No such Slurm account on the Platform."""


class DuplicateSlurmAccountError(SlurmAccountError):
    """The Platform already has an account with this name."""


class AccountLinkNotFoundError(SlurmAccountError, LookupError):
    """The account is not linked to the Project on that Platform."""


class PlatformNotGrantedError(SlurmAccountError):
    """The Project is not granted the Platform, so no account of it can be linked."""


@dataclass(frozen=True)
class SlurmAccount:
    """
    One Slurm account in one Platform's namespace.

    Attributes:
        id (`int`): Registry ID. Records that charge an account refer to this.
        platform_id (`UUID`): The Platform. Never changes.
        account_name (`str`): The Slurm account name, lowercase. Unique only
            within its Platform.
        kind (`str`): `standard`, or `chargeback` for an operator account charged
            through the Controller's own HPC identity, which is Mode A only.
        description (`str | None`): Operator note.
        status (`str`): `active` or `disabled`. A disabled account is never chosen.
        is_mode_a_default (`bool`): The Platform's operator-controlled Mode A default.
        created_at, updated_at (`datetime`): Row timestamps.
        disabled_at (`datetime | None`): When it was disabled.
    """

    id: int
    platform_id: UUID
    account_name: str
    kind: str
    description: str | None
    status: str
    is_mode_a_default: bool
    created_at: datetime
    updated_at: datetime
    disabled_at: datetime | None

    @property
    def active(self) -> bool:
        return self.status == "active"


@dataclass(frozen=True)
class ProjectAccountLink:
    """
    A Slurm account a Project may charge on a Platform.

    Attributes:
        project_id (`UUID`): The Project.
        platform_id (`UUID`): The Platform; always the account's.
        account ([`db.SlurmAccount`]): The account.
        modes (`tuple[str, ...]`): `A` and/or `B`, the identities it may be
            charged under for this Project.
        is_default (`bool`): The Project x Platform default.
        partitions (`tuple[str, ...]`): Partitions besides the Platform's default
            that calls charging this account may select (migration 0028), by name.
        gpu_types (`tuple[tuple[str, str], ...]`): `(partition, gpu_type)` pairs that
            calls charging this account may require (migration 0033).
        slurm_grants (`tuple[tuple[str, str], ...]`): `(option, value)` Slurm grants
            of calls charging this account (migration 0035): `("qos", name)`,
            `("exclusive", "true")` or `("profile", id)`.
    """

    project_id: UUID
    platform_id: UUID
    account: SlurmAccount
    modes: tuple[str, ...]
    is_default: bool
    partitions: tuple[str, ...] = ()
    gpu_types: tuple[tuple[str, str], ...] = ()
    slurm_grants: tuple[tuple[str, str], ...] = ()

    def slurm_granted(self, option: str) -> frozenset[str]:
        """The values of Slurm grant `option` (`qos`, `exclusive`, `profile`)."""
        return frozenset(value for name, value in self.slurm_grants if name == option)


@dataclass(frozen=True)
class ProjectAccountMapping:
    """
    Everything the account selection may choose from for one Project on one
    Platform, read in one transaction.

    Attributes:
        project_id (`UUID`): The Project.
        platform ([`db.Platform`]): The Platform.
        granted (`bool`): Whether the Project is granted the Platform. Without a
            grant there are no links.
        links (`tuple[ProjectAccountLink, ...]`): Linked accounts, by name.
        allow_native_default (`bool`): Whether a Mode B job may leave the account
            to Slurm's default for the User's HPC identity.
        slurm_defaults (`Mapping[str, Any] | None`): The Project's default Slurm
            options on the Platform (migration 0035), as stored: untrusted until
            parsed with [`slurm_options.SlurmOptions.parse`]. `None` without one.
    """

    project_id: UUID
    platform: Platform
    granted: bool
    links: tuple[ProjectAccountLink, ...]
    allow_native_default: bool
    slurm_defaults: Mapping[str, Any] | None = None

    def link(self, account_name: str) -> ProjectAccountLink | None:
        """The link of the account named `account_name`, or `None`."""
        return next((x for x in self.links if x.account.account_name == account_name), None)

    @property
    def default(self) -> ProjectAccountLink | None:
        """The Project x Platform default link, or `None`."""
        return next((x for x in self.links if x.is_default), None)

    @property
    def mode_a_default(self) -> ProjectAccountLink | None:
        """The link of the Platform's Mode A operator default, if the Project has one."""
        return next((x for x in self.links if x.account.is_mode_a_default), None)


def normalize_account_name(value: str) -> str:
    """
    A Slurm account name as the registry stores it: trimmed and lowercased, as
    Slurm itself stores account names.

    Raises:
        `ValueError`: If it is not 1 to 64 letters, digits, `_`, `.` or `-`,
            starting with a letter or digit.
    """
    name = str(value).strip().lower()
    if not _ACCOUNT_NAME.fullmatch(name):
        raise ValueError(
            "A Slurm account name is 1 to 64 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit"
        )
    return name


def _modes(modes: Iterable[str]) -> list[str]:
    result = list(dict.fromkeys(str(m).strip().upper() for m in modes if str(m).strip()))
    if not result or any(m not in ACCOUNT_MODES for m in result):
        raise ValueError("Account modes must be A and/or B")
    return sorted(result)


def _description(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not 1 <= len(text) <= 200:
        raise ValueError("description must be 1 to 200 characters")
    return text


def _account(row: Mapping[str, Any]) -> SlurmAccount:
    return SlurmAccount(**row)


class SlurmAccountStore:
    """
    Operator-side API of the Slurm Account Registry and Project mapping.

    Every change needs an `operator` and a `reason`, recorded in the security audit
    log; the schema refuses a change without an operator. Platforms are named by
    UUID or slug, accounts by name within their Platform.

    Args:
        database ([`db.Database`]): Open database.
    """

    def __init__(self, database: Database):
        self.database = database

    # Reading -----------------------------------------------------------------

    @staticmethod
    def _find(
        cursor: psycopg.Cursor[dict[str, Any]],
        platform: Platform,
        name: str,
        *,
        lock: bool = False,
    ) -> SlurmAccount:
        row = cursor.execute(
            f"SELECT {_ACCOUNT_COLUMNS} FROM slurm_accounts "
            "WHERE platform_id = %s AND account_name = %s" + (" FOR NO KEY UPDATE" if lock else ""),
            (platform.id, normalize_account_name(name)),
        ).fetchone()
        if row is None:
            raise SlurmAccountNotFoundError(
                f"Platform {platform.slug!r} has no Slurm account {normalize_account_name(name)!r}"
            )
        return _account(row)

    def get_account(self, platform: UUID | str, name: str) -> SlurmAccount | None:
        """An account by Platform and name, or `None`."""
        with transaction(self.database, None, "read a Slurm account") as cursor:
            found = PlatformStore._find(cursor, platform)
            try:
                return self._find(cursor, found, name)
            except SlurmAccountNotFoundError:
                return None

    def list_accounts(self, platform: UUID | str) -> list[SlurmAccount]:
        """A Platform's accounts, by name."""
        with transaction(self.database, None, "list Slurm accounts") as cursor:
            found = PlatformStore._find(cursor, platform)
            rows = cursor.execute(
                f"SELECT {_ACCOUNT_COLUMNS} FROM slurm_accounts WHERE platform_id = %s "
                "ORDER BY account_name",
                (found.id,),
            ).fetchall()
        return [_account(r) for r in rows]

    def mapping(self, project_id: UUID | str, platform: UUID | str) -> ProjectAccountMapping:
        """
        The Project's accounts and account policy on a Platform, in one read.

        Raises:
            [`db.PlatformNotFoundError`]: If there is no such Platform.
        """
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "read a Project's Slurm accounts") as cursor:
            found = PlatformStore._find(cursor, platform)
            return self._mapping(cursor, pid, found)

    def mappings(
        self, project_ids: Iterable[UUID | str], platform: UUID | str
    ) -> dict[UUID, ProjectAccountMapping]:
        """
        [`db.SlurmAccountStore.mapping`] for several Projects on one Platform, in a
        fixed number of queries whatever their number (platform administration's
        Project listing). Each answer is exactly what `mapping` returns for it.

        Raises:
            [`db.PlatformNotFoundError`]: If there is no such Platform.
        """
        pids = [as_uuid(p, "project_id") for p in project_ids]
        with transaction(self.database, None, "read Projects' Slurm accounts") as cursor:
            found = PlatformStore._find(cursor, platform)
            return self._mappings(cursor, pids, found)

    @staticmethod
    def _mapping(
        cursor: psycopg.Cursor[dict[str, Any]], project_id: UUID, platform: Platform
    ) -> ProjectAccountMapping:
        # One Project is a batch of one, so the two can never answer differently.
        return SlurmAccountStore._mappings(cursor, [project_id], platform)[project_id]

    @staticmethod
    def _mappings(
        cursor: psycopg.Cursor[dict[str, Any]], project_ids: list[UUID], platform: Platform
    ) -> dict[UUID, ProjectAccountMapping]:
        if not project_ids:
            return {}
        granted = {
            r["project_id"]
            for r in cursor.execute(
                "SELECT project_id FROM hpc_platform_project_grants WHERE platform_id = %s "
                "AND project_id = ANY(%s)",
                (platform.id, project_ids),
            ).fetchall()
        }
        rows = cursor.execute(
            f"SELECT l.project_id AS link_project, {_A_ACCOUNT_COLUMNS}, "
            "l.modes AS link_modes, l.is_default AS link_default "
            "FROM project_platform_accounts l "
            "JOIN slurm_accounts a ON a.platform_id = l.platform_id AND a.id = l.slurm_account_id "
            "WHERE l.project_id = ANY(%s) AND l.platform_id = %s "
            "ORDER BY l.project_id, a.account_name",
            (project_ids, platform.id),
        ).fetchall()
        partitions: dict[tuple[UUID, int], list[str]] = {}
        if _has_partitions(cursor):
            for r in cursor.execute(
                "SELECT project_id, slurm_account_id, partition "
                "FROM project_platform_account_partitions "
                "WHERE project_id = ANY(%s) AND platform_id = %s "
                "ORDER BY project_id, slurm_account_id, partition",
                (project_ids, platform.id),
            ).fetchall():
                partitions.setdefault((r["project_id"], r["slurm_account_id"]), []).append(
                    r["partition"]
                )
        gpu_types: dict[tuple[UUID, int], list[tuple[str, str]]] = {}
        if _has_gpu_types(cursor):
            for r in cursor.execute(
                "SELECT project_id, slurm_account_id, partition, gpu_type "
                "FROM project_platform_account_gpu_types "
                "WHERE project_id = ANY(%s) AND platform_id = %s "
                "ORDER BY project_id, slurm_account_id, partition, gpu_type",
                (project_ids, platform.id),
            ).fetchall():
                gpu_types.setdefault((r["project_id"], r["slurm_account_id"]), []).append(
                    (r["partition"], r["gpu_type"])
                )
        slurm_grants: dict[tuple[UUID, int], list[tuple[str, str]]] = {}
        slurm_defaults: dict[UUID, Mapping[str, Any]] = {}
        if _has_slurm_policy(cursor):
            for r in cursor.execute(
                "SELECT project_id, slurm_account_id, option, value "
                "FROM project_platform_account_slurm_grants "
                "WHERE project_id = ANY(%s) AND platform_id = %s "
                "ORDER BY project_id, slurm_account_id, option, value",
                (project_ids, platform.id),
            ).fetchall():
                slurm_grants.setdefault((r["project_id"], r["slurm_account_id"]), []).append(
                    (r["option"], r["value"])
                )
            for r in cursor.execute(
                "SELECT project_id, options FROM project_platform_slurm_defaults "
                "WHERE project_id = ANY(%s) AND platform_id = %s",
                (project_ids, platform.id),
            ).fetchall():
                slurm_defaults[r["project_id"]] = r["options"]
        links: dict[UUID, list[ProjectAccountLink]] = {pid: [] for pid in project_ids}
        for row in rows:
            data = dict(row)
            pid = data.pop("link_project")
            modes = tuple(data.pop("link_modes"))
            is_default = data.pop("link_default")
            account = _account(data)
            links[pid].append(
                ProjectAccountLink(
                    pid,
                    platform.id,
                    account,
                    modes,
                    is_default,
                    tuple(partitions.get((pid, account.id), ())),
                    tuple(gpu_types.get((pid, account.id), ())),
                    tuple(slurm_grants.get((pid, account.id), ())),
                )
            )
        native = {
            r["project_id"]: bool(r["allow_native_default"])
            for r in cursor.execute(
                "SELECT project_id, allow_native_default FROM project_platform_account_policies "
                "WHERE project_id = ANY(%s) AND platform_id = %s",
                (project_ids, platform.id),
            ).fetchall()
        }
        return {
            pid: ProjectAccountMapping(
                pid,
                platform,
                pid in granted,
                tuple(links[pid]),
                native.get(pid, False),
                slurm_defaults.get(pid),
            )
            for pid in project_ids
        }

    # Accounts ----------------------------------------------------------------

    def register_account(
        self,
        platform: UUID | str,
        name: str,
        *,
        operator: str,
        reason: str,
        kind: str = "standard",
        description: str | None = None,
    ) -> SlurmAccount:
        """
        Registers a Slurm account in a Platform's namespace.

        Registering does not create the account on the cluster: it records an
        account the cluster already has, so Projects can be linked to it.

        Args:
            platform (`UUID | str`): The Platform.
            name (`str`): The Slurm account name. Stored lowercase.
            kind (`str`): `standard`, or `chargeback` for an operator account
                charged through the Controller's own identity (Mode A only).
            description (`str`, *optional*): Operator note.

        Raises:
            [`db.DuplicateSlurmAccountError`]: If the Platform has the name already.
            [`db.PlatformNotFoundError`]: If there is no such Platform.
            `ValueError`: If an argument is invalid.
        """
        account_name = normalize_account_name(name)
        if kind not in ACCOUNT_KINDS:
            raise ValueError(f"kind must be one of {ACCOUNT_KINDS}")
        note = _description(description)
        with transaction(self.database, None, "register a Slurm account") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            with audit_context(cursor, operator=operator, reason=reason):
                try:
                    with cursor.connection.transaction():
                        row = cursor.execute(
                            "INSERT INTO slurm_accounts (platform_id, account_name, kind, "
                            f"description) VALUES (%s, %s, %s, %s) RETURNING {_ACCOUNT_COLUMNS}",
                            (found.id, account_name, kind, note),
                        ).fetchone()
                except pg_errors.UniqueViolation:
                    raise DuplicateSlurmAccountError(
                        f"Platform {found.slug!r} already has a Slurm account {account_name!r}"
                    ) from None
        assert row is not None
        account = _account(row)
        logger.info(
            "Slurm account registered platform_id=%s account_id=%s account=%s",
            account.platform_id,
            account.id,
            account.account_name,
        )
        return account

    def update_account(
        self,
        platform: UUID | str,
        name: str,
        *,
        operator: str,
        reason: str,
        status: str | None = None,
        description: str | None = _UNSET,
    ) -> SlurmAccount:
        """
        Changes an account's status or description. Its Platform, name and kind
        never change. A disabled account is never chosen and stops being the Mode A
        default; its links are kept so re-enabling restores them.

        Raises:
            [`db.SlurmAccountNotFoundError`], `ValueError`
        """
        if status is not None and status not in ("active", "disabled"):
            raise ValueError("status must be 'active' or 'disabled'")
        with transaction(self.database, None, "change a Slurm account") as cursor:
            found = PlatformStore._find(cursor, platform)
            account = self._find(cursor, found, name, lock=True)
            new_status = status or account.status
            note = _description(description) if description is not _UNSET else account.description
            if (new_status, note) == (account.status, account.description):
                return account
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "UPDATE slurm_accounts SET status = %s, description = %s, "
                    "disabled_at = CASE WHEN %s = 'disabled' THEN COALESCE(disabled_at, now()) "
                    "END, is_mode_a_default = is_mode_a_default AND %s = 'active', "
                    f"updated_at = now() WHERE id = %s RETURNING {_ACCOUNT_COLUMNS}",
                    (new_status, note, new_status, new_status, account.id),
                ).fetchone()
        assert row is not None
        return _account(row)

    def set_mode_a_default(
        self, platform: UUID | str, name: str | None, *, operator: str, reason: str
    ) -> SlurmAccount | None:
        """
        Makes an account the Platform's operator-controlled Mode A default, or
        clears it with `None`. It is used only for Projects linked to it for Mode A.

        Raises:
            [`db.SlurmAccountNotFoundError`], [`db.SlurmAccountError`] if disabled.
        """
        with transaction(self.database, None, "set the Mode A default account") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name, lock=True) if name is not None else None
            if account is not None and not account.active:
                raise SlurmAccountError("A disabled Slurm account cannot be the Mode A default")
            with audit_context(cursor, operator=operator, reason=reason):
                cursor.execute(
                    "UPDATE slurm_accounts SET is_mode_a_default = false, updated_at = now() "
                    "WHERE platform_id = %s AND is_mode_a_default AND id IS DISTINCT FROM %s",
                    (found.id, account.id if account else None),
                )
                if account is None:
                    return None
                row = cursor.execute(
                    "UPDATE slurm_accounts SET is_mode_a_default = true, updated_at = now() "
                    f"WHERE id = %s RETURNING {_ACCOUNT_COLUMNS}",
                    (account.id,),
                ).fetchone()
        assert row is not None
        return _account(row)

    # Project links -----------------------------------------------------------

    def link_project(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        name: str,
        *,
        modes: Iterable[str],
        operator: str | None = None,
        reason: str | None = None,
        default: bool = False,
        actor_user_id: UUID | None = None,
        conn: psycopg.Connection | None = None,
    ) -> ProjectAccountLink:
        """
        Lets a Project charge one of a Platform's accounts, or changes the modes
        and default of an existing link.

        Args:
            project_id (`UUID | str`): The Project. It must be granted the Platform.
            platform (`UUID | str`): The Platform.
            name (`str`): The account, looked up only on this Platform.
            modes (`Iterable[str]`): `A` and/or `B`. A chargeback account is `A` only.
            default (`bool`): Make it the Project x Platform default.
            operator, actor_user_id: Who makes the change: an operator, or an
                active `platform_admin` acting through Nest.
            conn (`psycopg.Connection`, *optional*): Transaction to join.

        Raises:
            [`db.PlatformNotGrantedError`]: If the Project is not granted the Platform.
            [`db.SlurmAccountNotFoundError`]: If the Platform has no such account.
            [`db.SlurmAccountError`]: If the link is not allowed, such as a
                chargeback account for Mode B, or a disabled account as default.
            `ValueError`: If an argument is invalid.
        """
        pid = as_uuid(project_id, "project_id")
        wanted = _modes(modes)
        with transaction(self.database, conn, "link a Slurm account") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name, lock=True)
            self._require_grant(cursor, pid, found)
            if account.kind == "chargeback" and "B" in wanted:
                raise SlurmAccountError(
                    f"{account.account_name!r} is a chargeback account of the Controller's "
                    "identity and can only be linked for Mode A"
                )
            if default and not account.active:
                raise SlurmAccountError("A disabled Slurm account cannot be a Project default")
            with audit_context(
                cursor, operator=operator, actor_user_id=actor_user_id, reason=reason
            ):
                if default:
                    cursor.execute(
                        "UPDATE project_platform_accounts SET is_default = false, "
                        "updated_at = now() WHERE project_id = %s AND platform_id = %s "
                        "AND is_default AND slurm_account_id <> %s",
                        (pid, found.id, account.id),
                    )
                cursor.execute(
                    "INSERT INTO project_platform_accounts (project_id, platform_id, "
                    "slurm_account_id, modes, is_default) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (project_id, platform_id, slurm_account_id) DO UPDATE SET "
                    "modes = EXCLUDED.modes, is_default = EXCLUDED.is_default, updated_at = now() "
                    "WHERE (project_platform_accounts.modes, project_platform_accounts.is_default) "
                    "IS DISTINCT FROM (EXCLUDED.modes, EXCLUDED.is_default)",
                    (pid, found.id, account.id, wanted, default),
                )
        logger.info(
            "Slurm account linked project_id=%s platform_id=%s account_id=%s modes=%s default=%s",
            pid,
            found.id,
            account.id,
            ",".join(wanted),
            default,
        )
        return ProjectAccountLink(pid, found.id, account, tuple(wanted), default)

    def unlink_project(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        name: str,
        *,
        operator: str | None = None,
        reason: str | None = None,
        actor_user_id: UUID | None = None,
        conn: psycopg.Connection | None = None,
    ) -> None:
        """
        Stops a Project charging an account. Jobs already recorded keep it.

        Raises:
            [`db.AccountLinkNotFoundError`]: If the account was not linked.
        """
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, conn, "unlink a Slurm account") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name)
            with audit_context(
                cursor, operator=operator, actor_user_id=actor_user_id, reason=reason
            ):
                row = cursor.execute(
                    "DELETE FROM project_platform_accounts WHERE project_id = %s "
                    "AND platform_id = %s AND slurm_account_id = %s RETURNING project_id",
                    (pid, found.id, account.id),
                ).fetchone()
            if row is None:
                raise AccountLinkNotFoundError(
                    f"{account.account_name!r} is not linked to the Project on {found.slug!r}"
                )

    def allow_partition(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        name: str,
        partition: str,
        *,
        operator: str,
        reason: str,
    ) -> bool:
        """
        Lets calls of a Project that charge one of its linked accounts on a Platform
        select a partition besides the Platform's default (`@nest.remote(partition=...)`).
        The Controller also needs the partition listed in the Platform's
        `<prefix>PARTITIONS`. Without both, the call is refused.

        Returns:
            `bool`: `False` when the account was already entitled to it.

        Raises:
            [`db.AccountLinkNotFoundError`]: If the account is not linked to the Project.
            [`db.SlurmAccountNotFoundError`]: If the Platform has no such account.
            `ValueError`: If `partition` is not a valid partition name.
        """
        pid = as_uuid(project_id, "project_id")
        partition = check_call_partition(partition)
        with transaction(self.database, None, "allow a Slurm partition") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name)
            link = cursor.execute(
                "SELECT 1 FROM project_platform_accounts WHERE project_id = %s "
                "AND platform_id = %s AND slurm_account_id = %s FOR KEY SHARE",
                (pid, found.id, account.id),
            ).fetchone()
            if link is None:
                raise AccountLinkNotFoundError(
                    f"{account.account_name!r} is not linked to the Project on {found.slug!r}; "
                    "link it first"
                )
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "INSERT INTO project_platform_account_partitions (project_id, platform_id, "
                    "slurm_account_id, partition) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING RETURNING partition",
                    (pid, found.id, account.id, partition),
                ).fetchone()
        logger.info(
            "Slurm partition allowed project_id=%s platform_id=%s account_id=%s partition=%s "
            "changed=%s",
            pid,
            found.id,
            account.id,
            partition,
            row is not None,
        )
        return row is not None

    def forbid_partition(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        name: str,
        partition: str,
        *,
        operator: str,
        reason: str,
    ) -> bool:
        """
        Stops calls charging the account from selecting `partition`. Attempts that
        are already recorded keep it, and Slurm decides what happens to their jobs.

        Returns:
            `bool`: `False` when the account was not entitled to it.
        """
        pid = as_uuid(project_id, "project_id")
        partition = check_call_partition(partition)
        with transaction(self.database, None, "forbid a Slurm partition") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name)
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "DELETE FROM project_platform_account_partitions WHERE project_id = %s "
                    "AND platform_id = %s AND slurm_account_id = %s AND partition = %s "
                    "RETURNING partition",
                    (pid, found.id, account.id, partition),
                ).fetchone()
        return row is not None

    def allow_gpu_type(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        name: str,
        partition: str,
        gpu_type: str,
        *,
        operator: str,
        reason: str,
    ) -> bool:
        """
        Lets calls of a Project that charge one of its linked accounts on a Platform
        require `gpu_type` on `partition` (`@nest.remote(gpu_type=...)`). The
        Controller also needs the type in its Platform's GPU type inventory for that
        partition, and a non-default partition still needs `allow_partition`.

        Returns:
            `bool`: `False` when the account was already entitled to it.

        Raises:
            [`db.AccountLinkNotFoundError`]: If the account is not linked to the Project.
            [`db.SlurmAccountNotFoundError`]: If the Platform has no such account.
            `ValueError`: If `partition` or `gpu_type` is not a valid name.
        """
        pid = as_uuid(project_id, "project_id")
        partition = check_call_partition(partition)
        gpu_type = _check_gpu_type(gpu_type)
        with transaction(self.database, None, "allow a GPU type") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name)
            link = cursor.execute(
                "SELECT 1 FROM project_platform_accounts WHERE project_id = %s "
                "AND platform_id = %s AND slurm_account_id = %s FOR KEY SHARE",
                (pid, found.id, account.id),
            ).fetchone()
            if link is None:
                raise AccountLinkNotFoundError(
                    f"{account.account_name!r} is not linked to the Project on {found.slug!r}; "
                    "link it first"
                )
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "INSERT INTO project_platform_account_gpu_types (project_id, platform_id, "
                    "slurm_account_id, partition, gpu_type) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING RETURNING gpu_type",
                    (pid, found.id, account.id, partition, gpu_type),
                ).fetchone()
        logger.info(
            "GPU type allowed project_id=%s platform_id=%s account_id=%s partition=%s "
            "gpu_type=%s changed=%s",
            pid,
            found.id,
            account.id,
            partition,
            gpu_type,
            row is not None,
        )
        return row is not None

    def forbid_gpu_type(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        name: str,
        partition: str,
        gpu_type: str,
        *,
        operator: str,
        reason: str,
    ) -> bool:
        """
        Stops calls charging the account from requiring `gpu_type` on `partition`.
        Attempts that are already recorded keep it, and Slurm decides what happens to
        their jobs.

        Returns:
            `bool`: `False` when the account was not entitled to it.
        """
        pid = as_uuid(project_id, "project_id")
        partition = check_call_partition(partition)
        gpu_type = _check_gpu_type(gpu_type)
        with transaction(self.database, None, "forbid a GPU type") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name)
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "DELETE FROM project_platform_account_gpu_types WHERE project_id = %s "
                    "AND platform_id = %s AND slurm_account_id = %s AND partition = %s "
                    "AND gpu_type = %s RETURNING gpu_type",
                    (pid, found.id, account.id, partition, gpu_type),
                ).fetchone()
        return row is not None

    def allow_slurm_grant(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        name: str,
        option: str,
        value: str,
        *,
        operator: str,
        reason: str,
    ) -> bool:
        """
        Lets calls of a Project that charge one of its linked accounts on a Platform
        use a Slurm grant: a QoS (`qos`, its name), exclusive nodes (`exclusive`), or
        a restricted profile (`profile`, its ID). The Platform's Slurm profile must
        also permit the option; a grant alone permits nothing.

        Returns:
            `bool`: `False` when the account already had it.

        Raises:
            [`db.AccountLinkNotFoundError`]: If the account is not linked to the Project.
            [`db.SlurmAccountNotFoundError`]: If the Platform has no such account.
            `ValueError`: If `option` or `value` is invalid.
        """
        pid = as_uuid(project_id, "project_id")
        option, value = _check_slurm_grant(option, value)
        with transaction(self.database, None, "allow a Slurm grant") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name)
            link = cursor.execute(
                "SELECT 1 FROM project_platform_accounts WHERE project_id = %s "
                "AND platform_id = %s AND slurm_account_id = %s FOR KEY SHARE",
                (pid, found.id, account.id),
            ).fetchone()
            if link is None:
                raise AccountLinkNotFoundError(
                    f"{account.account_name!r} is not linked to the Project on {found.slug!r}; "
                    "link it first"
                )
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "INSERT INTO project_platform_account_slurm_grants (project_id, platform_id, "
                    "slurm_account_id, option, value) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING RETURNING value",
                    (pid, found.id, account.id, option, value),
                ).fetchone()
        logger.info(
            "Slurm grant allowed project_id=%s platform_id=%s account_id=%s option=%s value=%s "
            "changed=%s",
            pid,
            found.id,
            account.id,
            option,
            value,
            row is not None,
        )
        return row is not None

    def forbid_slurm_grant(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        name: str,
        option: str,
        value: str,
        *,
        operator: str,
        reason: str,
    ) -> bool:
        """
        Removes a Slurm grant. Attempts already recorded keep what they resolved, and
        Slurm decides what happens to their jobs.

        Returns:
            `bool`: `False` when the account did not have it.
        """
        pid = as_uuid(project_id, "project_id")
        option, value = _check_slurm_grant(option, value)
        with transaction(self.database, None, "forbid a Slurm grant") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            account = self._find(cursor, found, name)
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "DELETE FROM project_platform_account_slurm_grants WHERE project_id = %s "
                    "AND platform_id = %s AND slurm_account_id = %s AND option = %s "
                    "AND value = %s RETURNING value",
                    (pid, found.id, account.id, option, value),
                ).fetchone()
        return row is not None

    def set_slurm_defaults(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        options: Mapping[str, Any],
        *,
        operator: str,
        reason: str,
    ) -> None:
        """
        Sets the Project's default Slurm options on a Platform, such as
        `{"srun": {"cpu_bind": "cores"}}`. They are validated with the closed
        vocabulary now, and again on every call against the Platform's profile and
        the account's grants then in force.

        Raises:
            `ValueError`: If the options are
                invalid, select a profile or set an account, or the Project is not
                granted the Platform.
        """
        pid = as_uuid(project_id, "project_id")
        try:
            parsed = SlurmOptions.parse(options)
        except SlurmOptionError as exc:
            raise ValueError(str(exc)) from None
        if parsed.profile is not None:
            raise ValueError("A Project default cannot select a Slurm profile")
        for section, option, _ in parsed.items():
            if SPECS[section][option].request_only:
                raise ValueError(
                    f"A Project default cannot set {SBATCH}.{option}: the Project's default "
                    "account comes from its Slurm account mapping (nest-db account link "
                    "--default)"
                )
        with transaction(self.database, None, "set Project Slurm defaults") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            granted = cursor.execute(
                "SELECT 1 FROM hpc_platform_project_grants WHERE platform_id = %s "
                "AND project_id = %s FOR KEY SHARE",
                (found.id, pid),
            ).fetchone()
            if granted is None:
                raise ValueError(f"The Project is not granted Platform {found.slug!r}")
            with audit_context(cursor, operator=operator, reason=reason):
                cursor.execute(
                    "INSERT INTO project_platform_slurm_defaults (project_id, platform_id, "
                    "options) VALUES (%s, %s, %s) ON CONFLICT (project_id, platform_id) DO "
                    "UPDATE SET options = EXCLUDED.options, updated_at = now()",
                    (pid, found.id, Jsonb(parsed.to_dict())),
                )
        logger.info("Project Slurm defaults set project_id=%s platform_id=%s", pid, found.id)

    def clear_slurm_defaults(
        self, project_id: UUID | str, platform: UUID | str, *, operator: str, reason: str
    ) -> bool:
        """Clears the Project's default Slurm options. `False` when it had none."""
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "clear Project Slurm defaults") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "DELETE FROM project_platform_slurm_defaults WHERE project_id = %s "
                    "AND platform_id = %s RETURNING project_id",
                    (pid, found.id),
                ).fetchone()
        return row is not None

    def clear_project_default(
        self, project_id: UUID | str, platform: UUID | str, *, operator: str, reason: str
    ) -> bool:
        """Clears the Project x Platform default. Returns `False` when there was none."""
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "clear a Project default account") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            with audit_context(cursor, operator=operator, reason=reason):
                row = cursor.execute(
                    "UPDATE project_platform_accounts SET is_default = false, updated_at = now() "
                    "WHERE project_id = %s AND platform_id = %s AND is_default "
                    "RETURNING project_id",
                    (pid, found.id),
                ).fetchone()
        return row is not None

    def set_native_default(
        self,
        project_id: UUID | str,
        platform: UUID | str,
        allowed: bool,
        *,
        operator: str,
        reason: str,
    ) -> None:
        """
        Allows or forbids Mode B jobs of the Project on the Platform to leave the
        account to Slurm's default for the User's own HPC identity. Never applies to
        Mode A.

        Raises:
            [`db.PlatformNotGrantedError`]: If the Project is not granted the Platform.
        """
        pid = as_uuid(project_id, "project_id")
        with transaction(self.database, None, "set a Project account policy") as cursor:
            found = PlatformStore._find(cursor, platform, lock=True)
            self._require_grant(cursor, pid, found)
            with audit_context(cursor, operator=operator, reason=reason):
                cursor.execute(
                    "INSERT INTO project_platform_account_policies (project_id, platform_id, "
                    "allow_native_default) VALUES (%s, %s, %s) "
                    "ON CONFLICT (project_id, platform_id) DO UPDATE SET "
                    "allow_native_default = EXCLUDED.allow_native_default, updated_at = now() "
                    "WHERE project_platform_account_policies.allow_native_default "
                    "IS DISTINCT FROM EXCLUDED.allow_native_default",
                    (pid, found.id, bool(allowed)),
                )

    @staticmethod
    def _require_grant(
        cursor: psycopg.Cursor[dict[str, Any]], project_id: UUID, platform: Platform
    ) -> None:
        row = cursor.execute(
            "SELECT 1 FROM hpc_platform_project_grants g JOIN projects p ON p.id = g.project_id "
            "WHERE g.platform_id = %s AND g.project_id = %s AND p.deleted_at IS NULL "
            "FOR KEY SHARE OF g",
            (platform.id, project_id),
        ).fetchone()
        if row is None:
            raise PlatformNotGrantedError(
                f"The Project is not granted Platform {platform.slug!r}; grant it first"
            )


def _check_gpu_type(value: str) -> str:
    gpu_type = parse_gpu_type(value)
    if gpu_type is None:
        raise ValueError("A GPU type is required")
    return gpu_type


def _has_gpu_types(cursor: psycopg.Cursor[dict[str, Any]]) -> bool:
    """Whether the database has migration 0033's GPU type entitlements."""
    row = cursor.execute(
        "SELECT to_regclass('project_platform_account_gpu_types') IS NOT NULL AS present"
    ).fetchone()
    return bool(row and row["present"])


def _has_slurm_policy(cursor: psycopg.Cursor[dict[str, Any]]) -> bool:
    """Whether the database has migration 0035's Slurm grants and Project defaults."""
    row = cursor.execute(
        "SELECT to_regclass('project_platform_account_slurm_grants') IS NOT NULL AS present"
    ).fetchone()
    return bool(row and row["present"])


SLURM_GRANT_OPTIONS = ("qos", "exclusive", "profile", "partition_auto")
"""The options a Slurm grant (migrations 0035 and 0036) may name."""

_SLURM_GRANT_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def _check_slurm_grant(option: str, value: str) -> tuple[str, str]:
    if option not in SLURM_GRANT_OPTIONS:
        raise ValueError(f"A Slurm grant is one of {', '.join(SLURM_GRANT_OPTIONS)}")
    if option in ("exclusive", "partition_auto"):
        if value not in ("true", ""):
            raise ValueError(f"A {option} grant takes no value")
        return option, "true"
    if not isinstance(value, str) or not _SLURM_GRANT_VALUE.fullmatch(value):
        raise ValueError(f"Invalid {option} name {value!r}")
    return option, value


def _has_partitions(cursor: psycopg.Cursor[dict[str, Any]]) -> bool:
    """Whether the database has migration 0028's partition entitlements."""
    row = cursor.execute(
        "SELECT to_regclass('project_platform_account_partitions') IS NOT NULL AS present"
    ).fetchone()
    return bool(row and row["present"])
