"""
`nest-controller`: run the Controller, or check and show its configuration.

- `nest-controller` (or `nest-controller serve`) starts the Controller, like
  `python -m nest.controller`.
- `nest-controller config check` validates the configuration file and the environment
  together, exactly as the Controller does at startup, without starting anything or
  contacting the database, SMTP server, Google or a Platform. Exits 0 when valid and
  2 when not.
- `--file PATH` checks a candidate file instead, and `--unset NAME` treats the variables
  the candidate replaces as unset, so a migration can be checked before the restart.
- `nest-controller config show` prints every setting that is set, with the file key,
  the variable, where the value came from (`file`, `env`, `env (overrides file)`) and
  the value. Secrets are always redacted; the database URL's password and query too.
  With `--database` it also reads the stored runtime settings (`NEST_DATABASE_URL`,
  read-only): a field of a stored section shows the source `database vN`, or
  `database vN (invalid)` and exits 2 when that version does not load.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Sequence

from . import config_file, runtime_settings
from .config import ConfigError, load_controller_config
from .db.connection import DatabaseError
from .runtime_settings import DEPLOYMENT, SECTIONS, SectionState, bootstrap_problems, evaluate


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nest-controller",
        description="Run the Nest Controller, or check and show its configuration.",
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="Start the Controller (the default)")
    configuration = commands.add_parser("config", help="Check or show the configuration")
    actions = configuration.add_subparsers(dest="action", required=True)
    for name, text in (
        ("check", "Validate the configuration file and environment, then exit"),
        ("show", "Print the effective settings and their sources, secrets redacted"),
    ):
        action = actions.add_parser(name, help=text, description=text)
        action.add_argument(
            "--file",
            metavar="PATH",
            help=f"Configuration file to read instead of {config_file.CONFIG_FILE_ENV} or "
            f"{config_file.CONFIG_TOML_ENV} (default {config_file.DEFAULT_CONFIG_FILE})",
        )
        action.add_argument(
            "--unset",
            action="append",
            default=[],
            metavar="NAME",
            help="Treat environment variable NAME as unset, such as one the candidate file "
            "replaces (NEST_PLATFORMS_ENV); repeat for each",
        )
        if name == "show":
            action.add_argument("--all", action="store_true", help="Include unset settings")
            action.add_argument("--json", action="store_true", help="Print JSON")
            action.add_argument(
                "--database",
                action="store_true",
                help="Also read the stored runtime settings from NEST_DATABASE_URL (read-only)",
            )
    return parser


def _environ(path: str | None, unset: Sequence[str] = ()) -> dict[str, str]:
    environ = dict(os.environ)
    for name in unset:
        # Empty means unset to every reader, as Compose passes an unset variable.
        environ[name] = ""
    if path is not None:
        # A candidate file given on the command line replaces any inline content.
        environ.pop(config_file.CONFIG_TOML_ENV, None)
        environ[config_file.CONFIG_FILE_ENV] = os.path.abspath(path)
    return environ


def _resolve(path: str | None, unset: Sequence[str] = ()) -> config_file.Resolution | None:
    try:
        return config_file.resolve(_environ(path, unset))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return None


def _validate(resolution: config_file.Resolution) -> list[str]:
    """Problems `load_controller_config` reports, each file value named by its key."""
    try:
        load_controller_config(resolution.environ)
    except ConfigError as exc:
        return resolution.annotate(exc.problems)
    return []


def check(path: str | None, unset: Sequence[str] = ()) -> int:
    resolution = _resolve(path, unset)
    if resolution is None:
        return 2
    source = resolution.describe()
    problems = _validate(resolution)
    for message in config_file.warnings(resolution):
        print(f"warning: {message}", file=sys.stderr)
    if problems:
        print(ConfigError(problems), file=sys.stderr)
        return 2
    print(f"Configuration is valid: {source}")
    return 0


def _stored(resolution: config_file.Resolution) -> dict[str, SectionState]:
    """
    Each deployment section as the Controller would load it from the database.

    Raises:
        [`config.ConfigError`]: If the configuration names no usable database.
        [`db.DatabaseError`]: If the database cannot be read.
    """
    from .db import Database, schema_status
    from .db.config_versions import ConfigVersionStore

    config = load_controller_config(resolution.environ)
    if config.database is None:
        raise ConfigError(["--database needs NEST_DATABASE_URL"])
    database = Database(config.database)
    database.open()
    try:
        with database.connection() as conn:
            unsupported = schema_status(conn).unsupported
        stored = {
            v.section: v
            for v in ConfigVersionStore(database).current()
            if v.scope == DEPLOYMENT and v.section in SECTIONS
        }
    finally:
        database.close()
    if unsupported:
        print(
            "warning: the database requires "
            + ", ".join(f"`{r}`" for r in unsupported)
            + ", which this Controller does not support; it would refuse to start",
            file=sys.stderr,
        )
    baseline = bootstrap_problems(resolution.environ)
    return {
        name: evaluate(schema, stored.get(name), resolution.environ, baseline=baseline)
        for name, schema in SECTIONS.items()
    }


def show(
    path: str | None,
    *,
    include_unset: bool,
    as_json: bool,
    unset: Sequence[str] = (),
    database: bool = False,
) -> int:
    resolution = _resolve(path, unset)
    if resolution is None:
        return 2
    states: dict[str, SectionState] = {}
    if database:
        try:
            states = _stored(resolution)
        except (ConfigError, DatabaseError) as exc:
            print(exc, file=sys.stderr)
            return 2 if isinstance(exc, ConfigError) else 3
    rows = runtime_settings.effective_rows(resolution, states, include_unset=include_unset)
    if not as_json:
        print(f"Configuration file: {resolution.describe()}")
    print(config_file.render(rows, as_json=as_json), flush=True)
    problems = _validate(resolution)
    for state in states.values():
        problems.extend(f"invalid stored setting: {p}" for p in state.problems)
    if problems:
        print(ConfigError(problems), file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None, *, serve: Callable[[], None] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "config":
        if args.action == "check":
            return check(args.file, args.unset)
        return show(
            args.file,
            include_unset=args.all,
            as_json=args.json,
            unset=args.unset,
            database=args.database,
        )
    if serve is None:
        from .controller import main as serve
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
