"""
Test email from the privileged management API: a platform administrator checks
that this deployment's configured mail delivery works (A07, G03).

[`authz.EmailTestService`] queues one fixed Nest test message to one address in
the existing outbox ([`db.EmailOutbox`]), with kind `test_email`, and the
Controller's own delivery worker sends it with the configured sender, SMTP
credentials and certificate verification. The test message reaches SMTP the same
way an invitation does. Nothing here opens an SMTP connection, and no User,
Project, invitation or membership is read or changed.

Every call needs an active `platform_admin` through a browser session, read in
the transaction that queues the message (see [`authz.AdminService`]). The request
names only the recipient and a client `request_id`. The subject, body, sender and
transport are fixed, so the endpoint cannot relay arbitrary mail. The message key
is `test_email:<administrator>:<request_id>`. A retried HTTP request (same
`request_id`) answers the message it already queued. A deliberate repeat (a new
`request_id`) queues another. Delivery stays at least once, exactly as for other
outbox messages.

Limits are checked under one transaction-scoped advisory lock, so concurrent
requests cannot overshoot them: [`authz.TEST_EMAIL_LIMITS`].
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from psycopg.types.json import Jsonb

from .._logging import get_logger
from ..db._transaction import as_uuid, transaction
from ..db.outbox import normalize_recipient
from ..mail import (
    TEST_EMAIL_KIND,
    TEST_EMAIL_RETENTION_DAYS,
    EmailService,
    RenderedEmail,
    format_email_time,
)
from .admin import AdminService
from .policy import Principal

logger = get_logger("nest.authz.email_test")

__all__ = [
    "TEST_EMAIL_KIND",
    "TEST_EMAIL_LIMITS",
    "EmailDisabledError",
    "EmailTestConflictError",
    "EmailTestLimitError",
    "EmailTestService",
    "EmailTestSettings",
    "TestEmail",
    "TestEmailLimits",
]


_LOCK_KEY = "nest.email_test"
_KEY_PREFIX = "test_email:"


@dataclass(frozen=True)
class TestEmailLimits:
    """
    Admission limits for test messages.

    Attributes:
        per_admin_per_hour (`int`): Test messages one administrator may queue in
            any rolling hour.
        per_deployment_per_hour (`int`): Test messages all administrators together
            may queue in any rolling hour.
        unsent (`int`): Test messages that may wait (`pending` or `sending`) at
            once, so test traffic never fills the worker's batches ahead of
            invitations.
        history_days (`int`): How far back the history and status reads look; the
            delivery worker deletes finished test messages after the same time
            ([`mail.TEST_EMAIL_RETENTION_DAYS`]).
        history_size (`int`): Most messages the history returns.
    """

    __test__ = False

    per_admin_per_hour: int = 5
    per_deployment_per_hour: int = 20
    unsent: int = 5
    history_days: int = TEST_EMAIL_RETENTION_DAYS
    history_size: int = 20


TEST_EMAIL_LIMITS = TestEmailLimits()
"""The limits the Controller applies."""


class EmailDisabledError(Exception):
    """Email delivery is not enabled on this deployment; nothing was queued."""


class EmailTestConflictError(Exception):
    """
    The `request_id` was already used, for another recipient or for a message that
    has since been deleted by the retention policy; nothing was queued.
    """


class EmailTestLimitError(Exception):
    """
    A limit refused the message; nothing was queued.

    Attributes:
        scope (`str`): `admin`, `deployment` or `unsent`.
        retry_after (`int`): Seconds until the limit lets another message in.
    """

    def __init__(self, scope: str, retry_after: int):
        super().__init__(f"test email limit reached: {scope}")
        self.scope = scope
        self.retry_after = max(1, retry_after)


@dataclass(frozen=True)
class EmailTestSettings:
    """
    What an administrator may know about the email settings: nothing secret.

    Attributes:
        enabled (`bool`): `NEST_EMAIL_ENABLED`.
        provider (`str | None`): Transport, `smtp`.
        sender (`str | None`): The configured `From` address.
        tls_mode (`str | None`): `starttls` or `implicit`.
        authenticated (`bool`): Whether SMTP credentials are configured (never which).
        custom_ca (`bool`): Whether a private CA replaces the system roots.
        max_attempts (`int | None`): Delivery attempts per message.
        public_url (`str | None`): `NEST_PUBLIC_URL`, which identifies the deployment.
    """

    enabled: bool
    provider: str | None = None
    sender: str | None = None
    tls_mode: str | None = None
    authenticated: bool = False
    custom_ca: bool = False
    max_attempts: int | None = None
    public_url: str | None = None


@dataclass(frozen=True)
class TestEmail:
    """
    One test message's delivery state. Never its body, SMTP reply or full address.

    Attributes:
        id (`int`): Outbox row ID.
        request_id (`UUID`): The client's idempotency key.
        requested_by (`UUID`): The administrator who queued it.
        requested_by_name (`str | None`): Their display name or address.
        recipient_hint (`str`): The recipient, masked, such as `a•••@example.org`.
        status (`str`): `pending`, `sending`, `sent` (accepted by the SMTP server)
            or `failed`.
        attempts, max_attempts (`int`): Attempts made and allowed.
        last_error (`str | None`): Error class and SMTP code, such as
            `SMTPRecipientsRefused code=550`.
        last_error_kind (`str | None`): `transient` or `permanent`.
        created_at, updated_at, next_attempt_at (`datetime`): Row times.
        sent_at (`datetime | None`): When the SMTP server accepted it.
        replayed (`bool`): Whether this answer is a retried request's message.
    """

    __test__ = False

    id: int
    request_id: UUID
    requested_by: UUID
    requested_by_name: str | None
    recipient_hint: str
    status: str
    attempts: int
    max_attempts: int
    last_error: str | None
    last_error_kind: str | None
    created_at: datetime
    updated_at: datetime
    next_attempt_at: datetime
    sent_at: datetime | None
    replayed: bool = False


def mask_recipient(address: str) -> str:
    """`ada@example.org` as `a•••@example.org`: enough to tell tests apart."""
    local, _, domain = address.rpartition("@")
    return f"{local[:1]}•••@{domain}"


def render_test_email(
    public_url: str, sender: str, request_id: UUID, when: datetime, timezone: str = "UTC"
) -> RenderedEmail:
    """
    The fixed test message: subject and plain-text body. It holds no link to act
    on, no token and nothing the requester typed. `when` is shown in `timezone`
    and UTC ([`mail.format_email_time`]).
    """
    host = urlsplit(public_url).hostname or public_url
    lines = [
        "This is a test message from Nest. A platform administrator sent it to check",
        "that this deployment can deliver email.",
        "",
        f"Deployment: {public_url}",
        f"Requested: {format_email_time(when, timezone)}",
        f"Reference: {request_id}",
        "",
        "No action is needed and there is nothing to reply to. If you did not expect",
        "this message, you can ignore it.",
        "",
        f"Sent by Nest from {sender}.",
    ]
    return RenderedEmail(
        subject=f"Nest test email ({host})"[:200], body_text="\n".join(lines) + "\n"
    )


_COLUMNS = (
    "o.id, o.message_key, o.recipient, o.status, o.attempts, o.max_attempts, o.last_error, "
    "o.last_error_kind, o.created_at, o.updated_at, o.next_attempt_at, o.sent_at, "
    "COALESCE(u.display_name, u.email) AS requested_by_name"
)
# The requester is the key's second part; the join only names them.
_FROM = (
    "FROM email_outbox o LEFT JOIN users u "
    "ON u.id::text = split_part(o.message_key, ':', 2) "
    "WHERE o.kind = 'test_email' AND o.message_key LIKE 'test\\_email:%%' "
    "AND o.created_at > now() - make_interval(days => %(days)s)"
)


def _test_email(row: dict[str, Any], *, replayed: bool = False) -> TestEmail:
    _, actor, request = row["message_key"].split(":", 2)
    return TestEmail(
        id=row["id"],
        request_id=UUID(request),
        requested_by=UUID(actor),
        requested_by_name=row["requested_by_name"],
        recipient_hint=mask_recipient(row["recipient"]),
        status=row["status"],
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        last_error=row["last_error"],
        last_error_kind=row["last_error_kind"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        next_attempt_at=row["next_attempt_at"],
        sent_at=row["sent_at"],
        replayed=replayed,
    )


class EmailTestService:
    """
    Sends and reads test messages for platform administrators. See the module
    documentation.

    Args:
        admin ([`authz.AdminService`]): Decides who is a platform administrator.
        email ([`mail.EmailService`], *optional*): The Controller's email service;
            `None` or disabled when email delivery is off.
        limits ([`authz.TestEmailLimits`], *optional*): Admission limits.
    """

    def __init__(
        self,
        admin: AdminService,
        email: EmailService | None = None,
        limits: TestEmailLimits = TEST_EMAIL_LIMITS,
    ):
        self.admin = admin
        self.database = admin.database
        self.email = email
        self.limits = limits

    @property
    def enabled(self) -> bool:
        return self.email is not None and self.email.enabled

    def settings(self, principal: Principal) -> EmailTestSettings:
        """The non-secret email settings, for a platform administrator."""
        self.admin._read(principal, "admin.email.read", "read the email settings")
        if not self.enabled:
            return EmailTestSettings(enabled=False)
        assert self.email is not None and self.email.config is not None
        config = self.email.config
        return EmailTestSettings(
            enabled=True,
            provider=config.provider,
            sender=config.sender_address,
            tls_mode=config.smtp.tls_mode,
            authenticated=config.smtp.username is not None,
            custom_ca=bool(config.smtp.ca_file or config.smtp.ca_data),
            max_attempts=config.max_attempts,
            public_url=config.public_url,
        )

    def history(self, principal: Principal) -> list[TestEmail]:
        """Recent test messages from every administrator, newest first."""
        with (
            self.admin._admin(principal, "admin.email.list", "list test emails") as conn,
            transaction(self.database, conn, "list test emails") as cursor,
        ):
            rows = cursor.execute(
                f"SELECT {_COLUMNS} {_FROM} ORDER BY o.id DESC LIMIT %(size)s",
                {"days": self.limits.history_days, "size": self.limits.history_size},
            ).fetchall()
        return [_test_email(row) for row in rows]

    def get(self, principal: Principal, message_id: int) -> TestEmail:
        """
        One test message. Any other outbox message, such as an invitation, is not
        found.

        Raises:
            `LookupError`: If there is no such recent test message.
        """
        if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id < 1:
            raise ValueError("id must be a positive integer")
        with (
            self.admin._admin(principal, "admin.email.read", "read a test email") as conn,
            transaction(self.database, conn, "read a test email") as cursor,
        ):
            row = cursor.execute(
                f"SELECT {_COLUMNS} {_FROM} AND o.id = %(id)s",
                {"days": self.limits.history_days, "id": message_id},
            ).fetchone()
        if row is None:
            raise LookupError("No such test email")
        return _test_email(row)

    def send(
        self,
        principal: Principal,
        recipient: object,
        request_id: object,
        *,
        other_fields: Iterable[str] = (),
    ) -> TestEmail:
        """
        Queues the fixed test message to one address.

        Args:
            principal ([`authz.Principal`]): The caller.
            recipient (`str`): One address. It need not belong to a Nest User.
            request_id (`str`): A UUID the client generates per deliberate send and
                reuses when it retries the same request.
            other_fields (`Iterable[str]`, *optional*): Any other field the request
                named. Refused, after authorization: nothing else is accepted.

        Returns:
            [`authz.TestEmail`]: The queued message, or with `replayed` the one this
                `request_id` already queued.

        Raises:
            [`authz.AccessDeniedError`]: Unless an active platform administrator.
            `ValueError`: If the recipient or `request_id` is invalid.
            [`authz.EmailDisabledError`]: If email delivery is off.
            [`authz.EmailTestConflictError`]: If `request_id` was used for another
                address, or already queued a message that has since been deleted.
            [`authz.EmailTestLimitError`]: If a limit is reached.
        """
        action = "admin.email.test"
        with (
            self.admin._admin(principal, action, "queue a test email") as conn,
            transaction(self.database, conn, "queue a test email") as cursor,
        ):
            # Validated only after authorization, so a refusal says nothing about input.
            if set(other_fields):
                raise ValueError("only recipient and request_id may be given")
            if not isinstance(recipient, str) or len(recipient) > 320:
                raise ValueError("recipient must be one email address")
            address = normalize_recipient(recipient)
            if not isinstance(request_id, str):
                raise TypeError("request_id must be a UUID")
            request = as_uuid(request_id, "request_id")
            if not self.enabled:
                self.admin._deny(principal, action, "email_disabled")
                raise EmailDisabledError("Email delivery is disabled")
            assert self.email is not None and self.email.outbox is not None
            assert self.email.config is not None
            key = f"{_KEY_PREFIX}{principal.user_id}:{request}"
            # One test admission at a time: the counts below can't be overshot.
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (_LOCK_KEY,))
            known = cursor.execute(
                "SELECT recipient FROM email_outbox WHERE message_key = %s", (key,)
            ).fetchone()
            row = None
            if known is not None and known["recipient"] == address:
                row = cursor.execute(
                    f"SELECT {_COLUMNS} {_FROM} AND o.message_key = %(key)s",
                    {"days": self.limits.history_days, "key": key},
                ).fetchone()
            if row is not None:
                return _test_email(row, replayed=True)
            # The audit record outlives the deleted message: an old key never sends again.
            used = known is not None or (
                cursor.execute(
                    "SELECT 1 FROM security_audit_events WHERE actor_user_id = %s "
                    "AND event = %s AND outcome = 'succeeded' "
                    "AND details->>'request_id' = %s LIMIT 1",
                    (principal.user_id, action, str(request)),
                ).fetchone()
                is not None
            )
            if used:
                self.admin._deny(principal, action, "request_id_reused")
                raise EmailTestConflictError("request_id was already used")
            self._admit(cursor, principal)
            config = self.email.config
            rendered = render_test_email(
                config.public_url,
                config.sender_address,
                request,
                datetime.now(UTC),
                config.timezone,
            )
            status = self.email.outbox.enqueue(
                message_key=key,
                kind=TEST_EMAIL_KIND,
                recipient=address,
                subject=rendered.subject,
                body_text=rendered.body_text,
                subject_ref="test_email",
                conn=conn,
            )
            # The record commits with the message, or neither does. No address in it.
            cursor.execute(
                "SELECT nest_security_audit(%s, p_actor => %s, p_resource_type => 'email_test', "
                "p_resource_id => %s, p_details => %s, p_session => %s)",
                (
                    action,
                    principal.user_id,
                    str(status.id),
                    Jsonb({"kind": TEST_EMAIL_KIND, "request_id": str(request)}),
                    principal.session_id,
                ),
            )
            row = cursor.execute(
                f"SELECT {_COLUMNS} {_FROM} AND o.id = %(id)s",
                {"days": self.limits.history_days, "id": status.id},
            ).fetchone()
            assert row is not None
            queued = _test_email(row)
        logger.info("Test email queued outbox_id=%s user_id=%s", queued.id, principal.user_id)
        self.admin.audit.seal()
        if self.email.worker is not None:
            self.email.worker.wake()
        return queued

    def _admit(self, cursor, principal: Principal) -> None:
        """Raises [`authz.EmailTestLimitError`], audited, when a limit is reached."""
        limits = self.limits
        row = cursor.execute(
            "SELECT "
            "count(*) FILTER (WHERE created_at > now() - interval '1 hour') AS hour, "
            "min(created_at) FILTER (WHERE created_at > now() - interval '1 hour') AS hour_first, "
            "count(*) FILTER (WHERE created_at > now() - interval '1 hour' "
            "                 AND split_part(message_key, ':', 2) = %(actor)s) AS mine, "
            "min(created_at) FILTER (WHERE created_at > now() - interval '1 hour' "
            "                 AND split_part(message_key, ':', 2) = %(actor)s) AS mine_first, "
            "count(*) FILTER (WHERE status IN ('pending', 'sending')) AS unsent, "
            "now() AS now "
            "FROM email_outbox WHERE kind = 'test_email' "
            "AND (created_at > now() - interval '1 hour' OR status IN ('pending', 'sending'))",
            {"actor": str(principal.user_id)},
        ).fetchone()

        def wait(first: datetime | None) -> int:
            if first is None:
                return 60
            return int((first - row["now"]).total_seconds()) + 3600 + 1

        scope = None
        if row["mine"] >= limits.per_admin_per_hour:
            scope, retry = "admin", wait(row["mine_first"])
        elif row["hour"] >= limits.per_deployment_per_hour:
            scope, retry = "deployment", wait(row["hour_first"])
        elif row["unsent"] >= limits.unsent:
            scope, retry = "unsent", 60
        if scope is not None:
            self.admin._deny(
                principal, "admin.email.test", "rate_limited", details={"limit": scope}
            )
            raise EmailTestLimitError(scope, retry)


def settings_json(settings: EmailTestSettings, limits: TestEmailLimits) -> dict[str, object]:
    return {**asdict(settings), "limits": asdict(limits)}
