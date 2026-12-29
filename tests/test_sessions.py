"""Browser session management: short-lived access tokens and rotating, revocable
refresh sessions (B04).

The store tests run against a real PostgreSQL (see `postgres_fixture`). The HTTP
tests sign in through `fake_oidc.FakeGoogle` and drive the Controller's auth
listener over real HTTP.
"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import unittest
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from unittest import mock

import psycopg
from fake_oidc import CLIENT_ID, CLIENT_SECRET, FakeGoogle
from postgres_fixture import PostgresTestCase, connect
from test_google_auth import Browser, start_on_free_port

from nest import config_file
from nest.auth import (
    INSECURE_REFRESH_COOKIE,
    INSECURE_SESSION_COOKIE,
    LOGIN_PATH,
    LOGOUT_PATH,
    REFRESH_PATH,
    SESSION_PATH,
    GoogleSignIn,
    start_auth_service,
)
from nest.config import (
    ConfigError,
    SessionPolicy,
    load_controller_config,
    load_database_config,
)
from nest.controller import build_session_cleaner
from nest.db import (
    CleanUp,
    CLILoginStore,
    Database,
    DatabaseError,
    IdentityStore,
    SessionRefreshError,
    SessionStore,
    hash_token,
    load_migrations,
    upgrade,
)
from nest.db.cli_logins import CLI_LOGIN_CAP_LOCK_CLASS
from nest.db.sessions import lock_session_family
from nest.session_cleanup import BATCHES_PER_PASS, SessionCleaner

GOOGLE = "https://accounts.google.com"


def google_env(**overrides: str) -> dict[str, str]:
    env = {
        "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
        "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
        "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
        "NEST_GOOGLE_REDIRECT_URL": "https://nest.example.com/auth/google/callback",
    }
    env.update(overrides)
    return {k: v for k, v in env.items() if v != ""}


def config_problems(env: dict[str, str]) -> str:
    with unittest.TestCase().assertRaises(ConfigError) as caught:
        load_controller_config(env)
    return str(caught.exception)


class SessionPolicyConfigTests(unittest.TestCase):
    def test_defaults(self):
        google = load_controller_config(google_env()).google
        assert google is not None
        self.assertEqual(google.sessions, SessionPolicy(900, 2_592_000, 2_592_000))
        self.assertEqual(google.summary()["sessions"], google.sessions.summary())

    def test_custom_lifetimes(self):
        google = load_controller_config(
            google_env(
                NEST_AUTH_ACCESS_TOKEN_TTL="300",
                NEST_AUTH_REFRESH_TTL="3600",
                NEST_AUTH_SESSION_MAX_LIFETIME="86400",
            )
        ).google
        assert google is not None
        self.assertEqual(google.sessions, SessionPolicy(300, 3600, 86_400))

    def test_unset_refresh_lifetime_follows_a_shorter_session_lifetime(self):
        day, month = 86_400, 2_592_000
        refresh, lifetime = "NEST_AUTH_REFRESH_TTL", "NEST_AUTH_SESSION_MAX_LIFETIME"
        for settings, expected in [
            # The compose files pass unset settings as empty strings.
            ({refresh: "", lifetime: ""}, (month, month)),
            ({refresh: "", lifetime: "604800"}, (7 * day, 7 * day)),
            ({refresh: " ", lifetime: "604800"}, (7 * day, 7 * day)),
            ({lifetime: "604800"}, (7 * day, 7 * day)),
            ({lifetime: "900"}, (900, 900)),
            ({lifetime: "7776000"}, (month, 90 * day)),
            ({refresh: "86400"}, (day, month)),
            ({refresh: "86400", lifetime: ""}, (day, month)),
            ({refresh: "86400", lifetime: "604800"}, (day, 7 * day)),
            ({refresh: "7776000", lifetime: "7776000"}, (90 * day, 90 * day)),
        ]:
            with self.subTest(settings=settings):
                google = load_controller_config({**google_env(), **settings}).google
                assert google is not None
                self.assertEqual(google.sessions, SessionPolicy(900, *expected))

    def test_configuration_file_lifetimes(self):
        for auth, environ, expected in [
            ("session_max_lifetime = 604800", {}, (604_800, 604_800)),
            ("session_max_lifetime = 604800", {"NEST_AUTH_REFRESH_TTL": ""}, (604_800, 604_800)),
            ("refresh_ttl = 86400", {}, (86_400, 2_592_000)),
            ("refresh_ttl = 86400\nsession_max_lifetime = 604800", {}, (86_400, 604_800)),
            ("", {}, (2_592_000, 2_592_000)),
        ]:
            with self.subTest(auth=auth, environ=environ):
                resolution = config_file.resolve(
                    {**google_env(), **environ, "NEST_CONFIG_TOML": f"[auth]\n{auth}\n"}
                )
                google = load_controller_config(resolution.environ).google
                assert google is not None
                self.assertEqual(google.sessions, SessionPolicy(900, *expected))

    def test_a_session_lifetime_below_the_access_token_is_named_itself(self):
        message = config_problems(google_env(NEST_AUTH_SESSION_MAX_LIFETIME="600"))
        self.assertIn(
            "NEST_AUTH_SESSION_MAX_LIFETIME (600 seconds) must be at least "
            "NEST_AUTH_ACCESS_TOKEN_TTL (900 seconds)",
            message,
        )
        self.assertNotIn("NEST_AUTH_REFRESH_TTL", message)

    def test_invalid_lifetimes(self):
        for overrides, expected in [
            ({"NEST_AUTH_ACCESS_TOKEN_TTL": "0"}, "positive number of seconds"),
            ({"NEST_AUTH_ACCESS_TOKEN_TTL": "soon"}, "positive number of seconds"),
            ({"NEST_AUTH_ACCESS_TOKEN_TTL": "30"}, "between 60 and 3600"),
            ({"NEST_AUTH_ACCESS_TOKEN_TTL": "7200"}, "between 60 and 3600"),
            (
                {"NEST_AUTH_ACCESS_TOKEN_TTL": "900", "NEST_AUTH_REFRESH_TTL": "600"},
                "NEST_AUTH_REFRESH_TTL (600 seconds) must be at least",
            ),
            (
                {"NEST_AUTH_REFRESH_TTL": "7200", "NEST_AUTH_SESSION_MAX_LIFETIME": "3600"},
                "NEST_AUTH_SESSION_MAX_LIFETIME (3600 seconds) must be at least",
            ),
            (
                {"NEST_AUTH_REFRESH_TTL": "2678400"},
                "NEST_AUTH_SESSION_MAX_LIFETIME (2592000 seconds) must be at least",
            ),
            ({"NEST_AUTH_SESSION_MAX_LIFETIME": "99999999"}, "at most 7776000 seconds"),
        ]:
            with self.subTest(overrides=overrides):
                self.assertIn(expected, config_problems(google_env(**overrides)))

    def test_lifetimes_need_google_sign_in(self):
        message = config_problems({"NEST_AUTH_REFRESH_TTL": "3600"})
        self.assertIn("NEST_AUTH_REFRESH_TTL needs NEST_GOOGLE_CLIENT_ID", message)

    def test_redirect_url_cannot_be_a_session_route(self):
        for path in (SESSION_PATH, REFRESH_PATH, LOGOUT_PATH):
            with self.subTest(path=path):
                message = config_problems(
                    google_env(NEST_GOOGLE_REDIRECT_URL=f"https://nest.example.com{path}")
                )
                self.assertIn("a browser session route", message)

    def test_policy_rejects_lifetimes_that_do_not_nest(self):
        with self.assertRaises(ValueError):
            SessionPolicy(access_token_ttl=600, refresh_ttl=60, max_lifetime=3600)


class _StoreBase(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.url = self.migrated_database()
        self.db = Database(load_database_config({"NEST_DATABASE_URL": self.url}))
        self.db.open()
        self.addCleanup(self.db.close)
        self.identities = IdentityStore(self.db)
        self.sessions = SessionStore(self.db)

    def user(self, subject: str = "sub-1") -> uuid.UUID:
        user, _, _ = self.identities.sign_in(
            issuer=GOOGLE, subject=subject, email=f"{subject}@example.org", email_verified=True
        )
        return user.id

    def sign_in(self, user_id, *, refresh_hours=24, family_hours=24 * 7, access_ttl=900):
        """Creates a session family with an access token. Returns (session, refresh, access)."""
        now = datetime.now(UTC)
        refresh, access = f"refresh-{uuid.uuid4()}", f"access-{uuid.uuid4()}"
        session = self.identities.create_session(
            user_id,
            kind="browser",
            token_hash=hash_token(refresh),
            expires_at=now + timedelta(hours=refresh_hours),
            family_expires_at=now + timedelta(hours=family_hours),
        )
        self.sessions.issue_access_token(
            session.id, token_hash=hash_token(access), ttl_seconds=access_ttl
        )
        return session, refresh, access

    def rotate(self, refresh: str, *, refresh_ttl=86_400.0, access_ttl=900.0):
        new_refresh, new_access = f"refresh-{uuid.uuid4()}", f"access-{uuid.uuid4()}"
        rotation = self.sessions.rotate(
            hash_token(refresh),
            new_refresh_hash=hash_token(new_refresh),
            new_access_hash=hash_token(new_access),
            refresh_ttl=refresh_ttl,
            access_ttl=access_ttl,
        )
        return rotation, new_refresh, new_access

    def refused(self, refresh: str) -> str:
        with self.assertRaises(SessionRefreshError) as caught:
            self.rotate(refresh)
        return caught.exception.reason

    def authenticated(self, access: str) -> bool:
        return self.sessions.authenticate(hash_token(access)) is not None

    def sql(self, query: str, *params):
        with connect(self.url) as conn:
            cursor = conn.execute(query, params)
            return cursor.fetchall() if cursor.description else []


class SessionStoreTests(_StoreBase):
    def test_access_token_authenticates_its_session(self):
        alice = self.user()
        session, _, access = self.sign_in(alice)
        grant = self.sessions.authenticate(hash_token(access))
        assert grant is not None
        self.assertEqual((grant.session.id, grant.session.user_id), (session.id, alice))
        self.assertEqual(grant.session.family_id, session.id)
        self.assertLessEqual(grant.access_expires_at, datetime.now(UTC) + timedelta(seconds=901))
        self.assertIsNone(self.sessions.authenticate(hash_token("unknown")))
        self.assertIsNone(self.sessions.authenticate(b"short"))

    def test_rotation_replaces_both_secrets(self):
        alice = self.user()
        first, refresh, access = self.sign_in(alice)
        rotation, new_refresh, new_access = self.rotate(refresh)
        self.assertEqual(rotation.replaced.id, first.id)
        self.assertEqual(rotation.replaced.revoked_reason, "rotated")
        self.assertEqual(rotation.replaced.replaced_by_session_id, rotation.session.id)
        self.assertEqual(rotation.session.family_id, first.family_id)
        self.assertEqual(rotation.session.family_expires_at, first.family_expires_at)
        # The old access token stops working at once; the new pair works.
        self.assertFalse(self.authenticated(access))
        self.assertTrue(self.authenticated(new_access))
        self.assertIsNone(self.identities.active_session(hash_token(refresh)))
        self.assertIsNotNone(self.identities.active_session(hash_token(new_refresh)))
        # Rotating again continues the same family.
        again, _, _ = self.rotate(new_refresh)
        self.assertEqual(again.session.family_id, first.family_id)
        self.assertEqual(len(self.sessions.active_sessions(alice)), 1)

    def test_reused_refresh_secret_revokes_the_family(self):
        alice = self.user()
        _, stolen, _ = self.sign_in(alice)
        other, other_refresh, other_access = self.sign_in(alice)
        _, legitimate, legitimate_access = self.rotate(stolen)
        self.assertEqual(self.refused(stolen), "reused")
        # The thief's replay ended the legitimate session too, and stays committed.
        self.assertFalse(self.authenticated(legitimate_access))
        self.assertEqual(self.refused(legitimate), "revoked")
        reasons = self.sql(
            "SELECT revoked_reason FROM user_sessions WHERE token_hash = %s",
            hash_token(legitimate),
        )
        self.assertEqual(reasons, [("refresh_reuse",)])
        # Another sign-in of the same User is untouched.
        self.assertTrue(self.authenticated(other_access))
        self.assertEqual([s.id for s in self.sessions.active_sessions(alice)], [other.id])
        self.rotate(other_refresh)

    def test_expired_sessions_and_tokens_are_rejected(self):
        alice = self.user()
        session, refresh, access = self.sign_in(alice)
        self.sql(
            "UPDATE session_access_tokens SET created_at = now() - interval '1 hour', "
            "expires_at = now() - interval '1 second'"
        )
        self.assertFalse(self.authenticated(access))
        # An expired access token does not stop the refresh.
        _, refresh, access = self.rotate(refresh)
        self.assertTrue(self.authenticated(access))
        self.sql(
            "UPDATE user_sessions SET created_at = now() - interval '2 days', "
            "expires_at = now() - interval '1 second' WHERE revoked_at IS NULL"
        )
        self.assertFalse(self.authenticated(access))
        self.assertEqual(self.refused(refresh), "expired")
        self.assertEqual(self.refused("never-issued"), "unknown")
        self.assertEqual(session.kind, "browser")

    def test_rotation_never_extends_the_family(self):
        alice = self.user()
        session, refresh, _ = self.sign_in(alice, refresh_hours=1, family_hours=2)
        rotation, _, _ = self.rotate(refresh, refresh_ttl=86_400, access_ttl=86_400)
        self.assertEqual(rotation.session.expires_at, session.family_expires_at)
        self.assertEqual(rotation.access_expires_at, session.family_expires_at)

    def test_access_token_never_outlives_its_session(self):
        alice = self.user()
        session, _, _ = self.sign_in(alice, refresh_hours=1)
        expires = self.sessions.issue_access_token(
            session.id, token_hash=hash_token("long"), ttl_seconds=86_400
        )
        self.assertEqual(expires, session.expires_at)
        self.identities.revoke_session(session.id)
        with self.assertRaises(LookupError):
            self.sessions.issue_access_token(
                session.id, token_hash=hash_token("late"), ttl_seconds=60
            )

    def test_a_sign_in_removing_expired_tokens_does_not_deadlock_with_a_clean_up_batch(self):
        """
        A clean-up batch deletes a login's sessions, and each of them takes its
        access tokens with it, one login after another in `family_id` order. A
        sign-in removes the expired access tokens in the order of their expiry.
        Taken in these two orders, the two can wait for each other. So the
        removal of a sign-in skips a token that another transaction holds, and
        a later removal takes it.
        """
        user = self.user()
        live, _, _ = self.sign_in(user)
        # Two ended logins of the User, in the order a batch deletes them. The
        # one deleted first has an expired access token and one more, which the
        # batch takes with it. The expired token of the login deleted second is
        # the older one, so the removal of a sign-in reaches it first.
        lower, higher = uuid.UUID(int=1), uuid.UUID(int=2)
        for family in (lower, higher):
            self.sql(
                "INSERT INTO user_sessions (id, family_id, user_id, kind, token_hash, "
                "created_at, expires_at, family_expires_at) VALUES (%s, %s, %s, 'browser', "
                "decode(md5(%s) || md5('t' || %s), 'hex'), now() - interval '3 hours', "
                "now() - interval '10 minutes', now() + interval '7 days')",
                family,
                family,
                user,
                str(family),
                str(family),
            )
        for family, name, age in ((lower, "younger", 179), (higher, "older", 178)):
            self.sql(
                "INSERT INTO session_access_tokens (token_hash, session_id, created_at, "
                "expires_at) VALUES (%s, %s, now() - interval '3 hours', "
                "now() - interval '3 hours' + %s * interval '1 minute')",
                hash_token(name),
                family,
                age,
            )
        self.sql(
            "INSERT INTO session_access_tokens (token_hash, session_id, expires_at) "
            "VALUES (%s, %s, now() + interval '10 minutes')",
            hash_token("kept"),
            lower,
        )
        issued, failures = [], []

        # Plain index scans, as on a large table: they take the rows in the order
        # of the index. Each runs in the transaction of the statement it is for.
        def index_scans(cursor, now):
            cursor.execute("SET LOCAL enable_seqscan = off")
            cursor.execute("SET LOCAL enable_bitmapscan = off")

        def sign_in(conn):
            return SessionStore(self.db).issue_access_token(
                live.id,
                token_hash=hash_token(f"signed-in-{uuid.uuid4()}"),
                ttl_seconds=60,
                conn=conn,
            )

        def sign_in_while_the_batch_runs():
            try:
                with connect(self.url) as conn, conn.transaction():
                    index_scans(conn, None)
                    issued.append(sign_in(conn))
            except DatabaseError as exc:
                failures.append(exc)

        def waiting():
            """The connections of this database that wait for a lock, this one left out."""
            return self.sql(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            )

        with connect(self.url) as holding, holding.transaction():
            # Another transaction holds the second token of the login the batch
            # deletes first. The batch has taken that login's first token and
            # waits for the second until this commits.
            holding.execute(
                "SELECT token_hash FROM session_access_tokens WHERE token_hash = %s FOR UPDATE",
                (hash_token("kept"),),
            )
            batch = PinnedDatabase(
                self.db, lambda db: SessionStore(db).clean_up(), after=0, pin=index_scans
            ).start()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and waiting() != [(1,)]:
                time.sleep(0.05)
            self.assertEqual(waiting(), [(1,)])

            signing_in = threading.Thread(target=sign_in_while_the_batch_runs, daemon=True)
            signing_in.start()
            signing_in.join(timeout=30)
            self.assertFalse(signing_in.is_alive(), "the sign-in waits for the batch")
            self.assertEqual(failures, [])
            # The sign-in removed the token nobody held and skipped the one the
            # batch holds.
            self.assertEqual(len(issued), 1)
            self.assertEqual(
                self.sql(
                    "SELECT session_id FROM session_access_tokens "
                    "WHERE expires_at <= now() ORDER BY 1"
                ),
                [(lower,)],
            )

        # The batch goes on behind the sign-in: neither was aborted.
        batch.thread.join(timeout=30)
        self.assertFalse(batch.thread.is_alive())
        self.assertEqual(batch.failures + failures, [])
        self.assertEqual(
            self.sql("SELECT family_id FROM user_sessions ORDER BY 1"), [(live.family_id,)]
        )
        # The sign-in's own token and the one the sign-in issued are all that is left.
        self.assertEqual(
            self.sql("SELECT session_id FROM session_access_tokens ORDER BY 1"),
            [(live.id,), (live.id,)],
        )

        # A token the removal skipped, held by a transaction that keeps it, is
        # removed by the next removal.
        self.sql(
            "INSERT INTO session_access_tokens (token_hash, session_id, created_at, "
            "expires_at) VALUES (%s, %s, now() - interval '2 hours', now() - interval '1 hour')",
            hash_token("held"),
            live.id,
        )
        with connect(self.url) as other, other.transaction():
            other.execute(
                "SELECT token_hash FROM session_access_tokens WHERE token_hash = %s FOR UPDATE",
                (hash_token("held"),),
            )
            issued.append(sign_in(None))
            self.assertEqual(
                self.sql(
                    "SELECT count(*) FROM session_access_tokens WHERE token_hash = %s",
                    hash_token("held"),
                ),
                [(1,)],
            )
        issued.append(sign_in(None))
        self.assertEqual(len(issued), 3)
        self.assertEqual(
            self.sql(
                "SELECT count(*) FROM session_access_tokens WHERE token_hash = %s",
                hash_token("held"),
            ),
            [(0,)],
        )

    def test_logout_revokes_the_family_from_any_member(self):
        alice = self.user()
        first, refresh, _ = self.sign_in(alice)
        _, refresh, access = self.rotate(refresh)
        # The rotated (first) session's ID still names the family.
        self.assertTrue(self.identities.revoke_session(first.id, reason="logout"))
        self.assertFalse(self.authenticated(access))
        self.assertEqual(self.refused(refresh), "revoked")
        self.assertFalse(self.identities.revoke_session(first.id))
        self.assertEqual(self.sql("SELECT count(*) FROM session_access_tokens"), [(0,)])

    def test_administrative_revocation_and_disable(self):
        alice, bob = self.user("alice"), self.user("bob")
        _, alice_refresh, alice_access = self.sign_in(alice)
        _, _, alice_other = self.sign_in(alice)
        _, bob_refresh, bob_access = self.sign_in(bob)
        self.assertEqual(self.identities.revoke_user_sessions(alice), 2)
        self.assertFalse(self.authenticated(alice_access))
        self.assertFalse(self.authenticated(alice_other))
        self.assertEqual(self.refused(alice_refresh), "revoked")
        self.assertTrue(self.authenticated(bob_access))
        self.identities.set_user_status(bob, "disabled")
        self.assertFalse(self.authenticated(bob_access))
        self.assertEqual(self.refused(bob_refresh), "revoked")

    def test_disabled_user_cannot_use_an_unrevoked_session(self):
        alice = self.user()
        _, refresh, access = self.sign_in(alice)
        # Bypass set_user_status, which would also revoke: the User check alone refuses.
        self.sql("UPDATE users SET status = 'disabled', disabled_at = now() WHERE id = %s", alice)
        self.assertFalse(self.authenticated(access))
        self.assertEqual(self.refused(refresh), "user_disabled")

    def old_login(self, user_id):
        """A 30-day login made 8 days ago and refreshed once since. Returns (first
        session, its rotated refresh secret, the current refresh and access secrets)."""
        first, rotated, _ = self.sign_in(user_id, refresh_hours=24 * 22, family_hours=24 * 22)
        self.sql(
            "UPDATE user_sessions SET created_at = now() - interval '8 days' WHERE id = %s",
            first.id,
        )
        _, refresh, access = self.rotate(rotated, refresh_ttl=2_592_000)
        self.assertTrue(self.authenticated(access))
        return first, rotated, refresh, access

    def test_a_login_older_than_seven_days_ends_at_once(self):
        def replay(_user, _first, rotated):
            self.assertEqual(self.refused(rotated), "reused")

        for name, end in {
            "logout": lambda _, first, __: self.identities.revoke_session(first.id),
            "revoke_user": lambda user, *_: self.identities.revoke_user_sessions(user),
            "disable": lambda user, *_: self.identities.set_user_status(user, "disabled"),
            "delete": lambda user, *_: self.identities.delete_user(user),
            "reuse": replay,
        }.items():
            with self.subTest(end=name):
                user = self.user(name)
                first, rotated, refresh, access = self.old_login(user)
                end(user, first, rotated)
                self.assertFalse(self.authenticated(access))
                self.assertEqual(self.refused(refresh), "revoked")
                self.assertEqual(self.sessions.active_sessions(user), [])

    def test_refreshing_an_old_login_keeps_its_end(self):
        user = self.user()
        first, _, refresh, _ = self.old_login(user)
        for _ in range(3):
            rotation, refresh, _ = self.rotate(refresh, refresh_ttl=2_592_000)
            self.assertEqual(rotation.session.expires_at, first.family_expires_at)
            self.assertEqual(rotation.session.family_expires_at, first.family_expires_at)

    def test_revoked_session_cannot_be_restored(self):
        alice = self.user()
        session, _, _ = self.sign_in(alice)
        self.identities.revoke_session(session.id)
        for statement in (
            "UPDATE user_sessions SET revoked_at = NULL, revoked_reason = NULL",
            "UPDATE user_sessions SET revoked_reason = 'admin_revoked'",
            "UPDATE user_sessions SET token_hash = sha256('x')",
            "UPDATE user_sessions SET family_id = gen_random_uuid()",
        ):
            with self.subTest(statement=statement), self.assertRaises(psycopg.Error):
                self.sql(statement)

    def test_concurrent_refreshes_rotate_once(self):
        alice = self.user()
        _, refresh, _ = self.sign_in(alice)
        workers = 6
        barrier = threading.Barrier(workers)
        results: list[object] = [None] * workers

        def run(index: int):
            barrier.wait()
            try:
                results[index] = self.rotate(refresh)[0]
            except SessionRefreshError as exc:
                results[index] = exc.reason

        threads = [threading.Thread(target=run, args=(i,)) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        rotated = [r for r in results if not isinstance(r, str)]
        self.assertEqual(len(rotated), 1, results)
        self.assertEqual(sorted(r for r in results if isinstance(r, str)), ["reused"] * 5)

    def _revoke_during_rotation(self, revoke):
        """
        Runs `revoke` while a rotation of a fresh sign-in is uncommitted, commits the
        rotation, and returns (revoke's result, the new refresh, the new access).
        """
        alice = self.user()
        first, refresh, _ = self.sign_in(alice)
        result: list[object] = []
        with self.db.connection() as rotating:
            new_refresh, new_access = "raced-refresh", "raced-access"
            self.sessions.rotate(
                hash_token(refresh),
                new_refresh_hash=hash_token(new_refresh),
                new_access_hash=hash_token(new_access),
                refresh_ttl=3600,
                access_ttl=900,
                conn=rotating,
            )
            revoker = threading.Thread(target=lambda: result.append(revoke(alice, first)))
            revoker.start()
            time.sleep(0.5)
            self.assertTrue(revoker.is_alive(), "the revocation should wait for the rotation")
            rotating.commit()
        revoker.join(timeout=30)
        self.assertFalse(revoker.is_alive())
        return result[0], new_refresh, new_access

    def test_logout_during_a_refresh_revokes_the_replacement(self):
        revoked, new_refresh, new_access = self._revoke_during_rotation(
            lambda _, first: self.identities.revoke_session(first.id, reason="logout")
        )
        self.assertTrue(revoked)
        self.assertFalse(self.authenticated(new_access))
        self.assertEqual(self.refused(new_refresh), "revoked")

    def test_user_revocation_during_a_refresh_revokes_the_replacement(self):
        count, new_refresh, new_access = self._revoke_during_rotation(
            lambda alice, _: self.identities.revoke_user_sessions(alice)
        )
        self.assertEqual(count, 1)
        self.assertFalse(self.authenticated(new_access))
        self.assertEqual(self.refused(new_refresh), "revoked")

    def test_disable_during_a_refresh_revokes_the_replacement(self):
        _, new_refresh, new_access = self._revoke_during_rotation(
            lambda alice, _: self.identities.set_user_status(alice, "disabled")
        )
        self.assertFalse(self.authenticated(new_access))
        self.assertEqual(self.refused(new_refresh), "revoked")

    def test_refresh_after_a_concurrent_logout_is_refused(self):
        alice = self.user()
        first, refresh, _ = self.sign_in(alice)
        result: list[object] = []
        with self.db.connection() as revoking:
            self.identities.revoke_session(first.id, reason="logout", conn=revoking)
            refresher = threading.Thread(target=lambda: result.append(self.refused(refresh)))
            refresher.start()
            time.sleep(0.5)
            self.assertTrue(refresher.is_alive(), "the refresh should wait for the logout")
            revoking.commit()
        refresher.join(timeout=30)
        self.assertEqual(result, ["revoked"])
        self.assertEqual(self.sessions.active_sessions(alice), [])

    def test_invalid_arguments(self):
        alice = self.user()
        session, refresh, _ = self.sign_in(alice)
        with self.assertRaises(ValueError):
            self.sessions.issue_access_token(session.id, token_hash=b"x", ttl_seconds=60)
        with self.assertRaises(ValueError):
            self.sessions.issue_access_token(session.id, token_hash=hash_token("a"), ttl_seconds=0)
        with self.assertRaises(ValueError):
            self.sessions.rotate(
                hash_token(refresh),
                new_refresh_hash=b"x",
                new_access_hash=hash_token("a"),
                refresh_ttl=60,
                access_ttl=60,
            )
        now = datetime.now(UTC)
        with self.assertRaises(ValueError):
            self.identities.create_session(
                alice,
                kind="browser",
                token_hash=hash_token("b"),
                expires_at=now + timedelta(hours=2),
                family_expires_at=now + timedelta(hours=1),
            )
        with self.assertRaises(DatabaseError):
            self.identities.revoke_session(session.id, reason="Not A Reason")


class SessionCleanUpConfigTests(unittest.TestCase):
    """`NEST_AUTH_SESSION_CLEANUP_INTERVAL`: off by default, validated at startup."""

    SETTING = "NEST_AUTH_SESSION_CLEANUP_INTERVAL"

    def loaded(self, value):
        env = {**google_env(), self.SETTING: value} if value is not None else google_env()
        return load_controller_config(env).session_cleanup_interval

    def test_off_by_default(self):
        self.assertIsNone(self.loaded(None))
        # The compose files pass an unset setting as an empty string.
        self.assertIsNone(self.loaded(""))
        self.assertIsNone(self.loaded("   "))

    def test_valid_intervals(self):
        for value, expected in (
            ("60", 60.0),
            (" 600 ", 600.0),
            ("86400", 86_400.0),
            ("2592000", 2_592_000.0),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.loaded(value), expected)

    def test_invalid_intervals_are_refused_at_startup(self):
        for value in ("0", "-1", "59", "59.9", "2592001", "soon", "1e400", "inf", "nan"):
            with self.subTest(value=value):
                self.assertIn(self.SETTING, config_problems(google_env(**{self.SETTING: value})))
        self.assertIn(
            f"{self.SETTING} must be a number of seconds from 60 to 2592000, got '59'",
            config_problems(google_env(**{self.SETTING: "59"})),
        )
        self.assertIn(
            "must be a positive number of seconds, got 'soon'",
            config_problems(google_env(**{self.SETTING: "soon"})),
        )

    def test_the_controller_builds_the_cleaner_only_when_the_interval_is_set(self):
        database = mock.Mock(spec=Database)
        self.assertIsNone(build_session_cleaner(load_controller_config(google_env()), database))
        config = load_controller_config(google_env(**{self.SETTING: "600"}))
        self.assertEqual(config.summary()["session_cleanup_interval"], 600.0)
        cleaner = build_session_cleaner(config, database)
        assert cleaner is not None
        self.assertEqual((cleaner.interval, cleaner.batches), (600.0, BATCHES_PER_PASS))
        self.assertIs(cleaner.database, database)
        self.assertFalse(cleaner._thread.is_alive())  # built; main() starts it

    def test_the_interval_needs_the_database(self):
        env = {self.SETTING: "600"}
        self.assertIn(f"{self.SETTING} needs NEST_DATABASE_URL", config_problems(env))
        env["NEST_DATABASE_URL"] = "postgresql://nest@db.example.internal:5432/nest"
        self.assertEqual(load_controller_config(env).session_cleanup_interval, 600.0)

    def test_configuration_file_interval(self):
        for auth, environ, expected in (
            ("session_cleanup_interval = 600", {}, 600.0),
            # The environment wins over the file.
            ("session_cleanup_interval = 600", {self.SETTING: "900"}, 900.0),
            ("", {}, None),
        ):
            with self.subTest(auth=auth, environ=environ):
                resolution = config_file.resolve(
                    {**google_env(), **environ, "NEST_CONFIG_TOML": f"[auth]\n{auth}\n"}
                )
                loaded = load_controller_config(resolution.environ).session_cleanup_interval
                self.assertEqual(loaded, expected)
        for auth in ("session_cleanup_interval = 0", "session_cleanup_interval = 'hour'"):
            with self.subTest(auth=auth), self.assertRaises(ConfigError) as caught:
                resolution = config_file.resolve(
                    {**google_env(), "NEST_CONFIG_TOML": f"[auth]\n{auth}\n"}
                )
                load_controller_config(resolution.environ)
            self.assertIn("session_cleanup_interval", str(caught.exception).lower())


# A statement that locks a row of one of the three tables of a sign-in, or writes
# to one of them.
LOCKING_STATEMENT = re.compile(
    r"\bFOR (?:UPDATE|SHARE)\b"
    r"|^\s*(?:INSERT INTO|UPDATE|DELETE FROM) (?:users|user_sessions|cli_login_requests)\b"
)


class PausingDatabase(Database):
    """
    A [`db.Database`] for one store method, run in a thread: its connection lets
    the method take its locks, and pauses it after the lock number `after`, until
    [`PausingDatabase.go`] is set. So a test can start something else while the
    method holds exactly those locks and nothing more.

    [`SessionCleanUpTests.paused`] starts one for a store method.
    """

    def __init__(
        self,
        database: Database,
        work: Callable[[Database], object] | None,
        *,
        after: int,
        pin: Callable[[PausingCursor, datetime], None] | None = None,
    ):
        # No Database of its own: every attribute but the connection comes from
        # `database` (see __getattr__).
        self.database = database
        self.work = work
        self.after = after
        self.locks = 0
        self.pin = pin
        self.pinned = False
        self.paused = threading.Event()
        self.go = threading.Event()
        self.failures: list[BaseException] = []
        self.results: list[object] = []
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __getattr__(self, name):
        return getattr(self.database, name)

    def start(self) -> PausingDatabase:
        self.thread.start()
        return self

    def _run(self):
        try:
            if self.work is not None:
                self.results.append(self.work(self))
        except Exception as exc:  # noqa: BLE001 - the test reads it
            self.failures.append(exc)

    @contextmanager
    def connection(self) -> Generator[PausingConnection]:
        with self.database.connection() as owned:
            yield PausingConnection(owned, self)


class PausingConnection:
    def __init__(self, connection: psycopg.Connection, owner: PausingDatabase):
        self._connection = connection
        self._owner = owner

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def cursor(self, *args, **kwargs):
        return PausingCursor(self._connection.cursor(*args, **kwargs), self._owner, self)


class PausingCursor:
    def __init__(
        self, cursor: psycopg.Cursor, owner: PausingDatabase, connection: PausingConnection
    ):
        self._cursor = cursor
        self._owner = owner
        self._connection = connection

    # Dunder names are looked up on the class, so they cannot come from
    # __getattr__.
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return self._cursor.__exit__(*exc_info)

    def __getattr__(self, name):
        return getattr(self._cursor, name)

    @property
    def connection(self):
        return self._connection

    def execute(self, query, *args, **kwargs):
        self._cursor.execute(query, *args, **kwargs)
        if isinstance(query, str) and LOCKING_STATEMENT.search(query):
            self._owner.locks += 1
            if self._owner.locks == self._owner.after:
                self._owner.paused.set()
                self._owner.go.wait(60)
        return self


class PinnedCursor(PausingCursor):
    def execute(self, query, *args, **kwargs):
        if self._owner.pin is not None and not self._owner.pinned:
            # The first statement of the transaction reads its own time, which
            # then holds for the whole transaction; the pin runs in it.
            # A cursor of its own, with plain rows.
            with self._cursor.connection.cursor() as time:
                now = time.execute("SELECT now()").fetchone()
            assert now is not None
            self._owner.pinned = True
            self._owner.pin(self, now[0])
        return super().execute(query, *args, **kwargs)


class PinnedConnection(PausingConnection):
    def cursor(self, *args, **kwargs):
        return PinnedCursor(self._connection.cursor(*args, **kwargs), self._owner, self)


class PinnedDatabase(PausingDatabase):
    """
    A database for one clean-up batch whose time is pinned: the first statement
    of the batch's transaction reads `now()`, and `pin(cursor, now)` runs in
    that transaction before it, so a test can set rows to exactly that time.
    """

    @contextmanager
    def connection(self) -> Generator[PinnedConnection]:
        with self.database.connection() as owned:
            yield PinnedConnection(owned, self)


class ReportingDatabase(Database):
    """A [`db.Database`] whose connections report their backend pid to `state`."""

    def __init__(self, database: Database, state: dict[str, int]):
        self.database = database
        self.state = state

    def __getattr__(self, name):
        return getattr(self.database, name)

    @contextmanager
    def connection(self) -> Generator[psycopg.Connection]:
        with self.database.connection() as connection:
            self.state["pid"] = connection.info.backend_pid
            yield connection


class SessionCleanUpTests(_StoreBase):
    """The sessions of ended logins are deleted whole; a live login keeps them all (#508)."""

    def login(self, user, refreshes=3):
        """
        A login refreshed `refreshes` times: (every session, oldest first; the
        refresh secret of each; the access token of the current one).
        """
        sessions, secrets = [], []
        session, refresh, access = self.sign_in(user)
        sessions.append(session)
        secrets.append(refresh)
        for _ in range(refreshes):
            rotation, refresh, access = self.rotate(refresh)
            sessions.append(rotation.session)
            secrets.append(refresh)
        return sessions, secrets, access

    def family(self, family_id):
        """The IDs of the sessions a login still has, in any order."""
        rows = self.sql("SELECT id FROM user_sessions WHERE family_id = %s", family_id)
        return {row[0] for row in rows}

    def expire(self, family_id):
        """Puts every session of the login past its expiry, none of them revoked:
        a login made two minutes ago whose sessions lasted one minute."""
        self.sql(
            "UPDATE user_sessions SET created_at = now() - interval '2 minutes', "
            "expires_at = now() - interval '1 minute', "
            "family_expires_at = now() - interval '1 minute' WHERE family_id = %s",
            family_id,
        )

    def tokens(self, sessions):
        [[count]] = self.sql(
            "SELECT count(*) FROM session_access_tokens WHERE session_id = ANY(%s)",
            [session.id for session in sessions],
        )
        return count

    def stored_last_active(self, user):
        [[at]] = self.sql("SELECT last_active_at FROM user_last_active WHERE user_id = %s", user)
        return at

    def wait_for(self, condition, seconds=30.0):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.05)
        return condition()

    def lock_waiters(self, *words):
        """The statements of this database's connections that wait for a lock now
        and contain every one of `words`."""
        return [
            query
            for query in (
                row[0]
                for row in self.sql(
                    "SELECT query FROM pg_stat_activity WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
                )
            )
            if all(word in query for word in words)
        ]

    def in_thread(self, work):
        """`work()` in a thread; (the thread, its results, its failures)."""
        results, failures = [], []

        def run():
            try:
                results.append(work())
            except Exception as exc:  # noqa: BLE001 - the test reads it
                failures.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, results, failures

    def paused(self, work, *, after):
        """`work(database)` in a thread, paused after its lock number `after`."""
        return PausingDatabase(self.db, work, after=after).start()

    def redeem(self, db, device_code="device-code"):
        return CLILoginStore(db).redeem(
            hash_token(device_code),
            refresh_hash=hash_token("cli-refresh"),
            access_hash=hash_token("cli-access"),
            poll_interval=0,
            refresh_ttl=3600,
            access_ttl=600,
            max_lifetime=3600,
        )

    def approved_request(self, user, session, device_code="device-code"):
        """A CLI sign-in request approved in `session`, and that login ended."""
        logins = CLILoginStore(self.db)
        request = logins.create(
            device_code_hash=hash_token(device_code),
            user_code_hash=hash_token(device_code.upper()),
            scope="jobs:run",
            client_name="test",
            ttl_seconds=600,
            max_pending=10,
        )
        logins.decide(request.id, approve=True, user_id=user, session_id=session.id)
        # The login that decided has ended; its request stays approved until it expires.
        self.identities.revoke_session(session.id)
        return request

    def check_batch_waits_for_the_user(self, change, status):
        user = self.user()
        sessions, _, _ = self.login(user, refreshes=1)
        # An ended login of the User, and a live one the change ends as well.
        self.identities.revoke_session(sessions[0].id)
        [live], _, _ = self.login(user, refreshes=0)
        revoking = self.paused(lambda db: change(IdentityStore(db), user), after=1)
        self.assertTrue(revoking.paused.wait(30))
        batch, results, failures = self.in_thread(self.sessions.clean_up)
        # The batch holds the ended login's lock only, and waits for the User.
        self.assertTrue(self.wait_for(lambda: self.lock_waiters("FROM users", "FOR SHARE")))
        self.assertEqual(len(self.family(sessions[0].family_id)), 2)
        revoking.go.set()
        revoking.thread.join(timeout=30)
        batch.join(timeout=30)
        self.assertFalse(revoking.thread.is_alive() or batch.is_alive())
        # The revocation is never the transaction aborted: neither was.
        self.assertEqual(revoking.failures + failures, [])
        self.assertEqual(results, [CleanUp(deleted=2, logins=2, after=None)])
        self.assertEqual(self.family(sessions[0].family_id), set())
        # The live login was not a candidate of that batch; the next deletes it.
        self.assertEqual(self.family(live.family_id), {live.id})
        self.assertEqual(self.sessions.clean_up(), CleanUp(deleted=1, logins=1, after=None))
        self.assertEqual(self.sql("SELECT status FROM users WHERE id = %s", user), [(status,)])

    def test_a_batch_waits_for_a_user_being_signed_out_everywhere(self):
        """A sign-out everywhere holds the User FOR UPDATE, then updates the
        sessions. A batch that deletes a login of that User takes the User FOR
        SHARE first, so it waits for the change."""
        self.check_batch_waits_for_the_user(
            lambda identities, user: identities.revoke_user_sessions(user), "active"
        )

    def test_a_batch_waits_for_a_user_being_disabled(self):
        self.check_batch_waits_for_the_user(
            lambda identities, user: identities.set_user_status(user, "disabled"), "disabled"
        )

    def test_a_batch_waits_for_a_user_being_deleted(self):
        self.check_batch_waits_for_the_user(
            lambda identities, user: identities.delete_user(user), "deleted"
        )

    def test_a_revocation_and_a_cli_sign_in_wait_for_a_batch_that_holds_its_locks(self):
        """The other order: the batch holds its locks until it commits. A sign-out
        everywhere and a redeem that arrive then wait for it and go on."""
        for name, device_code, arriving, words in (
            (
                "sign_out_everywhere",
                "device-one",
                lambda db, user: IdentityStore(db).revoke_user_sessions(user),
                ("FROM users", "FOR UPDATE"),
            ),
            (
                "redeem",
                "device-two",
                lambda db, user: self.redeem(db, "device-two"),
                ("FROM cli_login_requests", "FOR UPDATE"),
            ),
        ):
            with self.subTest(arriving=name):
                user = self.user(name)
                [browser], _, _ = self.login(user, refreshes=0)
                self.approved_request(user, browser, device_code)
                # The batch holds the User, the request row and the sessions it deleted.
                batch = self.paused(lambda db: SessionStore(db).clean_up(), after=3)
                self.assertTrue(batch.paused.wait(30))
                thread, results, failures = self.in_thread(
                    lambda arriving=arriving, user=user: arriving(self.db, user)
                )
                self.assertTrue(self.wait_for(lambda words=words: self.lock_waiters(*words)))
                self.assertEqual(results, [])
                batch.go.set()
                thread.join(timeout=30)
                batch.thread.join(timeout=30)
                self.assertFalse(thread.is_alive() or batch.thread.is_alive())
                self.assertEqual(failures + batch.failures, [])
                self.assertEqual(len(results), 1)
                self.assertEqual(self.family(browser.family_id), set())
                # The sign-out everywhere finds nothing left to revoke; the redeem
                # issues its session, and the request names that one alone.
                self.assertEqual(
                    self.sql(
                        "SELECT status, decided_by_session_id, session_id FROM cli_login_requests "
                        "WHERE device_code_hash = %s",
                        hash_token(device_code),
                    ),
                    [("consumed", None, results[0].session.id)]
                    if name == "redeem"
                    else [("approved", None, None)],
                )
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(1,)])

    def test_a_batch_waits_for_a_cli_sign_in_redeem_that_holds_its_request(self):
        """
        A redeem holds its request row, then goes on to its tokens. The batch
        locks the requests that name a session before it deletes, so it waits for
        the redeem instead of holding the tokens the redeem deletes.
        """
        user = self.user()
        [browser], _, _ = self.login(user, refreshes=0)
        self.approved_request(user, browser)
        signing_in = self.paused(lambda db: self.redeem(db), after=1)
        self.assertTrue(signing_in.paused.wait(30))
        batch, results, failures = self.in_thread(self.sessions.clean_up)
        # The batch waits for the request row the redeem holds.
        self.assertTrue(
            self.wait_for(lambda: self.lock_waiters("FROM cli_login_requests", "FOR UPDATE"))
        )
        signing_in.go.set()
        signing_in.thread.join(timeout=30)
        batch.join(timeout=30)
        self.assertFalse(signing_in.thread.is_alive() or batch.is_alive())
        self.assertEqual(signing_in.failures + failures, [])
        # Neither was aborted: the redeem issued its session, the batch deleted
        # the ended login and cleared the request's reference to it.
        [poll] = signing_in.results
        self.assertEqual(poll.outcome, "issued")
        assert poll.session is not None
        self.assertEqual(results, [CleanUp(deleted=1, logins=1, after=None)])
        self.assertEqual(self.family(browser.family_id), set())
        self.assertEqual(self.family(poll.session.family_id), {poll.session.id})
        self.assertEqual(
            self.sql(
                "SELECT status, user_id, decided_by_session_id, session_id FROM cli_login_requests"
            ),
            [("consumed", user, None, poll.session.id)],
        )

    def test_a_login_that_can_still_be_refreshed_is_not_locked_by_a_batch(self):
        """Only the logins that look ended are locked: a refresh in progress, which
        holds its login's lock, does not make a batch wait."""
        user = self.user()
        sessions, secrets, _ = self.login(user, refreshes=1)
        with self.db.connection() as refreshing:
            # A refresh of the login, uncommitted: it holds the login's lock.
            self.sessions.rotate(
                hash_token(secrets[-1]),
                new_refresh_hash=hash_token("refresh-in-progress"),
                new_access_hash=hash_token("access-in-progress"),
                refresh_ttl=3600,
                access_ttl=900,
                conn=refreshing,
            )
            batch, results, failures = self.in_thread(self.sessions.clean_up)
            batch.join(timeout=30)
            self.assertFalse(batch.is_alive(), "the batch waited for a live login")
            self.assertEqual(results, [CleanUp(deleted=0, logins=1, after=None)])
            self.assertEqual(failures, [])
            refreshing.commit()
        self.assertEqual(len(self.family(sessions[0].family_id)), 3)

    def test_a_login_that_can_be_refreshed_again_after_the_choice_is_not_deleted(self):
        """A candidate is checked again under its lock, with new statements."""
        user = self.user()
        [session], _, _ = self.login(user, refreshes=0)
        self.identities.revoke_session(session.id)

        def session_appears_before_the_lock(cursor, family_id):
            # Between the choice, read without locks, and the lock: a statement
            # that commits a session which can still be refreshed.
            self.sql(
                "INSERT INTO user_sessions (user_id, family_id, kind, token_hash, expires_at, "
                "family_expires_at) VALUES (%s, %s, 'browser', sha256('later'), "
                "now() + interval '1 day', now() + interval '1 day')",
                user,
                family_id,
            )
            lock_session_family(cursor, family_id)

        with mock.patch("nest.db.sessions.lock_session_family", session_appears_before_the_lock):
            result = self.sessions.clean_up()
        self.assertEqual(result, CleanUp(deleted=0, logins=1, after=None))
        self.assertEqual(len(self.family(session.family_id)), 2)

    def test_a_login_that_expires_in_a_few_seconds_keeps_every_row_and_can_be_refreshed(self):
        user = self.user()
        sessions, secrets, _ = self.login(user, refreshes=2)
        self.sql(
            "UPDATE user_sessions SET expires_at = now() + interval '20 seconds' WHERE id = %s",
            sessions[-1].id,
        )
        # Not ended, so neither locked nor deleted.
        with mock.patch("nest.db.sessions.lock_session_family") as lock:
            self.assertEqual(self.sessions.clean_up(), CleanUp(deleted=0, logins=1, after=None))
        lock.assert_not_called()
        self.assertEqual(self.family(sessions[0].family_id), {s.id for s in sessions})
        # The login can still be refreshed.
        _, _, refreshed = self.rotate(secrets[-1])
        self.assertEqual(self.authenticated(refreshed), True)

    def test_a_login_that_expired_a_moment_ago_is_deleted(self):
        user = self.user()
        sessions, _, _ = self.login(user, refreshes=2)
        self.sql(
            "UPDATE user_sessions SET created_at = now() - interval '2 minutes', "
            "expires_at = now() - interval '1 second' WHERE id = %s",
            sessions[-1].id,
        )
        self.assertEqual(self.sessions.clean_up(), CleanUp(deleted=3, logins=1, after=None))
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(0,)])

    def test_a_session_that_expires_exactly_at_the_time_of_the_batch_counts_as_ended(self):
        """`expires_at` equal to the `now()` of the batch's own transaction: ended."""
        user = self.user()
        [exact], _, _ = self.login(user, refreshes=0)
        [later], _, _ = self.login(user, refreshes=0)

        def pin(cursor, now):
            # Two logins end at the time of the batch, one of them a microsecond later.
            cursor.execute(
                "UPDATE user_sessions SET expires_at = %s WHERE id = %s", (now, exact.id)
            )
            cursor.execute(
                "UPDATE user_sessions SET expires_at = %s + interval '1 microsecond' WHERE id = %s",
                (now, later.id),
            )

        result = SessionStore(PinnedDatabase(self.db, None, after=0, pin=pin)).clean_up()
        self.assertEqual(result, CleanUp(deleted=1, logins=2, after=None))
        self.assertEqual(self.family(exact.family_id), set())
        self.assertEqual(self.family(later.family_id), {later.id})

    def test_a_cut_batch_at_the_end_of_the_table_goes_on_behind_the_login_it_took(self):
        """The logins a cut batch left are the next a call examines."""
        user = self.user()
        for number in range(1, 5):
            ended = number > 2
            self.sql(
                "INSERT INTO user_sessions (id, family_id, user_id, kind, token_hash, expires_at, "
                "family_expires_at, revoked_at, revoked_reason) VALUES (%s, %s, %s, 'browser', "
                "decode(md5(%s) || md5(%s), 'hex'), now() + interval '1 day', "
                "now() + interval '7 days', %s, %s)",
                uuid.UUID(int=number),
                uuid.UUID(int=number),
                user,
                f"login-{number}",
                f"login-{number}",
                datetime.now(UTC) - timedelta(minutes=1) if ended else None,
                "logout" if ended else None,
            )
        # One session a batch: the third login fills it and the fourth is cut,
        # at the end of the table.
        self.assertEqual(
            self.sessions.clean_up(batch=1),
            CleanUp(deleted=1, logins=4, after=uuid.UUID(int=3), pending=True),
        )
        # The next call goes on behind the third: it examines the fourth alone.
        self.assertEqual(
            self.sessions.clean_up(after=uuid.UUID(int=3), batch=1),
            CleanUp(deleted=1, logins=1, after=None),
        )
        self.assertEqual(
            self.sql("SELECT family_id FROM user_sessions ORDER BY 1"),
            [(uuid.UUID(int=1),), (uuid.UUID(int=2),)],
        )

    def test_last_active_does_not_move_back_when_the_refresh_started_first_commits_last(self):
        """
        Two connections, two refreshes of one User. A session write of a User
        waits for another one that is not committed, so the one that commits
        last always sees the other's time: the transaction that started first,
        whose time is the earlier one, commits last here.
        """
        user = self.user()
        _, earlier_secrets, _ = self.login(user, refreshes=0)
        _, later_secrets, _ = self.login(user, refreshes=0)

        def earlier(db):
            return SessionStore(db).rotate(
                hash_token(earlier_secrets[-1]),
                new_refresh_hash=hash_token("earlier-refresh"),
                new_access_hash=hash_token("earlier-access"),
                refresh_ttl=3600,
                access_ttl=900,
            )

        # The first refresh has its transaction's time and holds the User.
        first = self.paused(earlier, after=1)
        self.assertTrue(first.paused.wait(30))
        later = self.sessions.rotate(
            hash_token(later_secrets[-1]),
            new_refresh_hash=hash_token("later-refresh"),
            new_access_hash=hash_token("later-access"),
            refresh_ttl=3600,
            access_ttl=900,
        )
        self.assertEqual(self.stored_last_active(user), later.replaced.last_used_at)
        # The first refresh goes on from its earlier time and commits after the second.
        first.go.set()
        first.thread.join(timeout=30)
        self.assertFalse(first.thread.is_alive())
        self.assertEqual(first.failures, [])
        [rotation] = first.results
        self.assertLess(rotation.replaced.last_used_at, later.replaced.last_used_at)
        # The stored time did not move back.
        self.assertEqual(self.stored_last_active(user), later.replaced.last_used_at)
        self.assertEqual(self.identities.last_active([user])[user], later.replaced.last_used_at)

    def test_the_cleaner_thread_survives_an_error_that_is_not_a_database_error(self):
        [session], _, _ = self.login(self.user(), refreshes=0)
        self.identities.revoke_session(session.id)
        cleaner = SessionCleaner(self.db, interval=0.05)
        self.addCleanup(cleaner.stop)
        with (
            mock.patch.object(
                SessionStore, "clean_up", side_effect=RuntimeError("stopped")
            ) as batch,
            self.assertLogs("nest.session_cleanup", level="ERROR") as logs,
        ):
            cleaner.start()
            self.assertTrue(self.wait_for(lambda: batch.call_count >= 2))
        self.assertTrue(any("Session clean-up pass failed" in line for line in logs.output))
        self.assertTrue(cleaner._thread.is_alive())
        # The thread went on: a later pass cleans the login.
        self.assertTrue(self.wait_for(lambda: not self.family(session.family_id)))
        cleaner.stop()
        cleaner._thread.join(timeout=30)
        self.assertFalse(cleaner._thread.is_alive())

    def test_an_ended_login_is_deleted_whole_and_other_logins_keep_their_sessions(self):
        alice = self.user("alice")
        ended, ended_secrets, _ = self.login(alice)
        other_login, _, other_access = self.login(alice, refreshes=1)
        bob = self.user("bob")
        bob_sessions, _, bob_access = self.login(bob)
        # Expired, not signed out: the current session still has its access token.
        self.expire(ended[0].family_id)
        self.assertEqual(self.tokens(ended), 1)

        result = self.sessions.clean_up()

        self.assertEqual(result, CleanUp(deleted=4, logins=3, after=None))
        self.assertEqual(self.family(ended[0].family_id), set())
        self.assertEqual(self.tokens(ended), 0)
        # Another login of the same User, and another User's, are untouched.
        self.assertEqual(self.family(other_login[0].family_id), {s.id for s in other_login})
        self.assertEqual(self.family(bob_sessions[0].family_id), {s.id for s in bob_sessions})
        self.assertEqual(self.tokens(bob_sessions), 1)
        self.assertTrue(self.authenticated(other_access))
        self.assertTrue(self.authenticated(bob_access))
        # A deleted login can neither be refreshed nor signed out.
        self.assertEqual(self.refused(ended_secrets[-1]), "unknown")
        self.assertFalse(self.identities.revoke_session(ended[0].id))
        self.assertEqual(self.sessions.clean_up(), CleanUp(deleted=0, logins=2, after=None))

    def test_every_way_a_login_ends_lets_it_be_deleted(self):
        def reuse(sessions, secrets):
            self.rotate(secrets[-1])
            self.assertEqual(self.refused(secrets[-2]), "reused")

        for name, end, rows in (
            ("sign_out", lambda s, k: self.identities.revoke_session(s[0].id), 4),
            (
                "sign_out_everywhere",
                lambda s, k: self.identities.revoke_user_sessions(s[0].user_id),
                4,
            ),
            ("disable", lambda s, k: self.identities.set_user_status(s[0].user_id, "disabled"), 4),
            ("delete", lambda s, k: self.identities.delete_user(s[0].user_id), 4),
            ("reused_secret", reuse, 5),
            ("expired", lambda s, k: self.expire(s[0].family_id), 4),
        ):
            with self.subTest(end=name):
                alice = self.user(name)
                sessions, secrets, access = self.login(alice)
                [[was]] = self.sql(
                    "SELECT max(GREATEST(created_at, last_used_at)) FROM user_sessions "
                    "WHERE user_id = %s",
                    alice,
                )
                end(sessions, secrets)
                seen = self.identities.last_active([alice])
                if name != "reused_secret":  # the replayed secret rotates the login first
                    self.assertEqual(seen[alice], was)
                self.assertGreaterEqual(seen[alice], was)

                self.assertEqual(self.sessions.clean_up().deleted, rows)

                self.assertEqual(self.family(sessions[0].family_id), set())
                self.assertEqual(self.tokens(sessions), 0)
                self.assertFalse(self.authenticated(access))
                self.assertEqual(self.refused(secrets[-1]), "unknown")
                # "Last active" does not change when the sessions are deleted.
                self.assertEqual(self.identities.last_active([alice]), seen)
                self.assertEqual(self.stored_last_active(alice), seen[alice])

        # A login that none of these ended keeps its sessions and its reuse detection.
        alice = self.user("still_signed_in")
        sessions, secrets, access = self.login(alice)
        self.assertEqual(self.sessions.clean_up().deleted, 0)
        self.assertEqual(self.family(sessions[0].family_id), {s.id for s in sessions})
        self.assertTrue(self.authenticated(access))
        self.assertEqual(self.refused(secrets[-2]), "reused")

    def test_a_live_login_keeps_its_whole_history(self):
        alice = self.user()
        sessions, secrets, access = self.login(alice, refreshes=12)
        family = sessions[0].family_id
        # Twelve of the thirteen sessions expired long ago; only the last can be refreshed.
        self.sql(
            "UPDATE user_sessions SET created_at = now() - interval '2 days', "
            "expires_at = now() - interval '1 day' "
            "WHERE family_id = %s AND id <> %s",
            family,
            sessions[-1].id,
        )
        # However long its history, a live login is kept: nothing of it is read.
        result = self.sessions.clean_up(batch=5)
        self.assertEqual(result, CleanUp(deleted=0, logins=1, after=None))
        self.assertEqual(self.family(family), {s.id for s in sessions})
        self.assertTrue(self.authenticated(access))
        # A refresh secret that was rotated away is still recognised as reused.
        self.assertEqual(self.refused(secrets[0]), "reused")
        self.assertFalse(self.authenticated(access))
        # The login has ended now, so its whole history goes: one login alone may
        # hold more sessions than a batch deletes.
        self.assertEqual(self.sessions.clean_up(batch=5), CleanUp(deleted=13, logins=1, after=None))
        self.assertEqual(self.family(family), set())
        self.assertEqual(self.refused(secrets[-1]), "unknown")

    def test_an_expired_session_ends_its_login_like_a_revoked_one(self):
        alice = self.user()
        sessions, secrets, _ = self.login(alice, refreshes=1)
        self.assertEqual(self.sessions.clean_up().deleted, 0)
        self.expire(sessions[0].family_id)
        self.assertEqual(self.refused(secrets[-1]), "expired")
        self.assertEqual(self.sessions.clean_up().deleted, 2)
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(0,)])

    def test_clean_up_walks_the_logins_in_order_and_starts_over_at_the_end(self):
        ended = []
        for name in ("a", "b", "c", "d", "e"):
            [session], _, _ = self.login(self.user(name), refreshes=0)
            self.identities.revoke_session(session.id)
            ended.append(session.family_id)
        [live], _, _ = self.login(self.user("live"), refreshes=0)

        # Two logins a call: each login is examined once, then the cursor starts over.
        after, seen = None, []
        for _ in range(7):
            result = self.sessions.clean_up(after=after, logins=2)
            after = result.after
            seen.append(result.logins)
            if after is None:
                break
        self.assertEqual(seen, [2, 2, 2, 0])
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(1,)])
        self.assertEqual(self.family(live.family_id), {live.id})

    def test_a_batch_deletes_whole_logins_until_it_is_full(self):
        many, _, _ = self.login(self.user("many"), refreshes=9)
        [few], _, _ = self.login(self.user("few"), refreshes=0)
        [live], _, _ = self.login(self.user("live"), refreshes=0)
        self.identities.revoke_user_sessions(many[0].user_id)
        self.identities.revoke_user_sessions(few.user_id)
        [[first_ended]] = self.sql(
            "SELECT family_id FROM user_sessions WHERE family_id <> %s ORDER BY 1 LIMIT 1",
            live.family_id,
        )

        # Ended logins are deleted in order until the batch has its fill; a login
        # is never split, so the batch may be passed. This batch looked at every
        # login there is, so the one it left is reported, and the next call goes on
        # behind the login the batch took: it examines the two that are left.
        result = self.sessions.clean_up(batch=1)
        size = 10 if first_ended == many[0].family_id else 1
        self.assertEqual(result, CleanUp(deleted=size, logins=3, after=first_ended, pending=True))
        self.assertEqual(self.family(live.family_id), {live.id})
        self.assertEqual(self.sessions.clean_up(), CleanUp(deleted=11 - size, logins=2, after=None))
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(1,)])
        self.assertEqual(self.family(live.family_id), {live.id})

    def test_a_login_left_by_a_batch_at_the_end_of_the_table_is_a_backlog(self):
        many, _, _ = self.login(self.user("many"), refreshes=9)
        [few], _, _ = self.login(self.user("few"), refreshes=0)
        self.identities.revoke_user_sessions(many[0].user_id)
        self.identities.revoke_user_sessions(few.user_id)

        class OneSessionBatches(SessionStore):
            """The store with batches of one session, however many a login has."""

            def clean_up(self, **kwargs):
                return super().clean_up(batch=1, **kwargs)

        cleaner = SessionCleaner(self.db, interval=60, batches=1)
        cleaner.sessions = OneSessionBatches(self.db)
        # The only batch reaches the last login and leaves one ended login behind.
        deleted, more = cleaner.run_once()
        self.assertIn(deleted, (1, 10))
        self.assertTrue(more)
        # So the next pass follows at once and deletes it, behind the taken login.
        deleted, more = cleaner.run_once()
        self.assertIn(deleted, (1, 10))
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(0,)])
        self.assertFalse(more)

    def test_invalid_batch_arguments_delete_nothing(self):
        [session], _, _ = self.login(self.user(), refreshes=0)
        self.identities.revoke_session(session.id)
        for batch, logins in ((0, 128), (1000, 0), (-1, -1)):
            with self.subTest(batch=batch, logins=logins), self.assertRaises(ValueError):
                self.sessions.clean_up(batch=batch, logins=logins)
        self.assertEqual(self.family(session.family_id), {session.id})

    def test_audit_entries_and_cli_sign_in_records_outlive_their_sessions(self):
        alice = self.user()
        browser, _, _ = self.sign_in(alice)
        logins = CLILoginStore(self.db)
        request = logins.create(
            device_code_hash=hash_token("device-code"),
            user_code_hash=hash_token("BCDFGHJK"),
            scope="jobs:run",
            client_name="test",
            ttl_seconds=600,
            max_pending=10,
        )
        logins.decide(request.id, approve=True, user_id=alice, session_id=browser.id)
        poll = logins.redeem(
            hash_token("device-code"),
            refresh_hash=hash_token("cli-refresh"),
            access_hash=hash_token("cli-access"),
            poll_interval=0,
            refresh_ttl=3600,
            access_ttl=600,
            max_lifetime=3600,
        )
        self.assertEqual(poll.outcome, "issued")
        assert poll.session is not None
        self.identities.revoke_user_sessions(alice)
        columns = (
            "id, event, outcome, actor_user_id, session_id, target_user_id, resource_id, reason"
        )
        audit = self.sql(f"SELECT {columns} FROM security_audit_events ORDER BY id")
        named = {row[4] for row in audit if row[4] is not None}
        self.assertGreaterEqual(len(audit), 5)
        # sign-in, both sessions' creation and revocation, and the CLI sign-in decision.
        self.assertLessEqual(
            {"session.created", "session.revoked", "cli_login.approved"}, {row[1] for row in audit}
        )
        self.assertEqual(named, {browser.id, poll.session.id})

        self.assertEqual(self.sessions.clean_up().deleted, 2)

        # Every entry stays, with the session IDs it recorded.
        self.assertEqual(
            self.sql(f"SELECT {columns} FROM security_audit_events ORDER BY id"), audit
        )
        # The sign-in record stays; its two references to sessions are cleared.
        self.assertEqual(
            self.sql(
                "SELECT status, user_id, decided_by_session_id, session_id FROM cli_login_requests"
            ),
            [("consumed", alice, None, None)],
        )

    def test_last_active_does_not_depend_on_the_session_rows(self):
        alice, bob, never = (self.user(name) for name in ("alice", "bob", "never"))
        older, _, _ = self.login(alice, refreshes=1)
        newer, _, _ = self.login(bob, refreshes=0)
        self.identities.revoke_session(older[0].id)
        seen = self.identities.last_active([alice, bob, never])
        self.assertEqual(set(seen), {alice, bob, never})
        self.assertEqual(seen[alice], older[-1].created_at)
        self.assertEqual(seen[bob], newer[0].created_at)

        self.identities.revoke_session(newer[0].id)
        self.assertEqual(self.sessions.clean_up().deleted, 3)
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(0,)])
        self.assertEqual(self.identities.last_active([alice, bob, never]), seen)
        # A later sign-in moves it forward.
        later, _, _ = self.login(alice, refreshes=0)
        self.assertEqual(self.identities.last_active([alice])[alice], later[0].created_at)

    def test_last_active_follows_session_use_forward_only(self):
        alice = self.user()
        [session], secrets, _ = self.login(alice, refreshes=0)

        def stored():
            return self.identities.last_active([alice])[alice]

        self.assertEqual(stored(), session.created_at)
        # A session cannot be marked used before it existed, and nothing moves the time back.
        self.sql(
            "UPDATE user_sessions SET last_used_at = created_at - interval '1 day' WHERE id = %s",
            session.id,
        )
        self.assertEqual(stored(), session.created_at)
        # A refresh uses the login now: the rotated session is marked used at that moment.
        rotation, _, _ = self.rotate(secrets[-1])
        self.assertGreater(stored(), session.created_at)
        self.assertGreaterEqual(stored(), rotation.replaced.last_used_at)

    def test_a_batch_does_not_wait_for_a_login_whose_revocation_is_not_committed(self):
        """Only a login that looks ended is locked. A refresh secret used twice
        revokes its login, but until that commits the login looks live: a batch
        does not wait for it, and deletes nothing of it; the next batch does."""
        alice = self.user()
        sessions, secrets, _ = self.login(alice, refreshes=1)
        stolen = secrets[0]  # rotated away: presenting it again ends the login
        with self.db.connection() as rotating:
            # The reuse revokes every session of the login, uncommitted, and holds
            # the login's lock.
            with self.assertRaises(SessionRefreshError) as caught:
                self.sessions.rotate(
                    hash_token(stolen),
                    new_refresh_hash=hash_token("raced-refresh"),
                    new_access_hash=hash_token("raced-access"),
                    refresh_ttl=3600,
                    access_ttl=900,
                    conn=rotating,
                )
            self.assertEqual(caught.exception.reason, "reused")
            self.assertEqual(self.sessions.clean_up(), CleanUp(deleted=0, logins=1, after=None))
            rotating.commit()
        # The login is ended once that is committed, with all of its sessions.
        self.assertEqual(
            self.sessions.clean_up(), CleanUp(deleted=len(sessions), logins=1, after=None)
        )
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(0,)])

    def test_cleaner_resumes_where_it_stopped_and_reports_a_backlog(self):
        # Three hundred ended logins of one session each, made straight in the database.
        alice = self.user()
        self.sql(
            "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at, revoked_at, "
            "revoked_reason) SELECT %s, 'browser', decode(md5('ended ' || g) || md5('ended ' || g), 'hex'), "
            "now() + interval '1 day', now() - interval '1 minute', 'logout' FROM generate_series(1, 300) AS g",
            alice,
        )
        cleaner = SessionCleaner(self.db, interval=60, batches=2)
        # Two batches of at most 128 logins: the pass stops at its limit with a backlog.
        self.assertEqual(cleaner.run_once(), (256, True))
        # The next goes on where the last stopped, then finds the last 44 and no more.
        self.assertEqual(cleaner.run_once(), (44, False))
        self.assertEqual(cleaner.run_once(), (0, False))
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(0,)])

        # A pass that deleted nothing has no backlog, though it stopped at its limit.
        self.sql(
            "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at) "
            "SELECT %s, 'browser', decode(md5('live ' || g) || md5('live ' || g), 'hex'), now() + interval '1 day' "
            "FROM generate_series(1, 300) AS g",
            alice,
        )
        self.assertEqual(cleaner.run_once(), (0, False))
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(300,)])

    def test_a_batch_that_fails_does_not_hold_back_the_logins_behind_it(self):
        # Three ended logins of one session each, in family_id order.
        alice = self.user()
        self.sql(
            "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at, revoked_at, "
            "revoked_reason) SELECT %s, 'browser', decode(md5('ended ' || g) || md5('ended ' || g), 'hex'), "
            "now() + interval '1 day', now() - interval '1 minute', 'logout' FROM generate_series(1, 3) AS g",
            alice,
        )
        logins = [
            row[0] for row in self.sql("SELECT DISTINCT family_id FROM user_sessions ORDER BY 1")
        ]
        first, failing, last = logins
        clean_up = SessionStore.clean_up

        def batches_of_one(store, *, after=None, logins=128, **kwargs):
            # The second login fails every time it is tried, as one too large for a
            # statement timeout would.
            if store.next_login(after) == failing:
                raise DatabaseError("canceling statement due to statement timeout")
            return clean_up(store, after=after, logins=1, **kwargs)

        cleaner = SessionCleaner(self.db, interval=60)
        batches = mock.patch.object(
            SessionStore, "clean_up", autospec=True, side_effect=batches_of_one
        )
        with batches, self.assertLogs("nest.session_cleanup", level="ERROR") as logs:
            # One pass of 20 batches: the first and the third login are deleted, and
            # the walk went past the second to the end of the table.
            # The walk reached the end of the table: the failed login is not a
            # backlog, so the next pass waits for the interval.
            self.assertEqual(cleaner.run_once(), (2, False))
            self.assertEqual(self.family(first), set())
            self.assertEqual(self.family(last), set())
            self.assertEqual(len(self.family(failing)), 1)
            # Each later pass starts again at the first login, which is the failed
            # one now: it is tried again, and the walk still reaches the end.
            self.assertEqual(cleaner.run_once(), (0, False))
            self.assertEqual(cleaner.run_once(), (0, False))
        self.assertEqual(sum("batch failed" in line for line in logs.output), 3)
        # The sweep of the table comes back to the login once its batch can run.
        self.assertEqual(cleaner.run_once(), (1, False))
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(0,)])

    def test_a_pass_that_stops_at_its_limit_behind_a_failed_batch_is_followed_at_once(self):
        # Four ended logins of one session each, in family_id order; the first
        # fails every time it is tried.
        alice = self.user()
        self.sql(
            "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at, revoked_at, "
            "revoked_reason) SELECT %s, 'browser', decode(md5('ended ' || g) || md5('ended ' || g), 'hex'), "
            "now() + interval '1 day', now() - interval '1 minute', 'logout' FROM generate_series(1, 4) AS g",
            alice,
        )
        logins = [
            row[0] for row in self.sql("SELECT DISTINCT family_id FROM user_sessions ORDER BY 1")
        ]
        failing, third, fourth = logins[0], logins[2], logins[3]
        clean_up = SessionStore.clean_up

        def batches_of_one(store, *, after=None, **kwargs):
            if store.next_login(after) == failing:
                raise DatabaseError("canceling statement due to statement timeout")
            return clean_up(store, after=after, logins=1, **kwargs)

        cleaner = SessionCleaner(self.db, interval=60, batches=2)
        batches = mock.patch.object(
            SessionStore, "clean_up", autospec=True, side_effect=batches_of_one
        )
        with batches, self.assertLogs("nest.session_cleanup", level="ERROR"):
            # Two batches: the first fails, the second deletes the next login. The
            # pass stopped at its limit with logins not examined behind it.
            self.assertEqual(cleaner.run_once(), (1, True))
            self.assertEqual(len(self.family(third)), 1)
            # The next pass goes on behind the cursor: these logins are a backlog.
            self.assertEqual(cleaner.run_once(), (2, True))
            self.assertEqual(self.family(third), set())
            self.assertEqual(self.family(fourth), set())
            # It reached the end of the table: the failed login alone is not one.
            self.assertEqual(cleaner.run_once(), (0, False))
        self.assertEqual(cleaner.run_once(), (1, False))
        self.assertEqual(self.sql("SELECT count(*) FROM user_sessions"), [(0,)])

    def test_a_pass_in_which_every_batch_fails_waits_for_the_interval(self):
        [session], _, _ = self.login(self.user(), refreshes=0)
        self.identities.revoke_session(session.id)
        cleaner = SessionCleaner(self.db, interval=60)
        failing = mock.patch.object(
            SessionStore, "clean_up", side_effect=DatabaseError("database is down")
        )
        with failing, self.assertLogs("nest.session_cleanup", level="ERROR") as logs:
            # The batch of the only login fails; the walk goes past it and finds
            # nothing more. Nothing was deleted and nothing is waiting.
            self.assertEqual(cleaner.run_once(), (0, False))
        # The first failure is logged once, and once how many batches failed.
        self.assertEqual(len(logs.output), 2)
        self.assertIn("Session clean-up batch failed: database is down", logs.output[0])
        self.assertIn("Session clean-up: 2 batches failed in one pass", logs.output[1])
        self.assertEqual(self.family(session.family_id), {session.id})
        # The next pass starts behind the login and finds nothing; the one after
        # it comes round to the login and deletes it.
        self.assertEqual(cleaner.run_once(), (0, False))
        self.assertEqual(cleaner.run_once(), (1, False))

    def test_the_next_pass_follows_at_once_while_a_backlog_waits(self):
        # Three hundred ended logins of one session each: a batch leaves a backlog
        # until the last one, so the next pass must not wait for the interval.
        alice = self.user()
        self.sql(
            "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at, revoked_at, "
            "revoked_reason) SELECT %s, 'browser', decode(md5('ended ' || g) || md5('ended ' || g), 'hex'), "
            "now() + interval '1 day', now() - interval '1 minute', 'logout' FROM generate_series(1, 300) AS g",
            alice,
        )
        clean_up = SessionStore.clean_up
        starts = []

        def timed(store, **kwargs):
            starts.append(time.monotonic())
            return clean_up(store, **kwargs)

        # One batch a pass, an interval far longer than the test: only a backlog
        # can start the second pass.
        cleaner = SessionCleaner(self.db, interval=600, batches=1)
        cleaner._wait = 0
        self.addCleanup(cleaner.stop)
        with mock.patch.object(SessionStore, "clean_up", autospec=True, side_effect=timed):
            cleaner.start()
            # Wait for the third batch to finish: its start alone says nothing
            # about the rows it has deleted yet. 128 + 128 + 44 logins.
            self.assertTrue(
                self.wait_for(
                    lambda: self.sql("SELECT count(*) FROM user_sessions") == [(0,)],
                    seconds=30,
                )
            )
            self.assertGreaterEqual(len(starts), 3)
            # Each pass with a backlog was followed within a second, not after
            # the interval.
            for before, after in pairwise(starts[:3]):
                self.assertLess(after - before, 5)
            # The last pass found no backlog, so no further pass follows at once.
            self.assertFalse(self.wait_for(lambda: len(starts) >= 4, seconds=3))
            cleaner.stop()
            cleaner._thread.join(timeout=30)
            self.assertFalse(cleaner._thread.is_alive())

    def test_cleaner_arguments_are_checked(self):
        for interval, batches in ((0, 1), (-1, 1), (1, 0), (60, -2)):
            with self.subTest(interval=interval, batches=batches), self.assertRaises(ValueError):
                SessionCleaner(self.db, interval=interval, batches=batches)

    def test_cleaner_thread_cleans_up_until_stopped_and_survives_a_database_error(self):
        [session], _, _ = self.login(self.user(), refreshes=0)
        self.identities.revoke_session(session.id)
        cleaner = SessionCleaner(self.db, interval=0.05)
        self.addCleanup(cleaner.stop)
        with (
            mock.patch.object(
                SessionStore, "clean_up", side_effect=DatabaseError("database is down")
            ) as failing,
            self.assertLogs("nest.session_cleanup", level="ERROR") as logs,
        ):
            cleaner.start()
            # A failed pass is logged, and the next one runs just the same.
            self.assertTrue(self.wait_for(lambda: failing.call_count >= 2))
        self.assertIn("Session clean-up batch failed", logs.output[0])
        self.assertIn("database is down", logs.output[0])

        self.assertTrue(self.wait_for(lambda: not self.family(session.family_id)))
        cleaner.stop()
        cleaner._thread.join(timeout=30)
        self.assertFalse(cleaner._thread.is_alive())


class SessionMigrationTests(PostgresTestCase):
    LOCK_WAIT_SECONDS = 30.0
    LOCK_TIMEOUT = "60s"  # Longer than LOCK_WAIT_SECONDS, so the wait fails first.

    def test_existing_sessions_become_their_own_family(self):
        url = self.database()
        migrations = load_migrations()
        before = [m for m in migrations if m.version < 6]
        with connect(url) as conn:
            upgrade(conn, before)
            user = conn.execute("INSERT INTO users DEFAULT VALUES RETURNING id").fetchone()
            assert user is not None
            session = conn.execute(
                "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at) "
                "VALUES (%s, 'browser', sha256('old'), now() + interval '1 hour') "
                "RETURNING id, expires_at",
                (user[0],),
            ).fetchone()
            assert session is not None
            conn.commit()
            upgrade(conn)
            row = conn.execute(
                "SELECT family_id, family_expires_at FROM user_sessions WHERE id = %s",
                (session[0],),
            ).fetchone()
        self.assertEqual(row, (session[0], session[1]))

    def test_upgrade_fills_last_active_and_it_survives_a_restart(self):
        """Migration 0055 stores "last active" for each User from the sessions that exist."""
        url = self.database()
        before = [m for m in load_migrations() if m.version < 55]
        now = datetime.now(UTC).replace(microsecond=0)
        day = timedelta(days=1)
        with connect(url) as conn:
            upgrade(conn, before)
            used, never = (
                conn.execute("INSERT INTO users DEFAULT VALUES RETURNING id").fetchone()[0]
                for _ in range(2)
            )
            sessions = (
                (used, now - 9 * day, now - 8 * day),
                (used, now - 5 * day, None),  # never refreshed after its creation
                (used, now - 30 * day, now - 30 * day),
                (never, now - 1 * day, None),
            )
            # The latest of: used 8 days ago, created 5 days ago, and 30 days ago.
            expected = {used: now - 5 * day, never: now - day}
            for index, (user, created, last_used) in enumerate(sessions):
                conn.execute(
                    "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at, "
                    "created_at, last_used_at) VALUES (%s, 'browser', %s, %s, %s, %s)",
                    (user, hash_token(f"old-{index}"), created + 40 * day, created, last_used),
                )
            [old_formula] = conn.execute(
                "SELECT max(GREATEST(created_at, last_used_at)) FROM user_sessions "
                "WHERE user_id = %s",
                (used,),
            ).fetchone()
            self.assertEqual(old_formula, expected[used])

            upgrade(conn)

            self.assertEqual(
                conn.execute(
                    "SELECT user_id, last_active_at FROM user_last_active ORDER BY user_id"
                ).fetchall(),
                sorted(expected.items(), key=lambda item: item[0].bytes),
            )

        # A Controller started after the upgrade reads the stored times, and a
        # session it creates moves them, with no migration left to apply.
        db = Database(load_database_config({"NEST_DATABASE_URL": url}))
        db.open()
        self.addCleanup(db.close)
        identities = IdentityStore(db)
        self.assertEqual(identities.last_active([used, never]), expected)
        later = identities.create_session(
            used,
            kind="browser",
            token_hash=hash_token("after-the-restart"),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        self.assertEqual(
            identities.last_active([used, never]), {used: later.created_at, never: expected[never]}
        )
        with connect(url) as conn:
            upgrade(conn)
        self.assertEqual(identities.last_active([used, never])[used], later.created_at)

    def test_a_session_committed_during_the_upgrade_still_sets_last_active(self):
        """Migration 0055 fills "last active" under the lock of its trigger."""
        url = self.database()
        migration = next(m for m in load_migrations() if m.version == 55)
        # The migration in two, as its statements run: up to and including the
        # trigger, then everything after it.
        trigger = "EXECUTE FUNCTION nest_user_last_active();"
        end = migration.sql.index(trigger) + len(trigger)
        with_trigger, after_the_trigger = migration.sql[:end], migration.sql[end:]
        self.assertIn("CREATE TRIGGER", with_trigger)
        self.assertIn("INSERT INTO user_last_active", after_the_trigger)

        day = timedelta(days=1)
        now = datetime.now(UTC).replace(microsecond=0)
        signed_in = threading.Event()
        failures = []
        state: dict[str, int] = {}

        def sign_in_later():
            try:
                with connect(url) as other:
                    state["pid"] = other.info.backend_pid
                    other.execute(f"SET lock_timeout = '{self.LOCK_TIMEOUT}'")
                    other.execute(
                        "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at, "
                        "created_at) VALUES (%s, 'browser', sha256('late'), %s, %s)",
                        (user, now + day, now),
                    )
            except psycopg.Error as exc:
                failures.append(exc)
            finally:
                signed_in.set()

        with connect(url) as upgrading:
            upgrade(upgrading, [m for m in load_migrations() if m.version < 55])
            user = upgrading.execute("INSERT INTO users DEFAULT VALUES RETURNING id").fetchone()[0]
            upgrading.execute(
                "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at, "
                "created_at, last_used_at) VALUES (%s, 'browser', sha256('early'), %s, %s, %s)",
                (user, now + 30 * day, now - 9 * day, now - 8 * day),
            )
            thread = threading.Thread(target=sign_in_later, daemon=True)
            started = False
            try:
                with upgrading.transaction():
                    upgrading.execute(with_trigger.encode())
                    thread.start()
                    started = True
                    # The trigger locks user_sessions until the upgrade commits, so the
                    # sign-in of the other connection waits for a lock.
                    pid = self.wait_for_pid(state, thread, failures)
                    waiting = self.wait_for_lock_wait(upgrading, pid, thread, failures)
                    self.assertEqual(
                        waiting,
                        1,
                        (pid, thread.is_alive(), signed_in.is_set(), failures),
                    )
                    self.assertFalse(signed_in.is_set())
                    upgrading.execute(after_the_trigger.encode())
            finally:
                if started:
                    thread.join(timeout=self.LOCK_WAIT_SECONDS)
            # The upgrade committed: the sign-in goes through and the trigger records it.
            self.assertFalse(thread.is_alive(), (signed_in.is_set(), failures))
            self.assertTrue(signed_in.is_set())
            self.assertEqual(failures, [])
            [stored] = upgrading.execute(
                "SELECT last_active_at FROM user_last_active WHERE user_id = %s", (user,)
            ).fetchone()
        self.assertEqual(stored, now)

    # The order in which migration 0055 takes its locks on these tables, and the
    # transactions of the application that touch them.
    TABLES = ("users", "user_sessions", "cli_login_requests")
    # Where the upgrade also waits first: the lock a new sign-in request takes
    # before it writes `cli_login_requests`.
    WAITING_ELSEWHERE = ("an advisory lock",)
    TRANSACTIONS = (
        "sign_out_everywhere",
        "disable",
        "delete",
        "redeem",
        "decide",
        "new_request",
        "refresh",
    )

    def opened(self, url) -> Database:
        """An open database pool on `url`, closed with the test."""
        database = Database(load_database_config({"NEST_DATABASE_URL": url}))
        database.open()
        self.addCleanup(database.close)
        return database

    def transactions(self, database, user):
        """
        For a User on the schema before 0055, each transaction that locks or
        writes one of `TABLES`, as the store method runs it: (the method; what
        it leaves, as a query with parameters and the row it must answer).
        """
        browser = IdentityStore(database).create_session(
            user,
            kind="browser",
            token_hash=hash_token("refresh"),
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        logins = CLILoginStore(database)

        def request(device_code):
            return logins.create(
                device_code_hash=hash_token(device_code),
                user_code_hash=hash_token(device_code.upper()),
                scope="jobs:run",
                client_name="test",
                ttl_seconds=600,
                max_pending=10,
            )

        approved = request("approved")
        logins.decide(approved.id, approve=True, user_id=user, session_id=browser.id)
        pending = request("pending")

        def redeem(db):
            return CLILoginStore(db).redeem(
                hash_token("approved"),
                refresh_hash=hash_token("cli-refresh"),
                access_hash=hash_token("cli-access"),
                poll_interval=0,
                refresh_ttl=3600,
                access_ttl=600,
                max_lifetime=3600,
            )

        def refresh(db):
            return SessionStore(db).rotate(
                hash_token("refresh"),
                new_refresh_hash=hash_token("new-refresh"),
                new_access_hash=hash_token("new-access"),
                refresh_ttl=3600,
                access_ttl=900,
            )

        def create_request(db):
            return CLILoginStore(db).create(
                device_code_hash=hash_token("new"),
                user_code_hash=hash_token("NEW"),
                scope="jobs:run",
                client_name="test",
                ttl_seconds=600,
                max_pending=10,
            )

        def decide(db):
            return CLILoginStore(db).decide(
                pending.id, approve=True, user_id=user, session_id=browser.id
            )

        return {
            "sign_out_everywhere": (
                lambda db: IdentityStore(db).revoke_user_sessions(user),
                "SELECT count(*) FROM user_sessions WHERE revoked_at IS NULL",
                (),
                (0,),
            ),
            "disable": (
                lambda db: IdentityStore(db).set_user_status(user, "disabled"),
                "SELECT status FROM users WHERE id = %s",
                (user,),
                ("disabled",),
            ),
            "delete": (
                lambda db: IdentityStore(db).delete_user(user),
                "SELECT status FROM users WHERE id = %s",
                (user,),
                ("deleted",),
            ),
            "redeem": (
                redeem,
                "SELECT status FROM cli_login_requests WHERE id = %s",
                (approved.id,),
                ("consumed",),
            ),
            "decide": (
                decide,
                "SELECT status FROM cli_login_requests WHERE id = %s",
                (pending.id,),
                ("approved",),
            ),
            "new_request": (
                create_request,
                "SELECT count(*) FROM cli_login_requests",
                (),
                (3,),
            ),
            "refresh": (refresh, "SELECT count(*) FROM user_sessions", (), (4,)),
        }

    def user_with_sessions(self, url):
        """(User, the "last active" the back-fill must store) on the schema before 0055."""
        upgrade_to = [m for m in load_migrations() if m.version < 55]
        day = timedelta(days=1)
        now = datetime.now(UTC).replace(microsecond=0)
        with connect(url) as conn:
            upgrade(conn, upgrade_to)
            user = conn.execute("INSERT INTO users DEFAULT VALUES RETURNING id").fetchone()[0]
            for index, (created, last_used) in enumerate(
                ((now - 20 * day, None), (now - 9 * day, now - 8 * day))
            ):
                conn.execute(
                    "INSERT INTO user_sessions (user_id, kind, token_hash, expires_at, "
                    "created_at, last_used_at) VALUES (%s, 'browser', sha256(%s), %s, %s, %s)",
                    (user, f"session-{index}", now + 30 * day, created, last_used),
                )
        return user, now - 8 * day

    def wait_for_pid(self, state, thread, failures):
        """Waits until `thread` reports its connection's backend pid."""
        deadline = time.monotonic() + self.LOCK_WAIT_SECONDS
        while (
            "pid" not in state
            and thread.is_alive()
            and not failures
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        self.assertIn("pid", state, (thread.is_alive(), failures))
        return state["pid"]

    def wait_for_lock_wait(self, conn, pid, thread, failures):
        """Waits until the connection `pid` waits for a lock, unless its thread ends or fails."""
        deadline = time.monotonic() + self.LOCK_WAIT_SECONDS
        waiting = 0
        while time.monotonic() < deadline and thread.is_alive() and not failures:
            # A transaction keeps its first snapshot of the activity statistics.
            conn.execute("SELECT pg_stat_clear_snapshot()")
            [waiting] = conn.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                "AND pid = %s",
                (pid,),
            ).fetchone()
            if waiting:
                break
            time.sleep(0.05)
        return waiting

    def wait_for(self, condition, seconds=30.0):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.05)
        return condition()

    def ended_or_waiting(self, url, thread, state):
        """Whether the upgrade in `thread` ended, or waits at a table."""
        return not thread.is_alive() or (
            "pid" in state and self.locks_of(url, state["pid"])[1] is not None
        )

    def migrate_in_thread(self, url):
        """
        A thread that applies migration 0055 in one transaction, as the upgrade
        does: (the thread, its errors, a dict that then holds its `pid`).
        """
        failures, state = [], {}

        def migrate():
            try:
                with connect(url) as migrating, migrating.transaction():
                    state["pid"] = migrating.info.backend_pid
                    migrating.execute(
                        next(m for m in load_migrations() if m.version == 55).sql.encode()
                    )
            except psycopg.Error as exc:
                failures.append(exc)

        thread = threading.Thread(target=migrate, daemon=True)
        thread.start()
        return thread, failures, state

    def locks_of(self, url, pid):
        """
        The table locks of one connection of the database at `url`: (the tables
        it holds a lock on, the table it waits for or `None`).
        """
        with connect(url) as conn:
            rows = conn.execute(
                "SELECT l.granted, coalesce(c.relname, 'an advisory lock') FROM pg_locks l "
                "LEFT JOIN pg_class c ON c.oid = l.relation WHERE l.pid = %s "
                "AND l.locktype IN ('relation', 'advisory') "
                "AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())",
                (pid,),
            ).fetchall()
        held = {name for granted, name in rows if granted and name != "an advisory lock"}
        waiting = [name for granted, name in rows if not granted]
        return held, waiting[0] if waiting else None

    def test_a_transaction_started_before_the_upgrade_is_never_the_one_aborted(self):
        """
        Each transaction that touches one of the three tables is started
        before the upgrade and paused after one of its locks, each lock in turn:
        the upgrade waits for it or goes on, and neither is aborted.
        """
        for name in self.TRANSACTIONS:
            for after in range(1, 6):
                with self.subTest(transaction=name, paused_after=after):
                    url = self.database()
                    user, _ = self.user_with_sessions(url)
                    database = self.opened(url)
                    work, query, params, expected = self.transactions(database, user)[name]
                    pausing = PausingDatabase(database, work, after=after).start()
                    self.assertTrue(
                        self.wait_for(
                            lambda pausing=pausing: (
                                not pausing.thread.is_alive() or pausing.paused.is_set()
                            )
                        )
                    )
                    if not pausing.paused.is_set():
                        # The method took fewer locks than this: each was run.
                        self.assertEqual(pausing.failures, [])
                        break
                    migration, failures, state = self.migrate_in_thread(url)
                    # The upgrade ends while the transaction is paused, or waits
                    # for it at one table.
                    self.assertTrue(
                        self.wait_for(
                            lambda url=url, migration=migration, state=state: self.ended_or_waiting(
                                url, migration, state
                            )
                        )
                    )
                    if migration.is_alive():
                        held, waiting = self.locks_of(url, state["pid"])
                        self.assertIn(waiting, self.TABLES + self.WAITING_ELSEWHERE)
                        # It holds no table behind the one it waits at.
                        before = self.TABLES.index(waiting) if waiting in self.TABLES else 0
                        self.assertLessEqual(held, set(self.TABLES[:before]))
                    pausing.go.set()
                    pausing.thread.join(timeout=30)
                    migration.join(timeout=30)
                    self.assertFalse(pausing.thread.is_alive() or migration.is_alive())
                    self.assertEqual(pausing.failures + failures, [])
                    with connect(url) as conn:
                        self.assertEqual(conn.execute(query, params).fetchone(), expected)

    def test_a_transaction_started_after_the_upgrade_took_its_locks_waits_for_it(self):
        """
        Each transaction that touches one of the three tables, and a CLI sign-in
        among them, started while the upgrade holds its locks, waits for the whole
        upgrade and then goes through; neither is aborted.
        """
        migration = next(m for m in load_migrations() if m.version == 55)
        end = 0
        for statement in (
            "SELECT pg_advisory_xact_lock(",
            *(f"LOCK TABLE {table} IN" for table in self.TABLES),
        ):
            end = migration.sql.index(statement, end)
            end = migration.sql.index(";", end) + 1
        with_locks, after_the_locks = migration.sql[:end], migration.sql[end:]
        self.assertNotIn("LOCK TABLE", after_the_locks)
        self.assertIn("CREATE TABLE", after_the_locks)
        for name in self.TRANSACTIONS:
            with self.subTest(transaction=name):
                url = self.database()
                user, _ = self.user_with_sessions(url)
                other = self.opened(url)
                work, query, params, expected = self.transactions(other, user)[name]
                results, failures, state = [], [], {}
                reporting = ReportingDatabase(other, state)

                def run(work=work, reporting=reporting, results=results, failures=failures):
                    try:
                        results.append(work(reporting))
                    except DatabaseError as exc:
                        failures.append(exc)

                thread = threading.Thread(target=run, daemon=True)
                started = False
                try:
                    with connect(url) as upgrading, upgrading.transaction():
                        upgrading.execute(with_locks.encode())
                        thread.start()
                        started = True
                        # The transaction waits for its first lock: the lock of the
                        # sign-in cap or a lock on one of the three tables.
                        pid = self.wait_for_pid(state, thread, failures)
                        waiting = self.wait_for_lock_wait(upgrading, pid, thread, failures)
                        self.assertEqual(waiting, 1, (pid, thread.is_alive(), failures))
                        self.assertEqual(results, [])
                        upgrading.execute(after_the_locks.encode())
                finally:
                    if started:
                        thread.join(timeout=30)
                # The upgrade committed: the transaction goes through, and neither
                # was aborted as the deadlocked transaction.
                self.assertFalse(thread.is_alive())
                self.assertEqual(failures, [])
                with connect(url) as conn:
                    self.assertEqual(conn.execute(query, params).fetchone(), expected)

    def test_the_migration_takes_the_lock_the_code_uses_for_the_sign_in_cap(self):
        """
        The migration names the key of its advisory lock as a number; the code has
        it as `CLI_LOGIN_CAP_LOCK_CLASS`. A change of either one fails here: the
        number is the constant, and the migration waits for a connection that holds
        the lock the code takes, before it holds any table.
        """
        sql = next(m for m in load_migrations() if m.version == 55).sql
        # Comments are left out: they name the key in its hexadecimal form.
        statements = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
        [key] = re.findall(r"^SELECT pg_advisory_xact_lock\((\d+), 0\);$", statements, re.MULTILINE)
        self.assertEqual(int(key), CLI_LOGIN_CAP_LOCK_CLASS)

        url = self.database()
        self.user_with_sessions(url)
        with connect(url) as signing_in, signing_in.transaction():
            # The first lock of a new sign-in request of the command line
            # (CLILoginStore.create).
            signing_in.execute("SELECT pg_advisory_xact_lock(%s, 0)", (CLI_LOGIN_CAP_LOCK_CLASS,))
            migration, failures, state = self.migrate_in_thread(url)
            self.assertTrue(
                self.wait_for(
                    lambda: "pid" in state and self.locks_of(url, state["pid"])[1] is not None
                )
            )
            # The upgrade waits for that lock, and so holds no table.
            self.assertEqual(self.locks_of(url, state["pid"]), (set(), "an advisory lock"))
            self.assertTrue(migration.is_alive())
        migration.join(timeout=30)
        self.assertFalse(migration.is_alive())
        self.assertEqual(failures, [])


class BrowserSessionHTTPTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.url = self.migrated_database()
        self.db = Database(load_database_config({"NEST_DATABASE_URL": self.url}))
        self.db.open()
        self.addCleanup(self.db.close)
        self.fake = FakeGoogle()
        self.addCleanup(self.fake.close)

        def start(port: int):
            base = f"http://127.0.0.1:{port}"
            config = load_controller_config(
                {
                    "NEST_DATABASE_URL": self.url,
                    "NEST_GOOGLE_CLIENT_ID": CLIENT_ID,
                    "NEST_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
                    "NEST_GOOGLE_REDIRECT_URL": f"{base}/auth/google/callback",
                    "NEST_AUTH_HTTP_BIND": f"127.0.0.1:{port}",
                    "NEST_AUTH_ACCESS_TOKEN_TTL": "120",
                    "NEST_AUTH_REFRESH_TTL": "3600",
                    "NEST_AUTH_SESSION_MAX_LIFETIME": "7200",
                }
            ).google
            assert config is not None
            sign_in = GoogleSignIn(config, self.db, endpoints=self.fake.endpoints, timeout=5)
            return start_auth_service(config, self.db, sign_in=sign_in)

        port, self.service = start_on_free_port(start)
        self.base = f"http://127.0.0.1:{port}"
        self.addCleanup(self.service.stop)
        self.identities = IdentityStore(self.db)

    def login(self) -> Browser:
        browser = Browser()
        _, headers, _ = browser.get(self.base + LOGIN_PATH)
        _, headers, _ = browser.get(headers["Location"])
        status, _, body = browser.get(headers["Location"])
        self.assertEqual(status, 200, body)
        return browser

    def post(self, browser: Browser, path: str, **headers: str):
        return browser.get(self.base + path, method="POST", headers=headers)

    def describe(self, browser: Browser):
        status, headers, body = browser.get(self.base + SESSION_PATH)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")
        return status, json.loads(body)

    def same_origin(self) -> dict[str, str]:
        return {"Origin": self.base, "Sec-Fetch-Site": "same-origin"}

    def test_sign_in_sets_configured_lifetimes(self):
        browser = self.login()
        self.assertEqual(browser.cookies[INSECURE_SESSION_COOKIE][2]["max-age"], "120")
        self.assertEqual(browser.cookies[INSECURE_REFRESH_COOKIE][2]["max-age"], "3600")
        status, body = self.describe(browser)
        self.assertEqual(status, 200)
        self.assertEqual(
            set(body),
            {
                "user_id",
                "display_name",
                "email",
                "access_expires_at",
                "refresh_expires_at",
                "session_expires_at",
                "platform_admin",
                "locale",
            },
        )
        self.assertIs(body["platform_admin"], False)
        # The Console language chosen in the profile (#466); none until one is.
        self.assertIsNone(body["locale"])

    def test_describes_platform_admin_role_now(self):
        browser = self.login()
        _, body = self.describe(browser)
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO platform_role_assignments (user_id, role) "
                "VALUES (%s, 'platform_admin')",
                (body["user_id"],),
            )
        self.assertIs(self.describe(browser)[1]["platform_admin"], True)
        with connect(self.url) as conn:
            conn.execute("DELETE FROM platform_role_assignments")
        self.assertIs(self.describe(browser)[1]["platform_admin"], False)

    def test_only_platform_admins_are_told_the_operator_settings(self):
        browser = self.login()
        user_id = self.describe(browser)[1]["user_id"]

        def missing():
            status, _, body = browser.get(self.base + "/api/connect")
            self.assertEqual(status, 200, body)
            return json.loads(body)["missing_profile"]

        # A member is told why no profile is offered, never what the operator would set.
        self.assertEqual(missing(), {"reason": "unpublished", "operator_settings": []})
        with connect(self.url) as conn:
            conn.execute(
                "INSERT INTO platform_role_assignments (user_id, role) "
                "VALUES (%s, 'platform_admin')",
                (user_id,),
            )
        self.assertEqual(
            [name for name, _ in missing()["operator_settings"]],
            ["NEST_CONSOLE_CONTROLLER_ADDRESS", "NEST_CONSOLE_CONTROLLER_TLS"],
        )

    def test_refresh_rotates_both_cookies(self):
        browser = self.login()
        old_access = browser.cookies[INSECURE_SESSION_COOKIE][0]
        old_refresh = browser.cookies[INSECURE_REFRESH_COOKIE][0]
        status, _, body = self.post(browser, REFRESH_PATH, **self.same_origin())
        self.assertEqual(status, 200, body)
        new_access = browser.cookies[INSECURE_SESSION_COOKIE][0]
        new_refresh = browser.cookies[INSECURE_REFRESH_COOKIE][0]
        self.assertNotEqual(new_access, old_access)
        self.assertNotEqual(new_refresh, old_refresh)
        self.assertEqual(self.describe(browser)[0], 200)
        stale = Browser()
        stale.cookies[INSECURE_SESSION_COOKIE] = (old_access, "/", {})
        self.assertEqual(self.describe(stale), (401, {"error": "unauthenticated"}))

    def test_replayed_refresh_cookie_ends_the_session(self):
        browser = self.login()
        thief = Browser()
        thief.cookies = dict(browser.cookies)
        status, _, _ = self.post(browser, REFRESH_PATH)
        self.assertEqual(status, 200)
        with self.assertLogs("nest", logging.WARNING) as logs:
            status, _, body = self.post(thief, REFRESH_PATH)
        self.assertEqual((status, json.loads(body)), (401, {"error": "unauthenticated"}))
        self.assertIn("Refresh secret reused", "\n".join(logs.output))
        self.assertNotIn(INSECURE_REFRESH_COOKIE, thief.cookies)
        # The legitimate browser is signed out as well.
        self.assertEqual(self.describe(browser)[0], 401)
        self.assertEqual(self.post(browser, REFRESH_PATH)[0], 401)

    def test_lapsed_access_token_with_a_valid_refresh_asks_for_a_refresh(self):
        browser = self.login()
        with connect(self.url) as conn:
            conn.execute(
                "UPDATE session_access_tokens SET created_at = now() - interval '1 hour', "
                "expires_at = now() - interval '1 s'"
            )
        self.assertEqual(self.describe(browser), (200, {"refresh_needed": True}))
        # Only a check: the refresh session is not rotated and still refreshes.
        self.assertEqual(self.describe(browser), (200, {"refresh_needed": True}))
        self.assertEqual(self.post(browser, REFRESH_PATH)[0], 200)
        self.assertEqual(self.describe(browser)[0], 200)

    def test_logout_invalidates_and_clears(self):
        browser = self.login()
        copy = Browser()
        copy.cookies = dict(browser.cookies)
        status, _, body = self.post(browser, LOGOUT_PATH, **self.same_origin())
        self.assertEqual((status, json.loads(body)), (200, {"signed_out": True}))
        self.assertNotIn(INSECURE_SESSION_COOKIE, browser.cookies)
        self.assertNotIn(INSECURE_REFRESH_COOKIE, browser.cookies)
        # Copies of the cookies no longer work either.
        self.assertEqual(self.describe(copy)[0], 401)
        self.assertEqual(self.post(copy, REFRESH_PATH)[0], 401)
        with connect(self.url) as conn:
            reasons = conn.execute("SELECT revoked_reason FROM user_sessions").fetchall()
        self.assertEqual(reasons, [("logout",)])
        # Logging out again, or without cookies, is harmless.
        self.assertEqual(self.post(browser, LOGOUT_PATH)[0], 200)

    def test_logout_with_only_the_access_cookie(self):
        browser = self.login()
        del browser.cookies[INSECURE_REFRESH_COOKIE]
        refresh_holder = self.login()
        self.assertEqual(self.post(browser, LOGOUT_PATH)[0], 200)
        with connect(self.url) as conn:
            revoked = conn.execute(
                "SELECT count(*) FROM user_sessions WHERE revoked_reason = 'logout'"
            ).fetchone()
        self.assertEqual(revoked, (1,))
        self.assertEqual(self.describe(refresh_holder)[0], 200)

    def test_admin_revocation_is_immediate(self):
        browser = self.login()
        _, body = self.describe(browser)
        self.identities.revoke_user_sessions(body["user_id"])
        self.assertEqual(self.describe(browser)[0], 401)
        self.assertEqual(self.post(browser, REFRESH_PATH)[0], 401)

    def test_cross_site_requests_are_refused(self):
        browser = self.login()
        refresh = browser.cookies[INSECURE_REFRESH_COOKIE][0]
        for headers in (
            {"Origin": "https://attacker.example"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
        ):
            for path in (REFRESH_PATH, LOGOUT_PATH):
                with self.subTest(headers=headers, path=path):
                    status, _, body = self.post(browser, path, **headers)
                    self.assertEqual((status, json.loads(body)), (403, {"error": "cross_origin"}))
        # Nothing was rotated or revoked.
        self.assertEqual(browser.cookies[INSECURE_REFRESH_COOKIE][0], refresh)
        self.assertEqual(self.describe(browser)[0], 200)

    def test_methods_and_missing_cookies(self):
        browser = Browser()
        for path in (REFRESH_PATH, LOGOUT_PATH):
            status, headers, _ = browser.get(self.base + path)
            self.assertEqual((status, headers["Allow"]), (405, "POST"))
        status, headers, _ = self.post(browser, SESSION_PATH)
        self.assertEqual((status, headers["Allow"]), (405, "GET"))
        self.assertEqual(self.describe(browser), (401, {"error": "unauthenticated"}))
        self.assertEqual(self.post(browser, REFRESH_PATH)[0], 401)
        browser.cookies[INSECURE_REFRESH_COOKIE] = ("forged", "/auth/session", {})
        self.assertEqual(self.post(browser, REFRESH_PATH)[0], 401)

    def test_logs_contain_no_session_credentials(self):
        with self.assertLogs("nest", logging.DEBUG) as logs:
            browser = self.login()
            seen = [browser.cookies[INSECURE_SESSION_COOKIE][0]]
            seen.append(browser.cookies[INSECURE_REFRESH_COOKIE][0])
            replay = dict(browser.cookies)
            self.post(browser, REFRESH_PATH)
            seen.append(browser.cookies[INSECURE_SESSION_COOKIE][0])
            seen.append(browser.cookies[INSECURE_REFRESH_COOKIE][0])
            thief = Browser()
            thief.cookies = replay
            self.post(thief, REFRESH_PATH)
            self.describe(browser)
            self.post(browser, LOGOUT_PATH)
        output = "\n".join(logs.output)
        self.assertIn("Session refreshed", output)
        self.assertIn("Signed out", output)
        for secret in seen:
            self.assertNotIn(secret, output)
            self.assertNotIn(hash_token(secret).hex(), output)


class SessionCLITests(_StoreBase):
    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("NEST_DATABASE_")}
        env["NEST_DATABASE_URL"] = self.url
        result = subprocess.run(
            [sys.executable, "-m", "nest.db.cli", "sessions", *argv],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return result.returncode, result.stdout, result.stderr

    def test_list_and_revoke(self):
        alice, bob = self.user("alice"), self.user("bob")
        first, refresh, _ = self.sign_in(alice)
        _, _, other_access = self.sign_in(alice)
        _, _, bob_access = self.sign_in(bob)
        rotation, _, access = self.rotate(refresh)

        code, out, _ = self.run_cli("list", "--user-id", str(alice))
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn(f"family={first.id}", out)
        self.assertNotIn(refresh, out)

        code, out, _ = self.run_cli("revoke", "--session-id", str(rotation.session.id))
        self.assertEqual(code, 0, out)
        self.assertFalse(self.authenticated(access))
        self.assertTrue(self.authenticated(other_access))
        code, _, err = self.run_cli("revoke", "--session-id", str(first.id))
        self.assertEqual(code, 1)
        self.assertIn("No change", err)

        code, out, _ = self.run_cli("revoke", "--user-id", str(alice))
        self.assertEqual((code, out.strip()), (0, f"Revoked 1 session(s) of {alice}"))
        self.assertFalse(self.authenticated(other_access))
        self.assertTrue(self.authenticated(bob_access))
        self.assertEqual(self.run_cli("revoke", "--user-id", str(alice))[0], 1)
        reasons = self.sql(
            "SELECT DISTINCT revoked_reason FROM user_sessions WHERE user_id = %s "
            "AND revoked_reason <> 'rotated'",
            alice,
        )
        self.assertEqual(reasons, [("admin_revoked",)])

    def test_revoke_needs_one_target(self):
        self.assertEqual(self.run_cli("revoke")[0], 2)
        user = str(uuid.uuid4())
        self.assertEqual(self.run_cli("revoke", "--user-id", user, "--session-id", user)[0], 2)


if __name__ == "__main__":
    unittest.main()
