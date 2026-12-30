"""
The Controller's configuration file (`nest.toml`) and its schema.

The file holds the deployment's shape: listener, Platforms, database connection
options, email, sign-in and limits. Every key maps to exactly one existing `NEST_*`
variable, and the file is translated into those variables, so the checks in
[`config.load_controller_config`] apply to both forms unchanged.

Precedence is built-in default < file < environment: a non-empty environment variable
overrides the file's key for it. Secrets and inline credential material (passwords,
client secrets, private keys, inline certificates and `known_hosts` data) are refused
in the file; they come only from the environment, directly or through the existing
file forms (`NEST_DATABASE_PASSWORD_FILE`, `NEST_TLS_KEY_FILE`, ...), whose paths the
file may hold.

The file is `NEST_CONFIG_FILE`, or [`config_file.DEFAULT_CONFIG_FILE`] when that is
unset; `NEST_CONFIG_TOML` may give the same content inline instead. A missing default
file means none: the Controller reads only its environment, as before. A named file
that is missing, unreadable, not TOML, or has an unknown key, a secret, or a value of
the wrong type is an error.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from .config import (
    CHILD_EXCLUDED_SETTINGS,
    HIDDEN_FILE_SETTINGS,
    PARTITION_SHAPE_SETTINGS,
    PLATFORM_FIELDS,
    PLATFORMS_ENV,
    SECRET_SETTINGS,
    ConfigError,
    partition_setting_key,
    redact_url,
)

CONFIG_FILE_ENV = "NEST_CONFIG_FILE"
"""The variable naming the configuration file. It is read only from the environment."""

CONFIG_TOML_ENV = "NEST_CONFIG_TOML"
"""The configuration file's content given inline, instead of a file: the direct form of
`NEST_CONFIG_FILE`, for container platforms that cannot mount a file (such as a
read-only Dokploy service). It is read only from the environment, and never passed to
child processes (see [`config.child_environ`])."""

assert CONFIG_TOML_ENV in CHILD_EXCLUDED_SETTINGS

DEFAULT_CONFIG_FILE = "/etc/nest/nest.toml"
"""The configuration file read when `NEST_CONFIG_FILE` is unset, if it exists."""

KINDS = ("string", "boolean", "integer", "number", "list")
"""Value types of a file key: a TOML string, boolean, integer, integer or float, and
an array of strings (written to the variable comma-separated; a string is accepted
too)."""

REDACTED = "<redacted>"


@dataclass(frozen=True)
class FileKey:
    """
    One key of the configuration file.

    Args:
        key (`str`): Dotted key, such as `controller.bind`. Platform keys are relative
            to one `[[platforms]]` entry.
        env (`str`): The `NEST_*` variable it sets. For a Platform key, the suffix
            after `NEST_PLATFORM_<ID>_`.
        kind (`str`): One of [`config_file.KINDS`].
        secret (`bool`): Refused in the file and redacted by `config show`: set it in the
            environment, or point `file_key` at a file.
        file_key (`str | None`): For a secret, the key of its file form, if any.
    """

    key: str
    env: str
    kind: str = "string"
    secret: bool = False
    file_key: str | None = None


def _keys(section: str, *entries: tuple) -> tuple[FileKey, ...]:
    keys = []
    for entry in entries:
        name, env, *rest = entry
        kind = rest[0] if rest else "string"
        keys.append(FileKey(f"{section}.{name}", env, kind))
    return tuple(keys)


def _secret(key: str, env: str, file_key: str | None) -> FileKey:
    return FileKey(key, env, "string", secret=True, file_key=file_key)


_FIELD_KINDS = {
    "LOGIN_NODES": "list",
    "PARTITIONS": "list",
    "CPUS_PER_NODE": "integer",
    "DISTRIBUTED_CPUS": "integer",
    "MAX_GPUS": "integer",
    "MAX_NODES": "integer",
    "ENV_BUILD_GPUS": "integer",
    "ENV_BUILD_CPUS": "integer",
    "INTERCONNECT_PREFLIGHT_TIMEOUT": "integer",
}

_PARTITION_SETTINGS = (*PARTITION_SHAPE_SETTINGS, "MAX_TIME")
"""Settings of one `partition_settings.<name>` table: `<prefix>PARTITION_<KEY>_*`."""

PLATFORM_KEYS = tuple(
    FileKey(field.lower(), field, _FIELD_KINDS.get(field, "string")) for field in PLATFORM_FIELDS
)
"""Keys of one `[[platforms]]` entry besides `id` and `partition_settings`: the
`NEST_PLATFORM_<ID>_*` fields."""

PARTITION_KEYS = tuple(
    FileKey(setting.lower(), setting, _FIELD_KINDS.get(setting, "string"))
    for setting in _PARTITION_SETTINGS
)
"""Keys of one `partition_settings.<name>` table, in a Platform or in `[slurm]`."""

_SLURM_FIELDS = (
    "HOST",
    *(f for f in PLATFORM_FIELDS if f not in ("OPERATOR", "NAME")),
    "INTERCONNECT_PREFLIGHT",
    "INTERCONNECT_PREFLIGHT_TIMEOUT",
)

SETTINGS: tuple[FileKey, ...] = (
    *_keys(
        "controller",
        ("bind", "NEST_CONTROLLER_BIND"),
        ("executor", "NEST_EXECUTOR"),
        ("log_level", "NEST_LOG_LEVEL"),
        ("public_url", "NEST_PUBLIC_URL"),
        ("auth", "NEST_CONTROLLER_AUTH"),
        ("allow_plaintext", "NEST_CONTROLLER_ALLOW_PLAINTEXT", "boolean"),
        ("local_execution", "NEST_CONTROLLER_LOCAL_EXECUTION", "boolean"),
        ("execution_registry", "NEST_EXECUTION_REGISTRY"),
        ("execution_authorities", "NEST_EXECUTION_AUTHORITIES", "list"),
        ("legacy_workers", "NEST_LEGACY_WORKERS"),
        ("worker_bundle", "NEST_WORKER_BUNDLE"),
        ("provider_approvals", "NEST_PROVIDER_APPROVALS"),
        ("provider_allowed_projects", "NEST_PROVIDER_ALLOWED_PROJECTS", "list"),
        ("public_pilot", "NEST_PUBLIC_PILOT", "boolean"),
        ("default_platform", "NEST_DEFAULT_PLATFORM"),
        ("result_timeout", "NEST_RESULT_TIMEOUT", "number"),
        ("environment_timeout", "NEST_ENVIRONMENT_TIMEOUT", "number"),
        ("poll_interval", "NEST_POLL_INTERVAL", "number"),
        ("pending_blocked_timeout", "NEST_PENDING_BLOCKED_TIMEOUT", "number"),
        ("pending_limit_timeout", "NEST_PENDING_LIMIT_TIMEOUT", "number"),
        ("cancel_blocked_jobs", "NEST_CANCEL_BLOCKED_JOBS", "boolean"),
        ("package_download_timeout", "NEST_PACKAGE_DOWNLOAD_TIMEOUT", "number"),
        ("accounting_interval", "NEST_ACCOUNTING_INTERVAL", "number"),
        ("accounting_batch", "NEST_ACCOUNTING_BATCH", "integer"),
        ("accounting_deadline", "NEST_ACCOUNTING_DEADLINE", "number"),
        ("observe_interval", "NEST_OBSERVE_INTERVAL", "integer"),
        ("submission_reconcile", "NEST_SUBMISSION_RECONCILE", "boolean"),
        ("admission_abandon_after", "NEST_ADMISSION_ABANDON_AFTER", "number"),
    ),
    *_keys(
        "archive",
        ("backend", "NEST_ARCHIVE_BACKEND"),
        ("local_dir", "NEST_ARCHIVE_LOCAL_DIR"),
        ("interval", "NEST_ARCHIVE_INTERVAL", "number"),
        ("batch", "NEST_ARCHIVE_BATCH", "integer"),
        ("allow_unsafe", "NEST_ARCHIVE_ALLOW_UNSAFE", "boolean"),
        ("sweep", "NEST_ARCHIVE_SWEEP", "boolean"),
        ("sweep_allow_unsafe", "NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE", "boolean"),
        ("retention_days", "NEST_RETENTION_DAYS", "integer"),
    ),
    *_keys(
        "scratch",
        ("input_delete_at_terminal", "NEST_INPUT_DELETE_AT_TERMINAL", "boolean"),
        ("env_gc_days", "NEST_ENV_GC_DAYS", "integer"),
        ("disk_check", "NEST_DISK_CHECK", "boolean"),
        ("disk_high_percent", "NEST_DISK_HIGH_PERCENT", "integer"),
        ("disk_critical_percent", "NEST_DISK_CRITICAL_PERCENT", "integer"),
        ("interval", "NEST_SCRATCH_INTERVAL", "number"),
        ("allow_unsafe", "NEST_MAINTENANCE_ALLOW_UNSAFE", "boolean"),
    ),
    *_keys(
        "archive.s3",
        ("bucket", "NEST_ARCHIVE_S3_BUCKET"),
        ("region", "NEST_ARCHIVE_S3_REGION"),
        ("endpoint", "NEST_ARCHIVE_S3_ENDPOINT"),
        ("path_style", "NEST_ARCHIVE_S3_PATH_STYLE", "boolean"),
        ("prefix", "NEST_ARCHIVE_S3_PREFIX"),
        ("access_key_id", "NEST_ARCHIVE_S3_ACCESS_KEY_ID"),
        ("secret_access_key_file", "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE"),
    ),
    _secret(
        "archive.s3.secret_access_key",
        "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY",
        "archive.s3.secret_access_key_file",
    ),
    *_keys(
        "files",
        ("backend", "NEST_FILES_BACKEND"),
        ("link_seconds", "NEST_FILES_LINK_SECONDS", "integer"),
        ("project_bytes", "NEST_FILES_PROJECT_BYTES", "integer"),
        ("retention_days", "NEST_FILES_RETENTION_DAYS", "integer"),
    ),
    *_keys(
        "files.s3",
        ("bucket", "NEST_FILES_S3_BUCKET"),
        ("region", "NEST_FILES_S3_REGION"),
        ("endpoint", "NEST_FILES_S3_ENDPOINT"),
        ("path_style", "NEST_FILES_S3_PATH_STYLE", "boolean"),
        ("access_key_id", "NEST_FILES_S3_ACCESS_KEY_ID"),
        ("secret_access_key_file", "NEST_FILES_S3_SECRET_ACCESS_KEY_FILE"),
        ("encryption_at_rest", "NEST_FILES_S3_ENCRYPTION_AT_REST", "boolean"),
    ),
    _secret(
        "files.s3.secret_access_key",
        "NEST_FILES_S3_SECRET_ACCESS_KEY",
        "files.s3.secret_access_key_file",
    ),
    *_keys(
        "tls",
        ("cert_file", "NEST_TLS_CERT_FILE"),
        ("key_file", "NEST_TLS_KEY_FILE"),
    ),
    _secret("tls.cert", "NEST_TLS_CERT", "tls.cert_file"),
    _secret("tls.key", "NEST_TLS_KEY", "tls.key_file"),
    *_keys(
        "grpc",
        ("max_workers", "NEST_GRPC_MAX_WORKERS", "integer"),
        ("max_concurrent_rpcs", "NEST_GRPC_MAX_CONCURRENT_RPCS", "integer"),
        ("max_message_bytes", "NEST_GRPC_MAX_MESSAGE_BYTES", "integer"),
        ("max_metadata_bytes", "NEST_GRPC_MAX_METADATA_BYTES", "integer"),
        ("rate_limit_per_peer", "NEST_GRPC_RATE_LIMIT_PER_PEER", "integer"),
        ("rate_limit_per_user", "NEST_GRPC_RATE_LIMIT_PER_USER", "integer"),
        ("rate_burst_per_peer", "NEST_GRPC_RATE_BURST_PER_PEER", "integer"),
        ("rate_burst_per_user", "NEST_GRPC_RATE_BURST_PER_USER", "integer"),
        ("allowed_peers", "NEST_GRPC_ALLOWED_PEERS", "list"),
        ("trusted_proxies", "NEST_GRPC_TRUSTED_PROXIES", "list"),
    ),
    *_keys(
        "limits",
        ("admission_policy", "NEST_ADMISSION_POLICY"),
        ("active_per_user", "NEST_LIMIT_ACTIVE_PER_USER", "integer"),
        ("active_per_project", "NEST_LIMIT_ACTIVE_PER_PROJECT", "integer"),
        ("active_per_platform", "NEST_LIMIT_ACTIVE_PER_PLATFORM", "integer"),
        ("cpu_per_request", "NEST_LIMIT_CPU_PER_REQUEST", "integer"),
        ("gpu_per_request", "NEST_LIMIT_GPU_PER_REQUEST", "integer"),
        ("nodes_per_request", "NEST_LIMIT_NODES_PER_REQUEST", "integer"),
        ("cpu_per_project", "NEST_LIMIT_CPU_PER_PROJECT", "integer"),
        ("gpu_per_project", "NEST_LIMIT_GPU_PER_PROJECT", "integer"),
        ("walltime", "NEST_LIMIT_WALLTIME"),
        ("memory_per_node", "NEST_LIMIT_MEMORY_PER_NODE"),
        ("submissions_per_minute", "NEST_LIMIT_SUBMISSIONS_PER_MINUTE", "integer"),
        ("environment_builds", "NEST_LIMIT_ENVIRONMENT_BUILDS", "integer"),
        ("package_downloads", "NEST_LIMIT_PACKAGE_DOWNLOADS", "integer"),
        ("batch_scripts", "NEST_LIMIT_BATCH_SCRIPTS"),
    ),
    *_keys(
        "ssh",
        ("timeout", "NEST_SSH_TIMEOUT", "number"),
        ("modes_allowed", "NEST_SSH_MODES_ALLOWED", "list"),
        ("identity_file", "NEST_SSH_IDENTITY_FILE"),
        ("known_hosts", "NEST_SSH_KNOWN_HOSTS"),
    ),
    _secret("ssh.private_key", "NEST_SSH_PRIVATE_KEY", "ssh.identity_file"),
    _secret("ssh.known_hosts_data", "NEST_SSH_KNOWN_HOSTS_DATA", "ssh.known_hosts"),
    _secret("ssh.config", "NEST_SSH_CONFIG", None),
    *(
        FileKey(f"slurm.{f.lower()}", f"NEST_SLURM_{f}", _FIELD_KINDS.get(f, "string"))
        for f in _SLURM_FIELDS
    ),
    *_keys(
        "database",
        ("url", "NEST_DATABASE_URL"),
        ("required", "NEST_DATABASE_REQUIRED", "boolean"),
        ("tls_required", "NEST_DATABASE_TLS_REQUIRED", "boolean"),
        ("password_file", "NEST_DATABASE_PASSWORD_FILE"),
        ("sslmode", "NEST_DATABASE_SSLMODE"),
        ("sslrootcert", "NEST_DATABASE_SSLROOTCERT"),
        ("sslcert", "NEST_DATABASE_SSLCERT"),
        ("sslkey", "NEST_DATABASE_SSLKEY"),
        ("internal_ca_file", "NEST_DATABASE_INTERNAL_CA_FILE"),
        ("pool_min_size", "NEST_DATABASE_POOL_MIN_SIZE", "integer"),
        ("pool_max_size", "NEST_DATABASE_POOL_MAX_SIZE", "integer"),
        ("connect_timeout", "NEST_DATABASE_CONNECT_TIMEOUT", "number"),
        ("pool_timeout", "NEST_DATABASE_POOL_TIMEOUT", "number"),
    ),
    _secret("database.password", "NEST_DATABASE_PASSWORD", "database.password_file"),
    _secret("database.sslrootcert_data", "NEST_DATABASE_SSLROOTCERT_DATA", "database.sslrootcert"),
    _secret("database.sslcert_data", "NEST_DATABASE_SSLCERT_DATA", "database.sslcert"),
    _secret("database.sslkey_data", "NEST_DATABASE_SSLKEY_DATA", "database.sslkey"),
    *_keys(
        "email",
        ("enabled", "NEST_EMAIL_ENABLED", "boolean"),
        ("provider", "NEST_EMAIL_PROVIDER"),
        ("from", "NEST_EMAIL_FROM"),
        ("max_attempts", "NEST_EMAIL_MAX_ATTEMPTS", "integer"),
        ("retry_delay", "NEST_EMAIL_RETRY_DELAY", "number"),
        ("retry_max_delay", "NEST_EMAIL_RETRY_MAX_DELAY", "number"),
        ("poll_interval", "NEST_EMAIL_POLL_INTERVAL", "number"),
        ("timezone", "NEST_EMAIL_TIMEZONE"),
    ),
    *_keys(
        "email.smtp",
        ("host", "NEST_SMTP_HOST"),
        ("port", "NEST_SMTP_PORT", "integer"),
        ("starttls", "NEST_SMTP_STARTTLS", "boolean"),
        ("implicit_tls", "NEST_SMTP_IMPLICIT_TLS", "boolean"),
        ("username", "NEST_SMTP_USERNAME"),
        ("password_file", "NEST_SMTP_PASSWORD_FILE"),
        ("ca_file", "NEST_SMTP_CA_FILE"),
        ("timeout", "NEST_SMTP_TIMEOUT", "number"),
    ),
    _secret("email.smtp.password", "NEST_SMTP_PASSWORD", "email.smtp.password_file"),
    _secret("email.smtp.ca", "NEST_SMTP_CA", "email.smtp.ca_file"),
    *_keys(
        "auth",
        ("http_bind", "NEST_AUTH_HTTP_BIND"),
        ("access_token_ttl", "NEST_AUTH_ACCESS_TOKEN_TTL", "number"),
        ("refresh_ttl", "NEST_AUTH_REFRESH_TTL", "number"),
        ("session_max_lifetime", "NEST_AUTH_SESSION_MAX_LIFETIME", "number"),
        ("legacy_origins", "NEST_AUTH_LEGACY_ORIGINS", "list"),
        ("session_cleanup_interval", "NEST_AUTH_SESSION_CLEANUP_INTERVAL", "number"),
    ),
    *_keys(
        "auth.google",
        ("client_id", "NEST_GOOGLE_CLIENT_ID"),
        ("client_secret_file", "NEST_GOOGLE_CLIENT_SECRET_FILE"),
        ("redirect_url", "NEST_GOOGLE_REDIRECT_URL"),
    ),
    _secret(
        "auth.google.client_secret", "NEST_GOOGLE_CLIENT_SECRET", "auth.google.client_secret_file"
    ),
    *_keys(
        "console",
        ("controller_address", "NEST_CONSOLE_CONTROLLER_ADDRESS"),
        ("controller_tls", "NEST_CONSOLE_CONTROLLER_TLS", "boolean"),
        ("hosted_profile", "NEST_CONSOLE_HOSTED_PROFILE"),
        ("install_ref", "NEST_CONSOLE_INSTALL_REF"),
        ("languages", "NEST_CONSOLE_LANGUAGES", "list"),
    ),
    *_keys(
        "workload",
        ("oidc_audience", "NEST_WORKLOAD_OIDC_AUDIENCE"),
        ("token_ttl", "NEST_WORKLOAD_TOKEN_TTL", "number"),
        ("service_execution", "NEST_SERVICE_EXECUTION"),
        ("service_session_limit_max", "NEST_SERVICE_SESSION_LIMIT_MAX", "integer"),
    ),
    *_keys("bootstrap", ("admin_google_email", "NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL")),
)
"""Every top-level key of the file, other than `[[platforms]]`."""

BY_KEY = {s.key: s for s in SETTINGS}
BY_ENV = {s.env: s for s in SETTINGS}

PLATFORM_ENV = ("NEST_PLATFORMS", "NEST_PLATFORM_")
"""The variables `[[platforms]]` produces: the ID list and the per-Platform fields."""

REPLACED_BY_PLATFORMS = (PLATFORMS_ENV, "NEST_PROVIDERS", "NEST_DEFAULT_PROVIDER")
"""Older Platform forms the `[[platforms]]` tables replace (`NEST_PROVIDER_<ID>_*` too)."""

_SECTIONS = sorted({s.key.rpartition(".")[0] for s in SETTINGS})
_NAME = re.compile(r"(?<![A-Z0-9_])NEST_[A-Z0-9_]+(?![A-Z0-9_])")


@dataclass
class Resolution:
    """
    The Controller's settings after the file and the environment are combined.

    Attributes:
        path (`str | None`): The configuration file read, `NEST_CONFIG_TOML` for inline
            content, or `None` without either.
        environ (`dict[str, str]`): The environment with each file value added where
            the environment leaves its variable unset or empty.
        from_file (`dict[str, str]`): Variable name to file key, for values taken
            from the file.
        overridden (`dict[str, str]`): Variable name to file key, for file values an
            environment variable overrides.
        keys (`dict[str, str]`): Variable name to file key for every variable set from
            either source that the file can hold, including Platform fields.
    """

    path: str | None
    environ: dict[str, str]
    from_file: dict[str, str] = field(default_factory=dict)
    overridden: dict[str, str] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)

    @property
    def label(self) -> str:
        if self.path == CONFIG_TOML_ENV:
            return CONFIG_TOML_ENV
        return os.path.basename(self.path) if self.path else "nest.toml"

    writable: str | None = None
    """Why the configuration file or its directory is writable by group or other users,
    if it is; a startup warning, since its keys decide which hosts and peers are trusted."""

    def describe(self) -> str:
        """Where the settings came from, for the startup log and the commands."""
        if self.path == CONFIG_TOML_ENV:
            return f"{CONFIG_TOML_ENV} (inline)"
        return self.path or "none (environment only)"

    def replaceable(self) -> list[str]:
        """Environment variables set (not empty) that the file could hold instead."""
        names = [n for n, v in self.environ.items() if v.strip() and n not in self.from_file]
        return sorted(n for n in names if self.file_key(n) is not None and not _secret_env(n))

    def file_key(self, name: str) -> str | None:
        """The file key that holds variable `name`, if the file can hold it."""
        if name in self.keys:
            return self.keys[name]
        if name in BY_ENV:
            return BY_ENV[name].key
        if name in REPLACED_BY_PLATFORMS or name == "NEST_PLATFORMS":
            return "platforms"
        if name.startswith("NEST_PROVIDER_") and name != "NEST_PROVIDER_ALLOWED_PROJECTS":
            return "platforms"
        if name.startswith("NEST_PLATFORM_"):
            return _platform_key(name, self.platform_ids())
        if name.startswith("NEST_SLURM_PARTITION_") and name not in BY_ENV:
            return _partition_key("slurm", name.removeprefix("NEST_SLURM_PARTITION_"))
        return None

    def platform_ids(self) -> list[str]:
        raw = self.environ.get("NEST_PLATFORMS", "")
        return [i.strip() for i in raw.split(",") if i.strip()]

    def annotate(self, problems: Iterable[str]) -> list[str]:
        """`problems` with each variable that came from the file followed by its key."""
        if not self.from_file:
            return list(problems)

        def name(match: re.Match[str]) -> str:
            key = self.from_file.get(match.group(0))
            return f"{match.group(0)} ({self.label} {key})" if key else match.group(0)

        return [_NAME.sub(name, p) for p in problems]


def _secret_env(name: str) -> bool:
    entry = BY_ENV.get(name)
    return (entry is not None and entry.secret) or name in SECRET_SETTINGS


def _platform_key(name: str, ids: list[str]) -> str:
    rest = name.removeprefix("NEST_PLATFORM_")
    for platform_id in sorted(ids, key=len, reverse=True):
        prefix = platform_id.upper() + "_"
        if rest.startswith(prefix):
            field_name = rest.removeprefix(prefix)
            if field_name.startswith("PARTITION_") and field_name not in PLATFORM_FIELDS:
                return _partition_key(
                    f"platforms.{platform_id}", field_name.removeprefix("PARTITION_")
                )
            return f"platforms.{platform_id}.{field_name.lower()}"
    return "platforms"


def _partition_key(table: str, rest: str) -> str:
    for setting in sorted(_PARTITION_SETTINGS, key=len, reverse=True):
        if rest.endswith("_" + setting):
            key = rest.removesuffix("_" + setting).lower()
            return f"{table}.partition_settings.{key}.{setting.lower()}"
    return table


def config_path(environ: Mapping[str, str]) -> tuple[str, bool]:
    """The configuration file's path, and whether `NEST_CONFIG_FILE` named it."""
    named = environ.get(CONFIG_FILE_ENV, "").strip()
    return (named, True) if named else (DEFAULT_CONFIG_FILE, False)


def _value(value: object, kind: str, where: str, problems: list[str]) -> str | None:
    """Converts a TOML value of type `kind` to its variable's text, or reports it."""
    if kind == "string" and isinstance(value, str):
        return value
    if kind == "boolean" and isinstance(value, bool):
        return "true" if value else "false"
    if kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if kind == "number" and isinstance(value, int | float) and not isinstance(value, bool):
        return repr(value)
    if kind == "list":
        if isinstance(value, str):
            return value
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            if any("," in v for v in value):
                problems.append(f"{where} entries must not contain ','; list each separately")
                return None
            return ",".join(v.strip() for v in value)
    expected = {
        "string": "a string",
        "boolean": "true or false",
        "integer": "a whole number",
        "number": "a number",
        "list": "an array of strings",
    }[kind]
    problems.append(f"{where} must be {expected}, got {_type_name(value)}")
    return None


def _type_name(value: object) -> str:
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int | float):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, dict):
        return "a table"
    return "a date or time"


def _refuse_secret(entry: FileKey, where: str, problems: list[str]) -> None:
    alternative = f", or set {entry.file_key} to a file holding it" if entry.file_key else ""
    problems.append(
        f"{where} is a secret and is refused in the configuration file: set {entry.env} in "
        f"the environment{alternative}"
    )


def _database_url(value: str, where: str, problems: list[str]) -> bool:
    """Refuses a database URL that carries a password; the value is never echoed."""
    try:
        parts = urlsplit(value)
        password = parts.password
    except ValueError:
        return True
    query = {k.lower() for k in parse_qs(parts.query)}
    if password is not None or query & {"password", "sslpassword"}:
        problems.append(
            f"{where} must not contain a password: set database.password_file, or "
            "NEST_DATABASE_PASSWORD in the environment"
        )
        return False
    return True


def _table(
    data: Mapping[str, object],
    entries: Mapping[str, FileKey],
    where: str,
    problems: list[str],
    out: dict[str, tuple[str, str]],
    *,
    env_prefix: str = "",
    key_prefix: str = "",
    nested: Mapping[str, None] = {},
) -> None:
    """Translates one table's keys into `out` (variable -> (value, file key))."""
    for name, value in data.items():
        at = f"{where}.{name}" if where else name
        if name in nested:
            continue
        entry = entries.get(name)
        if entry is None:
            problems.append(f"{at} is not a known key")
            continue
        if entry.secret:
            _refuse_secret(entry, at, problems)
            continue
        text = _value(value, entry.kind, at, problems)
        if text is None:
            continue
        if entry.env == "NEST_DATABASE_URL" and not _database_url(text, at, problems):
            continue
        out[env_prefix + entry.env] = (text, key_prefix + entry.key.rpartition(".")[2])


def _partition_tables(
    data: object, prefix: str, where: str, problems: list[str], out: dict[str, tuple[str, str]]
) -> None:
    if not isinstance(data, dict):
        problems.append(f"{where} must be a table of partition tables, got {_type_name(data)}")
        return
    keys = {k.key: k for k in PARTITION_KEYS}
    seen: dict[str, str] = {}
    for name, table in data.items():
        at = f"{where}.{name}"
        if not isinstance(table, dict):
            problems.append(f"{at} must be a table, got {_type_name(table)}")
            continue
        partition = partition_setting_key(name)
        if partition in seen:
            problems.append(f"{at} and {where}.{seen[partition]} name the same partition settings")
            continue
        seen[partition] = name
        _table(
            table,
            keys,
            at,
            problems,
            out,
            env_prefix=f"{prefix}PARTITION_{partition}_",
            key_prefix=f"{at}.",
        )


def _platforms(data: object, problems: list[str], out: dict[str, tuple[str, str]]) -> None:
    if not isinstance(data, list) or not all(isinstance(p, dict) for p in data):
        problems.append("platforms must be an array of tables ([[platforms]])")
        return
    keys = {k.key: k for k in PLATFORM_KEYS}
    ids: list[str] = []
    for number, platform in enumerate(data):
        platform_id = platform.get("id")
        if not isinstance(platform_id, str) or not platform_id.strip():
            problems.append(f"platforms[{number}].id is required: the Platform ID")
            continue
        platform_id = platform_id.strip()
        where = f"platforms.{platform_id}"
        if platform_id in ids:
            problems.append(f"platforms has the id {platform_id!r} twice")
            continue
        ids.append(platform_id)
        prefix = f"NEST_PLATFORM_{platform_id.upper()}_"
        rest = {k: v for k, v in platform.items() if k != "id"}
        _table(
            rest,
            keys,
            where,
            problems,
            out,
            env_prefix=prefix,
            key_prefix=f"{where}.",
            nested={"partition_settings": None},
        )
        if "partition_settings" in rest:
            _partition_tables(
                rest["partition_settings"], prefix, f"{where}.partition_settings", problems, out
            )
    if ids:
        out["NEST_PLATFORMS"] = (",".join(ids), "platforms")


def parse_file(document: Mapping[str, object]) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """
    Validates a parsed configuration file against the schema.

    Args:
        document (`Mapping[str, object]`): The file, as parsed by `tomllib`.

    Returns:
        `tuple[dict[str, tuple[str, str]], list[str]]`: Variable name to (value, file
            key), and the problems found. Messages never contain values.
    """
    problems: list[str] = []
    out: dict[str, tuple[str, str]] = {}

    def walk(table: Mapping[str, object], section: str) -> None:
        entries = {
            s.key.rpartition(".")[2]: s for s in SETTINGS if s.key.rpartition(".")[0] == section
        }
        children = {
            s.removeprefix(section + ".").partition(".")[0]: None
            for s in _SECTIONS
            if s.startswith(section + ".")
        }
        if section == "slurm":
            children = {"partition_settings": None}
        for name in children:
            if name not in table:
                continue
            child = table[name]
            if name == "partition_settings":
                _partition_tables(child, "NEST_SLURM_", "slurm.partition_settings", problems, out)
            elif isinstance(child, dict):
                walk(child, f"{section}.{name}")
            else:
                problems.append(f"{section}.{name} must be a table, got {_type_name(child)}")
        _table(table, entries, section, problems, out, key_prefix=f"{section}.", nested=children)

    for name, value in document.items():
        if name == "platforms":
            _platforms(value, problems, out)
        elif name in {s.partition(".")[0] for s in _SECTIONS}:
            if isinstance(value, dict):
                walk(value, name)
            else:
                problems.append(f"{name} must be a table, got {_type_name(value)}")
        else:
            problems.append(f"{name} is not a known section or key")
    return out, problems


def resolve(environ: Mapping[str, str] | None = None) -> Resolution:
    """
    Reads the configuration file, if any, and combines it with the environment.

    Args:
        environ (`Mapping[str, str]`, *optional*): Environment. Defaults to `os.environ`.

    Returns:
        [`config_file.Resolution`]: The combined settings and the source of each.

    Raises:
        [`config.ConfigError`]: If the file is named but missing, unreadable, not TOML,
            or fails the schema. Every problem is reported, each naming the file key.
    """
    environ = dict(os.environ if environ is None else environ)
    path, named = config_path(environ)
    inline = environ.get(CONFIG_TOML_ENV, "").strip()
    if inline:
        if named or os.path.exists(path):
            raise ConfigError(
                [f"Set only one of {CONFIG_TOML_ENV} and the configuration file {path!r}"]
            )
        if "\n" not in inline:
            # One line, as a single-quoted .env value (Dokploy): `\n` separates lines.
            inline = inline.replace("\\n", "\n")
        document = _parse(lambda: tomllib.loads(inline), CONFIG_TOML_ENV)
        path = CONFIG_TOML_ENV
    elif not os.path.exists(path) and not named:
        return Resolution(None, environ, keys=_env_keys(environ))
    else:
        if not os.path.isabs(path):
            raise ConfigError([f"{CONFIG_FILE_ENV} must be an absolute path, got {path!r}"])
        document = _parse(
            lambda: _load(path),
            f"{CONFIG_FILE_ENV} {path!r}" if named else f"The configuration file {path!r}",
        )
    values, problems = parse_file(document)
    if problems:
        name = path if path == CONFIG_TOML_ENV else os.path.basename(path)
        raise ConfigError([f"{name}: {p}" for p in problems])
    resolution = Resolution(path, environ)
    if path != CONFIG_TOML_ENV:
        resolution.writable = _writable_by_others(path)
    for name, (value, key) in values.items():
        if environ.get(name, "").strip():
            resolution.overridden[name] = key
        else:
            resolution.environ[name] = value
            resolution.from_file[name] = key
    resolution.keys = {**_env_keys(resolution.environ), **resolution.from_file}
    for name, key in resolution.overridden.items():
        resolution.keys[name] = key
    return resolution


def _writable_by_others(path: str) -> str | None:
    """Why `path`, or its directory, can be changed by another user, or `None`."""
    for target in (path, os.path.dirname(path)):
        try:
            info = os.stat(target)
        except OSError:
            continue
        # Ownership is not checked: a file mounted into a container is usually owned
        # by a host user, which says nothing about who else can change it.
        if info.st_mode & 0o022:
            return f"{target!r} is writable by group or other users; chmod go-w it"
    return None


def _load(path: str) -> dict[str, object]:
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def _parse(read: Callable[[], dict[str, object]], label: str) -> dict[str, object]:
    """Runs `read`, reporting an unusable file or invalid TOML without its content."""
    try:
        return read()
    except FileNotFoundError:
        raise ConfigError([f"{label} does not exist"]) from None
    except IsADirectoryError:
        raise ConfigError([f"{label} is a directory, not a file"]) from None
    except OSError:
        raise ConfigError([f"{label} cannot be read"]) from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        # The decoder's message names a line and column, never a value.
        detail = str(exc) if isinstance(exc, tomllib.TOMLDecodeError) else "not UTF-8"
        raise ConfigError([f"{label} is not valid TOML: {detail}"]) from None


def _env_keys(environ: Mapping[str, str]) -> dict[str, str]:
    return {name: BY_ENV[name].key for name in environ if name in BY_ENV}


def warnings(resolution: Resolution) -> list[str]:
    """
    Startup warnings: environment variables the file could hold, and overrides.

    Names only; values are never included.
    """
    messages = []
    if resolution.writable:
        messages.append(
            f"The configuration file can be changed by other users: {resolution.writable}. "
            "Its keys decide which login nodes, peers and proxies the Controller trusts"
        )
    replaceable = resolution.replaceable()
    if replaceable:
        target = (
            resolution.describe()
            if resolution.path
            else f"{DEFAULT_CONFIG_FILE} (or {CONFIG_FILE_ENV} or {CONFIG_TOML_ENV})"
        )
        messages.append(
            "Configuring the Controller through environment variables is deprecated; move "
            f"these settings to the configuration file {target} (see `nest-controller "
            "config show` for their keys; secrets stay in the environment): "
            + ", ".join(replaceable)
        )
    if resolution.overridden:
        messages.append(
            "Environment variables override the configuration file: "
            + ", ".join(f"{n} ({k})" for n, k in sorted(resolution.overridden.items()))
        )
    return messages


def apply(resolution: Resolution, environ: MutableMapping[str, str]) -> None:
    """Writes the file's values into `environ` (the process environment) where unset."""
    for name in resolution.from_file:
        environ[name] = resolution.environ[name]


def shown_value(name: str, value: str) -> str:
    """
    A variable's value as `config show` prints it: secrets redacted. The path of a
    secret's or a certificate's file is shown only if that file exists; any other value
    could be a secret.
    """
    if _secret_env(name) and name != "NEST_DATABASE_URL":
        return REDACTED
    if name == "NEST_DATABASE_URL":
        return redact_url(value)
    if name in HIDDEN_FILE_SETTINGS and not os.path.isabs(value):
        return "<set, but not an absolute path>"
    if name in HIDDEN_FILE_SETTINGS and not os.path.isfile(value):
        return "<set, but no such file>"
    return value.replace("\r", "").replace("\n", "\\n")


def effective(resolution: Resolution, *, include_unset: bool = False) -> list[dict[str, str]]:
    """
    The settings `config show` prints, in schema order then by name.

    Each row has the file `key`, the variable `env`, the `source` (`file`, `env`,
    `env (overrides file)` or `default`) and the `value` (secrets redacted).
    """
    rows: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(name: str, key: str) -> None:
        seen.add(name)
        value = resolution.environ.get(name, "").strip()
        if not value:
            if include_unset:
                rows.append({"key": key, "env": name, "source": "default", "value": ""})
            return
        if name in resolution.from_file:
            source = "file"
        elif name in resolution.overridden:
            source = "env (overrides file)"
        else:
            source = "env"
        rows.append({"key": key, "env": name, "source": source, "value": shown_value(name, value)})

    for entry in SETTINGS:
        add(entry.env, entry.key)
    dynamic = sorted(
        name
        for name in resolution.environ
        if name not in seen and resolution.file_key(name) is not None
    )
    for name in dynamic:
        add(name, resolution.file_key(name) or "")
    return rows


def render(rows: list[dict[str, str]], *, as_json: bool = False) -> str:
    """Formats `config show` rows as an aligned table, or as JSON."""
    if as_json:
        return json.dumps(rows, indent=2)
    if not rows:
        return "No settings are set; every setting has its built-in default."
    headers = {"key": "KEY", "env": "VARIABLE", "source": "SOURCE", "value": "VALUE"}
    widths = {c: max(len(headers[c]), *(len(r[c]) for r in rows)) for c in ("key", "env", "source")}
    lines = []
    for row in [headers, *rows]:
        lines.append(
            "  ".join(row[c].ljust(widths[c]) for c in ("key", "env", "source"))
            + "  "
            + row["value"]
        )
    return "\n".join(line.rstrip() for line in lines)


_KIND_DOCS = {
    "string": "string",
    "boolean": "boolean",
    "integer": "integer",
    "number": "number",
    "list": "array of strings",
}


def _row(key: str, env: str, entry: FileKey) -> str:
    if entry.secret:
        file_form = f"; use `{entry.file_key}`" if entry.file_key else ""
        kind = f"Secret: environment only{file_form}"
    else:
        kind = _KIND_DOCS[entry.kind]
    return f"| `{key}` | `{env}` | {kind} |"


def reference_markdown() -> str:
    """The configuration file reference, generated from the schema."""
    lines: list[str] = []
    sections: dict[str, list[FileKey]] = {}
    for entry in SETTINGS:
        sections.setdefault(entry.key.rpartition(".")[0], []).append(entry)
    for section, entries in sections.items():
        lines += [f"### `[{section}]`", "", "| Key | Variable | Type |", "| --- | --- | --- |"]
        lines += [_row(e.key.rpartition(".")[2], e.env, e) for e in entries]
        if section == "slurm":
            lines.append(
                "| `partition_settings.<partition>.<setting>` | "
                "`NEST_SLURM_PARTITION_<KEY>_<SETTING>` | table; see below |"
            )
        lines.append("")
    lines += [
        "### `[[platforms]]`",
        "",
        "One table per HPC Platform, in order; the first is the default unless",
        "`controller.default_platform` names another. Together they set `NEST_PLATFORMS`.",
        "",
        "| Key | Variable | Type |",
        "| --- | --- | --- |",
        "| `id` | An entry of `NEST_PLATFORMS` | string, required |",
    ]
    lines += [_row(e.key, f"NEST_PLATFORM_<ID>_{e.env}", e) for e in PLATFORM_KEYS]
    lines += [
        (
            "| `partition_settings.<partition>.<setting>` | "
            "`NEST_PLATFORM_<ID>_PARTITION_<KEY>_<SETTING>` | table; see below |"
        ),
        "",
        "### `partition_settings.<partition>`",
        "",
        "A partition's own job-shape settings, in a `[[platforms]]` entry or in `[slurm]`.",
        "`<partition>` is the partition's name as listed in `partitions`; `<KEY>` is that",
        "name in upper case with `-` and `.` written as `_`.",
        "",
        "| Key | Variable suffix | Type |",
        "| --- | --- | --- |",
    ]
    lines += [_row(e.key, f"PARTITION_<KEY>_{e.env}", e) for e in PARTITION_KEYS]
    return "\n".join(lines) + "\n"


GENERATED_BEGIN = "<!-- BEGIN GENERATED: nest.config_file.reference_markdown -->"
GENERATED_END = "<!-- END GENERATED: nest.config_file.reference_markdown -->"


def render_reference(page: str) -> str:
    """`page` with the text between the generated-reference markers regenerated."""
    head, begin, rest = page.partition(GENERATED_BEGIN)
    _, end, tail = rest.partition(GENERATED_END)
    if not begin or not end:
        raise ValueError("the page has no generated-reference markers")
    return f"{head}{begin}\n\n{reference_markdown()}\n{end}{tail}"
