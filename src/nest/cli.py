"""
`nest`: sign the command line in to Nest.

Usage:

    nest login  [--url URL] [--no-browser]   # approve a CLI sign-in in a browser
    nest logout [--url URL] [--local]        # revoke the session and delete it
    nest auth status [--url URL] [--check] [--json]
    nest platforms list [--url URL] [--project-id UUID] [--json]
    nest platforms show SLUG [--url URL] [--project-id UUID] [--json]
    nest platforms default --project-id UUID [--url URL] [--json]
    nest projects list [--json]              # Projects you may run in on this Controller
    nest projects current [--json]           # the Project the SDK would use, and why
    nest projects select                     # choose it by name, on a terminal
    nest projects use ID|NAME                # save the Project the SDK uses here
    nest projects forget                     # forget the saved Project
    nest partitions list [--platform SLUG] [--json]   # partitions you may select there
    nest partitions current [--platform SLUG] [--json]
    nest partitions use NAME|auto [--platform SLUG]   # save the partition calls run on
    nest partitions forget [--platform SLUG]          # back to the Platform's default
    nest gpu-types list [--platform SLUG] [--json]    # GPU types your Project may require
    nest gpu-types current [--platform SLUG] [--json]
    nest gpu-types use TYPE [--platform SLUG]         # save the GPU type calls require
    nest gpu-types forget [--platform SLUG]           # back to untyped GPUs
    nest limits [--json]                     # your Project's usage limits and current use
    nest files upload DIR [--label L] [--resume ID] [--jobs N] [--exclude PATTERN]...
    nest files download ID DIR [--jobs N]
    nest files list [--page CURSOR] [--json]
    nest files show ID [--json]
    nest files files ID [--page N] [--json]
    nest files keep ID [--off]
    nest files delete ID [--remove-names] [--yes]
    nest files days [--json]
    nest execution list [--limit N] [--search TEXT] [--job-id N] [--name TEXT] [--state STATE]
                         [--since TIME] [--until TIME] [--partition NAME] [--submitter ID|me]
                         [--page CURSOR] [--json]
    nest execution status ID [--wait [--timeout S]] [--json]
    nest execution logs ID [--worker | --rank N] [--tail BYTES] [--offset N] [--follow [--timeout S]] [--json]
    nest execution cancel ID [--yes] [--json]

Every command talks to the Nest named by `--url`, else `NEST_AUTH_URL`, else the
Cerulean-hosted Nest at `https://nest.cerulean.works`. Its earlier origin,
`https://auth.nest.cerulean.works`, is retired: naming it prints a notice to sign in
again at the current origin (sessions are never moved between origins).

`nest login` is optional: commands that need a Nest session sign in the same way
when there is none. Sessions are kept in `NEST_CLI_CREDENTIALS_FILE` (default
`~/.config/nest/credentials.json`), one per Nest, readable only by you. No command takes a token
or password as an argument.

A login has a fixed end that using it does not extend; `nest auth status` shows it.
From 3 days before, commands that use the login say so on standard error, at most once
a day, except with `--json` or a CI service identity.

`nest platforms` lists only the HPC Platforms granted to your Projects.
`nest platforms default` shows which of a Project's eligible Platforms a job that
names none runs on, and why; a Project Owner or Admin chooses it in a browser.

`nest projects` asks the Controller the SDK is configured for (the same
`NEST_PROFILE`, `NEST_CONTROLLER_ADDRESS` and `NEST_AUTH_URL` settings) which Nest
Projects you may run in, and keeps the SDK's saved choice for that Controller and
account in `NEST_PREFERENCES_FILE`. `NEST_PROJECT_ID` always overrides it.
`nest projects select` lists them by name and role and saves your choice; it needs
a terminal. `nest projects use` takes a Project's ID or a name only one of them
has, and needs none. `nest project` is the same command.

`nest partitions` chooses the Slurm partition a call that names none in
`@nest.remote(partition=...)` runs on, saved per HPC Platform (the one the SDK's
Controller runs calls on, or `--platform`) and account beside the Project choice,
so a name meant for one cluster never reaches another. `NEST_PARTITION` overrides
it, and the decorator's `partition=` overrides both. `use auto` saves automatic
placement, which calls get only from a Controller that offers it; until then they
are refused. `nest partition` is the same command.

`nest limits` asks the Controller the SDK is configured for what it enforces for
your Project (chosen as the SDK chooses it) and what the Project's live Runs hold
now; [`nest.project_limits`] is the same in Python. It works with a CI service
identity too.

`nest gpu-types` likewise saves, per Platform and account, the GPU type (such as
`h200`) a call that names none in `@nest.remote(gpu_type=...)` requires.
`NEST_GPU_TYPE` overrides it, and the decorator's `gpu_type=` overrides both. A
type is sent only to a Controller that enforces GPU types (`gpu_type/v1`), against
its operator's inventory; any other Controller refuses calls that require one.
`list` shows the types your Project is granted there. `nest gpu-type` is the same
command.

`nest execution` reads a detached execution by its ID from the same Controller, for
example in a CI step: `status` prints its state, the Slurm job's exit code and the
function's outcome, and `--wait` polls until it is final; `logs` prints what its
function wrote to stdout and stderr (the last 64 KiB by default; `--rank N` for
a rank of a distributed call), or with `--worker` the whole worker job log, which
only a Platform administrator may read; `--follow` keeps printing new output
until the execution is final or `UNKNOWN`. `--json` prints machine-readable JSON (one object per
read with `logs --follow`).

`nest execution cancel` asks the Controller to cancel one execution by its Nest
execution ID, never a Slurm job ID, pattern or several IDs. It asks on a terminal
unless `--yes` is given; a non-interactive invocation without `--yes`, a no, EOF,
an invalid answer or Ctrl+C sends no cancellation request. It reports the
Controller's answer: `CANCEL_REQUESTED` (accepted; `scancel` is sent or pending,
and the execution is cancelled only once Slurm reports it), `CANCELLED` (before
`sbatch`; no Slurm job exists) or `ALREADY_FINAL` (nothing to cancel). `--json`
prints one object with `outcome`, `signalled` and `status`; prompts and
diagnostics go to standard error. A sent request whose reply is lost, timed out
or interrupted is reported as unconfirmed: it is not retried automatically and
it is not proof that a Slurm job stopped; check `nest execution status ID`.

Exit status: 0 on success, 1 when not signed in or the sign-in was denied or
expired, the Platform, Project or execution is not available, or no Project can be
chosen, 2 for invalid configuration or arguments, 3 when Nest is unreachable.
`nest execution status` and `nest execution logs --follow` exit 0 only when the
execution `SUCCEEDED`, 4 when it ended otherwise (`FAILED`, `CANCELLED` or
`UNKNOWN`), and 5 when it is not final yet (or `--timeout` passed first).
`nest execution cancel` exits 0 when the Controller accepted the request or the
execution was already final, 1 when the request was refused or its outcome is
unknown after a timeout or other error, or when a terminal answer declined, was
empty, EOF or invalid and no request was sent, 2 when it needs a terminal answer
or `--yes`, 3 when the Controller is unreachable or the connection was lost, and
130 when interrupted.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import sys
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

try:
    import termios
except ImportError:  # A terminal without POSIX termios still takes a typed answer.
    termios = None

import grpc

from .compute_network import DOCS_URL, NOTICE
from .config import (
    HOSTED_AUTH_URL,
    LEGACY_HOSTED_AUTH_URLS,
    MAIN_AUTH_URL,
    ConfigError,
    apply_client_profile,
    is_hosted_controller,
    load_cli_auth_config,
    load_client_config,
    load_client_profiles,
    save_client_profile,
)
from .errors import (
    AuthenticationRequiredError,
    ControllerRefusalError,
    FileSetBusyError,
    FileSetStateError,
    FileSetUnavailableError,
    FileSetUnknownError,
    FileTransferError,
    InfrastructureError,
    ProjectSelectionError,
    RemoteAccessDeniedError,
    RpcTimeoutError,
    UnsupportedFeatureError,
    never_sent,
)
from .execution import DEFAULT_LOG_BYTES, MAX_LOG_BYTES, error_text
from .login import (
    AuthError,
    CredentialsFileError,
    LoginDeniedError,
    LoginExpiredError,
    NestUnavailableError,
    SessionRefusedError,
    has_unsaved_login,
    login,
    logout,
    not_deleted,
    status,
)
from .login_notice import remaining_text, show_login_warning, write_line
from .manifest import shown
from .package_status import EnvironmentRebuildWarning, download_text, notice_text
from .platforms import (
    PlatformInfo,
    PlatformNotAvailableError,
    get_platform,
    list_platforms,
    project_platforms,
)
from .project_selection import is_interactive


def _version_line() -> str:
    from . import __version__

    return f"nest {__version__}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nest", description="Sign in to Nest and discover HPC Platforms."
    )
    parser.add_argument(
        "--version", action="version", version=_version_line(), help="show the SDK version"
    )
    url = argparse.ArgumentParser(add_help=False)
    url.add_argument(
        "--url",
        metavar="URL",
        help=(
            "Nest's sign-in address, such as https://nest.example.com "
            f"(default: NEST_AUTH_URL, else {HOSTED_AUTH_URL})"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="show the SDK version, as nest --version")
    signin = commands.add_parser(
        "login", parents=[url], help="sign in by approving this CLI in a browser"
    )
    signin.add_argument("--no-browser", action="store_true", help="only print the approval link")
    signout = commands.add_parser(
        "logout", parents=[url], help="revoke the Nest session and delete it"
    )
    signout.add_argument(
        "--local", action="store_true", help="only delete it here, without contacting Nest"
    )
    auth = commands.add_parser("auth", help="inspect or clear the Nest session")
    actions = auth.add_subparsers(dest="action", required=True)
    show = actions.add_parser("status", parents=[url], help="show the stored Nest session")
    show.add_argument("--check", action="store_true", help="also ask Nest whether it is valid")
    show.add_argument("--json", action="store_true", help="print JSON")
    clear = actions.add_parser("logout", parents=[url], help="same as nest logout")
    clear.add_argument("--local", action="store_true", help=argparse.SUPPRESS)
    platforms = commands.add_parser("platforms", help="list the HPC Platforms available to you")
    platform_actions = platforms.add_subparsers(dest="action", required=True)
    scope = argparse.ArgumentParser(add_help=False)
    scope.add_argument(
        "--project-id", type=UUID, metavar="UUID", help="only Platforms granted to this Project"
    )
    scope.add_argument("--json", action="store_true", help="print JSON")
    platform_actions.add_parser(
        "list", parents=[url, scope], help="list the Platforms available to you"
    )
    show_platform = platform_actions.add_parser(
        "show", parents=[url, scope], help="describe one available Platform"
    )
    show_platform.add_argument("platform", metavar="SLUG", help="the Platform's slug or ID")
    default_platform = platform_actions.add_parser(
        "default", parents=[url], help="show the Platform a Project's jobs default to"
    )
    default_platform.add_argument(
        "--project-id", type=UUID, metavar="UUID", required=True, help="the Project"
    )
    default_platform.add_argument("--json", action="store_true", help="print JSON")
    projects = commands.add_parser(
        "projects",
        aliases=["project"],
        help="choose the Nest Project the SDK runs in on this Controller",
    )
    project_actions = projects.add_subparsers(dest="action", required=True)
    as_json = argparse.ArgumentParser(add_help=False)
    as_json.add_argument("--json", action="store_true", help="print JSON")
    project_actions.add_parser(
        "list", parents=[as_json], help="list the Projects you may run in here"
    )
    project_actions.add_parser(
        "current", parents=[as_json], help="show the Project the SDK would run in, and why"
    )
    project_actions.add_parser(
        "select", help="choose the Project the SDK runs in here from a list, by name"
    )
    use = project_actions.add_parser("use", help="save the Project the SDK runs in here")
    use.add_argument(
        "project",
        metavar="PROJECT",
        help="an eligible Project's ID, or a name only one eligible Project has",
    )
    project_actions.add_parser("forget", help="forget the saved Project")
    profiles = commands.add_parser(
        "profile", aliases=["profiles"], help="list or choose the connection profile"
    )
    profile_actions = profiles.add_subparsers(dest="action", required=True)
    profile_actions.add_parser("list", help="list the profiles, marking the one in use")
    use_profile = profile_actions.add_parser(
        "use", help="save the profile the SDK and CLI use, in ~/.config/nest/config.toml"
    )
    use_profile.add_argument("name", metavar="NAME", help="hosted, local or a defined profile")
    partitions = commands.add_parser(
        "partitions",
        aliases=["partition"],
        help="choose the Slurm partition calls run on, per HPC Platform",
    )
    partition_actions = partitions.add_subparsers(dest="action", required=True)
    on_platform = argparse.ArgumentParser(add_help=False)
    on_platform.add_argument(
        "--platform",
        metavar="SLUG",
        help="the HPC Platform (default: the one the SDK's Controller runs calls on)",
    )
    partition_actions.add_parser(
        "list",
        parents=[on_platform, as_json],
        help="list the partitions your Project may select on the Platform",
    )
    partition_actions.add_parser(
        "current",
        parents=[on_platform, as_json],
        help="show the partition a call that names none runs on, and why",
    )
    use_partition = partition_actions.add_parser(
        "use", parents=[on_platform], help="save the partition calls run on, for this Platform"
    )
    use_partition.add_argument(
        "partition",
        metavar="NAME",
        help="a partition name, or `auto` to let the Controller place calls (when it can)",
    )
    partition_actions.add_parser(
        "forget",
        parents=[on_platform],
        help="forget the saved partition: calls use the Platform's default again",
    )
    gpu_type_parser = commands.add_parser(
        "gpu-types",
        aliases=["gpu-type"],
        help="choose the GPU type calls require, per HPC Platform",
    )
    gpu_type_actions = gpu_type_parser.add_subparsers(dest="action", required=True)
    gpu_type_actions.add_parser(
        "list",
        parents=[on_platform, as_json],
        help="list the GPU types your Project may require on the Platform, and your choice",
    )
    gpu_type_actions.add_parser(
        "current",
        parents=[on_platform, as_json],
        help="show the GPU type a call that names none requires, and why",
    )
    use_gpu_type = gpu_type_actions.add_parser(
        "use", parents=[on_platform], help="save the GPU type calls require, for this Platform"
    )
    use_gpu_type.add_argument("gpu_type", metavar="TYPE", help="a GPU type name, such as h200")
    gpu_type_actions.add_parser(
        "forget",
        parents=[on_platform],
        help="forget the saved GPU type: calls ask for untyped GPUs again",
    )
    limits = commands.add_parser(
        "limits", help="show your Project's usage limits and what its live Runs hold"
    )
    limits.add_argument("--json", action="store_true", help="print JSON")
    files = commands.add_parser("files", help="send, download and inspect file sets")
    file_actions = files.add_subparsers(dest="action", required=True)
    upload = file_actions.add_parser("upload", parents=[as_json], help="send a folder")
    upload.add_argument("directory", metavar="DIR", help="the folder to send")
    upload.add_argument("--label", default="", metavar="L", help="name the new file set")
    upload.add_argument("--resume", metavar="ID", help="take up an earlier upload")
    upload.add_argument("--jobs", type=int, default=4, metavar="N", help="files sent at once")
    upload.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PATTERN",
        help="leave out matching paths; repeat for several patterns",
    )
    download = file_actions.add_parser(
        "download", parents=[as_json], help="download a file set into a folder"
    )
    download.add_argument("file_set_id", metavar="ID", help="the file set to download")
    download.add_argument("directory", metavar="DIR", help="the folder to write")
    download.add_argument("--jobs", type=int, default=4, metavar="N", help="files read at once")
    list_files = file_actions.add_parser("list", parents=[as_json], help="list file sets")
    list_files.add_argument(
        "--page", default="", metavar="CURSOR", help="continue after an earlier listing"
    )
    show_file = file_actions.add_parser("show", parents=[as_json], help="describe a file set")
    show_file.add_argument("file_set_id", metavar="ID", help="the file set to describe")
    manifest_files = file_actions.add_parser(
        "files", parents=[as_json], help="list one page of a file set's manifest"
    )
    manifest_files.add_argument("file_set_id", metavar="ID", help="the file set to list")
    manifest_files.add_argument(
        "--page", type=int, default=0, metavar="N", help="the manifest page (default 0)"
    )
    keep_file = file_actions.add_parser("keep", help="keep a file set, or let it expire")
    keep_file.add_argument("file_set_id", metavar="ID", help="the file set to mark")
    keep_file.add_argument("--off", action="store_true", help="take the kept mark away")
    delete_file = file_actions.add_parser(
        "delete", help="ask for a file set's deletion", allow_abbrev=False
    )
    delete_file.add_argument("file_set_id", metavar="ID", help="the file set to delete")
    delete_file.add_argument(
        "--remove-names", action="store_true", help="remove its label and file names too"
    )
    delete_file.add_argument(
        "--yes", action="store_true", help="do not ask before the irreversible deletion"
    )
    file_actions.add_parser("days", parents=[as_json], help="show how long unkept file sets stay")
    execution = commands.add_parser(
        "execution", help="list executions, read one's status or log, or cancel one by its ID"
    )
    execution_actions = execution.add_subparsers(dest="action", required=True)
    target = argparse.ArgumentParser(add_help=False)
    target.add_argument("execution_id", metavar="ID", help="the Nest execution ID")
    target.add_argument("--json", action="store_true", help="print JSON")
    list_runs = execution_actions.add_parser(
        "list",
        help="list your Project's newest executions on this Controller, with their IDs",
    )
    list_runs.add_argument(
        "--limit", type=int, default=20, metavar="N", help="most executions (default 20, max 200)"
    )
    list_runs.add_argument(
        "--page", default="", metavar="CURSOR", help="continue after an earlier listing"
    )
    list_runs.add_argument(
        "--search",
        default="",
        metavar="TEXT",
        help=(
            "only runs matching TEXT: a Slurm job ID, an Execution ID or its first "
            "characters, or part of a function or Slurm job name"
        ),
    )
    list_runs.add_argument(
        "--job-id", type=int, metavar="N", help="only runs that had Slurm job N on this Platform"
    )
    list_runs.add_argument(
        "--name",
        default="",
        metavar="TEXT",
        help="only runs whose function or job name contains TEXT",
    )
    list_runs.add_argument(
        "--state",
        dest="states",
        action="append",
        default=[],
        metavar="STATE",
        help=(
            "only runs in this state (PREPARING, QUEUED, RUNNING, SUCCEEDED, FAILED, "
            "CANCELLED or UNKNOWN); repeat to list several"
        ),
    )
    list_runs.add_argument(
        "--since",
        metavar="TIME",
        help="only runs Nest accepted after TIME (ISO 8601: a date or date-time)",
    )
    list_runs.add_argument(
        "--until",
        metavar="TIME",
        help="only runs Nest accepted before TIME (ISO 8601: a date or date-time)",
    )
    list_runs.add_argument(
        "--partition", default="", metavar="NAME", help="only runs whose latest attempt is on NAME"
    )
    list_runs.add_argument(
        "--submitter",
        default="",
        metavar="ID|me",
        help="only runs this Nest User submitted; me is the signed-in User",
    )
    list_runs.add_argument("--json", action="store_true", help="print JSON")
    show_execution = execution_actions.add_parser(
        "status",
        parents=[target],
        help="show its state, exit code and outcome; exit 0 only if it succeeded",
    )
    show_execution.add_argument(
        "--wait", action="store_true", help="poll until it is final (or UNKNOWN)"
    )
    show_execution.add_argument(
        "--timeout", type=float, metavar="SECONDS", help="with --wait, give up after this long"
    )
    read_log = execution_actions.add_parser(
        "logs", parents=[target], help="print its function's output (stdout and stderr)"
    )
    read_log.add_argument(
        "--worker",
        action="store_true",
        help="print the whole worker job log instead (Platform administrators only)",
    )
    read_log.add_argument(
        "--rank", type=int, metavar="N", help="a distributed call's rank to read (default 0)"
    )
    read_log.add_argument(
        "--tail",
        type=int,
        metavar="BYTES",
        default=DEFAULT_LOG_BYTES,
        help=f"most bytes per read (default {DEFAULT_LOG_BYTES}, at most {MAX_LOG_BYTES})",
    )
    read_log.add_argument(
        "--offset", type=int, metavar="N", help="read from byte N instead of the end"
    )
    read_log.add_argument(
        "--follow",
        action="store_true",
        help="keep printing new output until it is final; exit 0 only if it succeeded",
    )
    read_log.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help="with --follow, stop after this long (exit 5 if it is not final yet)",
    )
    read_log.add_argument(
        "--interval",
        type=float,
        metavar="SECONDS",
        default=5.0,
        help="with --follow, seconds between reads (default 5)",
    )
    cancel_execution = execution_actions.add_parser(
        "cancel",
        parents=[target],
        help="ask the Controller to cancel it (asks first unless --yes)",
        allow_abbrev=False,
    )
    cancel_execution.add_argument(
        "--yes", action="store_true", help="do not ask before asking the Controller to cancel it"
    )
    return parser


def _platform_json(info: PlatformInfo) -> dict[str, object]:
    return {
        "id": str(info.id),
        "slug": info.slug,
        "display_name": info.display_name,
        "operator_name": info.operator_name,
        "scheduler": info.scheduler,
        "is_default": info.is_default,
        "transport_modes": list(info.transport_modes),
        "login_node_count": info.login_node_count,
        "compute_network": info.compute_network,
        "gpu": info.gpu,
    }


def _platforms(config, args) -> int:
    if args.action == "default":
        view = project_platforms(args.project_id, config)
        if args.json:
            payload = {
                "project_id": str(view.project_id),
                "platforms": [_platform_json(i) for i in view.platforms],
                "project_default_platform_id": _optional_id(view.project_default_platform_id),
                "default_platform_id": _optional_id(view.default_platform_id),
                "default_origin": view.default_origin,
                "unresolved_reason": view.unresolved_reason,
            }
            print(json.dumps(payload, indent=2))
            return 0
        chosen = next((i for i in view.platforms if i.id == view.default_platform_id), None)
        if chosen is not None:
            print(f"{chosen.slug} ({view.default_origin})")
            return 0
        reasons = {
            "none_authorized": "No HPC Platform is granted to this Project.",
            "ambiguous": "Several Platforms are eligible and none is the default; name one.",
            "default_unavailable": "The Project's default Platform is unavailable.",
        }
        print(reasons.get(view.unresolved_reason or "", "No default Platform."), file=sys.stderr)
        return 1
    if args.action == "show":
        info = get_platform(args.platform, config, project_id=args.project_id)
        if args.json:
            print(json.dumps(_platform_json(info), indent=2))
        else:
            print(f"{info.slug}: {info.display_name}")
            print(f"  id:          {info.id}")
            print(f"  operator:    {info.operator_name or '-'}")
            print(f"  scheduler:   {info.scheduler}")
            print(f"  ssh modes:   {','.join(info.transport_modes) or '-'}")
            print(f"  login nodes: {info.login_node_count}")
            print(f"  default:     {'yes' if info.is_default else 'no'}")
            print(f"  network:     {info.compute_network}")
            print(f"  gpus:        {'none (CPU only)' if info.cpu_only else 'available'}")
            if info.offline:
                print(f"  note:        {NOTICE} See {DOCS_URL}")
        return 0
    infos, default = list_platforms(config, project_id=args.project_id)
    if args.json:
        payload = {
            "platforms": [_platform_json(i) for i in infos],
            "default_platform_id": str(default) if default else None,
        }
        print(json.dumps(payload, indent=2))
    elif not infos:
        print("No HPC Platform is available to you.", file=sys.stderr)
    else:
        for info in infos:
            marker = "*" if info.id == default else " "
            operator = f" ({info.operator_name})" if info.operator_name else ""
            offline = "  [no internet on compute nodes]" if info.offline else ""
            cpu_only = "  [CPU only]" if info.cpu_only else ""
            print(
                f"{marker} {info.slug:<16} {info.display_name}{operator}  id={info.id}"
                f"{cpu_only}{offline}"
            )
    return 0


def _optional_id(value: UUID | None) -> str | None:
    return str(value) if value else None


def _status_time(value: object) -> str:
    """An ISO time of `status()` in local time to the minute; `value` if it cannot be converted."""
    text = str(value)
    try:
        return datetime.fromisoformat(text).astimezone().isoformat(sep=" ", timespec="minutes")
    except OverflowError, OSError, ValueError:
        return text


def _status(config, args) -> int:
    info = status(config, check=args.check)
    if args.json:
        print(json.dumps(info, indent=2))
    elif "user_id" not in info:
        print(f"Not signed in to {info['auth_url']}.")
    else:
        now = datetime.now(UTC)
        session_end = datetime.fromisoformat(str(info["session_expires_at"]))
        refresh_end = datetime.fromisoformat(str(info["refresh_expires_at"]))
        state = "Signed in" if info["signed_in"] else "Session ended; run nest login"
        print(f"{state}: {info['auth_url']}")
        print(f"  user:          {info['user_id']}")
        print(f"  session:       {info['session_id']}")
        print(f"  scope:         {info['scope']}")
        print(f"  access token:  expires {_status_time(info['access_expires_at'])}")
        print(f"  refresh:       expires {_status_time(info['refresh_expires_at'])}")
        if session_end <= now:
            print(f"  login ended:   {_status_time(info['session_expires_at'])}")
        else:
            print(
                f"  login ends:    {_status_time(info['session_expires_at'])} "
                f"({remaining_text(session_end - now)}); using Nest doesn't extend it"
            )
        if refresh_end < session_end:
            if refresh_end > now:
                print(f"  if unused:     ends earlier, {_status_time(info['refresh_expires_at'])}")
            elif session_end > now:
                print(
                    f"  if unused:     ended {_status_time(info['refresh_expires_at'])}, "
                    "because Nest wasn't used"
                )
        if "accepted" in info:
            print(f"  accepted by Nest: {'yes' if info['accepted'] else 'no'}")
        print(f"  stored in:     {info['credentials_file']}")
    return 0 if info["signed_in"] else 1


def _warn_legacy_origin(config) -> None:
    """Says when the sign-in origin is a retired one of Cerulean-hosted Nest."""
    if config.url in LEGACY_HOSTED_AUTH_URLS:
        print(
            f"nest: {config.url} is retired and no longer signs anyone in. Cerulean-hosted "
            f"Nest is now {HOSTED_AUTH_URL}, with its own accounts: unset NEST_AUTH_URL "
            "(or drop --url) and run `nest login`; the hosted profile "
            f"(NEST_PROFILE=hosted) accepts only that session. The Main deployment signs "
            f"in at {MAIN_AUTH_URL}.",
            file=sys.stderr,
        )


def _warn_custom_controller(config) -> None:
    """Says when the hosted session being created will not reach the configured
    Controller, which receives only the session of the origin NEST_AUTH_URL names."""
    address = apply_client_profile().get("NEST_CONTROLLER_ADDRESS", "").strip()
    if config.url_source == "hosted default" and address and not is_hosted_controller(address):
        print(
            f"nest: NEST_CONTROLLER_ADDRESS={address} is not the hosted Controller, so the "
            "SDK will not send it this hosted session. For a self-hosted Nest, set "
            "NEST_AUTH_URL to its sign-in address.",
            file=sys.stderr,
        )


def _profiles(args) -> int:
    """Lists the connection profiles, or saves the selected one."""
    file = load_client_profiles()
    names = ["hosted", "local", *file.profiles]
    chosen = os.environ.get("NEST_PROFILE", "").strip().lower() or None
    if args.action == "use":
        name = args.name.strip().lower()
        if name not in names:
            print(
                f"nest: {args.name!r} is not a profile: one of {', '.join(names)} "
                f"(define others in {file.path})",
                file=sys.stderr,
            )
            return 2
        save_client_profile(file.path, name)
        print(f"Using profile {name} ({file.path}).")
        if chosen is not None and chosen != name:
            print(f"nest: NEST_PROFILE={chosen} is set here and wins; unset it.", file=sys.stderr)
        return 0
    current = chosen or file.selected
    for name in names:
        print(f"{'*' if name == current else ' '} {name}")
    source = "NEST_PROFILE" if chosen else file.path if file.selected else None
    if source:
        print(f"selected by {source}")
    return 0


def _projects(args) -> int:
    """`nest projects`: Project selection against the SDK's configured Controller."""
    import grpc

    from . import project_selection as selection
    from .client import _channel, _controller_error

    client = load_client_config()
    if client.auth_url is None:
        print(
            f"nest: the SDK sends no Nest session to {client.address}, so no Project "
            "applies there. Set NEST_AUTH_URL to its sign-in address, or use "
            "NEST_PROFILE=hosted.",
            file=sys.stderr,
        )
        return 2
    from .login import ensure_session

    store = selection.store_for(client)
    session = ensure_session(load_cli_auth_config(url=client.auth_url))
    key = selection.preference_key(client, session.user_id)
    if args.action == "forget":
        removed = store is not None and key is not None and store.remove(key)
        print("Forgot the saved Project." if removed else "No Project was saved here.")
        return 0
    try:
        with _channel(client) as channel:
            if args.action == "current":
                try:
                    choice = selection.select_project(
                        client,
                        channel,
                        session.access_token,
                        session.user_id,
                        interactive=False,
                        submits=False,
                    )
                except ProjectSelectionError as exc:
                    if (
                        exc.reason != "ambiguous"
                        or client.service_identity  # never prompts: keep NEST_PROJECT_ID advice
                        or not selection.is_interactive()
                    ):
                        raise
                    # `current` never prompts, but this terminal could: say how to choose.
                    listed = str(exc).partition("\n")[2]
                    print(
                        "nest: you can run in several Nest Projects and none is chosen here. "
                        "Choose one with `nest projects select`, or `nest projects use <ID>`; "
                        "the first call from this terminal would also ask. Nothing was "
                        "saved.\n" + listed,
                        file=sys.stderr,
                    )
                    return 1
                if choice is None:
                    print("This Controller needs no Project.")
                    return 0
                if args.json:
                    print(json.dumps({"project_id": choice.project_id, "source": choice.source}))
                else:
                    print(f"{choice.project_id} ({choice.source})")
                return 0
            eligible = selection.list_eligible(channel, session.access_token)
            if args.action == "select":
                return _select(client, channel, session.access_token, eligible, store, key)
    except ProjectSelectionError as exc:
        print(f"nest: {exc}", file=sys.stderr)
        return 1
    except grpc.RpcError as exc:
        error = _controller_error(
            exc,
            client.address,
            selection.LIST_TIMEOUT,
            auth_url=client.auth_url,
            hosted=client.profile == "hosted",
            tls=client.tls,
            submits=False,  # listing Projects submits nothing
        )
        _note_refusal(args, error)
        print(f"nest: {error or _rpc_text(exc)}", file=sys.stderr)
        return 3 if isinstance(error, ConnectionError) else 1
    if eligible is None:
        print("This Controller needs no Project.")
        return 0
    saved = store.get(key) if store is not None and key is not None else None
    if args.action == "use":
        return _use(client, args.project, eligible, store, key)
    if args.json:
        payload = {
            "controller": client.address,
            "saved_project_id": saved,
            "projects": [{"id": p.id, "name": p.name, "role": p.role} for p in eligible],
        }
        print(json.dumps(payload, indent=2))
    elif not eligible:
        print(
            "You have no Project that may run on this Controller; ask a Project Owner or "
            "Admin to invite you.",
            file=sys.stderr,
        )
    else:
        for project in eligible:
            marker = "*" if project.id == saved else " "
            print(f"{marker} {selection.describe(project)}")
    return 0


def _use(client, wanted: str, eligible, store, key) -> int:
    """
    `nest projects use PROJECT`: save an eligible Project named by its ID or, without
    a terminal and without copying an ID (E07a), by a name only one eligible Project
    has. A name several Projects share is refused with their IDs, never guessed.
    """
    from . import project_selection as selection

    matches = selection.find_projects(eligible, wanted)
    shown = selection.printable(wanted)
    if not matches:
        print(
            f"nest: {shown!r} is not the ID or name of a Project you may run in on "
            f"{client.address}; see `nest projects list`.",
            file=sys.stderr,
        )
        return 1
    if len(matches) > 1:
        listed = "\n".join(f"  {selection.describe(p)}" for p in matches)
        print(
            f"nest: several Projects you may run in are named {shown!r}; nothing was "
            "saved. Name one by its ID with `nest projects use <ID>`, or choose it with "
            "`nest projects select`.\n" + listed,
            file=sys.stderr,
        )
        return 1
    if store is None or key is None:
        return 2
    chosen = matches[0]
    store.set(key, chosen.id)
    if client.project_id is not None:
        print(
            f"nest: NEST_PROJECT_ID is set to {client.project_id}, so the SDK keeps running "
            "in that Project until you unset it.",
            file=sys.stderr,
        )
    if _same_id(chosen.id, wanted):
        print(
            f"The SDK now runs in {chosen.id} on {client.address} (unless NEST_PROJECT_ID is set)."
        )
    else:
        label = selection.labels([chosen])[0]
        print(
            f"The SDK now runs in {label} [{chosen.id}] on {client.address} "
            "(unless NEST_PROJECT_ID is set)."
        )
    return 0


def _same_id(project_id: str, text: str) -> bool:
    try:
        return UUID(text.strip()) == UUID(project_id)
    except ValueError:
        return False


def _select(client, channel, token, eligible, store, key) -> int:
    """
    `nest projects select` (E07a): choose the saved Project by name on a terminal.

    The choice is checked against a fresh listing before it is saved, so a Project
    revoked while the prompt was open is never saved; a cancelled prompt changes
    nothing. `NEST_PROJECT_ID`, when set, keeps overriding the saved choice, and this
    says so instead of pretending the choice takes effect.
    """
    from . import project_selection as selection

    if eligible is None:
        print("This Controller needs no Project.")
        return 0
    if not eligible:
        print(
            f"nest: you have no Project that may run on {client.address}. Ask a Project "
            "Owner or Admin to invite you, or to have the Project approved for this "
            "Controller's HPC Platform. Nothing was saved.",
            file=sys.stderr,
        )
        return 1
    if store is None or key is None:
        return 2
    override = client.project_id
    if override is not None:
        print(
            f"nest: NEST_PROJECT_ID is set to {override}, so the SDK runs in that Project "
            "whatever you choose here. Unset it to use the Project you save.",
            file=sys.stderr,
        )
    if not selection.is_interactive():
        listed = "\n".join(f"  {selection.describe(p)}" for p in eligible)
        print(
            "nest: `nest projects select` needs a terminal to ask. Save a Project with "
            "`nest projects use <ID>` (or `nest projects use <NAME>` for a name only one "
            "of them has), or set NEST_PROJECT_ID. Nothing was saved.\n" + listed,
            file=sys.stderr,
        )
        return 1
    saved = store.get(key)
    chosen = selection.choose_project(
        eligible,
        sys.stderr,
        input,
        saved=saved,
        cancellable=True,
        heading=f"Nest Projects you may run in on {client.address}:",
        question="Select a Project",
    )
    if chosen is None:
        print("nest: cancelled; nothing was saved.", file=sys.stderr)
        return 1
    # Authorized again now: the list may be stale after a slow answer.
    current = selection.list_eligible(channel, token) or []
    if not any(p.id == chosen.id for p in current):
        print(
            f"nest: Project {chosen.id} is no longer one you may run in on {client.address}; "
            "nothing was saved. See `nest projects list`.",
            file=sys.stderr,
        )
        return 1
    store.set(key, chosen.id)
    label = selection.labels([chosen])[0]
    print(f"The SDK now runs in {label} [{chosen.id}] on {client.address}.")
    if override is not None:
        print("NEST_PROJECT_ID still overrides it while it is set.")
    return 0


_PLATFORM_SLUG = re.compile(r"[a-z][a-z0-9_]{0,31}")
"""What `--platform` must look like: a Platform slug, as `nest platforms list` shows it."""


def _partitions(args) -> int:
    """
    `nest partitions`: the Slurm partition a call that names none in `@nest.remote`
    runs on, saved per HPC Platform (see [`partition_selection`]).

    The Platform is `--platform`, else the one the SDK's Controller reports in
    `GetCapabilities`, so a name saved for one Platform never applies on another.
    `list` asks the Controller (`ListPartitions`) in the Project the SDK would use.
    """
    from . import partition_selection as partitions
    from .client import _channel, _controller_error
    from .config import AUTO_PARTITION, check_call_partition

    client = load_client_config()
    name = None
    if args.action == "use":
        try:
            name = check_call_partition(args.partition.strip())
        except ValueError as exc:
            print(f"nest: {exc}", file=sys.stderr)
            return 2
    platform = args.platform.strip().lower() if args.platform else None
    if platform is not None and not _PLATFORM_SLUG.fullmatch(platform):
        print(
            "nest: --platform must be a Platform slug, such as nano4 (see `nest platforms list`)",
            file=sys.stderr,
        )
        return 2
    token = user_id = None
    if client.auth_url is not None:
        from .login import ensure_session

        session = ensure_session(load_cli_auth_config(url=client.auth_url))
        token, user_id = session.access_token, session.user_id
    listing: tuple[str, list[partitions.ListedPartition]] | None = None
    unchecked = ""
    try:
        with _channel(client) as channel:
            if platform is None or args.action == "list":
                served = partitions.controller_platform(channel, _cli_metadata(client, token))
                if platform is None and not served:
                    print(
                        f"nest: the Controller at {client.address} does not say which HPC "
                        "Platform it runs calls on (it predates partition selection, or has no "
                        "Execution Registry, so calls there cannot select a partition). Name "
                        "the Platform with --platform.",
                        file=sys.stderr,
                    )
                    return 1
                if platform is not None and platform != served:
                    print(
                        f"nest: the Controller at {client.address} runs calls on "
                        f"{served or 'an unnamed Platform'}, not {platform}; point "
                        "NEST_CONTROLLER_ADDRESS at a Controller of that Platform to list "
                        "its partitions.",
                        file=sys.stderr,
                    )
                    return 1
                platform = platform or served
            if args.action == "list" or (
                args.action == "use" and args.platform is None and name != AUTO_PARTITION
            ):
                try:
                    listing = _listing(client, channel, token, user_id)
                except (ProjectSelectionError, grpc.RpcError) as exc:
                    if args.action == "list":
                        raise
                    unchecked = str(exc.details() if isinstance(exc, grpc.Call) else exc)
    except ProjectSelectionError as exc:
        print(f"nest: {exc}", file=sys.stderr)
        return 1
    except grpc.RpcError as exc:
        error = _controller_error(
            exc,
            client.address,
            partitions.LIST_TIMEOUT,
            auth_url=client.auth_url,
            hosted=client.profile == "hosted",
            tls=client.tls,
            submits=False,  # listing partitions submits nothing
        )
        _note_refusal(args, error)
        print(f"nest: {error or _rpc_text(exc)}", file=sys.stderr)
        return 3 if isinstance(error, ConnectionError) else 1
    assert platform is not None
    store = partitions.store_for(client)
    key = partitions.partition_key(client, user_id, platform)
    saved = store.get(key) if store is not None else None
    if args.action == "list":
        return _print_partitions(client, platform, listing, saved, args.json)
    if args.action == "current":
        return _current_partition(client, platform, saved, args.json)
    if store is None:
        return 2
    if args.action == "forget":
        removed = store.remove(key)
        print(
            f"Forgot the saved partition for {platform}; calls there use its default partition."
            if removed
            else f"No partition was saved for {platform}."
        )
        return 0
    assert name is not None
    if listing is not None:
        known = {p.name: p for p in listing[1]}
        if name not in known:
            print(
                f"nest: {platform} has no partition {name!r} that calls may select; nothing "
                f"was saved. It lists: {', '.join(known) or 'none'} (see `nest partitions "
                "list`).",
                file=sys.stderr,
            )
            return 1
        if not known[name].entitled:
            print(
                f"nest: your Project's Slurm accounts are not entitled to {name!r} on "
                f"{platform}, so calls there are refused until an operator allows it.",
                file=sys.stderr,
            )
    elif name != AUTO_PARTITION:
        why = f" ({unchecked})" if unchecked else ""
        print(
            f"nest: {name!r} was not checked against {platform}'s partitions{why}; the "
            "Controller checks it on every call.",
            file=sys.stderr,
        )
    store.set(key, name)
    print(
        f"Calls on {platform} now run on partition {name} unless @nest.remote(partition=...) "
        "or NEST_PARTITION names another."
    )
    if name == AUTO_PARTITION:
        print(
            "nest: calls are placed automatically only by a Controller that lists "
            "partition_auto, for a Project an operator enabled; elsewhere they are refused "
            "(nothing is run on another partition). `nest partitions forget` goes back to "
            "the Platform's default.",
            file=sys.stderr,
        )
    if client.partition is not None:
        print(
            f"nest: NEST_PARTITION is set to {client.partition}, so calls run there until "
            "you unset it.",
            file=sys.stderr,
        )
    return 0


def _cli_metadata(client, token, project_id: str | None = None):
    from .client import call_metadata

    return call_metadata(client, token, project_id)


def _listing(client, channel, token, user_id):
    """`ListPartitions` in the Project the SDK would use, or `None` where it is unavailable."""
    from . import partition_selection as partitions
    from . import project_selection as selection

    choice = selection.select_project(
        client, channel, token, user_id, interactive=False, submits=False
    )
    project = choice.project_id if choice is not None else None
    return partitions.list_partitions(channel, _cli_metadata(client, token, project))


def _print_partitions(client, platform: str, listing, saved: str | None, as_json: bool) -> int:
    if listing is None:
        print(
            f"nest: the Controller at {client.address} cannot list partitions (it predates "
            "ListPartitions, or has no Execution Registry, so calls there run on the "
            "Platform's default partition).",
            file=sys.stderr,
        )
        return 1
    _, listed = listing
    if as_json:
        payload = {
            "platform": platform,
            "saved_partition": saved,
            "env_partition": client.partition,
            "partitions": [p.as_dict() for p in listed],
        }
        print(json.dumps(payload, indent=2))
        return 0
    for p in listed:
        marker = "*" if p.name == (saved or "") else " "
        notes = []
        if p.is_default:
            notes.append("default")
        if not p.entitled:
            notes.append("not entitled")
        shape = ", ".join(
            f"{label} {value}"
            for label, value in (
                ("gpus", p.max_gpus),
                ("cpus/node", p.cpus_per_node),
                ("nodes", p.max_nodes),
                ("max time", p.max_time),
            )
            if value
        )
        line = f"{marker} {p.name:<20} {shape}".rstrip()
        print(line + (f"  ({', '.join(notes)})" if notes else ""))
    return 0


def _current_partition(client, platform: str, saved: str | None, as_json: bool) -> int:
    if client.partition is not None:
        partition, source = client.partition, "NEST_PARTITION"
    elif saved is not None:
        partition, source = saved, "saved"
    else:
        partition, source = None, "platform default"
    if as_json:
        print(json.dumps({"platform": platform, "partition": partition, "source": source}))
    elif partition is None:
        print(f"{platform}: the Platform's default partition (nothing saved)")
    else:
        print(f"{platform}: {partition} ({source})")
    return 0


def _gpu_types(args) -> int:
    """
    `nest gpu-types`: the GPU type a call that names none in `@nest.remote` requires,
    saved per HPC Platform (see [`gpu_type_selection`]).

    The Platform is `--platform`, else the one the SDK's Controller reports in
    `GetCapabilities`, so a type saved for one Platform never applies on another.
    `list` reports whether that Controller enforces GPU types (`gpu_type/v1`) and,
    when it does, asks it (`ListGpuTypes`) for the types the Project the SDK would
    use is granted, from its operator's inventory.
    """
    from . import gpu_type_selection as gpu_types
    from . import partition_selection as partitions
    from .client import _channel, _controller_error
    from .gpu_types import PROTOCOL_CAPABILITY, parse_gpu_type

    client = load_client_config()
    name = None
    if args.action == "use":
        try:
            name = parse_gpu_type(args.gpu_type.strip())
        except ValueError as exc:
            print(f"nest: {exc}", file=sys.stderr)
            return 2
    platform = args.platform.strip().lower() if args.platform else None
    if platform is not None and not _PLATFORM_SLUG.fullmatch(platform):
        print(
            "nest: --platform must be a Platform slug, such as nano4 (see `nest platforms list`)",
            file=sys.stderr,
        )
        return 2
    token = user_id = None
    if client.auth_url is not None:
        from .login import ensure_session

        session = ensure_session(load_cli_auth_config(url=client.auth_url))
        token, user_id = session.access_token, session.user_id
    enforced: bool | None = None  # Unknown when the Controller was not asked.
    listing = None
    if platform is None or args.action in ("list", "use"):
        try:
            with _channel(client) as channel:
                served, features = partitions.controller_capabilities(
                    channel, _cli_metadata(client, token)
                )
                if (
                    args.action == "list"
                    and PROTOCOL_CAPABILITY in features
                    and platform in (None, served)
                ):
                    listing = _gpu_listing(client, channel, token, user_id)
        except ProjectSelectionError as exc:
            print(f"nest: {exc}", file=sys.stderr)
            return 1
        except grpc.RpcError as exc:
            error = _controller_error(
                exc,
                client.address,
                partitions.LIST_TIMEOUT,
                auth_url=client.auth_url,
                hosted=client.profile == "hosted",
                tls=client.tls,
                submits=False,  # asking capabilities submits nothing
            )
            if platform is None or args.action == "list":
                _note_refusal(args, error)
                print(f"nest: {error or _rpc_text(exc)}", file=sys.stderr)
                return 3 if isinstance(error, ConnectionError) else 1
            served, features = "", frozenset()
        if platform is None and not served:
            print(
                f"nest: the Controller at {client.address} does not say which HPC Platform "
                "it runs calls on (it predates Platform-scoped choices, or has no Execution "
                "Registry). Name the Platform with --platform.",
                file=sys.stderr,
            )
            return 1
        if served and platform in (None, served):
            enforced = PROTOCOL_CAPABILITY in features
        elif args.action == "list":
            print(
                f"nest: the Controller at {client.address} runs calls on "
                f"{served or 'an unnamed Platform'}, not {platform}; point "
                "NEST_CONTROLLER_ADDRESS at a Controller of that Platform to list its GPU "
                "types.",
                file=sys.stderr,
            )
            return 1
        platform = platform or served
    assert platform is not None
    store = gpu_types.store_for(client)
    key = partitions.partition_key(client, user_id, platform)
    saved = store.get(key) if store is not None else None
    if args.action == "list":
        return _print_gpu_types(client, platform, bool(enforced), listing, saved, args.json)
    if args.action == "current":
        return _current_gpu_type(client, platform, saved, args.json)
    if store is None:
        return 2
    if args.action == "forget":
        removed = store.remove(key)
        print(
            f"Forgot the saved GPU type for {platform}; calls there ask for untyped GPUs."
            if removed
            else f"No GPU type was saved for {platform}."
        )
        return 0
    assert name is not None
    store.set(key, name)
    print(
        f"Calls on {platform} now require GPU type {name} unless @nest.remote(gpu_type=...) "
        "or NEST_GPU_TYPE names another."
    )
    if enforced is False:
        print(
            f"nest: the Controller at {client.address} does not enforce GPU types yet (its "
            f"GetCapabilities does not list {PROTOCOL_CAPABILITY}), so calls are refused "
            "before anything is sent (never run on another GPU type) until it does; `nest "
            "gpu-types forget` goes back to untyped GPUs.",
            file=sys.stderr,
        )
    elif enforced is None:
        print(
            f"nest: {name!r} was not checked against {platform}'s GPU types; the Controller "
            "checks it on every call.",
            file=sys.stderr,
        )
    if client.gpu_type is not None:
        print(
            f"nest: NEST_GPU_TYPE is set to {client.gpu_type}, so calls require that type "
            "until you unset it.",
            file=sys.stderr,
        )
    return 0


def _gpu_listing(client, channel, token, user_id):
    """`ListGpuTypes` in the Project the SDK would use, or `None` where it is unavailable."""
    from . import gpu_type_selection as gpu_types
    from . import project_selection as selection

    choice = selection.select_project(
        client, channel, token, user_id, interactive=False, submits=False
    )
    project = choice.project_id if choice is not None else None
    return gpu_types.list_gpu_types(channel, _cli_metadata(client, token, project))


def _print_gpu_types(
    client, platform: str, enforced: bool, listing, saved: str | None, as_json: bool
) -> int:
    listed = list(listing.gpu_types) if listing is not None else []
    if as_json:
        payload = {
            "platform": platform,
            "enforced": enforced,
            "inventory_version": listing.inventory_version if listing is not None else None,
            "inventory_stale": listing.inventory_stale if listing is not None else None,
            "saved_gpu_type": saved,
            "env_gpu_type": client.gpu_type,
            "gpu_types": [g.as_dict() for g in listed],
        }
        print(json.dumps(payload, indent=2))
        return 0
    if not enforced:
        print(
            f"{platform}: the Controller at {client.address} does not enforce GPU types yet, "
            "so it offers none; calls with a GPU type are refused there and calls without "
            "one ask for untyped GPUs."
        )
    elif listing is None:
        print(
            f"{platform}: the Controller enforces GPU types against its operator's "
            "inventory but cannot list them (it predates ListGpuTypes); ask the operator."
        )
    else:
        stale = (
            "; it is past its verification age, so every GPU type is refused until the "
            "operator re-verifies it"
            if listing.inventory_stale
            else ""
        )
        print(f"{platform}: GPU type inventory v{listing.inventory_version}{stale}")
        if not listed:
            print(
                "  Your Project is granted no GPU type here; calls without one ask for "
                "untyped GPUs. Ask the operator (nest-db account allow-gpu-type)."
            )
        for g in listed:
            where = f"{g.partition} (default)" if g.default_partition else g.partition
            caps = ", ".join(
                f"{label} {value}"
                for label, value in (
                    ("per Project", g.max_gpus_per_project),
                    ("in total", g.max_gpus),
                )
                if value is not None
            )
            usage = f"; {g.project_gpus_in_use} in use by your Project" if caps else ""
            if caps and g.project_gpus_counted > g.project_gpus_in_use:
                usage += (
                    f", {g.project_gpus_counted} counted against the limit with GPUs of "
                    "no recorded type that may be this one"
                )
            limit = f"; limit {caps}{usage}" if caps else ""
            print(
                f"  {g.gpu_type:<12} {where}: {g.architecture}, up to "
                f"{g.max_gpus_per_node} per node{limit}"
            )
    for label, value in (("saved", saved), ("NEST_GPU_TYPE", client.gpu_type)):
        if value is not None:
            print(f"  {label}: {value}")
    return 0


def _current_gpu_type(client, platform: str, saved: str | None, as_json: bool) -> int:
    if client.gpu_type is not None:
        gpu_type, source = client.gpu_type, "NEST_GPU_TYPE"
    elif saved is not None:
        gpu_type, source = saved, "saved"
    else:
        gpu_type, source = None, "untyped"
    if as_json:
        print(json.dumps({"platform": platform, "gpu_type": gpu_type, "source": source}))
    elif gpu_type is None:
        print(f"{platform}: untyped GPUs (nothing saved)")
    else:
        print(f"{platform}: {gpu_type} ({source})")
    return 0


EXIT_NOT_SUCCEEDED = 4
"""`nest execution` exit status: the execution ended without succeeding."""

EXIT_NOT_FINAL = 5
"""`nest execution` exit status: the execution is not final yet."""


def _outcome_status(status) -> int:
    """The exit status a CI step gets for an execution's state."""
    if status.state == "SUCCEEDED":
        return 0
    if status.terminal or status.state == "UNKNOWN":
        return EXIT_NOT_SUCCEEDED
    return EXIT_NOT_FINAL


def _print_status(status) -> None:
    print(f"{status.execution_id}  {status.state}")
    if status.slurm_job_id is not None:
        where = f" on {status.platform}" if status.platform else ""
        slurm_state = f" ({status.slurm_state})" if status.slurm_state else ""
        print(f"  slurm job:  {status.slurm_job_id}{slurm_state}{where}")
    if status.exit_code is not None:
        print(f"  exit code:  {status.exit_code} (signal {status.exit_signal})")
    if status.outcome is not None:
        print(f"  outcome:    {status.outcome}")
    if status.interconnect is not None:
        interconnect = status.interconnect
        count = interconnect.get("node_count", 0)
        print(
            f"  interconnect: {interconnect.get('status')} — "
            f"{interconnect.get('reason')} ({count} node{'s' if count != 1 else ''})"
        )
    if status.error_kind is not None:
        print(f"  error:      {error_text(status.error_kind, status.error_message)}")
    if status.package_download is not None:
        print(f"  packages:   {download_text(status.package_download.to_proto())}")
    if status.rebuild_notice is not None:
        print(f"  notice:     {notice_text(status.rebuild_notice.to_proto())}")
    if status.build_log_tail:
        print("  build log (last lines):")
        for line in status.build_log_tail.splitlines():
            print(f"    {line}".rstrip())
    print(f"  evidence:   {status.evidence}")


_CANCEL_OUTCOMES = frozenset({"CANCELLED", "CANCEL_REQUESTED", "ALREADY_FINAL"})


def _print_cancel(outcome) -> None:
    """Prints what `Execution.cancel()` achieved, without overstating it."""
    ident = outcome.status.execution_id
    print(f"{ident}  cancel outcome: {outcome.outcome}")
    if outcome.outcome == "CANCELLED":
        print("  Nest cancelled it before it was submitted to Slurm; no Slurm job exists.")
    elif outcome.outcome == "CANCEL_REQUESTED":
        status = outcome.status
        if outcome.signalled:
            print("  Nest accepted the cancellation request and sent scancel for its Slurm job.")
            print(
                "  The execution is cancelled only once Slurm reports it; a job that finished "
                "first keeps its final state."
            )
        elif status.evidence == "other_platform":
            print(
                "  Nest recorded the cancellation request, but this execution is on another "
                "Platform; this Controller does not send scancel for it."
            )
        elif status.evidence == "user_session_required":
            print(
                "  Nest recorded the cancellation request, but this Controller may not operate "
                "this execution; it does not send scancel for it."
            )
        elif status.state == "UNKNOWN":
            print(
                "  Nest recorded the cancellation request; nothing is released and no Slurm job "
                "can be signalled until an operator reconciles the UNKNOWN submission."
            )
        elif status.slurm_job_id is None:
            print(
                "  Nest recorded the cancellation request; no Slurm job is recorded yet, and the "
                "Controller sends scancel as soon as its job ID arrives."
            )
            print(
                "  The execution is cancelled only once Slurm reports it; a job that finished "
                "first keeps its final state."
            )
        else:
            print(
                "  Nest recorded the cancellation request; scancel was not sent now. The "
                "Controller's recovery sweep retries it while the job is live."
            )
            print(
                "  The execution is cancelled only once Slurm reports it; a job that finished "
                "first keeps its final state."
            )
        print(f"  Check `nest execution status {ident}` to confirm.")
    else:
        print("  The execution is already final; there is nothing to cancel.")
    _print_status(outcome.status)


def _print_cancel_unknown(ident: str) -> None:
    """Says a sent cancellation request ended without a confirmed outcome."""
    print(
        f"nest: Nest could not confirm whether the cancellation request for execution {ident} "
        "reached the Controller; it was not retried automatically. Check "
        f"`nest execution status {ident}` to see its actual state. This is not confirmation "
        "that its Slurm job stopped.",
        file=sys.stderr,
    )


def _cancel_outcome_unknown(error: BaseException) -> bool:
    """
    Whether a failed `Execution.cancel()` may have reached the Controller. A
    timeout, a connection lost after sending or an unclassified RPC error can
    leave the request unconfirmed, so the CLI never retries it or calls the job
    stopped.
    """
    if isinstance(error, RpcTimeoutError):
        return True
    if isinstance(error, ConnectionError):
        cause = error.__cause__
        # gRPC's pre-connection marker is the only proof the call was never sent.
        return not (
            isinstance(cause, grpc.RpcError) and never_sent(cast(grpc.Call, cause).details())
        )
    if isinstance(
        error,
        (
            RemoteAccessDeniedError,
            AuthenticationRequiredError,
            ControllerRefusalError,
            UnsupportedFeatureError,
            InfrastructureError,
        ),
    ):
        return False
    if isinstance(error, grpc.RpcError):
        # Only a method the Controller does not serve is a certain refusal.
        return cast(grpc.Call, error).code() != grpc.StatusCode.UNIMPLEMENTED
    return False


_LOG_SOURCE_NOTES = {
    "archive": "nest: the cluster log is gone; reading the run archive's copy",
    "excerpt": (
        "nest: the cluster log is gone; showing the masked excerpt Nest kept, "
        "which leaves out the middle of a long log"
    ),
}


def _log_json(log) -> str:
    import base64

    return json.dumps(
        {
            "execution_id": log.execution_id,
            "exists": log.exists,
            "offset": log.offset,
            "next_offset": log.next_offset,
            "size": log.size,
            "slurm_job_id": log.slurm_job_id,
            "state": log.state,
            "terminal": log.terminal,
            "stream": log.stream,
            "source": log.source,
            "text": log.text,
            "data_base64": base64.b64encode(log.data).decode(),
        }
    )


_LIMIT_LABELS = {
    "active_per_user": "your active Runs",
    "active_per_project": "active Runs",
    "cpu_per_project": "CPUs",
    "gpu_per_project": "GPUs",
    "cpu_per_request": "CPUs per call",
    "gpu_per_request": "GPUs per call",
    "nodes_per_request": "nodes per call",
    "walltime_seconds": "walltime seconds per call",
}


def _limits(args) -> int:
    """`nest limits`: the Project's usage limits and current use (see [`nest.project_limits`])."""
    from .usage import project_limits

    view = project_limits()
    if args.json:
        print(json.dumps(view.as_dict(), indent=2))
        return 0
    used = view.usage
    here = view.platform_usage
    print(
        f"{view.platform}: the Project's live Runs hold {used.gpus} GPUs and {used.cpus} CPUs "
        f"in {used.active_runs} active Runs on every Platform ({here.gpus}, {here.cpus} and "
        f"{here.active_runs} here)"
    )
    if not view.limits:
        print("  Nest caps nothing here; Slurm's own limits still apply.")
    for entry in view.limits:
        label = _LIMIT_LABELS.get(entry.name, entry.name)
        if entry.scope == "platform":
            label += " on this Platform"
        if entry.in_use is None:
            amount = f"at most {entry.limit}"
        else:
            amount = f"{entry.in_use} of {entry.limit} in use, {entry.remaining} left"
        print(f"  {label:<36} {amount}  [{entry.source}]")
    return 0


def _listing_time(option: str, text: str) -> datetime | None:
    """
    `--since` or `--until`: an ISO 8601 date (`2026-03-01`, that day's local
    midnight) or date-time, with an offset or in local time, as an aware datetime.
    A wall time without an offset has the local offset in force on that date.
    """
    if not text:
        return None
    text = text.strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"{option} must be an ISO 8601 date or date-time, such as 2026-03-01 or "
            f"2026-03-01T09:30:00+02:00; not {text!r}"
        ) from None
    # A time without an offset is local time; the Controller needs the offset.
    return moment if moment.tzinfo is not None else moment.astimezone()


def _list_executions(args) -> int:
    """`nest execution list`: the Project's newest executions and their IDs."""
    from .execution import ExecutionStatus, list_executions

    if not 1 <= args.limit <= 200:
        raise ValueError("--limit must be between 1 and 200")
    if args.states:
        # Imported here: `detached` is the Controller's, and too heavy for every command.
        from .detached import STATES

        if unknown := [state for state in args.states if state not in STATES]:
            raise ValueError(f"--state must be one of {', '.join(STATES)}; not {unknown[0]!r}")
    if args.job_id is not None and not 1 <= args.job_id <= 2**63 - 1:
        raise ValueError(f"--job-id must be between 1 and {2**63 - 1}")
    filters = {
        # As given: `list_executions` refuses a blank one rather than listing everything.
        "query": args.search,
        "name": args.name,
        "partition": args.partition,
        "submitter": args.submitter,
    }
    since = _listing_time("--since", args.since)
    until = _listing_time("--until", args.until)
    response = list_executions(
        args.limit,
        args.page,
        states=args.states,
        created_after=since,
        created_before=until,
        slurm_job_id=args.job_id,
        **filters,
    )
    rows = [(row, ExecutionStatus.from_proto(row.status)) for row in response.executions]
    if response.next_page_token:
        print(
            f"More executions matched; next page: --page {response.next_page_token}, in a "
            "repeat of this command with every other option unchanged",
            file=sys.stderr,
        )
    if args.json:
        listed = []
        for row, state in rows:
            entry = {**state.as_dict(), "kind": row.kind, "stage": row.stage}
            if row.matched_attempt:
                entry["matched_attempt"] = row.matched_attempt
            listed.append(entry)
        print(json.dumps(listed, indent=2))
        return 0
    if not rows:
        filtered = any(filters.values()) or args.states or args.job_id or since or until
        print("No executions match." if filtered else "No executions.")
        return 0
    for row, state in rows:
        job = f"  job {state.slurm_job_id}" if state.slurm_job_id is not None else ""
        stage = f" ({row.stage})" if row.stage else ""
        matched = (
            f"  (matched earlier attempt {row.matched_attempt})"
            if 0 < row.matched_attempt < state.attempt
            else ""
        )
        print(f"{state.execution_id}  {state.state}{stage}{job}{matched}")
    return 0


def _file_set_json(found) -> dict[str, object]:
    """A file set as JSON, with its times as ISO 8601 text."""
    payload = found.as_dict()
    for name in ("created_at", "expires_at"):
        if payload[name] is not None:
            payload[name] = payload[name].isoformat()
    return payload


def _file_command(args, ident: str) -> str:
    """A replayable command for printable names, else safe repeat instructions."""
    patterns = tuple(getattr(args, "exclude", []))
    if shown(args.directory) != args.directory or any(
        shown(pattern) != pattern for pattern in patterns
    ):
        excluded = "the same --exclude options in their original order, " if patterns else ""
        as_json = ", and --json" if args.json else ""
        if args.action == "upload":
            return (
                f"Repeat the upload with --resume {ident}, the same folder, {excluded}"
                f"--jobs {args.jobs}{as_json}."
            )
        return (
            f"Repeat the download of file set {ident} with the same folder, "
            f"--jobs {args.jobs}{as_json}."
        )
    words = ["nest", "files", args.action]
    words.extend(("--resume", ident) if args.action == "upload" else (ident,))
    words.extend(("--jobs", str(args.jobs)))
    words.extend(f"--exclude={pattern}" for pattern in patterns)
    if args.json:
        words.append("--json")
    words.extend(("--", args.directory))
    return shlex.join(words)


def _manifest_text(found, *, compact: bool = False) -> str:
    """The hash, or a truthful state/metadata reason it is absent."""
    if found.manifest_sha256 is not None:
        return found.manifest_sha256
    if found.state in ("uploading", "collecting"):
        text = "not sealed yet"
    else:
        text = "not reported or not allowed to read names"
    return text.replace(" ", "-") if compact else text


def _print_file_set(found, counts: list[int] | None = None) -> None:
    """The result of one file-set command as text, with names made safe."""
    print(f"File set {found.file_set_id}")
    if counts is not None:
        print(f"  files written:          {counts[0]}")
        print(f"  files already present:  {counts[1]}")
    print(f"  state:                  {found.state}")
    print(f"  files:                  {found.files}")
    print(f"  bytes:                  {found.bytes}")
    print(f"  manifest sha256:        {_manifest_text(found)}")
    kept = "unknown" if found.kept is None else ("yes" if found.kept else "no")
    print(f"  kept:                   {kept}")
    print(f"  expires:                {found.expires_at.isoformat() if found.expires_at else '-'}")
    if found.label is not None:
        print(f"  label:                  {shown(found.label)}")


def _file_id(text: str) -> str:
    """A CLI file-set ID, checked locally under the CLI's own argument name."""
    try:
        return str(UUID(text))
    except ValueError:
        raise ValueError("ID is not a valid UUID.") from None


def _confirmed_on_terminal(question: str, yes: bool, action: str) -> bool:
    """Whether a disruptive action was explicitly confirmed on a terminal."""
    if yes:
        return True
    if not is_interactive() or getattr(sys.stdin, "closed", False):
        raise ValueError(f"{action} needs a terminal answer, or --yes without a terminal.")
    if termios is not None:
        try:
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
        except termios.error:
            raise ValueError(
                f"{action} cannot discard waiting terminal input; use --yes to skip the question."
            ) from None
        except AttributeError, OSError, ValueError:
            # An in-memory terminal, or one without a descriptor, cannot be flushed.
            pass
    print(question, end="", file=sys.stderr, flush=True)
    answer = sys.stdin.readline()
    return answer.endswith("\n") and answer.strip().lower() in ("y", "yes")


def _delete_confirmed(ident: str, yes: bool, remove_names: bool) -> bool:
    """Whether an irreversible deletion was explicitly confirmed on a terminal."""
    names = " Its label and file names go too." if remove_names else ""
    return _confirmed_on_terminal(
        f"Delete file set {ident}?{names} This cannot be undone. [y/N] ", yes, "delete"
    )


def _cancel_confirmed(ident: str, yes: bool) -> bool:
    """Whether asking the Controller to cancel `ident` was explicitly confirmed."""
    return _confirmed_on_terminal(
        f"Cancel execution {ident}? Nest will ask the Controller to cancel it. [y/N] ",
        yes,
        "cancel",
    )


def _files(args) -> int:
    """The `nest files` actions over the SDK's existing file-set calls."""
    from . import file_set_calls

    if args.action == "list":
        page = file_set_calls.file_sets(after=args.page or None)
        if args.json:
            print(
                json.dumps(
                    {
                        "file_sets": [_file_set_json(found) for found in page.file_sets],
                        "next_after": page.next_after,
                        "held_bytes": page.held_bytes,
                    },
                    indent=2,
                )
            )
            return 0
        if not page.file_sets:
            print("No file sets.")
        for found in page.file_sets:
            kept = "unknown" if found.kept is None else ("yes" if found.kept else "no")
            expires = found.expires_at.isoformat() if found.expires_at else "-"
            label = f"  label={shown(found.label)}" if found.label is not None else ""
            print(
                f"{found.file_set_id}  {found.state}  files={found.files} bytes={found.bytes} "
                f"manifest={_manifest_text(found, compact=True)} kept={kept} expires={expires}{label}"
            )
        if page.next_after:
            print(
                f"More file sets matched; next page: --page {page.next_after}, in a repeat "
                "of this command with every other option unchanged"
            )
        return 0
    if args.action == "days":
        found = file_set_calls.project_file_days()
        if args.json:
            print(json.dumps(found.as_dict(), indent=2))
        else:
            print(f"Unkept file sets stay for {found.retention_days} days.")
            print(f"  set by Project: {'yes' if found.own else 'no (deployment default)'}")
        return 0
    if args.action == "files":
        from .manifest import SET_PAGES

        ident = _file_id(args.file_set_id)
        if not 0 <= args.page < SET_PAGES:
            raise ValueError(f"--page is a whole number from 0 to {SET_PAGES - 1}.")
        with file_set_calls._Act() as act:
            records, after = file_set_calls.files(act, ident, args.page)
        if args.json:
            payload = {"files": [record.as_dict() for record in records], "next_page": after}
            print(json.dumps(payload, indent=2))
            return 0
        if not records:
            print("No files.")
        for record in records:
            print(f"{record.place}  {record.size}  {record.sha256}  {shown(record.path)}")
        if after is not None:
            print(
                f"More files matched; next page: --page {after}, in a repeat "
                "of this command with every other option unchanged"
            )
        return 0
    if args.action == "show":
        found = file_set_calls.file_set(_file_id(args.file_set_id))
        if args.json:
            print(json.dumps(_file_set_json(found), indent=2))
        else:
            _print_file_set(found)
        return 0
    if args.action in ("keep", "delete"):
        ident = _file_id(args.file_set_id)
        if args.action == "delete" and not _delete_confirmed(ident, args.yes, args.remove_names):
            print("nest: deletion cancelled.", file=sys.stderr)
            return 1
        begun = False
        try:
            with file_set_calls._Act() as act:
                begun = True
                if args.action == "keep":
                    found = file_set_calls.set_kept(act, ident, not args.off)
                else:
                    found = file_set_calls.delete(act, ident, remove_names=args.remove_names)
            _print_file_set(found)
        except KeyboardInterrupt:
            if not begun:
                raise
            if args.action == "keep":
                warning = f"the kept mark of file set {ident} may have been changed"
            else:
                warning = f"deletion of file set {ident} may have been carried out"
            print(f"nest: {warning}. Inspect it with `nest files show {ident}`.", file=sys.stderr)
            return 130
        return 0

    def command(ident: str) -> str:
        return _file_command(args, ident)

    if args.action == "upload":
        if args.resume is not None:
            try:
                args.resume = str(UUID(args.resume))
            except ValueError:
                raise ValueError("--resume is not a valid UUID.") from None
        found = file_set_calls.send_files(
            args.directory,
            label=args.label,
            file_set_id=args.resume,
            jobs=args.jobs,
            exclude=args.exclude,
            _command=command,
        )
        if args.json:
            print(json.dumps(_file_set_json(found), indent=2))
        else:
            _print_file_set(found)
        return 0
    counts: list[int] = []
    found = file_set_calls.download_files(
        _file_id(args.file_set_id),
        args.directory,
        jobs=args.jobs,
        _command=command,
        _counts=counts,
    )
    if args.json:
        payload = _file_set_json(found)
        payload.update(files_written=counts[0], files_already_present=counts[1])
        print(json.dumps(payload, indent=2))
    else:
        _print_file_set(found, counts)
    return 0


def _execution(args) -> int:
    """`nest execution list|status|logs|cancel`: detached executions, for scripts and CI."""
    import warnings

    with warnings.catch_warnings():
        # `status` prints the notice itself.
        warnings.simplefilter("ignore", EnvironmentRebuildWarning)
        return _execution_command(args)


def _execution_command(args) -> int:
    import time

    from .execution import Execution

    if args.action == "list":
        return _list_executions(args)
    job = Execution.attach(args.execution_id)
    if args.action == "cancel":
        if not _cancel_confirmed(args.execution_id, args.yes):
            print("nest: cancellation not requested.", file=sys.stderr)
            return 1
        try:
            outcome = job.cancel()
        except KeyboardInterrupt:
            _print_cancel_unknown(args.execution_id)
            return 130
        except Exception as exc:
            if not _cancel_outcome_unknown(exc):
                raise
            _print_cancel_unknown(args.execution_id)
            return 3 if isinstance(exc, ConnectionError) else 1
        if outcome.outcome not in _CANCEL_OUTCOMES:
            print(
                f"nest: Nest reported an unknown cancellation outcome {outcome.outcome!r} for "
                f"execution {args.execution_id}. Check "
                f"`nest execution status {args.execution_id}` to see its actual state.",
                file=sys.stderr,
            )
            return 1
        if args.json:
            print(
                json.dumps(
                    {
                        "outcome": outcome.outcome,
                        "signalled": outcome.signalled,
                        "status": outcome.status.as_dict(),
                    },
                    indent=2,
                )
            )
        else:
            _print_cancel(outcome)
        return 0
    if args.action == "status":
        if args.wait:
            try:
                status = job.wait(timeout=args.timeout)
            except TimeoutError as exc:
                print(f"nest: {exc}", file=sys.stderr)
                status = job.status()
        else:
            status = job.status()
        if args.json:
            print(json.dumps(status.as_dict(), indent=2))
        else:
            _print_status(status)
        return _outcome_status(status)
    if args.timeout is not None and args.timeout < 0:
        raise ValueError("--timeout must not be negative")
    deadline = None if args.timeout is None else time.monotonic() + args.timeout
    stream = "worker" if args.worker else "output"
    if args.worker and args.rank is not None:
        raise ValueError("--rank reads the output stream; it does not apply with --worker")
    log = job.logs(args.tail, offset=args.offset, stream=stream, rank=args.rank)
    interval = max(args.interval, 0.5)
    first = True
    noted: set[str] = set()
    while True:
        if args.json:
            if first or log.data or log.complete:
                print(_log_json(log), flush=True)
        elif log.data:
            if log.source in _LOG_SOURCE_NOTES and log.source not in noted:
                noted.add(log.source)
                print(_LOG_SOURCE_NOTES[log.source], file=sys.stderr, flush=True)
            sys.stdout.buffer.write(log.data)
            sys.stdout.buffer.flush()
        if not args.follow:
            return 0
        if log.complete:
            break
        first = False
        # The deadline holds on every read, also while catching up with a backlog.
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            print(
                f"nest: stopped following after {args.timeout:g}s; the execution is {log.state}",
                file=sys.stderr,
            )
            return _outcome_status(log)
        if not (log.exists and log.next_offset < log.size):
            # Caught up: wait for more output.
            time.sleep(interval if remaining is None else min(interval, remaining))
        # A log that did not exist yet is read from its start once it does.
        log = job.logs(
            args.tail,
            offset=log.next_offset if log.exists else 0,
            stream=stream,
            rank=args.rank,
        )
    return _outcome_status(job.status())


def _rpc_text(exc: grpc.RpcError) -> str:
    """An unclassified gRPC error as `CODE: details`, never its internal repr."""
    from .progress import _reason

    return _reason(exc) or "request failed"


_WARNED_COMMANDS = frozenset(
    {
        "platforms",
        "projects",
        "project",
        "partitions",
        "partition",
        "gpu-types",
        "gpu-type",
        "limits",
        "files",
        "execution",
    }
)

_SERVICE_IDENTITY_SETTINGS = (
    "NEST_SERVICE_TOKEN",
    "NEST_SERVICE_PRINCIPAL_ID",
    "NEST_WORKLOAD_AUDIENCE",
)


def _note_refusal(args, error: BaseException | None) -> None:
    """Records that the command failed because its login is no longer accepted. The
    error then says to sign in again, so [`_warn_login_ends`] stays quiet."""
    if isinstance(error, (AuthenticationRequiredError, SessionRefusedError)) or (
        isinstance(error, grpc.Call) and error.code() == grpc.StatusCode.UNAUTHENTICATED
    ):
        args.login_refused = True


def _warn_login_ends(args, code: int) -> None:
    """
    Prints one line on standard error when the stored Nest login a command uses
    ends within [`login_notice.WARNING_WINDOW`], at most once a day per sign-in
    origin (see [`login_notice.show_login_warning`]).

    `login`, `logout` and `auth status` do not warn: `login` has just renewed the
    login, `logout` ends it, and `auth status` shows its end itself. Nothing is
    printed for `--json` output, for `version` or profiles, when a CI service
    identity is configured, after invalid arguments or settings (`code` 2, where no
    login was used) or Ctrl-C (130), or when the login was just refused. Best
    effort: no failure changes the exit status or prints an error.
    """
    try:
        if args.command not in _WARNED_COMMANDS or getattr(args, "json", False):
            return
        if code in (2, 130) or getattr(args, "login_refused", False):
            return
        environment = apply_client_profile()
        if any(str(environment.get(name, "")).strip() for name in _SERVICE_IDENTITY_SETTINGS):
            return
        if args.command == "platforms":
            config = load_cli_auth_config(url=args.url)
        else:
            client = load_client_config()
            if client.auth_url is None:
                return
            config = load_cli_auth_config(url=client.auth_url)
            config = replace(config, url_source=client.auth_url_source)
        show_login_warning(config, sys.stderr)
    except Exception:  # noqa: BLE001 - a notice never changes a command's result
        return


def _download_again(error: BaseException) -> bool:
    """Whether the actual error says that another download can help."""
    if isinstance(error, (ConnectionError, RpcTimeoutError, FileSetBusyError)):
        return True
    if isinstance(error, FileSetUnavailableError):
        return error.reason == "file_store"
    return isinstance(error, FileTransferError) and error.again


def _upload_failure_text(text: str) -> str:
    """Translate fixed SDK envelopes, leaving every user-supplied part byte-for-byte."""
    tail = r"(?P<tail> The ID of the file set is [0-9a-fA-F-]{36}\.)?"
    matched = re.fullmatch(
        r'The pattern "(?P<pattern>.*)" of exclude matches no file in the folder\.' + tail,
        text,
        flags=re.DOTALL,
    )
    if matched is not None:
        return f'The pattern "{matched["pattern"]}" of --exclude matches no file in the folder.' + (
            matched["tail"] or ""
        )
    matched = re.fullmatch(
        r"exclude took every file of the folder (?P<folder>.*), so there is no file to send\."
        + tail,
        text,
        flags=re.DOTALL,
    )
    if matched is not None:
        return (
            f"--exclude took every file of the folder {matched['folder']}, "
            "so there is no file to send." + (matched["tail"] or "")
        )
    sentences = (
        (
            "label names a new file set, so it is not given with file_set_id.",
            "--label names a new file set, so it is not given with --resume.",
        ),
        ("Every pattern of exclude is text.", "Every pattern of --exclude is text."),
    )
    for old, new in sentences:
        matched = re.fullmatch(re.escape(old) + tail, text)
        if matched is not None:
            return new + (matched["tail"] or "")
    created = (
        "Nest cannot say whether the file set was made: the call that makes it ended "
        "without an answer that says. Read the file sets of the Project with `nest.file_sets()`"
    )
    if text.startswith(created):
        return text.replace("`nest.file_sets()`", "`nest files list`", 1)
    return text


def _file_set_read(text: str, ident: str) -> str:
    """Translate an SDK read instruction, not the same text inside a user's name."""
    old, new = f"`nest.file_set({ident!r})`", f"`nest files show {ident}`"
    for lead in ("Read the set with ", "Read it with "):
        text = text.replace(lead + old, lead + new)
    return text


def _continuation_ending(text: str, old: str, new: str) -> tuple[str, bool]:
    """Translate one complete final SDK sentence, never text inside a pattern."""
    if not text.endswith(old):
        return text, False
    return text[: -len(old)] + new, True


def _print_failure(args, error: BaseException) -> None:
    """Prints an error, adding useful CLI-specific file-transfer advice."""
    plain = isinstance(error, grpc.RpcError) and not isinstance(error, RuntimeError)
    text = _rpc_text(error) if plain else str(error)
    ident = getattr(error, "file_set_id", None) if args.command == "files" else None
    continued = False
    if args.command == "files" and args.action == "upload":
        text = _upload_failure_text(text)
        if ident is not None and isinstance(error, (FileSetUnknownError, FileSetStateError)):
            text = _file_set_read(text, ident)
        if ident is not None:
            old = f'Send the folder again with file_set_id="{ident}" to take the send up again.'
            text, continued = _continuation_ending(text, old, "Take the send up again as follows")
            old = f"To go on from what was sent, run `nest files upload DIR --resume {ident}`."
            text, second = _continuation_ending(
                text, old, "To go on from what was sent, take it up again as follows"
            )
            continued = continued or second
    elif args.command == "files" and args.action in ("keep", "delete"):
        if isinstance(error, FileSetUnknownError):
            try:
                normalized = _file_id(args.file_set_id)
            except ValueError:
                normalized = args.file_set_id
            text = _file_set_read(text, normalized)
    elif args.command == "files" and args.action == "list":
        text = text.replace(
            "after is the file_set_id of the last file set of the page before.",
            "--page is the ID of the last file set of the page before.",
        )
    print(f"nest: {text}", file=sys.stderr)
    if ident is not None and args.action == "download" and _download_again(error):
        print(
            "nest: the files that are whole are kept. Take the download up again as follows",
            file=sys.stderr,
        )
        continued = True
    if continued and ident is not None:
        print(_file_command(args, ident), file=sys.stderr)


def _run(args) -> int:
    """Runs the parsed command `args`. Returns the exit status."""
    if args.command == "version":
        print(_version_line())
        return 0
    if args.command in ("execution", "limits", "files"):
        try:
            if args.command == "files":
                return _files(args)
            return _limits(args) if args.command == "limits" else _execution(args)
        except (ConfigError, ValueError) as exc:
            _print_failure(args, exc)
            return 2
        except (ConnectionError, NestUnavailableError) as exc:
            _print_failure(args, exc)
            return 3
        except KeyboardInterrupt:
            print("\nnest: cancelled", file=sys.stderr)
            return 130
        except (PermissionError, RuntimeError, OSError, AuthError, grpc.RpcError) as exc:
            # Refused, not found, not signed in, or a Controller error: never a pass.
            _note_refusal(args, exc)
            _print_failure(args, exc)
            return 1
    if args.command in ("profile", "profiles"):
        try:
            return _profiles(args)
        except (ConfigError, OSError) as exc:
            print(f"nest: {exc}", file=sys.stderr)
            return 2
    if args.command in ("projects", "project", "partitions", "partition", "gpu-types", "gpu-type"):
        try:
            if args.command.startswith("gpu-type"):
                return _gpu_types(args)
            return _projects(args) if args.command.startswith("project") else _partitions(args)
        except ConfigError as exc:
            print(f"nest: {exc}", file=sys.stderr)
            return 2
        except NestUnavailableError as exc:
            print(f"nest: {exc}", file=sys.stderr)
            return 3
        except AuthError as exc:
            print(f"nest: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\nnest: cancelled", file=sys.stderr)
            return 130
    try:
        config = load_cli_auth_config(url=args.url)
    except ConfigError as exc:
        print(f"nest: {exc}", file=sys.stderr)
        return 2
    try:
        if args.command == "login":
            _warn_legacy_origin(config)
            _warn_custom_controller(config)
            login(config, open_browser=not args.no_browser)
            return 0
        if args.command == "platforms":
            return _platforms(config, args)
        if args.command == "logout" or (args.command == "auth" and args.action == "logout"):
            result = logout(config, revoke=not args.local)
            unconfirmed = (
                f"Nest did not confirm that the session ended (HTTP {result.http_status}"
                + (
                    ", a redirect: check the configured address)"
                    if 300 <= result.http_status < 400
                    else ")"
                )
                if result.http_status
                else "Nest could not be reached to revoke the session"
            )
            if result.busy and result.revoked is not None:
                print(
                    "Signed out of Nest. The ended login is still in the credentials file, "
                    "because another command is using it; nest login replaces it."
                    + _also_stored(result.left),
                    file=sys.stderr,
                )
            elif result.busy:
                print(
                    "nest: the login is still stored, because another command is using the "
                    "credentials file. Try again, or end that command."
                    + (f" {unconfirmed}." if result.http_status else "")
                    + _also_stored(result.left),
                    file=sys.stderr,
                )
                return 1
            elif not result.removed:
                print("Not signed in to Nest.", file=sys.stderr)
            elif result.revoked is None and not args.local:
                print(
                    f"Signed out here, but {unconfirmed}; it ends when it expires.",
                    file=sys.stderr,
                )
            else:
                print("Signed out of Nest.", file=sys.stderr)
            if result.left and not result.busy:
                print(not_deleted(result.left), file=sys.stderr)
            return 0
        return _status(config, args)
    except (LoginDeniedError, LoginExpiredError) as exc:
        print(f"nest: {exc}", file=sys.stderr)
        return 1
    except PlatformNotAvailableError as exc:
        print(f"nest: {exc}", file=sys.stderr)
        return 1
    except NestUnavailableError as exc:
        print(f"nest: {exc}", file=sys.stderr)
        return 3
    except CredentialsFileError as exc:
        print(f"nest: {exc}", file=sys.stderr)
        return 2
    except AuthError as exc:
        _note_refusal(args, exc)
        print(f"nest: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nnest: cancelled", file=sys.stderr)
        return 130


def _also_stored(files: tuple[str, ...]) -> str:
    return f" A renewed login may also be stored in {', '.join(files)}." if files else ""


def _warn_login_unsaved() -> None:
    """
    Prints one line on standard error when this command renewed the login but could
    not store it, whatever the command's result or output format. Never changes the
    exit status, and writes nowhere else when standard error cannot be used.
    """
    if sys.stderr is None or not has_unsaved_login():
        return
    with contextlib.suppress(OSError, ValueError):
        write_line(
            sys.stderr,
            "nest: the renewed login could not be saved, because the credentials file cannot "
            "be written now. The next command may need a new sign-in: run nest login.",
        )


def main(argv: list[str] | None = None) -> int:
    """Runs `nest`. Returns the exit status."""
    args = _parser().parse_args(argv)
    try:
        code = _run(args)
    finally:
        _warn_login_unsaved()
    _warn_login_ends(args, code)
    return code


if __name__ == "__main__":
    sys.exit(main())
