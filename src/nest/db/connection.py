"""PostgreSQL connections and the Controller's connection pool."""

from __future__ import annotations

import ipaddress
import logging
import math
import re
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Self
from urllib.parse import parse_qsl, urlsplit
from weakref import WeakKeyDictionary

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import ConnectionPool, PoolTimeout

from .._logging import get_logger, register_secret
from ..config import DatabaseConfig
from ..runtime_files import private_directory, write_private_file

logger = get_logger("nest.db")

UNENCRYPTED_SSLMODES = (None, "disable", "allow", "prefer")
"""`sslmode` values that do not guarantee an encrypted, verified connection."""


@dataclass(frozen=True)
class Transport:
    """
    How one connection reaches PostgreSQL, as the server's `pg_stat_ssl` reports it.

    Attributes:
        encrypted (`bool | None`): Whether the connection uses TLS; `None` when the
            server's view could not be read.
        version (`str | None`): TLS protocol version, such as `TLSv1.3`.
        cipher (`str | None`): Cipher suite name.
        bits (`int | None`): Cipher key length.
    """

    encrypted: bool | None
    version: str | None = None
    cipher: str | None = None
    bits: int | None = None

    def describe(self) -> str:
        """`off`, `unknown`, or the protocol and cipher, for logs."""
        if self.encrypted is None:
            return "unknown"
        if not self.encrypted:
            return "off"
        return f"{self.version}/{self.cipher}"


class DatabaseError(RuntimeError):
    """
    The database is unreachable, misconfigured, or has the wrong schema.

    Messages are actionable and never contain the database password or any value
    from the URL's query string.

    Attributes:
        sqlstate (`str | None`): The driver error's SQLSTATE, such as `40P01` for a
            deadlock, when one caused it.
        constraint (`str | None`): The constraint or trigger name the driver
            reported, when one caused it.
    """

    sqlstate: str | None = None
    constraint: str | None = None


_QUOTED = re.compile(r"\"([^\"]*)\"|'([^']*)'")


class _ScrubFilter(logging.Filter):
    """Applies a scrubber to records from psycopg's pool, which logs libpq errors."""

    def __init__(self, scrub):
        super().__init__()
        self.scrub = scrub

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.scrub(record.getMessage())
        record.args = None
        return True


_after_commit: WeakKeyDictionary[psycopg.Connection, list[Callable[[], None]]] = WeakKeyDictionary()


def after_commit(conn: psycopg.Connection, call: Callable[[], None]) -> None:
    """
    Runs `call` after the transaction of `conn` commits.

    The call runs when the block of [`db.Database.connection`] that lent `conn`
    ends without an error, which is after the pool committed the transaction. It
    is dropped when the transaction rolls back or when the commit itself fails,
    so nothing is done for a change that did not happen.
    """
    _after_commit.setdefault(conn, []).append(call)


def _is_loopback(host: str | None) -> bool:
    if not host or host.startswith("/") or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Database:
    """
    Connects to the externally managed PostgreSQL database named by a
    [`config.DatabaseConfig`].

    Nest never creates the server or the database. [`db.Database.open`] fails with
    [`db.DatabaseError`] when the database cannot be reached; callers must not fall
    back to another store.

    Args:
        config ([`config.DatabaseConfig`]): Validated database settings.
        application_name (`str`, *optional*): Name shown in `pg_stat_activity`.
    """

    def __init__(self, config: DatabaseConfig, *, application_name: str = "nest-controller"):
        self.config = config
        self.application_name = application_name
        self._pool: ConnectionPool | None = None
        self._password: str | None = None
        if config.password is not None:
            self._password = config.password.reveal()
        elif config.password_file:
            with open(config.password_file) as handle:
                self._password = handle.read().strip()
        self._ssl_files = self._ssl_paths(config)
        parts = urlsplit(config.url.reveal())
        self._secrets = [
            value
            for value in (self._password, parts.password, *(v for _, v in parse_qsl(parts.query)))
            if value
        ]
        # Quoted strings libpq may echo that are not secret: query keys, the host
        # and port, and file paths from the NEST_DATABASE_* variables.
        self._safe = {key for key, _ in parse_qsl(parts.query)} | {
            str(value)
            for value in (
                parts.hostname,
                parts.port,
                *self._ssl_files.values(),
                config.password_file,
            )
            if value
        }
        for secret in (self._password, parts.password):
            if secret:
                register_secret(secret)
        if config.sslkey_data is not None:
            register_secret(config.sslkey_data.reveal())
        self._pool_filter = _ScrubFilter(self.scrub)

    @staticmethod
    def _ssl_paths(config: DatabaseConfig) -> dict[str, str]:
        """
        Returns libpq's TLS file settings, writing inline values to private files.

        libpq accepts only paths, so a CA bundle, client certificate or client key
        given in a `NEST_DATABASE_*_DATA` setting is written to a new `0700` runtime
        directory (mode `0600` files) each time the database is opened.
        """
        paths = {
            key: value
            for key in ("sslrootcert", "sslcert", "sslkey")
            if (value := getattr(config, key)) is not None
        }
        inline = {
            "sslrootcert": config.sslrootcert_data,
            "sslcert": config.sslcert_data,
            "sslkey": config.sslkey_data.reveal() if config.sslkey_data is not None else None,
        }
        if any(inline.values()):
            directory = private_directory("nest-db-tls-")
            for key, content in inline.items():
                if content is not None:
                    paths[key] = write_private_file(directory, key, content)
        return paths

    def conninfo(self) -> str:
        """
        Returns the libpq connection string, including TLS and timeout settings.

        The result can contain the password; never log it.
        """
        settings: dict[str, object] = {
            "application_name": self.application_name,
            "connect_timeout": max(1, math.ceil(self.config.connect_timeout)),
            # Text columns always decode as str, even on a SQL_ASCII server.
            "client_encoding": "UTF8",
        }
        if self.config.sslmode is not None:
            settings["sslmode"] = self.config.sslmode
        if self.config.tls_required:
            # Never GSSAPI encryption instead of TLS (the configuration allows only
            # `disable` in the URL, so this never contradicts it).
            settings["gssencmode"] = "disable"
        settings.update(self._ssl_files)
        if self._password is not None:
            settings["password"] = self._password
        return make_conninfo(self.config.url.reveal(), **settings)

    def describe(self) -> str:
        """Returns the redacted URL, for messages and logs."""
        return self.config.redacted_url

    def scrub(self, text: str) -> str:
        """
        Removes the password and URL query values from a driver or server message.

        libpq and PostgreSQL quote the values they reject, so every quoted string is
        masked unless it is a query key, the host, the port, or a configured file
        path. The password and each query value are also masked wherever they appear
        as a whole word.
        """
        text = " ".join(text.split())

        def quoted(match: re.Match) -> str:
            value = match[1] if match[1] is not None else match[2]
            return match[0] if value in self._safe else '"***"'

        text = _QUOTED.sub(quoted, text)
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = re.sub(rf"(?<![\w-]){re.escape(secret)}(?![\w-])", "***", text)
        return text

    def _error(self, action: str, exc: BaseException) -> DatabaseError:
        detail = self.scrub(str(exc)) or type(exc).__name__
        return DatabaseError(
            f"Cannot {action} PostgreSQL at {self.describe()}: {detail}. Check NEST_DATABASE_URL, "
            "the database's network access and credentials, and the NEST_DATABASE_SSL* settings"
        )

    def connect(self, *, autocommit: bool = True) -> psycopg.Connection:
        """
        Opens one connection outside the pool, as `nest-db` does.

        Args:
            autocommit (`bool`, *optional*, defaults to `True`): Connection mode.
                Use explicit `connection.transaction()` blocks for atomic work.

        Raises:
            [`db.DatabaseError`]: If the connection fails.
        """
        try:
            conn = psycopg.connect(self.conninfo(), autocommit=autocommit)
        except psycopg.Error as exc:
            raise self._error("connect to", exc) from None
        if self.config.tls_required:
            try:
                self.transport(conn)
                if not autocommit:
                    conn.rollback()
            except BaseException:
                conn.close()
                raise
        return conn

    def transport(self, conn: psycopg.Connection) -> Transport:
        """
        Reports how `conn` reaches the server, from the server's own `pg_stat_ssl`.

        It is the evidence that a connection is encrypted, rather than the client's
        settings. Nothing in the result is secret.

        Raises:
            [`db.DatabaseError`]: With `NEST_DATABASE_TLS_REQUIRED=true`, if the
                connection is not encrypted or its state cannot be read.
        """
        try:
            row = conn.execute(
                "SELECT ssl, version, cipher, bits FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
            ).fetchone()
        except psycopg.Error as exc:
            if self.config.tls_required:
                raise self._error("check the TLS state of the connection to", exc) from None
            return Transport(encrypted=None)
        transport = (
            Transport(encrypted=bool(row[0]), version=row[1], cipher=row[2], bits=row[3])
            if row is not None
            else Transport(encrypted=None)
        )
        if self.config.tls_required and not conn.pgconn.ssl_in_use:
            # libpq's own view (PQsslInUse), checked alongside the server's.
            raise DatabaseError(
                f"The connection to PostgreSQL at {self.describe()} does not use TLS "
                "(libpq), but NEST_DATABASE_TLS_REQUIRED=true; refusing to use it"
            )
        if self.config.tls_required and not transport.encrypted:
            raise DatabaseError(
                f"The connection to PostgreSQL at {self.describe()} is not encrypted "
                "(pg_stat_ssl), but NEST_DATABASE_TLS_REQUIRED=true; refusing to use it. "
                "Check that the server has TLS enabled and that NEST_DATABASE_URL names "
                "it by a TCP host name"
            )
        return transport

    def _require_tls(self, conn: psycopg.Connection) -> None:
        """Checks each new pooled connection, as `connect` does, and leaves it idle."""
        self.transport(conn)
        conn.rollback()

    def warn_if_unencrypted(self) -> None:
        """Logs a warning when a remote database connection may be unencrypted."""
        host = conninfo_to_dict(self.config.url.reveal()).get("host")
        if self.config.effective_sslmode in UNENCRYPTED_SSLMODES and not _is_loopback(
            str(host) if host else None
        ):
            logger.warning(
                "Database connection to %s may be unencrypted or unverified sslmode=%s; "
                "set NEST_DATABASE_SSLMODE=verify-full and NEST_DATABASE_SSLROOTCERT",
                self.describe(),
                self.config.effective_sslmode or "prefer",
            )

    def open(self) -> None:
        """
        Checks connectivity, then opens the connection pool.

        A direct connection is made first so a failure reports the server's own
        reason (refused, authentication failed, TLS required) rather than a pool
        timeout.

        Raises:
            [`db.DatabaseError`]: If the database is unreachable.
        """
        if self._pool is not None:
            return
        with self.connect() as probe:
            transport = self.transport(probe)
        self.warn_if_unencrypted()
        pool_logger = logging.getLogger("psycopg.pool")
        added_filter = self._pool_filter not in pool_logger.filters
        if added_filter:
            pool_logger.addFilter(self._pool_filter)
        pool = None
        try:
            pool = ConnectionPool(
                self.conninfo(),
                min_size=self.config.pool_min_size,
                max_size=self.config.pool_max_size,
                timeout=self.config.pool_timeout,
                check=ConnectionPool.check_connection,
                configure=self._require_tls if self.config.tls_required else None,
                name="nest",
                open=False,
            )
            pool.open(wait=True, timeout=self.config.connect_timeout)
        except BaseException as exc:
            # No pool is kept, so nothing will call close(): undo everything here,
            # including the filter, so repeated failures do not accumulate filters.
            if pool is not None:
                pool.close()
            if added_filter:
                pool_logger.removeFilter(self._pool_filter)
            if isinstance(exc, PoolTimeout):
                raise self._error("open a connection pool to", exc) from None
            raise
        self._pool = pool
        logger.info(
            "Database connected url=%s sslmode=%s tls=%s tls_required=%s pool_min=%s pool_max=%s",
            self.describe(),
            self.config.effective_sslmode or "prefer",
            transport.describe(),
            str(self.config.tls_required).lower(),
            self.config.pool_min_size,
            self.config.pool_max_size,
        )

    def close(self) -> None:
        """Closes the pool and all its connections. Safe to call more than once."""
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()
            logging.getLogger("psycopg.pool").removeFilter(self._pool_filter)
            logger.info("Database pool closed")

    @contextmanager
    def connection(self) -> Generator[psycopg.Connection]:
        """
        Borrows a pooled connection for one transaction.

        The transaction commits when the block exits normally and rolls back when
        it raises. What was given to [`db.after_commit`] for the connection runs
        after the commit; nothing of it runs after a rollback or a failed commit.

        Raises:
            [`db.DatabaseError`]: If the pool is closed or no connection is free
                within `NEST_DATABASE_POOL_TIMEOUT`.
        """
        if self._pool is None:
            raise DatabaseError("The database pool is not open")
        conn: psycopg.Connection | None = None
        committed = False
        try:
            with self._pool.connection() as borrowed:
                conn = borrowed
                yield conn
            committed = True
        except PoolTimeout as exc:
            raise self._error("get a pooled connection to", exc) from None
        finally:
            # After the commit, what waited for it is done. After a rollback, or
            # a commit that failed, nothing of it is done.
            calls = _after_commit.pop(conn, None) if conn is not None else None
            for call in (calls or ()) if committed else ():
                call()

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()
