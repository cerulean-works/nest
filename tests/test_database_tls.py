"""Verified PostgreSQL TLS: `NEST_DATABASE_TLS_REQUIRED` and `nest-db tls-status` (#127).

Configuration tests need no server. `HandshakeTests` run a local socket that speaks
PostgreSQL's TLS negotiation with throwaway certificates, so an expired certificate
and a server without TLS can be presented to the real libpq. `RequiredTLSServerTests`
use the real TLS-enabled PostgreSQL of `postgres_fixture` (CI starts one), and
`RequiredTLSPlainServerTests` the plain one. These are `unittest` cases so they also
run inside the Controller image, where PostgreSQL tests skip.
"""

import datetime
import logging
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from postgres_fixture import (
    ADMIN_URL,
    TLS_CA_FILE,
    TLS_OTHER_CA_FILE,
    TLS_URL,
    PostgresTestCase,
    PostgresTLSTestCase,
    connect,
)
from test_controller import controller_at_free_port, controller_environment

from nest.config import (
    LIBPQ_TLS_ENVIRONMENT,
    ConfigError,
    DatabaseConfig,
    Secret,
    load_controller_config,
    load_database_config,
)
from nest.db import Database, DatabaseError, Transport

PASSWORD = "tls-db-secret-7f3a"


@contextmanager
def _without_libpq_tls_environment():
    """Removes libpq's own TLS variables for the block (empty values are invalid)."""
    saved = {name: os.environ.pop(name) for name in LIBPQ_TLS_ENVIRONMENT if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


class RequiredTLSConfigTests(unittest.TestCase):
    """`NEST_DATABASE_TLS_REQUIRED=true` accepts only verify-full with a named CA."""

    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(directory))
        self.ca = directory / "ca.crt"
        self.ca.write_text("-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n")
        self.url = f"postgresql://nest:{PASSWORD}@nest-postgres-main:5432/nest"

    def problems(self, settings) -> str:
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(settings)
        text = str(caught.exception)
        self.assertNotIn(PASSWORD, text)
        return text

    def test_requires_a_database_url(self):
        text = self.problems({"NEST_DATABASE_TLS_REQUIRED": "true"})
        self.assertIn("NEST_DATABASE_TLS_REQUIRED have no effect without NEST_DATABASE_URL", text)
        self.assertIn(
            "NEST_DATABASE_TLS_REQUIRED must be true or false",
            self.problems({"NEST_DATABASE_URL": self.url, "NEST_DATABASE_TLS_REQUIRED": "maybe"}),
        )

    def test_requires_verify_full_and_a_ca(self):
        text = self.problems({"NEST_DATABASE_URL": self.url, "NEST_DATABASE_TLS_REQUIRED": "true"})
        self.assertIn("requires sslmode=verify-full", text)
        self.assertIn("not the libpq default (prefer)", text)
        self.assertIn("NEST_DATABASE_SSLROOTCERT or NEST_DATABASE_SSLROOTCERT_DATA", text)

    def test_weaker_modes_are_refused_even_with_a_ca(self):
        for mode in ("disable", "allow", "prefer", "require", "verify-ca"):
            with self.subTest(mode=mode):
                text = self.problems(
                    {
                        "NEST_DATABASE_URL": self.url,
                        "NEST_DATABASE_TLS_REQUIRED": "true",
                        "NEST_DATABASE_SSLROOTCERT": str(self.ca),
                        "NEST_DATABASE_SSLMODE": mode,
                    }
                )
                self.assertIn("requires sslmode=verify-full (server certificate and host", text)
        text = self.problems(
            {
                "NEST_DATABASE_URL": self.url + "?sslmode=require",
                "NEST_DATABASE_TLS_REQUIRED": "true",
            }
        )
        self.assertIn("not require", text)

    def test_a_ca_alone_selects_verify_full(self):
        for settings in (
            {"NEST_DATABASE_SSLROOTCERT": str(self.ca)},
            {"NEST_DATABASE_SSLROOTCERT_DATA": self.ca.read_text()},
            {"NEST_DATABASE_SSLROOTCERT": str(self.ca), "NEST_DATABASE_SSLMODE": "verify-full"},
        ):
            with self.subTest(settings=sorted(settings)), _without_libpq_tls_environment():
                config = load_controller_config(
                    {
                        "NEST_DATABASE_URL": self.url,
                        "NEST_DATABASE_TLS_REQUIRED": "true",
                        **settings,
                    }
                )
                assert config.database is not None
                self.assertTrue(config.database.tls_required)
                self.assertEqual(config.database.effective_sslmode, "verify-full")
                self.assertIs(config.database.summary()["tls_required"], True)

    def test_url_query_settings_are_accepted(self):
        url = f"{self.url}?sslmode=verify-full&sslrootcert={self.ca}"
        with _without_libpq_tls_environment():
            config = load_controller_config(
                {"NEST_DATABASE_URL": url, "NEST_DATABASE_TLS_REQUIRED": "true"}
            )
        assert config.database is not None
        self.assertTrue(config.database.tls_required)

    def test_a_unix_socket_is_refused(self):
        # libpq never negotiates TLS on a Unix socket, whatever sslmode says.
        for url in (
            "postgresql://nest@/nest?host=/var/run/postgresql",
            "postgresql://nest@/nest?host=@abstract",
            # The query's host overrides the URL's in libpq.
            "postgresql://nest@db.internal/nest?host=/var/run/postgresql",
            # libpq percent-decodes the URL host into a socket path.
            "postgresql://nest@%2Fvar%2Frun%2Fpostgresql/nest",
        ):
            with self.subTest(url=url):
                text = self.problems(
                    {
                        "NEST_DATABASE_URL": url,
                        "NEST_DATABASE_TLS_REQUIRED": "true",
                        "NEST_DATABASE_SSLROOTCERT": str(self.ca),
                    }
                )
                self.assertIn("a TCP host name in NEST_DATABASE_URL, not a Unix socket", text)

    def test_gssapi_encryption_is_refused(self):
        for value in ("prefer", "require", "allow"):
            with self.subTest(value=value):
                text = self.problems(
                    {
                        "NEST_DATABASE_URL": f"{self.url}?gssencmode={value}",
                        "NEST_DATABASE_TLS_REQUIRED": "true",
                        "NEST_DATABASE_SSLROOTCERT": str(self.ca),
                    }
                )
                self.assertIn("gssencmode=disable (or unset)", text)
        with _without_libpq_tls_environment():
            config = load_controller_config(
                {
                    "NEST_DATABASE_URL": f"{self.url}?gssencmode=disable",
                    "NEST_DATABASE_TLS_REQUIRED": "true",
                    "NEST_DATABASE_SSLROOTCERT": str(self.ca),
                }
            )
        assert config.database is not None
        self.assertIn("gssencmode=disable", Database(config.database).conninfo())

    def test_libpq_tls_variables_must_be_unset(self):
        for name in LIBPQ_TLS_ENVIRONMENT:
            with self.subTest(name=name):
                text = self.problems(
                    {
                        "NEST_DATABASE_URL": self.url,
                        "NEST_DATABASE_TLS_REQUIRED": "true",
                        "NEST_DATABASE_SSLROOTCERT": str(self.ca),
                        name: "disable",
                    }
                )
                self.assertIn(f"to be the only TLS settings; unset {name}", text)

    def test_default_is_unchanged(self):
        # Local and non-hosted deployments keep libpq's default.
        config = load_controller_config({"NEST_DATABASE_URL": self.url, "PGSSLMODE": "disable"})
        assert config.database is not None
        self.assertFalse(config.database.tls_required)
        self.assertIsNone(config.database.effective_sslmode)

    def test_controller_and_nest_db_read_the_same_policy(self):
        # The migrate service runs nest-db; it must apply the Controller's policy.
        settings = {
            "NEST_DATABASE_URL": self.url,
            "NEST_DATABASE_TLS_REQUIRED": "true",
            "NEST_DATABASE_SSLROOTCERT": str(self.ca),
        }
        with _without_libpq_tls_environment():
            controller = load_controller_config(settings).database
            migrate = load_database_config(settings)
        self.assertEqual(controller, migrate)
        with self.assertRaises(ConfigError) as caught:
            load_database_config({**settings, "NEST_DATABASE_SSLMODE": "require"})
        self.assertIn("requires sslmode=verify-full", str(caught.exception))


class InternalCAConfigTests(unittest.TestCase):
    """#432: `NEST_DATABASE_INTERNAL_CA_FILE`, the local-db server's internal CA, is the
    CA only when nothing else names one, and only when its file exists."""

    def setUp(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(directory))
        self.internal = directory / "internal-ca.crt"
        self.internal.write_text(
            "-----BEGIN CERTIFICATE-----\ninternal\n-----END CERTIFICATE-----\n"
        )
        self.operator = directory / "operator-ca.crt"
        self.operator.write_text(self.internal.read_text())
        self.url = "postgresql://nest@postgres:5432/nest"
        self.missing = str(directory / "absent" / "ca.crt")

    def load(self, **settings):
        with _without_libpq_tls_environment():
            config = load_database_config({"NEST_DATABASE_URL": self.url, **settings})
        assert config is not None
        return config

    def test_internal_ca_selects_verify_full(self):
        for required in ({}, {"NEST_DATABASE_TLS_REQUIRED": "true"}):
            with self.subTest(required=required):
                config = self.load(NEST_DATABASE_INTERNAL_CA_FILE=str(self.internal), **required)
                self.assertEqual(config.sslrootcert, str(self.internal))
                self.assertEqual(config.effective_sslmode, "verify-full")
                self.assertIn(f"sslrootcert={self.internal}", Database(config).conninfo())

    def test_an_explicit_ca_overrides_it(self):
        inline = self.operator.read_text()
        for settings, expected in (
            ({"NEST_DATABASE_SSLROOTCERT": str(self.operator)}, str(self.operator)),
            ({"NEST_DATABASE_SSLROOTCERT_DATA": inline}, None),
        ):
            with self.subTest(settings=sorted(settings)):
                config = self.load(NEST_DATABASE_INTERNAL_CA_FILE=str(self.internal), **settings)
                self.assertEqual(config.sslrootcert, expected)
                self.assertEqual(config.sslrootcert_data, inline if expected is None else None)
        url_ca = self.load(
            NEST_DATABASE_URL=f"{self.url}?sslmode=verify-full&sslrootcert={self.operator}",
            NEST_DATABASE_INTERNAL_CA_FILE=str(self.internal),
        )
        self.assertIsNone(url_ca.sslrootcert)

    def test_an_explicit_weaker_sslmode_is_not_upgraded(self):
        for settings in (
            {"NEST_DATABASE_SSLMODE": "require"},
            {"NEST_DATABASE_URL": f"{self.url}?sslmode=prefer"},
        ):
            with self.subTest(settings=sorted(settings)):
                config = self.load(NEST_DATABASE_INTERNAL_CA_FILE=str(self.internal), **settings)
                self.assertIsNone(config.sslrootcert)
        verify_ca = self.load(
            NEST_DATABASE_INTERNAL_CA_FILE=str(self.internal), NEST_DATABASE_SSLMODE="verify-ca"
        )
        self.assertEqual(verify_ca.sslrootcert, str(self.internal))

    def test_a_missing_file_is_no_ca(self):
        # No local-db server (an external database): nothing was written.
        config = self.load(NEST_DATABASE_INTERNAL_CA_FILE=self.missing)
        self.assertIsNone(config.sslrootcert)
        self.assertIsNone(config.effective_sslmode)
        with _without_libpq_tls_environment(), self.assertRaises(ConfigError) as caught:
            load_database_config(
                {
                    "NEST_DATABASE_URL": self.url,
                    "NEST_DATABASE_TLS_REQUIRED": "true",
                    "NEST_DATABASE_INTERNAL_CA_FILE": self.missing,
                }
            )
        self.assertIn("local-db server's internal CA", str(caught.exception))

    def test_set_without_a_database_is_not_a_stray_setting(self):
        # compose.dokploy.yaml sets it for every deployment, with or without a database.
        config = load_controller_config({"NEST_DATABASE_INTERNAL_CA_FILE": self.missing})
        self.assertIsNone(config.database)


class TransportTests(unittest.TestCase):
    """The connection check after libpq connects; it never trusts settings alone."""

    def database(self, *, tls_required: bool) -> Database:
        return Database(
            DatabaseConfig(
                url=Secret(f"postgresql://nest:{PASSWORD}@db.internal/nest"),
                tls_required=tls_required,
            )
        )

    def fake_connection(self, row, *, client_tls: bool = True):
        conn = mock.Mock()
        conn.execute.return_value.fetchone.return_value = row
        conn.pgconn.ssl_in_use = client_tls
        return conn

    def test_libpq_must_also_report_tls(self):
        # Defense in depth: the client's own view (PQsslInUse) must agree.
        row = (True, "TLSv1.3", "TLS_AES_256_GCM_SHA384", 256)
        with self.assertRaisesRegex(DatabaseError, r"does not use TLS \(libpq\)"):
            self.database(tls_required=True).transport(self.fake_connection(row, client_tls=False))
        self.assertTrue(
            self.database(tls_required=False)
            .transport(self.fake_connection(row, client_tls=False))
            .encrypted
        )

    def test_an_unencrypted_connection_is_refused_when_required(self):
        database = self.database(tls_required=True)
        for row in ((False, None, None, None), None):
            with self.subTest(row=row), self.assertRaises(DatabaseError) as caught:
                database.transport(self.fake_connection(row))
            self.assertIn("is not encrypted (pg_stat_ssl)", str(caught.exception))
            self.assertNotIn(PASSWORD, str(caught.exception))

    def test_each_pooled_connection_is_checked_and_left_idle(self):
        database = self.database(tls_required=True)
        good = self.fake_connection((True, "TLSv1.3", "TLS_AES_256_GCM_SHA384", 256))
        database._require_tls(good)
        good.rollback.assert_called_once()
        with self.assertRaisesRegex(DatabaseError, "is not encrypted"):
            database._require_tls(self.fake_connection((False, None, None, None)))

    def test_an_unreadable_state_fails_closed_only_when_required(self):
        import psycopg

        conn = mock.Mock()
        conn.execute.side_effect = psycopg.OperationalError("boom")
        with self.assertRaisesRegex(DatabaseError, "check the TLS state"):
            self.database(tls_required=True).transport(conn)
        self.assertEqual(
            self.database(tls_required=False).transport(conn), Transport(encrypted=None)
        )

    def test_describe(self):
        self.assertEqual(Transport(encrypted=None).describe(), "unknown")
        self.assertEqual(Transport(encrypted=False).describe(), "off")
        self.assertEqual(
            Transport(True, "TLSv1.3", "TLS_AES_256_GCM_SHA384", 256).describe(),
            "TLSv1.3/TLS_AES_256_GCM_SHA384",
        )


def _make_pki(directory: Path, *, expired: bool) -> tuple[Path, Path, Path]:
    """A CA and a `localhost` leaf, valid or expired yesterday; returns ca, cert, key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Nest TLS test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=3))
        .not_valid_after(now + datetime.timedelta(days=3))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    end = now - datetime.timedelta(days=1) if expired else now + datetime.timedelta(days=1)
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=2))
        .not_valid_after(end)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    paths = directory / "ca.crt", directory / "server.crt", directory / "server.key"
    paths[0].write_bytes(ca.public_bytes(pem))
    paths[1].write_bytes(leaf.public_bytes(pem))
    paths[2].write_bytes(
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    paths[2].chmod(0o600)
    return paths


class _NegotiatingServer:
    """
    Answers PostgreSQL's SSLRequest on 127.0.0.1: `S` and a TLS handshake with the
    given certificate, or `N` (no TLS) when there is none. Nothing after the
    handshake is served; libpq's verification is what is under test.
    """

    SSL_REQUEST = (8).to_bytes(4, "big") + (80877103).to_bytes(4, "big")

    def __init__(self, cert: Path | None = None, key: Path | None = None):
        self.context = None
        if cert is not None and key is not None:
            self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.context.load_cert_chain(cert, key)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                try:
                    if conn.recv(8) != self.SSL_REQUEST:
                        continue
                    if self.context is None:
                        conn.sendall(b"N")
                        conn.recv(1024)
                        continue
                    conn.sendall(b"S")
                    with self.context.wrap_socket(conn, server_side=True) as tls:
                        tls.recv(1024)
                except OSError, ssl.SSLError:
                    continue

    def close(self) -> None:
        self.listener.close()
        self.thread.join(timeout=5)


class HandshakeTests(unittest.TestCase):
    """Real libpq against certificates no test server can be configured with."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.directory))

    def open(self, server: _NegotiatingServer, ca: Path) -> None:
        self.addCleanup(server.close)
        with _without_libpq_tls_environment():
            config = load_database_config(
                {
                    "NEST_DATABASE_URL": f"postgresql://nest:{PASSWORD}@localhost:{server.port}/nest",
                    "NEST_DATABASE_TLS_REQUIRED": "true",
                    "NEST_DATABASE_SSLROOTCERT": str(ca),
                    "NEST_DATABASE_CONNECT_TIMEOUT": "5",
                }
            )
        Database(config).open()

    def test_an_expired_certificate_is_refused(self):
        ca, cert, key = _make_pki(self.directory, expired=True)
        with self.assertRaises(DatabaseError) as caught:
            self.open(_NegotiatingServer(cert, key), ca)
        self.assertIn("certificate verify failed", str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))
        # Control: the same chain, unexpired, passes verification. The fixture
        # serves nothing after the handshake, so the connection then fails later.
        valid = self.directory / "valid"
        valid.mkdir()
        ca, cert, key = _make_pki(valid, expired=False)
        with self.assertRaises(DatabaseError) as caught:
            self.open(_NegotiatingServer(cert, key), ca)
        self.assertNotIn("certificate verify failed", str(caught.exception))

    def test_a_server_without_tls_is_refused(self):
        ca, _, _ = _make_pki(self.directory, expired=False)
        with self.assertRaises(DatabaseError) as caught:
            self.open(_NegotiatingServer(), ca)
        self.assertIn("server does not support SSL", str(caught.exception))


def _tls_url(host: str = "localhost", database: str | None = None) -> str:
    parts = urlsplit(TLS_URL)
    auth = parts.netloc.rsplit("@", 1)[0] + "@" if "@" in parts.netloc else ""
    return f"postgresql://{auth}{host}:{parts.port or 5432}/{database or parts.path.lstrip('/')}"


class RequiredTLSServerTests(PostgresTLSTestCase):
    """`NEST_DATABASE_TLS_REQUIRED=true` against a real TLS-enabled PostgreSQL."""

    def setUp(self):
        super().setUp()
        self.enterContext(_without_libpq_tls_environment())

    def config(self, url: str, **settings: str) -> DatabaseConfig:
        return load_database_config(
            {
                "NEST_DATABASE_URL": url,
                "NEST_DATABASE_TLS_REQUIRED": "true",
                "NEST_DATABASE_CONNECT_TIMEOUT": "5",
                **settings,
            }
        )

    def fresh_database(self) -> str:
        """A new database on the TLS server, dropped afterwards; returns its name."""
        import uuid

        from psycopg import sql

        name = f"nest_tls_{uuid.uuid4().hex[:12]}"
        admin = _tls_url()
        import psycopg
        from psycopg.conninfo import make_conninfo

        admin = make_conninfo(admin, sslmode="verify-full", sslrootcert=TLS_CA_FILE)

        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(
                    sql.Identifier(name)
                )
            )

        def drop():
            with psycopg.connect(admin, autocommit=True) as conn:
                conn.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                    (name,),
                )
                conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))

        self.addCleanup(drop)
        return name

    def test_pool_connections_are_encrypted_and_logged(self):
        database = Database(self.config(_tls_url(), NEST_DATABASE_SSLROOTCERT=TLS_CA_FILE))
        with self.assertLogs("nest.db", logging.INFO) as logs:
            database.open()
        self.addCleanup(database.close)
        with database.connection() as conn:
            transport = database.transport(conn)
        self.assertTrue(transport.encrypted)
        self.assertTrue((transport.version or "").startswith("TLSv1."))
        line = next(m for m in logs.output if "Database connected" in m)
        self.assertIn("sslmode=verify-full tls=TLSv1.", line)
        self.assertIn("tls_required=true", line)
        self.assertNotIn("may be unencrypted", "\n".join(logs.output))

    def test_wrong_ca_and_wrong_host_name_are_refused(self):
        for url, ca, message in (
            (_tls_url(), TLS_OTHER_CA_FILE, "certificate verify failed"),
            # The certificate names only DNS:localhost.
            (_tls_url("127.0.0.1"), TLS_CA_FILE, "does not match host name"),
        ):
            with self.subTest(message=message):
                database = Database(self.config(url, NEST_DATABASE_SSLROOTCERT=ca))
                with self.assertRaisesRegex(DatabaseError, message):
                    database.open()

    def nest_db(self, *args: str, **settings: str) -> subprocess.CompletedProcess:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("NEST_DATABASE_") and k not in LIBPQ_TLS_ENVIRONMENT
        }
        env.update(settings)
        return subprocess.run(
            [sys.executable, "-m", "nest.db.cli", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_migrate_tls_status_and_controller_share_the_verified_path(self):
        url = _tls_url(database=self.fresh_database())
        password = urlsplit(url).password or ""
        settings = {
            "NEST_DATABASE_URL": url,
            "NEST_DATABASE_TLS_REQUIRED": "true",
            "NEST_DATABASE_SSLROOTCERT": TLS_CA_FILE,
        }
        upgraded = self.nest_db("upgrade", **settings)
        self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
        self.assertIn("applied 0001_providers_and_jobs", upgraded.stdout)
        status = self.nest_db("tls-status", **settings)
        self.assertEqual(status.returncode, 0, status.stderr)
        lines = dict(line.split(": ", 1) for line in status.stdout.splitlines())
        self.assertEqual(lines["sslmode"], "verify-full")
        self.assertEqual(lines["server_ssl"], "on")
        self.assertEqual(lines["encrypted"], "true")
        self.assertEqual(lines["verified"], "true")
        self.assertEqual(lines["tls_required"], "true")
        self.assertTrue(lines["protocol"].startswith("TLSv1."))
        self.assertIn(":***@", lines["database"])
        if password and password != urlsplit(url).username:
            self.assertNotIn(password, status.stdout + status.stderr)
        # The same settings, with the CA swapped, stop both with the same verdict.
        for command in ("upgrade", "verify", "tls-status"):
            with self.subTest(command=command):
                result = self.nest_db(
                    command, **{**settings, "NEST_DATABASE_SSLROOTCERT": TLS_OTHER_CA_FILE}
                )
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertIn("certificate verify failed", result.stderr)

        # The Controller serves with the same settings, and stops with the wrong CA.
        with controller_at_free_port(**settings) as (process, _, _):
            self.assertIsNone(process.poll())
        refused = subprocess.run(
            [sys.executable, "-m", "nest.controller"],
            env=controller_environment(
                NEST_CONTROLLER_BIND="127.0.0.1:0",
                **{**settings, "NEST_DATABASE_SSLROOTCERT": TLS_OTHER_CA_FILE},
            ),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(refused.returncode, 3, refused.stderr)
        self.assertIn("certificate verify failed", refused.stderr)


class RequiredTLSPlainServerTests(PostgresTestCase):
    """The plain test server has no TLS: a required connection must never be made."""

    def setUp(self):
        super().setUp()
        with connect(ADMIN_URL) as conn:
            if conn.execute("SHOW ssl").fetchone() == ("on",):
                self.skipTest("the plain test server accepts TLS")

    def test_verify_full_refuses_a_server_without_tls(self):
        url = self.database()
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(directory))
        ca, _, _ = _make_pki(directory, expired=False)
        with _without_libpq_tls_environment():
            config = load_database_config(
                {
                    "NEST_DATABASE_URL": url,
                    "NEST_DATABASE_TLS_REQUIRED": "true",
                    "NEST_DATABASE_SSLROOTCERT": str(ca),
                }
            )
        with self.assertRaisesRegex(DatabaseError, "server does not support SSL"):
            Database(config).open()

    def test_the_connection_check_refuses_plaintext_whatever_the_settings(self):
        # Defense in depth: even a configuration that bypassed the loader (here,
        # tls_required without verify-full) cannot use an unencrypted connection.
        url = self.database()
        database = Database(DatabaseConfig(url=Secret(url), tls_required=True))
        # libpq's own view refuses it first; the pg_stat_ssl check is covered with a
        # fake connection in TransportTests.
        with self.assertRaisesRegex(DatabaseError, r"does not use TLS \(libpq\)"):
            database.open()
        with self.assertRaisesRegex(DatabaseError, r"does not use TLS \(libpq\)"):
            database.connect(autocommit=False)
        # Without the requirement the same connection works and reports tls=off.
        plain = Database(DatabaseConfig(url=Secret(url)))
        with self.assertLogs("nest.db", logging.INFO) as logs:
            plain.open()
        self.addCleanup(plain.close)
        self.assertIn("tls=off tls_required=false", "\n".join(logs.output))

    def test_tls_status_reports_an_unverified_connection(self):
        url = self.database()
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("NEST_DATABASE_") and k not in LIBPQ_TLS_ENVIRONMENT
        }
        env["NEST_DATABASE_URL"] = url
        result = subprocess.run(
            [sys.executable, "-m", "nest.db.cli", "tls-status"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("encrypted: false", result.stdout)
        self.assertIn("verified: false", result.stdout)
        self.assertIn("not both encrypted and verified", result.stderr)


if __name__ == "__main__":
    unittest.main()
