"""Verified database TLS for hosted deployments (#127): `NEST_DATABASE_TLS_REQUIRED`.

Configuration tests need no server. The others run against the real PostgreSQL
servers of `postgres_fixture`: the TLS-enabled one (certificate for DNS:localhost
only) and the plain one, which has TLS disabled.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from urllib.parse import urlsplit

import psycopg
from postgres_fixture import (
    ADMIN_URL,
    TLS_CA_FILE,
    TLS_OTHER_CA_FILE,
    TLS_URL,
    PostgresTestCase,
    PostgresTLSTestCase,
    connect,
)
from psycopg import sql
from test_controller import controller_environment

from nest.config import ConfigError, DatabaseConfig, Secret, load_database_config
from nest.db import Database, DatabaseError, SessionTLS, session_tls

PASSWORD = "hunter2-tls-secret"
CA_PEM = "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"


def _load(**settings: str) -> DatabaseConfig:
    config = load_database_config(settings)
    assert config is not None
    return config


class RequiredTLSConfigTests(unittest.TestCase):
    """What `NEST_DATABASE_TLS_REQUIRED=true` accepts and refuses, without a server."""

    URL = "postgresql://nest@postgres:5432/nest"

    def problems(self, **settings: str) -> str:
        with self.assertRaises(ConfigError) as caught:
            load_database_config(settings)
        return str(caught.exception)

    def test_default_is_not_required(self):
        config = _load(NEST_DATABASE_URL=self.URL)
        self.assertFalse(config.tls_required)
        self.assertFalse(config.summary()["tls_required"])

    def test_required_with_an_inline_ca_is_verify_full(self):
        config = _load(
            NEST_DATABASE_URL=self.URL,
            NEST_DATABASE_TLS_REQUIRED="true",
            NEST_DATABASE_SSLROOTCERT_DATA=CA_PEM.replace("\n", "\\n"),
        )
        self.assertTrue(config.tls_required)
        self.assertEqual(config.effective_sslmode, "verify-full")
        self.assertEqual(config.summary()["sslrootcert"], "inline")
        self.assertTrue(config.summary()["tls_required"])

    def test_required_with_explicit_verify_full_and_a_ca_file(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(directory))
        ca = directory / "ca.crt"
        ca.write_text(CA_PEM)
        config = _load(
            NEST_DATABASE_URL=self.URL,
            NEST_DATABASE_TLS_REQUIRED="1",
            NEST_DATABASE_SSLMODE="verify-full",
            NEST_DATABASE_SSLROOTCERT=str(ca),
        )
        self.assertEqual(config.sslrootcert, str(ca))

    def test_required_conninfo_is_explicit_and_disables_gssapi(self):
        from psycopg.conninfo import conninfo_to_dict

        database = Database(
            _load(
                NEST_DATABASE_URL=self.URL,
                NEST_DATABASE_TLS_REQUIRED="true",
                NEST_DATABASE_SSLROOTCERT_DATA=CA_PEM,
            )
        )
        params = conninfo_to_dict(database.conninfo())
        self.assertEqual(params["sslmode"], "verify-full")
        self.assertEqual(params["gssencmode"], "disable")
        self.assertTrue(str(params["sslrootcert"]).endswith("sslrootcert"))
        plain = Database(_load(NEST_DATABASE_URL=self.URL))
        self.assertNotIn("gssencmode", conninfo_to_dict(plain.conninfo()))

    def test_required_needs_a_ca(self):
        text = self.problems(NEST_DATABASE_URL=self.URL, NEST_DATABASE_TLS_REQUIRED="true")
        self.assertIn("needs sslmode=verify-full", text)
        self.assertIn("needs the CA", text)
        text = self.problems(
            NEST_DATABASE_URL=self.URL,
            NEST_DATABASE_TLS_REQUIRED="true",
            NEST_DATABASE_SSLMODE="verify-full",
        )
        self.assertIn("needs the CA", text)

    def test_required_refuses_weaker_modes(self):
        for mode in ("disable", "allow", "prefer", "require", "verify-ca"):
            with self.subTest(mode=mode):
                text = self.problems(
                    NEST_DATABASE_URL=self.URL,
                    NEST_DATABASE_TLS_REQUIRED="true",
                    NEST_DATABASE_SSLMODE=mode,
                    NEST_DATABASE_SSLROOTCERT_DATA=CA_PEM,
                )
                self.assertIn("needs sslmode=verify-full", text)

    def test_required_refuses_tls_settings_in_the_url(self):
        for query in (
            "sslmode=verify-full",
            "sslrootcert=/etc/ssl/ca.crt",
            "sslrootcert=system",
            "sslnegotiation=direct",
            "requiressl=1",
            "gssencmode=prefer",
        ):
            with self.subTest(query=query):
                text = self.problems(
                    NEST_DATABASE_URL=f"postgresql://nest:{PASSWORD}@postgres/nest?{query}",
                    NEST_DATABASE_TLS_REQUIRED="true",
                    NEST_DATABASE_SSLROOTCERT_DATA=CA_PEM,
                )
                self.assertIn("from the NEST_DATABASE_URL query", text)
                self.assertNotIn(PASSWORD, text)
                self.assertNotIn("/etc/ssl", text)

    def test_required_refuses_unix_sockets(self):
        for url in (
            "postgresql://nest@%2Fvar%2Frun%2Fpostgresql/nest",
            "postgresql://nest@postgres/nest?host=/var/run/postgresql",
            "postgresql://nest@postgres/nest?host=postgres,/tmp",
            "postgresql://nest@postgres/nest?host=@abstract",
        ):
            with self.subTest(url=url):
                text = self.problems(
                    NEST_DATABASE_URL=url,
                    NEST_DATABASE_TLS_REQUIRED="true",
                    NEST_DATABASE_SSLROOTCERT_DATA=CA_PEM,
                )
                self.assertIn("Unix socket", text)

    def test_required_is_a_boolean_and_needs_a_url(self):
        self.assertIn(
            "NEST_DATABASE_TLS_REQUIRED must be true or false",
            self.problems(NEST_DATABASE_URL=self.URL, NEST_DATABASE_TLS_REQUIRED="strict"),
        )
        self.assertIn(
            "NEST_DATABASE_TLS_REQUIRED have no effect without NEST_DATABASE_URL",
            self.problems(NEST_DATABASE_TLS_REQUIRED="true"),
        )

    def test_explicit_false_keeps_local_development(self):
        config = _load(
            NEST_DATABASE_URL=self.URL,
            NEST_DATABASE_TLS_REQUIRED="false",
            NEST_DATABASE_SSLMODE="disable",
        )
        self.assertFalse(config.tls_required)
        self.assertEqual(config.effective_sslmode, "disable")


class _FakeConnection:
    def __init__(self, client: bool, server: tuple | None):
        self.pgconn = SimpleNamespace(ssl_in_use=client)
        self.server = server
        self.queries: list[str] = []

    def execute(self, query: str):
        self.queries.append(query)
        return SimpleNamespace(fetchone=lambda: self.server)


def _fake(client: bool, server: tuple | None) -> tuple[_FakeConnection, psycopg.Connection]:
    conn = _FakeConnection(client, server)
    return conn, cast(psycopg.Connection, conn)


class RequireTLSTests(unittest.TestCase):
    """The post-connect check refuses a session either end reports unencrypted."""

    def database(self) -> Database:
        return Database(
            DatabaseConfig(url=Secret("postgresql://nest@db.example/nest"), tls_required=True)
        )

    def test_both_ends_must_report_encryption(self):
        database = self.database()
        state = database.require_tls(_fake(True, (True, "TLSv1.3", "X", 256))[1])
        self.assertEqual(state, SessionTLS(True, True, "TLSv1.3", "X", 256))
        for client, server in (
            (False, (True, "TLSv1.3", "X", 256)),
            (True, (False, None, None, None)),
            (True, None),
        ):
            with (
                self.subTest(client=client, server=server),
                self.assertRaisesRegex(DatabaseError, "is not encrypted"),
            ):
                database.require_tls(_fake(client, server)[1])

    def test_pooled_connections_are_checked_without_a_query(self):
        database = self.database()
        fake, conn = _fake(False, None)
        with self.assertRaisesRegex(DatabaseError, "NEST_DATABASE_TLS_REQUIRED=true"):
            database._configure_pooled(conn)
        self.assertEqual(fake.queries, [])
        fake, conn = _fake(True, None)
        database._configure_pooled(conn)
        self.assertEqual(fake.queries, [])


def _tls_url(host: str = "localhost") -> str:
    parts = urlsplit(TLS_URL)
    auth = parts.netloc.rsplit("@", 1)[0] + "@" if "@" in parts.netloc else ""
    return f"postgresql://{auth}{host}:{parts.port or 5432}{parts.path}"


def _run(module: str, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


class RequiredTLSServerTests(PostgresTLSTestCase):
    """`NEST_DATABASE_TLS_REQUIRED=true` against the real TLS-enabled server."""

    def setUp(self):
        super().setUp()
        # A throwaway database on the TLS server, so migrations run on a clean schema.
        name = f"nest_tls_{os.urandom(4).hex()}"
        admin = _tls_url()
        with psycopg.connect(
            admin, autocommit=True, sslmode="verify-full", sslrootcert=TLS_CA_FILE
        ) as conn:
            conn.execute(
                sql.SQL("CREATE DATABASE {} ENCODING UTF8 TEMPLATE template0").format(
                    sql.Identifier(name)
                )
            )
        self.addCleanup(self._drop, admin, name)
        parts = urlsplit(admin)
        self.url = f"{parts.scheme}://{parts.netloc}/{name}"
        self.settings = {
            "NEST_DATABASE_URL": self.url,
            "NEST_DATABASE_TLS_REQUIRED": "true",
            "NEST_DATABASE_SSLROOTCERT": TLS_CA_FILE,
            "NEST_DATABASE_CONNECT_TIMEOUT": "5",
        }

    @staticmethod
    def _drop(admin: str, name: str) -> None:
        with psycopg.connect(
            admin, autocommit=True, sslmode="verify-full", sslrootcert=TLS_CA_FILE
        ) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )

    def env(self, **overrides: str) -> dict[str, str]:
        return controller_environment(
            NEST_CONTROLLER_BIND="127.0.0.1:0", **{**self.settings, **overrides}
        )

    def test_pool_and_probe_are_encrypted_and_verified(self):
        database = Database(_load(**self.settings, NEST_DATABASE_POOL_MAX_SIZE="3"))
        database.open()
        self.addCleanup(database.close)
        with database.connection() as conn:
            state = session_tls(conn)
        self.assertTrue(state.encrypted)
        self.assertTrue(state.server_encrypted)
        self.assertTrue((state.version or "").startswith("TLSv1."))
        with database.connect() as direct:
            self.assertTrue(session_tls(direct).encrypted)

    def test_non_autocommit_connect_leaves_no_open_transaction(self):
        database = Database(_load(**self.settings))
        with database.connect(autocommit=False) as conn:
            self.assertEqual(conn.info.transaction_status, psycopg.pq.TransactionStatus.IDLE)

    def test_migrate_tls_status_and_controller_share_the_settings(self):
        env = self.env()
        upgrade = _run("nest.db.cli", "upgrade", env=env)
        self.assertEqual(upgrade.returncode, 0, upgrade.stderr)
        self.assertIn("Schema is at version", upgrade.stdout)
        verify = _run("nest.db.cli", "verify", env=env)
        self.assertEqual(verify.returncode, 0, verify.stderr)
        status = _run("nest.db.cli", "tls-status", env=env)
        self.assertEqual(status.returncode, 0, status.stderr)
        for line in (
            "sslmode:          verify-full",
            "tls_required:     true",
            "client_encrypted: true",
            "server_encrypted: true",
            "nest-db\ttrue\t1",
        ):
            self.assertIn(line, status.stdout)
        self.assertNotIn("\tfalse\t", status.stdout)
        # Never the password (the URL is printed redacted) or the CA content.
        password = urlsplit(TLS_URL).password or ""
        for output in (upgrade.stdout + upgrade.stderr, status.stdout + status.stderr):
            if password:
                self.assertNotIn(f":{password}@", output)
            self.assertNotIn("BEGIN CERTIFICATE", output)
        self.assertIn(":***@", status.stdout)

    def test_wrong_ca_fails_closed_for_every_client(self):
        env = self.env(NEST_DATABASE_SSLROOTCERT=TLS_OTHER_CA_FILE)
        for module, args in (
            ("nest.controller", ()),
            ("nest.db.cli", ("upgrade",)),
            ("nest.db.cli", ("tls-status",)),
        ):
            with self.subTest(module=module, args=args):
                result = _run(module, *args, env=env)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("certificate verify failed", result.stderr)

    def test_wrong_host_name_fails_closed(self):
        # The certificate names only DNS:localhost.
        parts = urlsplit(self.url)
        url = self.url.replace(f"@{parts.hostname}:", "@127.0.0.1:")
        env = self.env(NEST_DATABASE_URL=url)
        for module, args in (("nest.controller", ()), ("nest.db.cli", ("upgrade",))):
            with self.subTest(module=module):
                result = _run(module, *args, env=env)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("does not match host name", result.stderr)

    def test_weaker_settings_are_a_config_error_before_connecting(self):
        result = _run("nest.db.cli", "upgrade", env=self.env(NEST_DATABASE_SSLMODE="require"))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("needs sslmode=verify-full", result.stderr)

    def test_libpq_environment_does_not_weaken_the_settings(self):
        # PG* variables apply only to keywords the conninfo leaves out; Nest always
        # passes sslmode and sslrootcert, so these cannot lower verification.
        env = self.env()
        env.update(PGSSLMODE="disable", PGSSLROOTCERT=TLS_OTHER_CA_FILE)
        result = _run("nest.db.cli", "tls-status", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("server_encrypted: true", result.stdout)


class TLSDisabledServerTests(PostgresTestCase):
    """The plain test server has TLS off: required TLS must refuse it."""

    def setUp(self):
        super().setUp()
        with connect(ADMIN_URL) as conn:
            if conn.execute("SHOW ssl").fetchone() == ("on",):
                self.skipTest("the plain test server accepts TLS")
        self.url = self.database()

    def test_required_tls_refuses_a_server_without_tls(self):
        if not TLS_CA_FILE:
            self.skipTest("set NEST_TEST_TLS_CA_FILE")
        env = controller_environment(
            NEST_CONTROLLER_BIND="127.0.0.1:0",
            NEST_DATABASE_URL=self.url,
            NEST_DATABASE_TLS_REQUIRED="true",
            NEST_DATABASE_SSLROOTCERT=TLS_CA_FILE,
            NEST_DATABASE_CONNECT_TIMEOUT="5",
        )
        for module, args in (("nest.controller", ()), ("nest.db.cli", ("upgrade",))):
            with self.subTest(module=module):
                result = _run(module, *args, env=env)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("does not support SSL", result.stderr)

    def test_post_connect_check_refuses_plaintext(self):
        # A configuration the loader would refuse, built directly, to prove the
        # runtime check holds on its own.
        database = Database(
            DatabaseConfig(url=Secret(self.url), sslmode="disable", tls_required=True)
        )
        with self.assertRaisesRegex(DatabaseError, "is not encrypted"):
            database.connect()
        with self.assertRaisesRegex(DatabaseError, "is not encrypted"):
            database.open()

    def test_tls_status_reports_plaintext_and_fails(self):
        env = controller_environment(NEST_DATABASE_URL=self.url, NEST_DATABASE_SSLMODE="disable")
        result = _run("nest.db.cli", "tls-status", env=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("server_encrypted: false", result.stdout)
        self.assertIn("tls_required:     false", result.stdout)
        self.assertIn("This session is not encrypted", result.stderr)


if __name__ == "__main__":
    unittest.main()
