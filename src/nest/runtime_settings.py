"""
Database-backed runtime settings: document schemas, upgrades, validation and the
effective value of each setting with its source (#428, item 1).

A *section* is one document stored in `config_versions` (migration 0046): the
deployment's `console` and `limits` sections, each imported separately, and later
one document per Platform (#436 Phase 3). Each section has a versioned schema in
code ([`runtime_settings.SECTIONS`]): a positive allowlist of runtime fields with
their types. A section with a stored version is owned by the database for exactly
those fields; env and file values for them are then ignored. A section without one
is owned by env and file, as before. Fields outside the allowlist always stay with
their startup source.

Every load checks a stored document, and so will every write:

- **Allowlist.** An unknown field, a startup-only field, a secret or a file path is
  refused by name; no value is echoed.
- **Old documents** are read through pure upgrade functions; stored rows are never
  rewritten. A document newer than this Controller's schema is refused.
- **Safety fields** (the deployment limits) must each be present, as a value or as
  `unlimited` where unset means no Nest cap.
- **Current bootstrap.** The document is translated into its `NEST_*` variables,
  merged with the current env and file values, and checked by
  [`config.load_controller_config`], the same code as at startup.

An invalid current version never falls back to an earlier one: the section reports
its problems instead of values.

Storing a version registers the forward-guard requirements (`config_db_settings`,
`config_schema_<section>_v<N>`) in the same transaction (migration 0046). This
release applies the deployment `console` section's schema v1; a Controller that
does not list a stored version's requirements in [`db.SUPPORTED_REQUIREMENTS`]
refuses to start on that database. Writes and imports validate with
[`runtime_settings.validate`] and record `settings.changed` / `settings.imported`
in the security audit log; an invalid current version fails closed for the Console
connection display and never falls back to env, file or an earlier version.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from packaging.version import InvalidVersion, Version

from . import config_file
from .config import (
    CONSOLE_HOSTED_PROFILES,
    SECRET_SETTINGS,
    ConfigError,
    ConsoleConnectConfig,
    console_connect_from_environ,
    load_controller_config,
)

__all__ = [
    "SECTIONS",
    "UNLIMITED",
    "DocumentError",
    "RuntimeField",
    "SchemaVersion",
    "SectionSchema",
    "SectionState",
    "SettingsError",
    "SettingsNotStoredError",
    "SettingsValidationError",
    "SettingsVersionConflictError",
    "StoredVersion",
    "applies",
    "bootstrap_digest",
    "bootstrap_problems",
    "check_document",
    "console_connect",
    "document_from_bootstrap",
    "drifted_fields",
    "effective_rows",
    "evaluate",
    "schema_requirement",
    "to_environ",
    "validate",
]

UNLIMITED = "unlimited"
"""The explicit value of a safety field that sets no Nest cap (its built-in default
is the largest allowed value). Distinct from a missing field, which is invalid."""

DB_SETTINGS_REQUIREMENT = "config_db_settings"
"""Forward-guard entry recorded with the first stored version of any section."""

DEPLOYMENT = "deployment"
PLATFORM = "platform"

KINDS = ("string", "boolean", "integer")


def schema_requirement(section: str, version: int) -> str:
    """The forward-guard entry recorded with the first document of a schema version."""
    return f"config_schema_{section}_v{version}"


class DocumentError(ValueError):
    """A stored or submitted document does not match its schema."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class SettingsError(ValueError):
    """A settings write or import was refused. Nothing was changed.

    Attributes:
        reason (`str`): Machine-readable reason, for the API and the audit log.
    """

    reason = "invalid_settings"


class SettingsValidationError(SettingsError):
    """The submitted document failed validation; nothing was written.

    Attributes:
        problems (`list[str]`): What failed, each naming a field and never its
            value.
    """

    reason = "invalid_settings"

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class SettingsVersionConflictError(SettingsError):
    """
    The section changed since the caller read it (optimistic concurrency), or an
    import found it already stored.

    Attributes:
        current_version (`int`): The version now stored.
    """

    reason = "version_conflict"

    def __init__(self, current_version: int):
        self.current_version = current_version
        super().__init__(
            "The runtime settings were changed by someone else since you read them "
            f"(they are now at version {current_version}); reload and try again"
        )


class SettingsNotStoredError(SettingsError):
    """The section was never imported into the database; import it before editing."""

    reason = "not_imported"

    def __init__(self, section: str):
        super().__init__(
            f"The {section} section has not been imported into the database; import it first"
        )


@dataclass(frozen=True)
class RuntimeField:
    """
    One runtime field of a section document.

    Attributes:
        name (`str`): Key inside the document, such as `install_ref`.
        env (`str`): The `NEST_*` variable it replaces.
        kind (`str`): One of [`runtime_settings.KINDS`], as in `nest.toml`.
        safety (`bool`): Bounds what admission accepts: never takes an implicit
            default, so a document must hold it.
        unlimited (`bool`): Accepts [`runtime_settings.UNLIMITED`], meaning the
            variable is unset (its built-in default sets no Nest cap).
        choices (`tuple[str, ...]`): For a string field, its only accepted values.
            These are not secret, so a problem may show them.
    """

    name: str
    env: str
    kind: str = "string"
    safety: bool = False
    unlimited: bool = False
    choices: tuple[str, ...] = ()


Upgrade = Callable[[Mapping[str, object]], dict[str, object]]


@dataclass(frozen=True)
class SchemaVersion:
    """
    One version of a section's schema.

    Attributes:
        version (`int`): 1, 2, ...
        fields (`tuple[RuntimeField, ...]`): The allowlist.
        upgrade (`Callable`, *optional*): Turns a document of the previous version
            into one of this version, without changing its effective values. Pure: it
            must not modify its argument. A safety field added here must be given
            the value that keeps the previous behavior, never a new default.
    """

    version: int
    fields: tuple[RuntimeField, ...]
    upgrade: Upgrade | None = None

    def field(self, name: str) -> RuntimeField | None:
        return next((f for f in self.fields if f.name == name), None)


@dataclass(frozen=True)
class SectionSchema:
    """
    The versioned schema of one section.

    Attributes:
        section (`str`): `console`, `limits` or `platform`; also the `nest.toml`
            table its fields come from.
        scope (`str`): `deployment` or `platform`.
        versions (`tuple[SchemaVersion, ...]`): Versions 1 to N, in order.
        title (`str`): Shown in the Console.
    """

    section: str
    scope: str
    versions: tuple[SchemaVersion, ...]
    title: str = ""

    def __post_init__(self) -> None:
        numbers = [v.version for v in self.versions]
        if numbers != list(range(1, len(numbers) + 1)):
            raise ValueError(f"{self.section} schema versions must be 1..N, got {numbers}")
        if any(v.upgrade is None for v in self.versions[1:]):
            raise ValueError(f"every {self.section} schema after v1 needs an upgrade function")

    @property
    def current(self) -> SchemaVersion:
        return self.versions[-1]

    @property
    def fields(self) -> tuple[RuntimeField, ...]:
        return self.current.fields

    def key(self, name: str) -> str:
        return f"{self.section}.{name}"

    def upgrade(self, schema_version: int, document: Mapping[str, object]) -> dict[str, object]:
        """
        `document`, stored with `schema_version`, as a document of the current version.

        Raises:
            [`runtime_settings.DocumentError`]: If the version is unknown or newer
                than this Controller's.
        """
        if schema_version > self.current.version:
            raise DocumentError(
                [
                    (
                        f"{self.section} is stored with schema v{schema_version}, newer than this "
                        f"Controller's v{self.current.version}; deploy a release that knows it"
                    )
                ]
            )
        if schema_version < 1:
            raise DocumentError([f"{self.section} has an invalid schema version {schema_version}"])
        upgraded = copy.deepcopy(dict(document))
        for step in self.versions[schema_version:]:
            assert step.upgrade is not None
            upgraded = step.upgrade(copy.deepcopy(upgraded))
        return upgraded


def _fields(section: str, *entries: tuple) -> tuple[RuntimeField, ...]:
    """Fields named after their `nest.toml` keys, with the file's variable and type."""
    fields = []
    for name, *flags in entries:
        entry = config_file.BY_KEY[f"{section}.{name}"]
        choices = next((f for f in flags if isinstance(f, tuple)), ())
        fields.append(
            RuntimeField(
                name,
                entry.env,
                entry.kind,
                safety="safety" in flags,
                unlimited="unlimited" in flags,
                choices=choices,
            )
        )
    return tuple(fields)


CONSOLE = SectionSchema(
    "console",
    DEPLOYMENT,
    (
        SchemaVersion(
            1,
            _fields(
                "console",
                ("controller_address",),
                ("controller_tls",),
                ("hosted_profile", CONSOLE_HOSTED_PROFILES),
                ("install_ref",),
            ),
        ),
    ),
    title="Console connection",
)

# `limits.admission_policy` stays startup-only (maintainer decision, #428): it is
# refused in the document like any other startup setting.
LIMITS = SectionSchema(
    "limits",
    DEPLOYMENT,
    (
        SchemaVersion(
            1,
            _fields(
                "limits",
                ("active_per_user", "safety"),
                ("active_per_project", "safety"),
                ("active_per_platform", "safety"),
                ("cpu_per_request", "safety", "unlimited"),
                ("gpu_per_request", "safety", "unlimited"),
                ("nodes_per_request", "safety", "unlimited"),
                ("cpu_per_project", "safety", "unlimited"),
                ("gpu_per_project", "safety", "unlimited"),
                ("walltime", "safety"),
                ("memory_per_node", "safety", "unlimited"),
                ("submissions_per_minute", "safety"),
                ("environment_builds", "safety"),
                ("batch_scripts", "safety"),
            ),
        ),
    ),
    title="Deployment limits",
)

SECTIONS: dict[str, SectionSchema] = {s.section: s for s in (CONSOLE, LIMITS)}
"""The deployment-scope sections, each its own document. The Platform document is
#436 Phase 3's schema and joins this table with it."""


# Allowlist ------------------------------------------------------------------------

_PLATFORM_KEYS = {k.key for k in config_file.PLATFORM_KEYS} | {"partition_settings", "id"}
_MAX_DEPTH = 4
_MAX_FIELDS = 200


def _flatten(path: str, value: object, depth: int = 0):
    """The leaf paths under `path`; an empty or too-deep table is a leaf itself."""
    if isinstance(value, Mapping) and value and depth < _MAX_DEPTH:
        for name, child in value.items():
            yield from _flatten(f"{path}.{name}", child, depth + 1)
    else:
        yield path, value


def _paths(schema: SectionSchema, document: Mapping[str, object]):
    """
    Each field of `document` with its value, whatever type it has; under any other
    key, each leaf path, so a key is refused even when its value is an empty table.
    """
    current = schema.current
    for name, value in document.items():
        if current.field(str(name)) is not None:
            yield str(name), value
        else:
            yield from _flatten(str(name), value)


def _refusal(section: str, path: str) -> str:
    """Why `path` is not a field of `section`'s document. Names only, never values."""
    label = f"{section}.{path}"
    entry = config_file.BY_KEY.get(label) or config_file.BY_KEY.get(path)
    env = path.upper() if path.upper().startswith("NEST_") else (entry.env if entry else None)
    env_entry = config_file.BY_ENV.get(env) if env else None
    if (entry is not None and entry.secret) or (
        env is not None and (env in SECRET_SETTINGS or (env_entry is not None and env_entry.secret))
    ):
        return f"{label} is a secret; secrets stay in the environment or a *_FILE"
    if path.lower().endswith("_file") or (env is not None and env.endswith("_FILE")):
        return f"{label} is a file path; file paths are never stored in the database"
    leaf = path.rsplit(".", 1)[-1]
    if (
        entry is not None
        or env_entry is not None
        or path in _PLATFORM_KEYS
        or leaf in _PLATFORM_KEYS
    ):
        return f"{label} is a startup-only setting; it stays in the environment or nest.toml"
    return f"{label} is not a field of the {section} document"


def _type_name(value: object) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, str):
        return "string"
    if isinstance(value, Mapping):
        return "table"
    if isinstance(value, list):
        return "array"
    return "null" if value is None else type(value).__name__


def document_from_bootstrap(
    schema: SectionSchema, bootstrap: Mapping[str, str]
) -> tuple[dict[str, object], list[str]]:
    """
    The version 1 document imported from env and file values: only the section's
    runtime fields that are explicitly set (non-empty), typed and canonicalised.
    Built-in defaults are never copied, and an unparseable boolean or integer is
    reported by field name without echoing its value.

    Returns:
        `(document, problems)`: The document (also usable when a problem is
            returned, though it will not pass validation) and any parse problems.
    """
    document: dict[str, object] = {}
    problems: list[str] = []
    for spec in schema.fields:
        raw = bootstrap.get(spec.env)
        if raw is None:
            continue
        value = raw.strip()
        if not value:
            continue
        key = schema.key(spec.name)
        if spec.unlimited and value == UNLIMITED:
            document[spec.name] = UNLIMITED
            continue
        if spec.kind == "boolean":
            lowered = value.lower()
            if lowered in ("1", "true", "yes", "on"):
                document[spec.name] = True
            elif lowered in ("0", "false", "no", "off"):
                document[spec.name] = False
            else:
                problems.append(f"{key} must be true or false")
        elif spec.kind == "integer":
            try:
                document[spec.name] = int(value)
            except ValueError:
                problems.append(f"{key} must be a whole number")
        elif spec.choices:
            lowered = value.lower()
            document[spec.name] = lowered
        else:
            document[spec.name] = value
    return document, problems


def check_document(schema: SectionSchema, document: object) -> list[str]:
    """
    Checks a current-version document against `schema`'s allowlist and types.

    Returns:
        `list[str]`: Problems, each naming the field and never its value.
    """
    if not isinstance(document, Mapping):
        return [f"{schema.section} must be a table, got {_type_name(document)}"]
    current = schema.current
    problems: list[str] = []
    seen: set[str] = set()
    for count, (path, value) in enumerate(_paths(schema, document)):
        if count >= _MAX_FIELDS:
            problems.append(f"{schema.section} has more than {_MAX_FIELDS} fields")
            break
        spec = current.field(path)
        if spec is None:
            problems.append(_refusal(schema.section, path))
            continue
        seen.add(path)
        key = schema.key(path)
        if spec.unlimited and value == UNLIMITED:
            continue
        expected = {"string": str, "boolean": bool, "integer": int}[spec.kind]
        if spec.kind == "integer" and isinstance(value, bool):
            ok = False
        else:
            ok = isinstance(value, expected)
        if not ok:
            allowed = f"{spec.kind} or {UNLIMITED!r}" if spec.unlimited else spec.kind
            article = "an" if allowed[0] in "aeiou" else "a"
            problems.append(f"{key} must be {article} {allowed}, got {_type_name(value)}")
        elif isinstance(value, str) and not value.strip():
            problems.append(f"{key} must not be empty")
        elif isinstance(value, str) and (
            value != value.strip() or any(unicodedata.category(ch) in ("Cc", "Cf") for ch in value)
        ):
            problems.append(
                f"{key} must not have leading or trailing whitespace or control characters"
            )
        elif spec.choices and value not in spec.choices:
            problems.append(f"{key} must be one of {', '.join(spec.choices)}")
        elif isinstance(value, str) and value == UNLIMITED:
            problems.append(f"{key} has no unlimited value; set an explicit bound")
    for spec in current.fields:
        if spec.safety and spec.name not in seen:
            hint = f"a value or {UNLIMITED!r}" if spec.unlimited else "a value"
            problems.append(
                f"{schema.key(spec.name)} is a safety field and must be set ({hint}); a "
                "missing one means missing or corrupted policy"
            )
    return problems


# Translation and validation -------------------------------------------------------


def _env_value(spec: RuntimeField, value: object) -> str:
    """A document value as its variable's string; empty (unset) for `unlimited`."""
    if spec.unlimited and value == UNLIMITED:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def to_environ(schema: SectionSchema, document: Mapping[str, object]) -> dict[str, str]:
    """
    The variables a current-version document sets: every field of the section, with
    an absent field unset (its built-in default), since the database owns them all.
    """
    environ = {spec.env: "" for spec in schema.fields}
    for spec in schema.fields:
        if spec.name in document:
            environ[spec.env] = _env_value(spec, document[spec.name])
    return environ


def bootstrap_problems(environ: Mapping[str, str]) -> list[str]:
    """What the startup loader reports for `environ`, empty when it is valid."""
    try:
        load_controller_config(environ)
    except ConfigError as exc:
        return list(exc.problems)
    return []


_NAME = re.compile(r"(?<![A-Z0-9_])NEST_[A-Z0-9_]+(?![A-Z0-9_])")


def _name_fields(schema: SectionSchema, problems: list[str]) -> list[str]:
    keys = {spec.env: schema.key(spec.name) for spec in schema.fields}

    def name(match: re.Match[str]) -> str:
        key = keys.get(match.group(0))
        return key if key else match.group(0)

    return [_NAME.sub(name, p) for p in problems]


_WINDOW = 6
_GOT = re.compile(r"[;,]?\s+got\s.*$")
"""The loader's trailing `got <value>` clause."""


def _echoes(problem: str, values: list[str]) -> bool:
    """Whether `problem` shows any part of a value: a whole short value, or any run
    of `_WINDOW` characters of a longer one (loaders may quote a truncated value)."""
    for value in values:
        if len(value) < _WINDOW:
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])", problem):
                return True
        elif any(value[i : i + _WINDOW] in problem for i in range(len(value) - _WINDOW + 1)):
            return True
    return False


def _value_free(
    schema: SectionSchema, document: Mapping[str, object], problems: list[str]
) -> list[str]:
    """
    The startup loader's problems with the fields named by their keys and no stored
    value in them: a problem that would show one is replaced by one naming the
    fields only, since a stored value reaches logs, the Console and `config show`.
    Only free-form strings are checked: integers, booleans and choices passed
    `check_document`, so they cannot carry arbitrary text.
    """
    values = [
        text
        for spec in schema.fields
        if spec.name in document and spec.kind == "string" and not spec.choices
        for text in {_env_value(spec, document[spec.name]), str(document[spec.name])}
        if text
    ]
    keys = [schema.key(spec.name) for spec in schema.fields]
    clean = []
    for problem in _name_fields(schema, problems):
        problem = _GOT.sub("", problem)
        if _echoes(problem, values):
            named = [k for k in keys if k in problem] or [schema.section]
            problem = (
                f"{', '.join(named)}: the startup checks reject this value (not shown, "
                "since stored values are never echoed)"
            )
        if problem not in clean:
            clean.append(problem)
    return clean


_RELEASE_TAG = re.compile(r"v\d{1,4}\.\d{1,4}\.\d{1,4}(?:(?:a|b|rc)\d{1,4})?")


def _install_ref_problems(document: Mapping[str, object]) -> list[str]:
    """A stored release ref must not name a release newer than this Controller."""
    ref = document.get("install_ref")
    if not isinstance(ref, str) or not _RELEASE_TAG.fullmatch(ref):
        return []
    from . import __version__

    try:
        running = Version(__version__)
        wanted = Version(ref[1:])
    except InvalidVersion, TypeError:
        return []
    if wanted > running:
        return [
            (
                "console.install_ref names a release newer than this Controller's version "
                f"{running}; move it with the Release Deploy"
            )
        ]
    return []


def _bootstrap_without_section(
    schema: SectionSchema, bootstrap: Mapping[str, str]
) -> dict[str, str]:
    """The bootstrap with the section's own runtime variables removed, so problems
    they cause are not mistaken for problems of the rest of the configuration."""
    keys = {spec.env for spec in schema.fields}
    return {name: value for name, value in bootstrap.items() if name not in keys}


def validate(
    schema: SectionSchema,
    document: Mapping[str, object],
    bootstrap: Mapping[str, str],
) -> list[str]:
    """
    Checks a current-version document merged with the current env and file values,
    with the startup loader. Problems the bootstrap has on its own outside this
    section are not the document's and are left out; problems caused by the
    section's variables (mounting defaults from the document) are the document's.
    """
    problems = check_document(schema, document)
    if problems:
        return problems
    merged = {**bootstrap, **to_environ(schema, document)}
    known = set(bootstrap_problems(_bootstrap_without_section(schema, bootstrap)))
    problems = _value_free(
        schema, document, [p for p in bootstrap_problems(merged) if p not in known]
    )
    if schema.section == "console":
        problems.extend(_install_ref_problems(document))
    return problems


# Stored versions and their state --------------------------------------------------


@dataclass(frozen=True)
class StoredVersion:
    """One row of `config_versions`."""

    scope: str
    section: str
    version: int
    schema_version: int
    document: object
    actor: str
    reason: str | None = None
    created_at: datetime | None = None
    platform_id: UUID | None = None

    @property
    def digest(self) -> str:
        """SHA-256 of the schema version and document as canonical JSON, so a row
        changed in place (outside the immutability trigger) is validated again."""
        canonical = json.dumps(
            [self.schema_version, self.document],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class SectionState:
    """
    A section as this Controller sees it.

    Attributes:
        schema ([`runtime_settings.SectionSchema`]): Its schema.
        stored ([`runtime_settings.StoredVersion`] or `None`): The current stored
            version, or `None` while env and file own the section.
        document (`dict` or `None`): The stored document upgraded to the current
            schema, when it is valid.
        problems (`tuple[str, ...]`): Why the stored version is invalid. An invalid
            section has no values: it never falls back to an earlier version.
    """

    schema: SectionSchema
    stored: StoredVersion | None = None
    document: dict[str, object] | None = None
    problems: tuple[str, ...] = field(default_factory=tuple)

    @property
    def owner(self) -> str:
        """`database` when a version is stored, else `bootstrap` (env and file)."""
        return "database" if self.stored is not None else "bootstrap"

    @property
    def valid(self) -> bool:
        return not self.problems


def evaluate(
    schema: SectionSchema,
    stored: StoredVersion | None,
    bootstrap: Mapping[str, str],
) -> SectionState:
    """
    Loads a section's current stored version: upgrade, allowlist, then validation
    with the current bootstrap. Never raises for a bad document; the problems are in
    the result.
    """
    if stored is None:
        return SectionState(schema)
    if not isinstance(stored.document, Mapping):
        return SectionState(
            schema,
            stored,
            problems=(f"{schema.section} must be a table, got {_type_name(stored.document)}",),
        )
    try:
        document = schema.upgrade(stored.schema_version, stored.document)
    except DocumentError as exc:
        return SectionState(schema, stored, problems=tuple(exc.problems))
    problems = validate(schema, document, bootstrap)
    if problems:
        return SectionState(schema, stored, problems=tuple(problems))
    return SectionState(schema, stored, document)


# Drift --------------------------------------------------------------------------


def _normalized(spec: RuntimeField, raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    value = raw.strip()
    if spec.kind == "boolean":
        lowered = value.lower()
        if lowered in ("1", "true", "yes", "on"):
            return "true"
        if lowered in ("0", "false", "no", "off"):
            return "false"
        return value
    if spec.kind == "integer":
        try:
            return str(int(value))
        except ValueError:
            return value
    return value


def _bootstrap_values(schema: SectionSchema, bootstrap: Mapping[str, str]) -> dict[str, str | None]:
    return {spec.name: _normalized(spec, bootstrap.get(spec.env)) for spec in schema.fields}


def bootstrap_digest(schema: SectionSchema, bootstrap: Mapping[str, str]) -> str:
    """SHA-256 of this replica's env and file values for the section's runtime fields."""
    canonical = json.dumps(_bootstrap_values(schema, bootstrap), sort_keys=True)
    return hashlib.sha256(f"{schema.section}\n{canonical}".encode()).hexdigest()


def drifted_fields(state: SectionState, bootstrap: Mapping[str, str]) -> list[str]:
    """
    Keys of the runtime fields whose env and file value differs from the stored
    document, including a field set in the document but unset in env. Empty while
    the section is not stored; every field of an invalid stored section differs.
    """
    if state.stored is None:
        return []
    schema = state.schema
    if state.document is None:
        return [schema.key(spec.name) for spec in schema.fields]
    ours = _bootstrap_values(schema, bootstrap)
    drifted = []
    for spec in schema.fields:
        stored = state.document.get(spec.name)
        theirs = None if stored is None else _normalized(spec, _env_value(spec, stored))
        if ours[spec.name] != theirs:
            drifted.append(schema.key(spec.name))
    return drifted


# Effective values -----------------------------------------------------------------


def _shown(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def effective_rows(
    resolution: config_file.Resolution,
    states: Mapping[str, SectionState],
    *,
    include_unset: bool = False,
) -> list[dict[str, str]]:
    """
    `config show` rows with the database applied: each field of a stored section has
    the source `database vN` and the stored value, `default` when the document leaves
    it out, or `database vN (invalid)` without a value when the version does not
    load. Other rows are [`config_file.effective`]'s.
    """
    owned = {
        spec.env: (state, spec)
        for state in states.values()
        if state.stored is not None
        for spec in state.schema.fields
    }
    rows = []
    for row in config_file.effective(resolution, include_unset=True):
        hit = owned.get(row["env"])
        if hit is not None:
            state, spec = hit
            assert state.stored is not None
            label = f"database v{state.stored.version}"
            if state.document is None:
                row = {**row, "source": f"{label} (invalid)", "value": ""}
            elif spec.name in state.document:
                row = {**row, "source": label, "value": _shown(state.document[spec.name])}
            else:
                row = {**row, "source": "default", "value": ""}
        if include_unset or row["value"] or row["source"].startswith("database"):
            rows.append(row)
    return rows


def applies(state: SectionState, supported: frozenset[str]) -> bool:
    """
    Whether a Controller supporting `supported` requirements applies the section's
    stored version. A stored version it cannot apply registers a requirement it
    lacks, so it keeps its env and file values until restarted, and then refuses
    to start.
    """
    return (
        state.stored is not None
        and {
            DB_SETTINGS_REQUIREMENT,
            schema_requirement(state.schema.section, state.stored.schema_version),
        }
        <= supported
    )


def console_connect(
    state: SectionState,
    bootstrap: Mapping[str, str],
    redirect_url: str | None = None,
) -> tuple[ConsoleConnectConfig | None, list[str]]:
    """
    The Console connection settings built from a stored `console` section merged
    with the current bootstrap, or the section's problems when it is invalid.

    The database owns every runtime field of a stored section: a field absent from
    the document is unset (its built-in default), never the env or file value. A
    caller uses env and file only when no version applies.

    Returns:
        `(connect, problems)`: The effective settings, or `None` with the value-free
            problems when the stored section does not load.
    """
    if state.schema.section != "console":
        raise ValueError("only the console section has connection settings")
    if state.stored is None:
        return None, []
    if state.document is None:
        return None, list(state.problems)
    merged = {**bootstrap, **to_environ(state.schema, state.document)}
    redirect = redirect_url or bootstrap.get("NEST_GOOGLE_REDIRECT_URL")
    connect, problems = console_connect_from_environ(merged, redirect)
    if problems:
        return None, _value_free(state.schema, state.document, problems)
    return connect, []


def field_views(
    state: SectionState, resolution: config_file.Resolution, *, applied: bool
) -> list[dict[str, object]]:
    """
    Each field of a section for the Console. `value` and `source` are what this
    replica has in force: the stored version's when it applies it (`applied`), else
    its env and file values. `stored` is the stored version's value, `None` when
    unset, invalid or nothing is stored. `value` is `None` for a built-in default
    and, when the applied version is invalid, for every field.
    """
    rows = {r["env"]: r for r in config_file.effective(resolution, include_unset=True)}
    drifted = set(drifted_fields(state, resolution.environ))
    document = state.document or {}
    views = []
    for spec in state.schema.fields:
        key = state.schema.key(spec.name)
        stored = document.get(spec.name)
        if applied and state.document is None:
            source, value = "database", None
        elif applied:
            source, value = ("database", stored) if stored is not None else ("default", None)
        else:
            row = rows.get(spec.env)
            source = row["source"] if row else "default"
            value = row["value"] if row and row["value"] else None
        views.append(
            {
                "key": key,
                "env": spec.env,
                "source": source,
                "value": value,
                "stored": stored,
                "safety": spec.safety,
                "drifted": key in drifted,
            }
        )
    return views
