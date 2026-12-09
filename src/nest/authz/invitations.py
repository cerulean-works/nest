"""
Email invitations, Invite Links and membership onboarding, each authorized on
the server.

[`authz.InvitationService`] is the one entry point for every interface. Issuing an
invitation is checked as [`authz.Action`] `MEMBER_INVITE` with the role it grants,
so only an Owner or Admin may issue one and nobody can grant `owner`; listing,
resending and revoking are `INVITATION_MANAGE`, for Owners and Admins. Each check
holds the Project lock while the change is made, in one transaction.

Redeeming needs no Project role: an email invitation is redeemed by the User whose
verified sign-in identity reports the invited address, and an Invite Link by any
signed-in User who explicitly accepts it. Both need a browser session; opening a
link changes nothing. A Project role, however obtained, never grants Provider or
HPC authority (see [`authz.ProviderAuthority`]).

Email is optional. When it is enabled, issuing and resending queue the invitation
email in the same transaction ([`mail.EmailService`]); either way the caller gets
the recipient-bound link once, to copy and share manually.

Many addresses can be invited at once ([`authz.InvitationService.invite_many`]),
up to [`authz.MAX_BATCH`]: each is checked and recorded exactly as a single
invitation, with its own outcome. Every inviter may issue at most
[`authz.INVITATIONS_PER_HOUR`] invitations an hour, whichever way they are sent.

While typing, a manager is offered people to invite
([`authz.InvitationService.suggest`]): only those who already share a live Project
with them, or anyone when they are an active `platform_admin`.
"""

from __future__ import annotations

import math
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg

from .._logging import get_logger
from ..db._transaction import as_uuid, transaction
from ..db.connection import Database
from ..db.identity import hash_token
from ..db.invitations import (
    MAX_INVITATION_TTL,
    Acceptance,
    AlreadyInvitedError,
    EmailInvitation,
    EmailMismatchError,
    InvitationNotFoundError,
    InvitationPreview,
    InvitationStore,
    InvitationUnavailableError,
    InviteLink,
    PendingInvitation,
    normalize_invited_email,
)
from ..db.projects import DuplicateMemberError, like_pattern
from ..mail import INVITATION_KIND, EmailService, invitation_link, render_invitation
from ..rpc_guard import TokenBuckets
from .policy import Action, Decision, Principal, session_allows
from .service import AccessDeniedError, Authorizer, ProjectService, is_platform_admin

logger = get_logger("nest.authz.invitations")

DEFAULT_INVITATION_TTL = 7 * 86_400.0
"""Default lifetime of an email invitation or Invite Link: 7 days."""

DEFAULT_LINK_MAX_USES = 1
"""Default use limit of an Invite Link."""

TOKEN_BYTES = 32
"""Random bytes in each invitation token (256 bits)."""

MAX_BATCH = 50
"""Most distinct addresses one batch invitation takes."""

INVITATIONS_PER_HOUR = 200
"""Most email invitations one User may issue in any hour, across all Projects and
both the single and batch routes. Each address counts once."""

SUGGESTIONS_PER_MINUTE = 120
"""Suggestion lookups one User may make a minute (in this process), with a burst of
a tenth of that. Typing with the Console's debounce stays well inside it."""

MIN_SUGGESTION_QUERY = 3
"""Fewest non-space characters a suggestion lookup takes."""

MAX_SUGGESTION_QUERY = 200
"""Most characters a suggestion lookup takes."""

MAX_SUGGESTIONS = 10
"""Most people one suggestion lookup returns."""

_RATE_LOCK = 0x6E657374  # "nest": the namespace of the per-inviter advisory lock.

_SEPARATORS = re.compile(r"[\s,;]+")

_ROLE_NAMES = {"admin": "Admin", "member": "Member", "viewer": "Viewer"}


def new_token() -> str:
    """A fresh high-entropy invitation token. Only its SHA-256 is ever stored."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def split_addresses(entries: str | Iterable[str]) -> list[str]:
    """
    The addresses in `entries`, in order and without repeats: a string, or a list of
    strings, each holding one address or several separated by commas, semicolons,
    spaces or line breaks. Two entries are the same address when they normalize
    alike (trimmed and lowercased); entries that are not valid addresses are kept,
    trimmed, so the caller can report them.
    """
    texts = [entries] if isinstance(entries, str) else list(entries)
    seen: set[str] = set()
    found: list[str] = []
    for text in texts:
        if not isinstance(text, str):
            raise TypeError("emails must be strings")
        for part in _SEPARATORS.split(text):
            if not part:
                continue
            try:
                key = normalize_invited_email(part)
            except ValueError:
                key = part.lower()
            if key not in seen:
                seen.add(key)
                found.append(part)
    return found


class InvitationRateLimitError(Exception):
    """
    The caller has issued, or looked up, as much as their limit allows for now.

    Attributes:
        scope (`str`): `invitations` ([`authz.INVITATIONS_PER_HOUR`]) or
            `suggestions` ([`authz.SUGGESTIONS_PER_MINUTE`]).
        retry_after (`int`): Seconds until the limit allows another.
    """

    def __init__(self, scope: str, retry_after: int):
        super().__init__(f"Rate limit reached: {scope}")
        self.scope = scope
        self.retry_after = retry_after


class BatchTooLargeError(ValueError):
    """A batch invitation names more than [`authz.MAX_BATCH`] distinct addresses."""

    def __init__(self, count: int):
        super().__init__(f"A batch takes at most {MAX_BATCH} addresses; it had {count}")
        self.count = count


@dataclass(frozen=True)
class BatchOutcome:
    """
    What happened to one address of a batch invitation.

    Attributes:
        email (`str`): The normalized address, or the entry as given (trimmed) when
            it is not a valid address.
        status (`str`): `created`; `already_invited` (a pending invitation exists:
            resend or revoke it instead); `already_member` (a member signs in with
            it); `invalid` (not one valid address); or `rate_limited` (over
            [`authz.INVITATIONS_PER_HOUR`]: nothing was issued for it).
        issued ([`authz.IssuedInvitation`] or `None`): For `created`, the
            invitation and its link, returned once.
        invitation_id (`int | None`): For `already_invited`, the pending invitation.
        retry_after (`int | None`): For `rate_limited`, seconds until the limit
            allows another.
    """

    email: str
    status: str
    issued: IssuedInvitation | None = None
    invitation_id: int | None = None
    retry_after: int | None = None

    def __repr__(self) -> str:
        return f"BatchOutcome(status={self.status!r}, invitation_id={self.invitation_id})"


@dataclass(frozen=True)
class Suggestion:
    """
    A person the caller may invite, offered while they type.

    Attributes:
        display_name (`str | None`): Their name.
        email (`str`): Their last verified address, to invite.
    """

    display_name: str | None
    email: str

    def __repr__(self) -> str:
        return "Suggestion()"


@dataclass(frozen=True)
class IssuedInvitation:
    """
    An email invitation just issued or resent, with its link. The link holds the
    raw token: it is returned only here, once, and never stored or logged.

    Attributes:
        invitation ([`db.EmailInvitation`]): The invitation and delivery state.
        link (`str`): The recipient-bound link, to copy and share manually.
        emailed (`bool`): Whether an email was queued for delivery.
    """

    invitation: EmailInvitation
    link: str
    emailed: bool

    def __repr__(self) -> str:
        return f"IssuedInvitation(invitation={self.invitation!r}, emailed={self.emailed})"


@dataclass(frozen=True)
class IssuedInviteLink:
    """
    An Invite Link just created, with its URL. The URL holds the raw token: it is
    returned only here, once, and never stored or logged.

    Attributes:
        invite_link ([`db.InviteLink`]): The link's record.
        link (`str`): The URL to share.
    """

    invite_link: InviteLink
    link: str

    def __repr__(self) -> str:
        return f"IssuedInviteLink(invite_link={self.invite_link!r})"


def _ttl(ttl_seconds: float | None) -> float:
    ttl = DEFAULT_INVITATION_TTL if ttl_seconds is None else float(ttl_seconds)
    if not 60 <= ttl <= MAX_INVITATION_TTL:
        raise ValueError(f"The lifetime must be 60 to {MAX_INVITATION_TTL} seconds")
    return ttl


class InvitationService:
    """
    Invitation and Invite Link operations, each authorized for its caller.

    Args:
        database ([`db.Database`]): Open database.
        projects ([`authz.ProjectService`], *optional*): Defaults to one on `database`.
        email ([`mail.EmailService`], *optional*): Email delivery. Defaults to a
            disabled service: invitations are then shared by their link only.
        link_base_url (`str`, *optional*): Base of links when email is disabled,
            such as the auth listener's public origin. With email enabled,
            `NEST_PUBLIC_URL` is used.
        invitations_per_hour (`int`, *optional*): Each inviter's hourly limit,
            [`authz.INVITATIONS_PER_HOUR`] by default.
        suggestions_per_minute (`int`, *optional*): Each User's suggestion lookup
            rate, [`authz.SUGGESTIONS_PER_MINUTE`] by default.
    """

    def __init__(
        self,
        database: Database,
        projects: ProjectService | None = None,
        email: EmailService | None = None,
        *,
        link_base_url: str | None = None,
        invitations_per_hour: int = INVITATIONS_PER_HOUR,
        suggestions_per_minute: int = SUGGESTIONS_PER_MINUTE,
    ):
        if invitations_per_hour < 1 or suggestions_per_minute < 1:
            raise ValueError("The invitation and suggestion limits must be at least 1")
        self.database = database
        self.projects = projects or ProjectService(database)
        self.authorizer: Authorizer = self.projects.authorizer
        self.email = email or EmailService()
        self.store = InvitationStore(database)
        self.invitations_per_hour = invitations_per_hour
        self.suggestion_buckets = TokenBuckets(suggestions_per_minute)
        if self.email.enabled and self.email.config is not None:
            self.link_base_url = self.email.config.public_url
        elif link_base_url:
            self.link_base_url = link_base_url.rstrip("/")
        else:
            raise ValueError("link_base_url is required when email delivery is disabled")

    def _link(self, token: str) -> str:
        return invitation_link(self.link_base_url, token)

    def _refuse(
        self,
        principal: Principal,
        event: str,
        reason: str,
        *,
        project_id: UUID | None = None,
        resource: tuple[str, str] | None = None,
    ) -> None:
        self.authorizer.denied(
            principal,
            event,
            project_id,
            reason,
            {"resource_type": resource[0], "resource_id": resource[1]} if resource else None,
        )

    def _browser_only(self, principal: Principal, event: str) -> None:
        if principal.session_kind != "browser":
            decision = Decision(False, "browser_only")
            self._refuse(principal, event, decision.reason)
            raise AccessDeniedError(event, decision)

    # Issuing -------------------------------------------------------------------

    def _queue_email(
        self,
        conn: psycopg.Connection,
        invitation: EmailInvitation,
        token: str,
        inviter: UUID,
    ) -> bool:
        if not self.email.enabled or self.email.config is None:
            return False
        with transaction(self.database, conn, "prepare an invitation email") as cursor:
            row = cursor.execute(
                "SELECT p.name, u.display_name, "
                "(SELECT count(*) FROM email_outbox WHERE subject_ref = %s) AS sent "
                "FROM projects p, users u WHERE p.id = %s AND u.id = %s",
                (f"invitation:{invitation.id}", invitation.project_id, inviter),
            ).fetchone()
        assert row is not None
        rendered = render_invitation(
            self.email.config,
            token=token,
            project_name=row["name"],
            role=_ROLE_NAMES.get(invitation.role, invitation.role),
            inviter_name=row["display_name"],
            expires=invitation.expires_at.strftime("on %Y-%m-%d at %H:%M UTC"),
        )
        self.email.queue(
            message_key=f"invitation:{invitation.id}:send:{row['sent'] + 1}",
            kind=INVITATION_KIND,
            recipient=invitation.email,
            subject=rendered.subject,
            body_text=rendered.body_text,
            subject_ref=f"invitation:{invitation.id}",
            conn=conn,
        )
        return True

    def _budget(self, conn: psycopg.Connection, inviter: UUID) -> tuple[int, int]:
        """
        How many more invitations `inviter` may issue now, and the seconds until the
        oldest one counted leaves the hour. Holds a transaction-scoped advisory lock
        on the inviter until the caller's transaction ends, so concurrent requests
        are counted one after another and cannot overshoot the limit together.
        """
        with transaction(self.database, conn, "count recent invitations") as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (_RATE_LOCK, str(inviter))
            )
            row = cursor.execute(
                "SELECT count(*) AS used, min(created_at) AS first, now() AS now "
                "FROM project_email_invitations WHERE invited_by_user_id = %s "
                "AND created_at > now() - interval '1 hour'",
                (inviter,),
            ).fetchone()
        assert row is not None
        left = max(0, self.invitations_per_hour - row["used"])
        first: datetime | None = row["first"]
        wait = 0 if first is None else 3600 - (row["now"] - first).total_seconds()
        return left, max(1, math.ceil(wait))

    def _rate_limited(
        self, principal: Principal, project_id: UUID | str, refused: int, retry_after: int
    ) -> None:
        self.authorizer.denied(
            principal,
            "invitation.create",
            as_uuid(project_id, "project_id"),
            "rate_limited",
            {"refused": refused},
        )
        logger.warning(
            "Invitations refused by the hourly limit user_id=%s project_id=%s refused=%s "
            "retry_after=%s",
            principal.user_id,
            project_id,
            refused,
            retry_after,
        )

    def invite(
        self,
        principal: Principal,
        project_id: UUID | str,
        email: str,
        role: str,
        *,
        ttl_seconds: float | None = None,
        send_email: bool = True,
    ) -> IssuedInvitation:
        """
        Invites an address, registered or not, with `role`. Owners and Admins only.

        No User or membership is created: the invitation stays `pending` until the
        address's owner signs in (first sign-in redeems it at once) or accepts it.
        With email enabled and `send_email`, the invitation email is queued in the
        same transaction; a later delivery failure never changes the invitation.

        Raises:
            [`authz.AccessDeniedError`]: If not allowed, including for `owner`.
            [`authz.InvitationRateLimitError`]: If the caller has issued
                [`authz.INVITATIONS_PER_HOUR`] invitations in the last hour.
            [`db.AlreadyInvitedError`]: If the address has a pending invitation.
            [`db.DuplicateMemberError`]: If a member already signs in with it.
            `ValueError`: If the address or lifetime is invalid.
        """
        ttl = _ttl(ttl_seconds)
        token = new_token()
        try:
            with self.projects._authorized(
                principal,
                project_id,
                Action.MEMBER_INVITE,
                "issue an email invitation",
                new_role=role,
            ) as conn:
                left, retry_after = self._budget(conn, principal.user_id)
                if left < 1:
                    raise InvitationRateLimitError("invitations", retry_after)
                invitation = self.store.create_email_invitation(
                    project_id,
                    email,
                    role,
                    invited_by_user_id=principal.user_id,
                    token_hash=hash_token(token),
                    ttl_seconds=ttl,
                    conn=conn,
                )
                emailed = send_email and self._queue_email(
                    conn, invitation, token, principal.user_id
                )
        except InvitationRateLimitError as exc:
            self._rate_limited(principal, project_id, 1, exc.retry_after)
            raise
        return IssuedInvitation(
            self.store.get_email_invitation(invitation.project_id, invitation.id),
            self._link(token),
            emailed,
        )

    def invite_many(
        self,
        principal: Principal,
        project_id: UUID | str,
        emails: str | Iterable[str],
        role: str,
        *,
        ttl_seconds: float | None = None,
        send_email: bool = True,
    ) -> list[BatchOutcome]:
        """
        Invites several addresses with one `role`. Owners and Admins only.

        `emails` is split and de-duplicated as [`authz.split_addresses`] does. The
        caller and role are checked once, under the Project lock; then each address
        is issued exactly as [`authz.InvitationService.invite`] issues one, in its
        own savepoint, so one address's refusal leaves the others issued. Each
        created invitation, and each email queued, is audited on its own. Every
        address issued counts against [`authz.INVITATIONS_PER_HOUR`]; those beyond
        the caller's remaining allowance are reported `rate_limited`, not issued.

        Returns:
            `list[BatchOutcome]`: One per distinct entry, in the order given.

        Raises:
            [`authz.AccessDeniedError`]: If not allowed, including for `owner`.
            [`authz.BatchTooLargeError`]: If there are more than
                [`authz.MAX_BATCH`] distinct entries.
            `ValueError`: If there are none, or the lifetime is invalid.
        """
        ttl = _ttl(ttl_seconds)
        entries = split_addresses(emails)
        if not entries:
            raise ValueError("Give at least one email address")
        if len(entries) > MAX_BATCH:
            raise BatchTooLargeError(len(entries))
        outcomes: list[BatchOutcome | None] = []
        wanted: list[tuple[int, str]] = []
        for entry in entries:
            try:
                address = normalize_invited_email(entry)
            except ValueError:
                outcomes.append(BatchOutcome(entry, "invalid"))
                continue
            wanted.append((len(outcomes), address))
            outcomes.append(None)
        created: list[tuple[int, str, EmailInvitation, str, bool]] = []
        limited = retry_after = 0
        # Authorized even when every entry is invalid, so only managers get an answer.
        with self.projects._authorized(
            principal,
            project_id,
            Action.MEMBER_INVITE,
            "issue email invitations",
            new_role=role,
        ) as conn:
            if wanted:
                left, retry_after = self._budget(conn, principal.user_id)
                for index, address in wanted:
                    if left < 1:
                        outcomes[index] = BatchOutcome(
                            address, "rate_limited", retry_after=retry_after
                        )
                        limited += 1
                        continue
                    token = new_token()
                    try:
                        with conn.transaction():
                            invitation = self.store.create_email_invitation(
                                project_id,
                                address,
                                role,
                                invited_by_user_id=principal.user_id,
                                token_hash=hash_token(token),
                                ttl_seconds=ttl,
                                conn=conn,
                            )
                            emailed = send_email and self._queue_email(
                                conn, invitation, token, principal.user_id
                            )
                    except AlreadyInvitedError as exc:
                        outcomes[index] = BatchOutcome(
                            address, "already_invited", invitation_id=exc.invitation_id
                        )
                    except DuplicateMemberError:
                        outcomes[index] = BatchOutcome(address, "already_member")
                    else:
                        left -= 1
                        created.append((index, address, invitation, token, emailed))
        if limited:
            self._rate_limited(principal, project_id, limited, retry_after)
        for index, address, invitation, token, emailed in created:
            issued = IssuedInvitation(
                self.store.get_email_invitation(invitation.project_id, invitation.id),
                self._link(token),
                emailed,
            )
            outcomes[index] = BatchOutcome(address, "created", issued=issued)
        logger.info(
            "Batch invitation project_id=%s entries=%s created=%s limited=%s",
            project_id,
            len(entries),
            len(created),
            limited,
        )
        return [outcome for outcome in outcomes if outcome is not None]

    def suggest(self, principal: Principal, project_id: UUID | str, query: str) -> list[Suggestion]:
        """
        People to offer while a manager types whom to invite: active Users whose
        name or last verified address contains `query` (ignoring case), who are not
        already members of the Project, at most [`authz.MAX_SUGGESTIONS`].

        Authorized like managing the Project's invitations (Owners and Admins). An
        ordinary manager is offered only people who already share at least one live
        Project with them, never the whole directory; an active `platform_admin`
        is offered anyone, as the admin directory search would find them. The
        answer is the same shape whether or not other Users match, so it never
        tells whether an address exists outside the caller's scope.

        Raises:
            [`authz.AccessDeniedError`]: If not allowed.
            [`authz.InvitationRateLimitError`]: Past
                [`authz.SUGGESTIONS_PER_MINUTE`].
            `ValueError`: If `query` has fewer than [`authz.MIN_SUGGESTION_QUERY`]
                non-space characters, or more than [`authz.MAX_SUGGESTION_QUERY`].
        """
        if not isinstance(query, str):
            raise TypeError("q must be a string")
        term = query.strip().lower()
        if len(term.replace(" ", "")) < MIN_SUGGESTION_QUERY or len(term) > MAX_SUGGESTION_QUERY:
            raise ValueError(f"q needs {MIN_SUGGESTION_QUERY} to {MAX_SUGGESTION_QUERY} characters")
        pid = as_uuid(project_id, "project_id")
        wait = self.suggestion_buckets.allow(str(principal.user_id))
        if wait is not None:
            logger.warning("Invitation suggestions rate-limited user_id=%s", principal.user_id)
            raise InvitationRateLimitError("suggestions", max(1, math.ceil(wait)))
        self.authorizer.require(principal, Action.INVITATION_MANAGE, pid)
        with transaction(self.database, None, "suggest people to invite") as cursor:
            everyone = is_platform_admin(cursor, principal.user_id)
            rows = cursor.execute(
                # `users.email` is not unique: each address is offered once, under one
                # of its Users' names, chosen the same way every time.
                "SELECT display_name, email FROM ("
                "SELECT DISTINCT ON (lower(btrim(u.email))) "
                "u.display_name, lower(btrim(u.email)) AS email FROM users u "
                "WHERE u.status = 'active' AND u.email IS NOT NULL AND btrim(u.email) <> '' "
                "AND (lower(coalesce(u.display_name, '')) LIKE %(like)s ESCAPE '\\' "
                "     OR lower(u.email) LIKE %(like)s ESCAPE '\\') "
                "AND NOT EXISTS (SELECT 1 FROM project_memberships m "
                "     WHERE m.project_id = %(pid)s AND m.user_id = u.id) "
                "AND (%(everyone)s OR EXISTS ("
                "     SELECT 1 FROM project_memberships mine "
                "     JOIN projects p ON p.id = mine.project_id AND p.deleted_at IS NULL "
                "     JOIN project_memberships theirs ON theirs.project_id = mine.project_id "
                "     WHERE mine.user_id = %(caller)s AND theirs.user_id = u.id)) "
                "ORDER BY lower(btrim(u.email)), u.display_name NULLS LAST, u.created_at, u.id"
                ") found ORDER BY lower(coalesce(display_name, email)), email LIMIT %(limit)s",
                {
                    "like": like_pattern(term),
                    "pid": pid,
                    "everyone": everyone,
                    "caller": principal.user_id,
                    "limit": MAX_SUGGESTIONS,
                },
            ).fetchall()
        logger.info(
            "Invitation suggestions project_id=%s user_id=%s scope=%s found=%s",
            pid,
            principal.user_id,
            "all" if everyone else "shared",
            len(rows),
        )
        return [Suggestion(row["display_name"], row["email"]) for row in rows]

    def resend(
        self,
        principal: Principal,
        project_id: UUID | str,
        invitation_id: int,
        *,
        send_email: bool = True,
    ) -> IssuedInvitation:
        """
        Issues a new link for a pending invitation and, with email enabled, queues
        it again; the previous link stops working. Use it to retry a failed
        delivery or to redistribute the link manually. Owners and Admins only.

        Raises:
            [`authz.AccessDeniedError`]: If not allowed.
            [`db.InvitationNotFoundError`]: If the Project has no such invitation.
            [`db.InvitationUnavailableError`]: If it is no longer pending.
        """
        token = new_token()
        with self.projects._authorized(
            principal, project_id, Action.INVITATION_MANAGE, "resend an invitation"
        ) as conn:
            invitation = self.store.reissue_token(
                project_id, invitation_id, token_hash=hash_token(token), conn=conn
            )
            emailed = send_email and self._queue_email(conn, invitation, token, principal.user_id)
        return IssuedInvitation(
            self.store.get_email_invitation(invitation.project_id, invitation.id),
            self._link(token),
            emailed,
        )

    def revoke(
        self, principal: Principal, project_id: UUID | str, invitation_id: int
    ) -> EmailInvitation:
        """Revokes a pending invitation. Owners and Admins only."""
        with self.projects._authorized(
            principal, project_id, Action.INVITATION_MANAGE, "revoke an invitation"
        ) as conn:
            return self.store.revoke_email_invitation(
                project_id, invitation_id, actor_user_id=principal.user_id, conn=conn
            )

    def invitations(
        self, principal: Principal, project_id: UUID | str, *, include_closed: bool = False
    ) -> list[EmailInvitation]:
        """
        The Project's email invitations with their delivery state, newest first.
        Owners and Admins only.
        """
        pid = as_uuid(project_id, "project_id")
        self.authorizer.require(principal, Action.INVITATION_MANAGE, pid)
        self.store.expire_stale()
        return self.store.list_email_invitations(pid, include_closed=include_closed)

    def create_link(
        self,
        principal: Principal,
        project_id: UUID | str,
        role: str,
        *,
        max_uses: int = DEFAULT_LINK_MAX_USES,
        ttl_seconds: float | None = None,
    ) -> IssuedInviteLink:
        """
        Creates an Invite Link granting `role` to up to `max_uses` Users who accept
        it while signed in. Owners and Admins only; never `owner`.

        Raises:
            [`authz.AccessDeniedError`]: If not allowed.
            `ValueError`: If the use limit or lifetime is invalid.
        """
        ttl = _ttl(ttl_seconds)
        token = new_token()
        with self.projects._authorized(
            principal, project_id, Action.MEMBER_INVITE, "create an Invite Link", new_role=role
        ) as conn:
            link = self.store.create_invite_link(
                project_id,
                role,
                created_by_user_id=principal.user_id,
                token_hash=hash_token(token),
                ttl_seconds=ttl,
                max_uses=max_uses,
                conn=conn,
            )
        return IssuedInviteLink(link, self._link(token))

    def revoke_link(self, principal: Principal, project_id: UUID | str, link_id: int) -> InviteLink:
        """Revokes an Invite Link. Owners and Admins only."""
        with self.projects._authorized(
            principal, project_id, Action.INVITATION_MANAGE, "revoke an Invite Link"
        ) as conn:
            return self.store.revoke_invite_link(
                project_id, link_id, actor_user_id=principal.user_id, conn=conn
            )

    def links(
        self, principal: Principal, project_id: UUID | str, *, include_closed: bool = False
    ) -> list[InviteLink]:
        """The Project's Invite Links, newest first. Owners and Admins only."""
        pid = as_uuid(project_id, "project_id")
        self.authorizer.require(principal, Action.INVITATION_MANAGE, pid)
        return self.store.list_invite_links(pid, include_closed=include_closed)

    # Redeeming -----------------------------------------------------------------

    def pending(self, principal: Principal) -> list[PendingInvitation]:
        """
        The caller's own pending invitations: those addressed to an address their
        verified sign-in identities report. A CLI session needs `projects:read`.
        """
        decision = session_allows(principal, Action.PROJECT_READ)
        if not decision:
            self._refuse(principal, "invitation.list", decision.reason)
            raise AccessDeniedError("invitation.list", decision)
        return self.store.pending_for_user(principal.user_id)

    def _redeemed(
        self,
        principal: Principal,
        event: str,
        call,
        *,
        resource: tuple[str, str] | None = None,
    ):
        try:
            return call()
        except (EmailMismatchError, InvitationUnavailableError) as exc:
            self._refuse(principal, event, exc.reason, resource=resource)
            raise
        except InvitationNotFoundError:
            self._refuse(principal, event, "not_found", resource=resource)
            raise

    def accept(self, principal: Principal, invitation_id: int) -> Acceptance:
        """
        Accepts one of the caller's pending invitations, by ID. Browser sessions
        only. An invitation not addressed to the caller is reported as not found.

        Raises:
            [`authz.AccessDeniedError`]: If the session is not a browser session.
            [`db.InvitationNotFoundError`], [`db.InvitationUnavailableError`].
        """
        self._browser_only(principal, "invitation.accept")
        return self._redeemed(
            principal,
            "invitation.accept",
            lambda: self.store.accept_email_invitation(
                principal.user_id, invitation_id=invitation_id
            ),
            resource=("invitation", str(invitation_id)),
        )

    def decline(self, principal: Principal, invitation_id: int) -> EmailInvitation:
        """Declines one of the caller's pending invitations, by ID. Browser sessions only."""
        self._browser_only(principal, "invitation.decline")
        return self._redeemed(
            principal,
            "invitation.decline",
            lambda: self.store.decline_email_invitation(
                principal.user_id, invitation_id=invitation_id
            ),
            resource=("invitation", str(invitation_id)),
        )

    def preview(self, principal: Principal, token: str) -> InvitationPreview:
        """
        Describes what a link's token grants, so the caller can decide. Changes
        nothing. Browser sessions only.

        Raises:
            [`db.InvitationNotFoundError`]: If the token is unknown.
        """
        self._browser_only(principal, "invitation.preview")
        return self._redeemed(
            principal, "invitation.preview", lambda: self.store.preview(hash_token(token))
        )

    def redeem(
        self, principal: Principal, token: str, *, accept: bool = True
    ) -> Acceptance | EmailInvitation:
        """
        Accepts (or, for an email invitation, declines) the invitation or Invite
        Link a token names, on the caller's explicit request. Browser sessions only.

        Returns:
            [`db.Acceptance`] when accepted, or the declined [`db.EmailInvitation`].

        Raises:
            [`authz.AccessDeniedError`]: If the session is not a browser session.
            [`db.InvitationNotFoundError`]: If the token is unknown.
            [`db.EmailMismatchError`]: If an email invitation is for another address.
            [`db.InvitationUnavailableError`]: If it cannot be used now.
            [`db.DuplicateMemberError`]: If, for an Invite Link, the caller is a
                member already.
            `ValueError`: If declining an Invite Link.
        """
        event = "invitation.accept" if accept else "invitation.decline"
        self._browser_only(principal, event)
        token_hash = hash_token(token)
        kind = self.store.token_kind(token_hash)
        if kind is None:
            self._refuse(principal, event, "not_found")
            raise InvitationNotFoundError("No such invitation")
        if kind == "link":
            if not accept:
                raise ValueError("An Invite Link cannot be declined; just do not accept it")
            return self._redeemed(
                principal,
                "invite_link.redeem",
                lambda: self.store.redeem_invite_link(principal.user_id, token_hash=token_hash),
            )
        if accept:
            return self._redeemed(
                principal,
                event,
                lambda: self.store.accept_email_invitation(
                    principal.user_id, token_hash=token_hash
                ),
            )
        return self._redeemed(
            principal,
            event,
            lambda: self.store.decline_email_invitation(principal.user_id, token_hash=token_hash),
        )
