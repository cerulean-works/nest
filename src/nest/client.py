import os
import re
import stat
import sys
import time
import warnings
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import cloudpickle
import grpc

from . import code_files, function_name, python_version
from . import compute_network as nest_network
from . import source as nest_source
from ._logging import current_request_id, get_logger, operation, request_context
from .config import (
    AUTO_PARTITION,
    DEFAULT_GRPC_MAX_MESSAGE_BYTES,
    HOSTED_GRPC_ADDRESS,
    PUBLIC_GATEWAY_DEADLINE_MAX,
    ClientConfig,
    load_client_config,
)
from .errors import (
    AUTHORIZATION_METADATA,
    ERROR_KIND_METADATA,
    EXECUTION_ID_METADATA,
    INFRASTRUCTURE_ERRORS,
    JOB_ID_METADATA,
    PENDING_REASON_METADATA,
    PROJECT_METADATA,
    AuthenticationRequiredError,
    ControllerRefusalError,
    QueueTimeoutError,
    RemoteAccessDeniedError,
    RemoteExecutionError,
    ResultLoadError,
    RpcTimeoutError,
    UnsupportedFeatureError,
    check_executions_hint,
    connection_error,
    failed_rpc,
    mark_unconfirmed,
    never_sent,
    rpc_context,
    unsupported_features,
)
from .gpu_type_selection import GpuTypeChoice, resolve_gpu_type_choice
from .gpu_type_selection import how_to_change as how_to_change_gpu_type
from .gpu_types import PROTOCOL_CAPABILITY as GPU_TYPE_CAPABILITY
from .package_status import read_notice, warn_rebuild
from .partition_selection import PartitionChoice, how_to_change, resolve_partition
from .progress import POLL_TIMEOUT, Progress, run_url
from .project_selection import ProjectChoice, forget_refused, is_interactive, select_project
from .proto import execution_pb2, execution_pb2_grpc
from .service_auth import ServiceCredential, service_credential

if TYPE_CHECKING:
    from .login import NestSession

logger = get_logger(__name__)

_EXECUTION_ID = re.compile(r"[0-9a-f]{32}")
_EXECUTION_ID_ATTRIBUTE = "execution_id"
_last_execution_id: ContextVar[str | None] = ContextVar("nest_last_execution_id", default=None)


def last_execution_id() -> str | None:
    """
    The execution ID of the latest blocking remote call made in this thread (or
    asyncio task), once the Controller reported it.

    `.remote()` returns only the function's value, so this is where its execution
    ID is found after a successful call. Pass the ID to `nest execution status`
    and `nest execution logs`. Each call clears it first, so it is never the ID
    of an earlier call. Failed calls carry the ID as the exception's
    `execution_id` attribute.

    Returns:
        `str | None`: The 32-character execution ID, or `None` when the latest
            call has none: the Controller refused it before admission, uses the
            legacy (`NEST_EXECUTION_REGISTRY=legacy`) path, or predates
            execution IDs, or its deadline passed before an older Controller
            could report it.

    Example:

    ```python
    >>> from nest.client import last_execution_id
    >>> result = compute.remote(21)  # doctest: +SKIP
    >>> last_execution_id()  # doctest: +SKIP
    '4795d3a88c544e069e0be05db9626b03'
    ```
    """
    return _last_execution_id.get()


def _execution_id_from(metadata: Any) -> str | None:
    """The `nest-execution-id` value of gRPC metadata, if it is a valid ID."""
    for key, value in metadata or ():
        if key == EXECUTION_ID_METADATA and isinstance(value, str):
            return value if _EXECUTION_ID.fullmatch(value) else None
    return None


def _attach_execution_id(error: BaseException, execution_id: str | None) -> None:
    """
    Records a known execution ID on an exception raised by a blocking call: as its
    `execution_id` attribute and as a note shown with its traceback.
    """
    if execution_id is None:
        return
    # Set on the instance: builtin and gRPC exceptions (ConnectionError,
    # grpc.RpcError) have no such field, so callers read it with getattr.
    setattr(error, _EXECUTION_ID_ATTRIBUTE, execution_id)
    error.add_note(
        f"Nest execution ID: {execution_id}. Check it with `nest execution status "
        f"{execution_id}` and read its log with `nest execution logs {execution_id}`."
    )


def channel_options(config: ClientConfig) -> list[tuple[str, int]]:
    """
    The channel options of a Controller connection.

    Retries are off, so the channel never sends a call twice: an `Execute` reaches
    the Controller at most once per attempt the SDK makes. With a keepalive (by
    default through a Cerulean-hosted public gateway, or `NEST_CONTROLLER_KEEPALIVE`),
    HTTP/2 PINGs keep NAT and firewall state alive during a silent call, and a PING
    unanswered for `keepalive_timeout` closes a dead connection: its calls fail
    with `UNAVAILABLE` then, not at their deadline, and the next call reconnects.
    The interval is one the Controller and the gateway accept. PINGs continue
    while no call is open only through the gateway, whose Envoy answers them; a
    Controller reached directly refuses them (H06). Every SDK channel lives only
    for one operation, such as a `.remote()` call or one status read, so such PINGs
    never outlast the wait they guard.
    """
    options = [("grpc.enable_retries", 0)]
    if config.keepalive > 0:
        options += [
            ("grpc.keepalive_time_ms", int(config.keepalive * 1000)),
            ("grpc.keepalive_timeout_ms", int(config.keepalive_timeout * 1000)),
            # grpc 1.8x bounds a keepalive PING's answer by the general PING
            # timeout (one minute by default), so both are set.
            ("grpc.http2.ping_timeout_ms", int(config.keepalive_timeout * 1000)),
            ("grpc.keepalive_permit_without_calls", int(config.keepalive_without_calls)),
            # Unlimited: a silent call (a queued or running job) sends no data for
            # minutes, and grpc's default stops PINGing after two.
            ("grpc.http2.max_pings_without_data", 0),
        ]
    return options


def _channel(config: ClientConfig) -> grpc.Channel:
    """
    Opens a plaintext or TLS channel to the configured Controller.

    A TLS channel always verifies the certificate chain and that it names the
    address's host; nothing overrides the expected name, and a failed handshake is
    an error, never a reason to try plaintext.

    Args:
        config ([`config.ClientConfig`]): Validated client configuration.

    Returns:
        `grpc.Channel`: The channel; close it after use.
    """
    options = channel_options(config)
    if not config.tls:
        return grpc.insecure_channel(config.address, options=options)
    roots = config.tls_root_certificates
    if config.tls_ca_file is not None:
        with open(config.tls_ca_file, "rb") as handle:
            roots = handle.read()
    return grpc.secure_channel(config.address, grpc.ssl_channel_credentials(roots), options=options)


DEADLINE_RESET_SLACK = 0.1
"""
Seconds before the call's own deadline within which a stream reset still counts
as that deadline (see [`client._reset_at_deadline`]). grpc writes the remaining
time into `grpc-timeout` truncated to whole milliseconds, so the gateway's
deadline can fall up to about a millisecond ahead of the client's.
"""

_PEER_RESET = re.compile(r"\bRST_STREAM with error code 0\b")
"""
How grpc's `INTERNAL` details describe a stream the peer reset with HTTP/2
`NO_ERROR` (code 0), as Envoy does when it ends a stream at its deadline:
"Stream removed (RST_STREAM (Received RST_STREAM with error code 0))".
"""

_RESET_CODE = re.compile(r"\bRST_STREAM with error code (\d+)\b")
"""The HTTP/2 error code of any stream reset grpc's details describe."""

GATEWAY_CAP_WINDOW = 2.0
"""
Seconds after [`config.PUBLIC_GATEWAY_DEADLINE_MAX`] within which a stream reset
still counts as the gateway's limit (see [`client._ended_at_gateway_cap`]): the
gateway starts its timer when the call reaches it and the reset takes a trip back.
"""

NEAR_DEADLINE_WINDOW = 2.0
"""
Seconds before a deadline (the call's own, or the gateway's limit below it) within
which an `INTERNAL` that is not the gateway's reset is logged at debug level (see
[`client._log_unmatched_internal`]).
"""


def _peer_reset(call: grpc.Call) -> bool:
    """Whether `call` ended in `INTERNAL` because the peer reset the stream with
    `NO_ERROR` ([`client._PEER_RESET`])."""
    return call.code() == grpc.StatusCode.INTERNAL and bool(
        _PEER_RESET.search(call.details() or "")
    )


def _reset_at_deadline(call: grpc.Call, timeout: float, elapsed: float | None) -> bool:
    """
    Whether `call` is a peer's stream reset that arrived at the call's own deadline.

    The public gateway (Envoy, `max_stream_duration.grpc_timeout_header_max`)
    enforces the same deadline the client sent in `grpc-timeout`. When the Controller
    has already sent its response headers, as `Execute` does once it admits a call,
    Envoy cannot answer `DEADLINE_EXCEEDED` and resets the stream with `NO_ERROR`
    instead; grpc reports that as `INTERNAL` with the details [`client._PEER_RESET`]
    matches. Whichever of the two deadlines fires first is the same expiry, so such
    a reset once `timeout` has passed is reported as one.

    Both are required. Any other `INTERNAL`, such as an error the Controller itself
    returned, stays as it came even at the deadline, and so does a reset with time
    left (except at the gateway's own limit, see [`client._ended_at_gateway_cap`]).
    `elapsed` is the time since the call was sent, measured by the caller on the
    monotonic clock: grpc's own `time_remaining()` follows the wall clock, which can
    step. With no `elapsed`, it is not a timeout.
    """
    if elapsed is None or not _peer_reset(call):
        return False
    return elapsed >= timeout - DEADLINE_RESET_SLACK


def _ended_at_gateway_cap(call: grpc.Call, timeout: float, elapsed: float | None) -> bool:
    """
    Whether `call` ended at the public gateway's deadline limit,
    [`config.PUBLIC_GATEWAY_DEADLINE_MAX`], while `timeout` had time left.

    The gateway honors `grpc-timeout` only up to that limit, so a longer deadline
    still ends there. It ends either as the peer's `NO_ERROR` stream reset (see
    [`client._reset_at_deadline`]) or as `DEADLINE_EXCEEDED` from a peer: the
    gateway's own reply, or the Controller's when the capped deadline reaches it
    first. Either one well before `timeout` cannot be the client's own deadline.
    The SDK refuses such a `NEST_RPC_TIMEOUT` for the gateways it knows
    ([`config.is_public_gateway`]); this covers a custom address behind one. The
    call must end from the limit to [`client.GATEWAY_CAP_WINDOW`] after it, and
    before its own deadline (within [`client.DEADLINE_RESET_SLACK`]), which is
    otherwise reported as itself.
    """
    if elapsed is None or timeout <= PUBLIC_GATEWAY_DEADLINE_MAX:
        return False
    if call.code() != grpc.StatusCode.DEADLINE_EXCEEDED and not _peer_reset(call):
        return False
    if elapsed >= timeout - DEADLINE_RESET_SLACK:
        return False
    cap = PUBLIC_GATEWAY_DEADLINE_MAX
    return cap - DEADLINE_RESET_SLACK <= elapsed < cap + GATEWAY_CAP_WINDOW


def _log_unmatched_internal(call: grpc.Call, timeout: float, elapsed: float | None) -> None:
    """
    Logs, at debug level, an unclassified `INTERNAL` that arrived from
    [`client.NEAR_DEADLINE_WINDOW`] before to [`client.GATEWAY_CAP_WINDOW`] after
    the call's deadline, or the gateway's limit below it, but is not the gateway's
    reset, so it stays `INTERNAL`. This
    makes a change in how a gateway or grpc ends a call at its deadline visible.

    Only timings, the length of the details and the HTTP/2 code of a stream reset
    are logged: never the details themselves, which can carry the Controller's
    error text, or any metadata.
    """
    if call.code() != grpc.StatusCode.INTERNAL or elapsed is None:
        return
    deadlines = [timeout]
    if timeout > PUBLIC_GATEWAY_DEADLINE_MAX:
        deadlines.append(PUBLIC_GATEWAY_DEADLINE_MAX)
    if not any(d - NEAR_DEADLINE_WINDOW <= elapsed < d + GATEWAY_CAP_WINDOW for d in deadlines):
        return
    details = call.details() or ""
    reset = _RESET_CODE.search(details)
    logger.debug(
        "INTERNAL near the deadline is not a deadline reset, kept as INTERNAL "
        "elapsed=%.3f timeout=%g gateway_limit=%g reset_code=%s details_length=%d",
        elapsed,
        timeout,
        PUBLIC_GATEWAY_DEADLINE_MAX,
        reset.group(1) if reset else "none",
        len(details),
    )


_TRANSPORT_CODES = frozenset(
    {
        grpc.StatusCode.UNAVAILABLE,
        grpc.StatusCode.DEADLINE_EXCEEDED,
        grpc.StatusCode.INTERNAL,
        grpc.StatusCode.UNKNOWN,
        grpc.StatusCode.CANCELLED,
    }
)


def _may_have_arrived(call: grpc.Call) -> bool:
    """
    Whether a sent submission ended in a way that does not say whether the
    Controller got it: a transport status with no Nest error kind, unless gRPC
    reports that no connection was established.
    """
    if any(key == ERROR_KIND_METADATA for key, _ in call.trailing_metadata() or ()):
        return False
    if call.code() == grpc.StatusCode.UNAVAILABLE and never_sent(call.details()):
        return False
    return call.code() in _TRANSPORT_CODES


def _controller_error(
    exc: grpc.RpcError,
    address: str,
    timeout: float,
    *,
    auth_url: str | None = None,
    hosted: bool = False,
    tls: bool = False,
    submits: bool = True,
    elapsed: float | None = None,
    execution_id: str | None = None,
    execution_url: str | None = None,
    project_id: str | None = None,
) -> Exception | None:
    """
    Converts a Controller RPC error into a typed Nest exception when possible.

    Args:
        exc (`grpc.RpcError`): Error raised by the stub call.
        address (`str`): Controller address, used in messages.
        timeout (`float`): RPC deadline in seconds, used in messages.
        auth_url (`str`, *optional*): The sign-in origin whose session was used,
            used in messages.
        hosted (`bool`): Whether `address` is the hosted profile's gateway.
        tls (`bool`): Whether the channel used TLS, used in messages.
        submits (`bool`): Whether the RPC can submit a Slurm job; a read-only one
            says it is safe to try again after a lost connection.
        elapsed (`float`, *optional*): Monotonic seconds from sending the call to
            its error, when the caller measured it; a gateway's stream reset after
            `timeout`, or at the gateway's own limit below it, is then reported as
            the timeout (see [`client._reset_at_deadline`] and
            [`client._ended_at_gateway_cap`]).
        execution_id (`str`, *optional*): The execution ID the Controller sent
            for the failed call.
        execution_url (`str`, *optional*): That execution's Console page.
        project_id (`str`, *optional*): The Project the call was sent in.

    An error [`errors.rpc_context`] marked is reported with that RPC's own
    deadline, in place of `timeout`.

    Returns:
        `Exception | None`: The exception to raise, or `None` to re-raise `exc`.
    """
    call = cast(grpc.Call, exc)
    metadata = {key: value for key, value in call.trailing_metadata() or ()}
    error_class = INFRASTRUCTURE_ERRORS.get(str(metadata.get(ERROR_KIND_METADATA, "")))

    if error_class is not None:
        job_id = str(metadata.get(JOB_ID_METADATA, ""))
        message = call.details() or ""
        parsed_id = int(job_id) if job_id.isdecimal() else None
        if issubclass(error_class, QueueTimeoutError):
            reason = str(metadata.get(PENDING_REASON_METADATA, "")) or None
            return error_class(message, job_id=parsed_id, pending_reason=reason)
        return error_class(message, job_id=parsed_id)

    status = call.code()
    failed = failed_rpc(exc)
    if failed is not None:
        timeout, submits = failed.timeout, failed.submits
    if status == grpc.StatusCode.UNAUTHENTICATED:
        if auth_url is None:
            return AuthenticationRequiredError(
                f"Nest Controller at {address} requires a Nest session. The SDK sends one "
                f"only to the hosted gateway ({HOSTED_GRPC_ADDRESS}, NEST_PROFILE=hosted) or "
                "to the Nest "
                "that NEST_AUTH_URL names: set NEST_AUTH_URL to this Controller's sign-in "
                "address and run `nest login`."
            )
        return AuthenticationRequiredError(
            f"Nest Controller at {address} requires a Nest session from {auth_url}. "
            f"Run `nest login --url {auth_url}` and try again."
        )
    if status in (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.NOT_FOUND):
        return RemoteAccessDeniedError(
            f"Nest Controller at {address} refused the call: {call.details() or status.name}. "
            "Check NEST_PROJECT_ID and your role in that Project."
            # "Nothing was run" fits a refused submit only, not a read.
            + (" Nothing was run." if submits else "")
        )

    # A fenced or cancelled submission keeps its own handling; every other refusal,
    # tagged with a kind or not, is a ControllerRefusalError.
    if status in _REFUSAL_STATUSES and metadata.get(ERROR_KIND_METADATA) not in _OWN_PATH_KINDS:
        return _refusal(call, status)

    if not submits:
        outcome = ""
    elif execution_id is not None:
        page = f" ({execution_url})" if execution_url else ""
        outcome = (
            f"The Controller had accepted this call as execution {execution_id}{page}: check "
            f"`nest execution status {execution_id}`."
        )
    else:
        outcome = (
            "No execution ID was received, so the Controller may or may not have received "
            f"this call. {check_executions_hint(project_id)}"
        )

    if _ended_at_gateway_cap(call, timeout, elapsed):
        return RpcTimeoutError(
            f"The call to Nest Controller at {address} was ended after "
            f"{PUBLIC_GATEWAY_DEADLINE_MAX:g} seconds while NEST_RPC_TIMEOUT ({timeout:g} "
            f"seconds) still had time left. That is the public gateway's longest deadline, "
            f"so a gateway in front of this Controller likely ended it. "
            f"{outcome + ' ' if outcome else ''}"
            f"Any Slurm job it submitted was not cancelled. Set NEST_RPC_TIMEOUT to at most "
            f"{PUBLIC_GATEWAY_DEADLINE_MAX:g} seconds for this Controller."
        )
    if status == grpc.StatusCode.DEADLINE_EXCEEDED or _reset_at_deadline(call, timeout, elapsed):
        if not submits:
            request = failed.name if failed is not None else "a read-only request"
            return RpcTimeoutError(
                f"Nest Controller at {address} did not reply to {request} within "
                f"{timeout:g} seconds. That request submits nothing, so it is safe to try again."
            )
        # A detached submission's own deadline is capped, whatever the setting says.
        longer = "" if failed is not None else " Set NEST_RPC_TIMEOUT to allow longer calls."
        return RpcTimeoutError(
            f"Nest Controller at {address} did not reply within {timeout:g} seconds. "
            f"{outcome} Any Slurm job it submitted was not cancelled.{longer}"
        )
    _log_unmatched_internal(call, timeout, elapsed)

    if status == grpc.StatusCode.UNAVAILABLE:
        return connection_error(
            address,
            call.details(),
            hosted_profile=hosted,
            tls=tls,
            submits=submits,
            execution_id=execution_id,
            execution_url=execution_url,
            project_id=project_id,
        )

    return None


_REFUSAL_STATUSES = frozenset(
    {
        grpc.StatusCode.FAILED_PRECONDITION,
        grpc.StatusCode.RESOURCE_EXHAUSTED,
        grpc.StatusCode.INVALID_ARGUMENT,
        grpc.StatusCode.OUT_OF_RANGE,
        grpc.StatusCode.ABORTED,  # [outcome_unknown], [attempt_in_flight]
        grpc.StatusCode.ALREADY_EXISTS,  # [execution_closed], a duplicate submission
    }
)
"""Statuses the Controller returns when it refuses a request, a limit for example."""

_OWN_PATH_KINDS = frozenset({"fenced", "execution_cancelled"})

_REASON_SUFFIX = re.compile(r"\s*\[([a-z][a-z0-9_]*)\]\s*$")


def _refusal(call: grpc.Call, status: grpc.StatusCode) -> ControllerRefusalError:
    """
    Builds the Nest error for a refusal status, splitting the Controller's
    trailing `[reason]` (such as `[limit_walltime]`) from its message.
    """
    details = (call.details() or "").strip()
    match = _REASON_SUFFIX.search(details)
    reason = match.group(1) if match else None
    if match:
        details = details[: match.start()].rstrip()
    return ControllerRefusalError(
        status.name, details, reason, call if isinstance(call, grpc.RpcError) else None
    )


def _session(config: ClientConfig, *, interactive: bool) -> NestSession | ServiceCredential | None:
    """
    The stored Nest session of `config.auth_url`, refreshed when needed, or `None`
    when no sign-in origin applies to this Controller (see [`config.ClientConfig`])
    or no one is signed in and `interactive` is `False`. Only the session of
    `config.auth_url` is read, so a Controller never receives another Nest's session.

    When the environment names a CI service identity (`NEST_SERVICE_TOKEN`, or
    `NEST_SERVICE_PRINCIPAL_ID` with `NEST_WORKLOAD_AUDIENCE`, D10), that service
    session is used instead, held in memory only; no stored User session is read
    and the browser is never opened, whatever `interactive` says.
    """
    if config.auth_url is None:
        return None
    if config.service_identity:
        return service_credential(config)
    from .config import load_cli_auth_config
    from .login import NotSignedInError, ensure_session

    try:
        return ensure_session(load_cli_auth_config(url=config.auth_url), interactive=interactive)
    except NotSignedInError:
        return None


def poll_metadata(
    config: ClientConfig,
    metadata: tuple[tuple[str, str], ...],
    session: NestSession | ServiceCredential | None,
) -> tuple[tuple[str, str], ...]:
    """
    The metadata of one progress poll during a call sent with `metadata` and
    `session`: the same request ID and Project, with the session's current access
    token. A call can outlive its access token (15 minutes), so the stored session
    is read again, and refreshed when needed, before every poll; never interactively.

    Raises:
        [`errors.AuthenticationRequiredError`]: If the session ended, or now
            belongs to another User than the one who sent the call. No poll is sent
            then.
    """
    if session is None:
        return metadata
    current = _session(config, interactive=False)
    if current is None or current.user_id != session.user_id:
        raise AuthenticationRequiredError(
            "The Nest session that sent this call ended or changed; progress stops"
        )
    return tuple(
        (key, f"Bearer {current.access_token}") if key == AUTHORIZATION_METADATA else (key, value)
        for key, value in metadata
    )


def call_metadata(
    config: ClientConfig, token: str | None, project_id: str | None = None
) -> tuple[tuple[str, str], ...]:
    """
    Request metadata for a Controller call: the request ID, the Project
    (`project_id`, else `NEST_PROJECT_ID`), and the Nest session's bearer token
    when there is one.
    """
    metadata = [("x-nest-request-id", current_request_id())]
    project = project_id or config.project_id
    if project is not None:
        metadata.append((PROJECT_METADATA, project))
    if token is not None:
        metadata.append((AUTHORIZATION_METADATA, f"Bearer {token}"))
    return tuple(metadata)


def session_metadata(
    config: ClientConfig | None = None, *, interactive: bool = True
) -> tuple[tuple[str, str], ...]:
    """
    Metadata for a direct gRPC call to the Controller, such as `SubmitJob`: the
    request ID, the Project, and, when a sign-in origin applies (`NEST_AUTH_URL`,
    or the hosted origin for the hosted Controller), the Nest session's bearer token,
    signing in first when `interactive` and no session is stored.

    The Project is `NEST_PROJECT_ID`, else the one
    [`project_selection.select_project`] chooses (asking on a terminal only when
    `interactive`).

    Args:
        config ([`config.ClientConfig`], *optional*): Defaults to the environment.
        interactive (`bool`): Sign in through the browser, and choose among several
            Projects, when needed.

    Raises:
        [`errors.ProjectSelectionError`]: If no Project can be chosen.
    """
    config = config or load_client_config()
    session = _session(config, interactive=interactive)
    token = session.access_token if session is not None else None
    choice = None
    if config.project_id is None and session is not None:
        with _channel(config) as channel:
            try:
                choice = select_project(
                    config,
                    channel,
                    token,
                    session.user_id,
                    interactive=interactive and is_interactive(),
                )
            except grpc.RpcError as exc:
                error = _controller_error(
                    exc,
                    config.address,
                    config.rpc_timeout,
                    auth_url=config.auth_url,
                    hosted=config.profile == "hosted",
                    tls=config.tls,
                    submits=False,  # listing Projects submits nothing
                )
                if error is None:
                    raise
                raise error from exc
    return call_metadata(config, token, choice.project_id if choice else None)


SourceSetting = bool | str | Path | None
"""`source=` of [`remote.remote`]: `None` or `True` discovers, `False` sends none, a
path names the root."""

_source_setting: ContextVar[SourceSetting] = ContextVar("nest_source_setting", default=None)


@contextmanager
def source_setting(setting: SourceSetting) -> Generator[None]:
    """Applies a function's `source=` to the remote calls made inside the block."""
    token = _source_setting.set(setting)
    try:
        yield
    finally:
        _source_setting.reset(token)


def discover_source(func: Callable, setting: SourceSetting) -> nest_source.SourceRoot | None:
    """
    The source root of a remote call of `func` under its `source=` setting: the
    one definition of the source root, shared by the source archive, the
    dependency files (see [`client.build_request`]) and the deprecated `project=`.
    `None` when `setting` is `False` or no project is found.

    Raises:
        [`source.SourcePackagingError`]: If `setting` names a path that is not a
            directory.
    """
    if setting is False:
        return None
    root = None if setting is None or setting is True else Path(setting)
    return nest_source.discover(func, root)


def _source_package(found: nest_source.SourceRoot) -> nest_source.SourcePackage:
    """
    The packaged source project `found` (see [`source`]).

    Raises:
        [`source.SourcePackagingError`]: If the project cannot be packaged safely.
    """
    package = nest_source.package(found)
    logger.info(
        "Source packaged digest=%s files=%s bytes=%s archive_bytes=%s",
        package.digest,
        package.files,
        package.size,
        len(package.archive),
    )
    return package


class ProjectConflictError(ValueError):
    """The deprecated `project=` names another directory than the discovered source root."""


def _check_project(project: Path | None, found: nest_source.SourceRoot | None) -> None:
    """
    Raises:
        [`client.ProjectConflictError`]: If `project` and the discovered source
            root disagree; nothing was sent.
    """
    if project is not None and found is not None and found.root != project:
        raise ProjectConflictError(
            f"project={str(project)!r} differs from the discovered source root "
            f"{str(found.root)!r}. project= is deprecated: remove it to use the source "
            "root's pyproject.toml and uv.lock, or choose the root with source=<directory>. "
            "Nothing was sent"
        )


_hinted_unlocked: set[Path] = set()

_warned_offline: set[str] = set()


def warn_no_compute_network(address: str) -> None:
    """
    Warns, once per Controller in this process, that its Platform's compute nodes
    have no internet access (#435), as a [`compute_network.NoComputeNetworkWarning`]
    pointing at the caller's code.
    """
    if address in _warned_offline:
        return
    _warned_offline.add(address)
    logger.warning("Platform has no compute network address=%s", address)
    warnings.warn(
        nest_network.SDK_WARNING,
        nest_network.NoComputeNetworkWarning,
        skip_file_prefixes=(str(Path(__file__).parent),),
    )


def _hint(root: Path, why: str) -> None:
    """Prints a one-line hint about `root`'s environment, once per root."""
    if root in _hinted_unlocked:
        return
    _hinted_unlocked.add(root)
    print(f"nest: {why}", file=sys.stderr)


def _named(packages: list[str]) -> str:
    return f"({', '.join(packages[:3])}{', ...' if len(packages) > 3 else ''})"


def _local_packages_error(root: Path, local: list[str]) -> str:
    """
    Why a call whose packaged `uv.lock` installs `local` packages is refused
    before anything is sent (#483), and the ways out.
    """
    return (
        f"The uv.lock of {root} installs local packages ({', '.join(local)}), "
        "which the remote environment build cannot install: it gets only pyproject.toml "
        "and uv.lock. Nothing was sent. To run without the project environment, with "
        "the source alone (local packages inside the source root import from it), add "
        f'"uv.lock" to [tool.nest.source] exclude in {root / "pyproject.toml"}:\n\n'
        '    [tool.nest.source]\n    exclude = ["uv.lock"]\n\n'
        "To build the environment instead, make each workspace member among them "
        "virtual ([tool.uv] package = false in its pyproject.toml, then `uv lock`), or "
        "depend on those packages from a package index or Git rather than a local path."
    )


def _environment_files(
    project: Path | None, package: nest_source.SourcePackage | None
) -> execution_pb2.EnvironmentFiles | None:
    """
    The `pyproject.toml` and `uv.lock` that build the call's remote environment.

    With a source package they are taken from it ([`source.packaged_file`]), so
    they obey the source's exclusions, symlink and size rules and are the very
    bytes sent as source: both must be regular files at its root. A
    `pyproject.toml` without a packaged `uv.lock` sends none and prints a one-line
    hint, once per root. A lock that installs local packages (uv workspace members
    that are packages, path dependencies; see [`source.local_packages`]) cannot be
    built, so the call is refused rather than run without its environment, unless
    the deprecated `project=` is set; `virtual` members do not count (#483).
    Otherwise, the deprecated `project=` (`project`) reads
    them from that directory, as before, up to [`source.MAX_FILE_BYTES`] each, and
    warns on stderr when the source left one of them out.

    Raises:
        `OSError`: If `project`'s files cannot be read.
        [`source.SourcePackagingError`]: If one of `project`'s files is too long,
            or the packaged `uv.lock` installs local packages; nothing was sent.
    """
    if package is not None:
        pyproject_toml = nest_source.packaged_file(package, "pyproject.toml")
        uv_lock = nest_source.packaged_file(package, "uv.lock")
        if pyproject_toml is not None and uv_lock is not None:
            environment = execution_pb2.EnvironmentFiles(
                pyproject_toml=pyproject_toml, uv_lock=uv_lock
            )
            local = nest_source.local_packages(uv_lock)
            if not local:
                return environment
            if project is not None:
                # The deprecated project= keeps sending them, as before, from the snapshot.
                print(
                    f"nest: project= sends the uv.lock of {package.root} although it installs "
                    f"local packages {_named(local)}, which an environment build cannot "
                    "install. Without project=, this call is refused before it is sent "
                    'unless "uv.lock" is in [tool.nest.source] exclude.',
                    file=sys.stderr,
                )
                return environment
            raise nest_source.SourcePackagingError(_local_packages_error(package.root, local))
        elif project is None:
            if pyproject_toml is not None:
                why = (
                    "is not sent: it is excluded from the source or not a regular file"
                    if (package.root / "uv.lock").exists()
                    else "is missing"
                )
                _hint(
                    package.root,
                    f"the uv.lock of {package.root} {why}; remote calls run without the "
                    "project environment. Run `uv lock` there to use its dependencies.",
                )
            return None
    if project is None:
        return None
    if package is not None:
        # Only reached when the source left one of the two files out.
        print(
            f"nest: project= sends {project}'s pyproject.toml and uv.lock although the "
            "source leaves one out (excluded or not a regular file); remove project= to "
            "follow the source's rules.",
            file=sys.stderr,
        )
    return execution_pb2.EnvironmentFiles(
        pyproject_toml=_read_bounded(project / "pyproject.toml"),
        uv_lock=_read_bounded(project / "uv.lock"),
    )


def _read_bounded(path: Path) -> bytes:
    """
    A dependency file of the deprecated `project=`: a regular file (a symlink to
    one is followed, as before), at most [`source.MAX_FILE_BYTES`] long. It is
    opened without blocking, so a FIFO or device is refused, never waited on.

    Raises:
        `OSError`: If it cannot be read.
        [`source.SourcePackagingError`]: If it is not a regular file or is longer;
            nothing was sent.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise nest_source.SourcePackagingError(
                f"{path} is not a regular file. Nothing was sent"
            )
        data = handle.read(nest_source.MAX_FILE_BYTES + 1)
    if len(data) > nest_source.MAX_FILE_BYTES:
        raise nest_source.SourcePackagingError(
            f"{path} is over {nest_source.MAX_FILE_BYTES} bytes. Nothing was sent"
        )
    return data


def build_request(
    func: Callable,
    resources: Any,
    project: Path | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> execution_pb2.ExecuteRequest:
    """
    The `ExecuteRequest` of `func(*args, **kwargs)`: the serialized call, its
    resources, and, unless the function's `source=` is `False`, the caller's
    source project (see [`source`]) with its dependency files: the source root's
    `pyproject.toml` and `uv.lock` when the packaged source holds both as regular
    files. The deprecated `project=` (`project`) still sends its dependency files;
    it must name the discovered source root when there is one.

    Raises:
        `OSError`: If project environment files cannot be read.
        [`client.ProjectConflictError`]: If `project` is not the discovered source
            root.
        [`errors.PythonVersionMismatchError`]: If the project's `requires-python`
            excludes this interpreter's version (see [`python_version`]).
        [`source.SourcePackagingError`]: If the source project cannot be packaged,
            or its `uv.lock` installs local packages an environment build cannot install.
    """
    if project is not None:
        project = project.expanduser().resolve()
    found = discover_source(func, _source_setting.get())
    if found is None:
        logger.debug("No source project found; sending no source")
    _check_project(project, found)
    package = _source_package(found) if found is not None else None
    # Code sent by value names its file relative to the project, as the worker
    # extracts it, so a remote traceback shows that file and its lines (#327).
    payload = code_files.dumps(
        (func, args, kwargs),
        package.root if package is not None else None,
        package.python_sources if package is not None else {},
    )
    request = execution_pb2.ExecuteRequest(
        payload=payload,
        gpu=resources.gpu,
        cpu=resources.cpu,
        nodes=resources.nodes or 0,
        # Unset (empty) keeps the Platform's default time limit.
        time=getattr(resources, "time", None) or "",
        # Unset (empty) keeps the Platform's memory per node.
        memory=getattr(resources, "memory", None) or "",
        # Unset (empty) keeps the Platform's default partition.
        partition=getattr(resources, "partition", None) or "",
        # Unset (empty) keeps the worker script's job name (nest-worker).
        job_name=getattr(resources, "job_name", None) or "",
        # Unset (empty) asks for untyped GPUs, as before GPU types existed.
        gpu_type=getattr(resources, "gpu_type", None) or "",
        # The worker refuses to unpickle the call with another Python minor version.
        python_version=python_version.client_version(),
    )
    slurm = getattr(resources, "slurm", None)
    if slurm:
        # Only when set: an unset `slurm=` leaves the request byte-identical.
        for section, name, value in slurm.items():
            getattr(request.slurm, section)[name] = value
        if slurm.profile is not None:
            request.slurm.profile = slurm.profile
    # Shown in the Console and GetExecution; the Controller never unpickles to find it.
    name = function_name.describe(func)
    if name is not None:
        request.function.module, request.function.qualname = name
    environment = _environment_files(project, package)
    if environment is not None:
        python_version.check_project(environment.pyproject_toml, environment.uv_lock)
        request.environment.CopyFrom(environment)
    if package is not None:
        request.source.CopyFrom(
            execution_pb2.SourceArchive(
                archive=package.archive, digest=package.digest, python_paths=package.python_paths
            )
        )
        # The archive shares the Controller's (and gateway's) 4 MiB message limit
        # with the arguments: say so here rather than as an opaque RESOURCE_EXHAUSTED.
        if request.ByteSize() > DEFAULT_GRPC_MAX_MESSAGE_BYTES:
            raise nest_source.SourcePackagingError(
                f"The call is {request.ByteSize()} bytes with its source archive "
                f"({len(package.archive)} bytes) and pickled arguments "
                f"({len(request.payload)} bytes), over the {DEFAULT_GRPC_MAX_MESSAGE_BYTES}-byte "
                "message limit. Exclude large files from the source ([tool.nest.source] "
                "exclude), pass large data by path on the HPC filesystem, or call with "
                "@nest.remote(source=False). Nothing was sent"
            )
    return request


CAPABILITIES_TIMEOUT = 30.0
"""Most seconds a `GetCapabilities` call may take."""


def required_features(request: execution_pb2.ExecuteRequest) -> tuple[str, ...]:
    """
    The request features (see [`errors.REQUEST_FEATURES`]) a call uses: `distributed`
    for `nodes`, `walltime` for `time`, `memory` for `memory`, `source` for a
    source archive, `partition` for `partition`, the reserved `partition_auto`
    (see [`errors.RESERVED_FEATURES`]) for `partition="auto"`, `job_name` for
    `job_name`, [`gpu_types.PROTOCOL_CAPABILITY`] (`gpu_type/v1`) for `gpu_type`,
    `slurm` for structured Slurm options, and also `slurm_profile` when they select
    a Platform Slurm profile. None for a call with default values and no source.
    """
    features = []
    if request.nodes > 0:
        features.append("distributed")
    if request.time:
        features.append("walltime")
    if request.memory:
        features.append("memory")
    if request.job_name:
        features.append("job_name")
    if request.partition:
        features.append("partition_auto" if request.partition == AUTO_PARTITION else "partition")
    if request.gpu_type:
        features.append(GPU_TYPE_CAPABILITY)
    if request.HasField("source"):
        features.append("source")
    if request.HasField("slurm"):
        features.append("slurm")
        if request.slurm.profile:
            features.append("slurm_profile")
    return tuple(features)


class ControllerFeatures:
    """
    The request features one Controller connection honors, asked with
    `GetCapabilities` at most once, and only by a call that uses one: a call with
    default values makes no extra RPC.

    Args:
        address (`str`): The Controller's address, used in messages.
    """

    def __init__(self, address: str):
        self.address = address
        self._honored: frozenset[str] | None = None
        self._platform = ""
        self._unimplemented: grpc.RpcError | None = None

    def _ask(self, stub: Any, metadata: Any) -> None:
        """Calls `GetCapabilities` once; `UNIMPLEMENTED` is remembered as honoring nothing."""
        if self._honored is not None:
            return
        try:
            with rpc_context("the capability check (GetCapabilities)", CAPABILITIES_TIMEOUT):
                reply = stub.GetCapabilities(
                    execution_pb2.CapabilitiesRequest(),
                    timeout=CAPABILITIES_TIMEOUT,
                    metadata=metadata,
                )
        except grpc.RpcError as exc:
            if cast(grpc.Call, exc).code() != grpc.StatusCode.UNIMPLEMENTED:
                raise
            self._unimplemented = exc
            self._honored = frozenset()
            return
        self._honored = frozenset(reply.features)
        platform = getattr(reply, "platform", "")
        self._platform = platform if isinstance(platform, str) else ""

    def platform(self, stub: Any, *, metadata: Any) -> str:
        """
        The Platform the Controller runs calls on, as `GetCapabilities` names it
        (asked at most once); empty when it does not say.

        Raises:
            `grpc.RpcError`: If `GetCapabilities` fails other than `UNIMPLEMENTED`.
        """
        self._ask(stub, metadata)
        return self._platform

    def missing(
        self, stub: Any, features: tuple[str, ...], *, metadata: Any
    ) -> tuple[tuple[str, ...], str]:
        """
        The features among `features` the Controller does not honor, and why: it
        answered `GetCapabilities` with `UNIMPLEMENTED` (it predates them), or it
        does not list them. Empty when it honors every one. Asks `GetCapabilities`
        at most once.

        Raises:
            `grpc.RpcError`: If `GetCapabilities` fails other than `UNIMPLEMENTED`.
        """
        if not features:
            return (), ""
        self._ask(stub, metadata)
        assert self._honored is not None
        if self._unimplemented is not None:
            return tuple(features), (
                "it answered GetCapabilities with UNIMPLEMENTED, so it predates them"
            )
        missing = tuple(f for f in features if f not in self._honored)
        if missing:
            return missing, f"its GetCapabilities does not list {', '.join(missing)}"
        return (), ""

    def require(
        self, stub: Any, features: tuple[str, ...], *, metadata: Any, listed: bool = False
    ) -> None:
        """
        Returns when the Controller honors every one of `features`.

        Raises:
            [`errors.UnsupportedFeatureError`]: If it does not list one, or answers
                `GetCapabilities` with `UNIMPLEMENTED` (it predates them). Nothing
                was submitted, or nothing was listed by a listing that passes
                `listed=True`. A [`errors.DistributedUnsupportedError`] when
                `distributed` is missing.
            `grpc.RpcError`: If `GetCapabilities` fails otherwise.
        """
        if not features:
            return
        missing, reason = self.missing(stub, features, metadata=metadata)
        if not missing:
            return
        # A Controller that predates GetCapabilities honors none of them.
        named = features if self._unimplemented is not None else missing
        error = unsupported_features(self.address, named, reason, listed=listed)
        if self._unimplemented is not None:
            raise error from self._unimplemented
        raise error


def choose_partition(
    config: ClientConfig,
    request: execution_pb2.ExecuteRequest,
    explicit: str,
    user_id: object,
    features: ControllerFeatures,
    stub: Any,
    metadata: Any,
) -> PartitionChoice:
    """
    Sets `request.partition` to the partition the call runs on (see
    [`partition_selection.resolve_partition`]): the call's own `explicit` one,
    else `NEST_PARTITION`, else the saved choice for the Controller's Platform, else
    none (the Platform's default, sent as nothing, so the request is unchanged).
    Asks `GetCapabilities` (through `features`) only when a saved choice exists.
    """
    choice = resolve_partition(
        config,
        explicit or None,
        user_id,
        lambda: features.platform(stub, metadata=metadata),
    )
    request.partition = choice.partition or ""
    if choice.source in ("NEST_PARTITION", "saved"):
        logger.info(
            "Running on partition partition=%s source=%s platform=%s",
            choice.partition,
            choice.source,
            choice.platform,
        )
    return choice


def choose_gpu_type(
    config: ClientConfig,
    request: execution_pb2.ExecuteRequest,
    explicit: str,
    user_id: object,
    features: ControllerFeatures,
    stub: Any,
    metadata: Any,
) -> GpuTypeChoice:
    """
    Sets `request.gpu_type` to the GPU type the call requires (see
    [`gpu_type_selection.resolve_gpu_type_choice`]): the call's own `explicit` one,
    else `NEST_GPU_TYPE`, else the saved choice for the Controller's Platform, else
    none (untyped GPUs, sent as nothing, so the request is unchanged). Asks
    `GetCapabilities` (through `features`) only when a saved choice exists.
    """
    choice = resolve_gpu_type_choice(
        config,
        explicit or None,
        user_id,
        lambda: features.platform(stub, metadata=metadata),
    )
    request.gpu_type = choice.gpu_type or ""
    if choice.source in ("NEST_GPU_TYPE", "saved"):
        logger.info(
            "Requiring GPU type gpu_type=%s source=%s platform=%s",
            choice.gpu_type,
            choice.source,
            choice.platform,
        )
    return choice


def require_request_features(
    features: ControllerFeatures,
    stub: Any,
    request: execution_pb2.ExecuteRequest,
    choice: PartitionChoice | None,
    *,
    metadata: Any,
    gpu_choice: GpuTypeChoice | None = None,
) -> None:
    """
    [`client.ControllerFeatures.require`] for the features `request` uses, saying
    how to change a partition or GPU type the call itself did not name when it is
    one the Controller cannot honor.
    """
    try:
        features.require(stub, required_features(request), metadata=metadata)
    except UnsupportedFeatureError as exc:
        hints = []
        if choice is not None and {"partition", "partition_auto"} & set(exc.features):
            hints.append(how_to_change(choice))
        if gpu_choice is not None and GPU_TYPE_CAPABILITY in exc.features:
            hints.append(how_to_change_gpu_type(gpu_choice))
        hint = " ".join(h for h in hints if h)
        if hint:
            raise type(exc)(f"{exc} {hint}", exc.features) from exc
        raise


def _logged_execution(method):
    @wraps(method)
    def wrapper(*args, **kwargs):
        with request_context(), operation(logger, "Remote execution"):
            return method(*args, **kwargs)

    return wrapper


@_logged_execution
def execute_remote(
    func: Callable, resources: Any, project: Path | None, *args: Any, **kwargs: Any
) -> Any:
    """
    Serializes a function call and executes it through the controller.

    Reads its settings with [`config.load_client_config`]: `NEST_CONTROLLER_ADDRESS`
    (or `NEST_PROFILE=local`, [`config.DEFAULT_CONTROLLER_ADDRESS`]) when set, else the
    hosted connection profile, the default (verified TLS to
    [`config.HOSTED_GRPC_ADDRESS`]; `NEST_PROFILE=hosted` names it explicitly). The call
    has a 900-second deadline unless `NEST_RPC_TIMEOUT` sets another positive number
    of seconds. Non-loopback custom addresses require an explicit
    `NEST_CONTROLLER_TLS` setting or `NEST_CONTROLLER_TLS_CA_FILE`. A TLS failure is
    an error; the SDK never retries in plaintext, and the channel never retries.

    With the hosted profile, with `NEST_AUTH_URL` set, or when
    `NEST_CONTROLLER_ADDRESS` names a hosted Controller (see
    [`config.is_hosted_controller`]), the stored Nest session of that origin (see
    [`login.ensure_session`]) is sent as a bearer token. Any other Controller
    receives no session. The call runs in `NEST_PROJECT_ID`, or, when it is unset,
    in the Project [`project_selection.select_project`] chooses for this account
    and Controller; the Controller authorizes it on every call. A call without
    its own `partition` runs on `NEST_PARTITION` or the saved choice for the
    Controller's Platform (see [`client.choose_partition`]), and one without its
    own `gpu_type` requires `NEST_GPU_TYPE` or the saved choice for that Platform
    (see [`client.choose_gpu_type`]). When the
    Controller requires a session and none is stored, an interactive terminal
    signs in through the browser and the call is sent once more; nothing ran the
    first time. Otherwise the call is never retried. Only send trusted functions
    and accept results from trusted hosts: deserializing Python objects can
    execute code.

    Args:
        func (`Callable`): Function to serialize with cloudpickle.
        resources (`Any`): Object with `gpu` and `cpu` resource counts, and
            `nodes` (`None` or at least 1); a call with `nodes` is sent through
            `ExecuteDistributed`, any other through `Execute`.
        project (`Path | None`): The deprecated `project=` directory whose
            `pyproject.toml` and `uv.lock` are sent with the request. `None`
            takes them from the discovered source root (see
            [`client.build_request`]).
        *args (`Any`): Positional arguments for the function.
        **kwargs (`Any`): Keyword arguments for the function.

    Returns:
        `Any`: The decoded worker result.

    The caller's local source project, discovered from where `func` is defined, is
    packaged and sent with the call (see [`source`] and [`client.build_request`]).

    While the call waits, its progress (admitted, environment build, queued,
    running, finished or failed) is reported on stderr as `NEST_PROGRESS` chooses,
    from `GetExecution` polled with the call's own metadata once the Controller
    sent the execution ID (see [`progress.Progress`]). Nothing is written to
    stdout, and a failed poll never affects the call.

    Raises:
        `OSError`: If project environment files cannot be read.
        [`errors.PythonVersionMismatchError`]: If the project's `requires-python`
            excludes this client's Python minor version. Nothing was sent.
        [`source.SourcePackagingError`]: If the source project cannot be packaged
            safely, or its `uv.lock` installs local packages an environment
            build cannot install; nothing was sent.
        [`config.ConfigError`]: If a client setting is invalid. It is a `ValueError`.
        `ConnectionError`: If gRPC reports that the controller is unavailable.
        [`errors.AuthenticationRequiredError`]: If the Controller requires a Nest
            session and none was accepted.
        [`errors.RemoteAccessDeniedError`]: If the Controller's Project policy or
            Provider refused the call. A refused saved Project choice is forgotten.
        [`errors.ProjectSelectionError`]: If `NEST_PROJECT_ID` is unset and no
            Project can be chosen.
        [`errors.UnsupportedFeatureError`]: If the call sets `nodes`, `time`, `memory`
            or `job_name` or a partition (its own, `NEST_PARTITION` or the saved
            choice; `auto` always, for now) or a GPU type (likewise from any
            source), or carries source, and the Controller
            does not honor it (see
            [`client.ControllerFeatures`]); a [`errors.DistributedUnsupportedError`]
            for `nodes`. Nothing was submitted, and the call is never sent without
            that argument.
        [`login.AuthError`]: If signing in fails.
        [`errors.RpcTimeoutError`]: If the RPC deadline expires.
        [`errors.InfrastructureError`]: If the Controller reports a classified SSH or
            Slurm failure, such as [`errors.SSHTimeoutError`],
            [`errors.QueueTimeoutError`], [`errors.ExecutionTimeoutError`], or
            [`errors.SubmissionUnknownError`]. These are also `grpc.RpcError`s.
        `grpc.RpcError`: If another RPC error occurs.
        [`errors.RemoteExecutionError`]: If the result contains a remote error record.
    """
    # First, so a call that fails in any step never leaves an earlier call's ID.
    _last_execution_id.set(None)
    request = build_request(func, resources, project, args, kwargs)
    payload = request.payload
    distributed = request.nodes > 0

    config = load_client_config()
    address, timeout = config.address, config.rpc_timeout

    logger.info(
        "Calling controller address=%s profile=%s tls=%s gpu=%s cpu=%s nodes=%s time=%s "
        "memory=%s partition=%s job_name=%s payload_bytes=%s",
        address,
        config.profile,
        config.tls,
        resources.gpu,
        resources.cpu,
        resources.nodes,
        request.time or None,
        request.memory or None,
        request.partition or None,
        request.job_name or None,
        len(payload),
    )

    session = _session(config, interactive=False)
    progress = Progress(config.progress)
    choice: ProjectChoice | None = None
    execution_id: str | None = None
    # Whether the Controller said the call's Platform has no compute network (#435).
    offline = False
    # That the call's environment can't be built again (#435), shown once the call ended.
    notice: execution_pb2.RebuildNotice | None = None
    # When the Execute call itself was sent (monotonic), for a gateway's reset at
    # its deadline; None while an earlier step (Project, features) is running.
    sent_at: float | None = None

    def learn(metadata: Any) -> None:
        """
        Logs the call's execution ID once, the first time the Controller sends it, and
        warns once when it says the Platform has no compute network.
        """
        nonlocal execution_id, offline
        if not offline and nest_network.offline_in(metadata):
            offline = True
            warn_no_compute_network(address)
        if execution_id is not None:
            return
        execution_id = _execution_id_from(metadata)
        if execution_id is not None:
            _last_execution_id.set(execution_id)
            logger.info("Execution accepted execution_id=%s", execution_id)

    def attempt(stub, session) -> execution_pb2.ExecuteResponse:
        nonlocal choice, sent_at, notice
        sent_at = None
        token = session.access_token if session is not None else None
        user_id = session.user_id if session is not None else None
        # The Project is chosen before every call; the Controller authorizes it anew.
        choice = select_project(config, channel, token, user_id)
        project = choice.project_id if choice is not None else None
        if choice is not None and choice.source != "NEST_PROJECT_ID":
            logger.info("Running in Project project_id=%s source=%s", project, choice.source)
        metadata = call_metadata(config, token, project)
        # Decided on every attempt from the call's own value: nothing ran before a
        # retry, which may be the first attempt with a session (and a saved choice).
        partition = choose_partition(
            config, request, explicit_partition, user_id, features, stub, metadata
        )
        gpu_type = choose_gpu_type(
            config, request, explicit_gpu_type, user_id, features, stub, metadata
        )
        # Never send a field an older Controller would drop: check it honors them.
        require_request_features(
            features, stub, request, partition, metadata=metadata, gpu_choice=gpu_type
        )
        # A distributed call goes only through ExecuteDistributed: a Controller
        # that predates it answers UNIMPLEMENTED, where Execute would drop `nodes`.
        rpc = "ExecuteDistributed" if distributed else "Execute"
        # Invoked as unary-stream, which is the same on the wire for a unary RPC:
        # grpc's unary-unary client receives the initial metadata only together
        # with the reply, and the execution ID must reach the caller before that.
        send = channel.unary_stream(
            f"/nest.ExecutionService/{rpc}",
            request_serializer=execution_pb2.ExecuteRequest.SerializeToString,
            response_deserializer=execution_pb2.ExecuteResponse.FromString,
        )
        sent_at = time.monotonic()
        call = send(request, timeout=timeout, metadata=metadata)
        progress.start(environment=request.HasField("environment"))
        # A Controller with the Execution Registry sends the execution ID in its
        # initial metadata once it admitted the call, before it waits for the job,
        # and again in its trailing metadata; an older one only in the trailing
        # metadata, or not at all. initial_metadata() returns as soon as headers
        # arrive, or when the call ends without any.
        learn(call.initial_metadata())
        if execution_id is not None:
            # Only such a Controller (it has the registry) answers GetExecution, which
            # is polled for progress with the call's own metadata until it ends.
            ref = execution_pb2.ExecutionRef(execution_id=execution_id)
            progress.accepted(
                execution_id,
                run_url(config.auth_url, project, execution_id),
                poll=lambda: stub.GetExecution(
                    ref, timeout=POLL_TIMEOUT, metadata=poll_metadata(config, metadata, session)
                ),
            )
        # Raises the call (a grpc.RpcError) when it ends with an error status.
        responses = list(call)
        learn(call.trailing_metadata())
        notice = read_notice(call.trailing_metadata())
        if len(responses) != 1:
            error = RuntimeError(f"Nest Controller at {address} answered {rpc} without one reply")
            _attach_execution_id(error, execution_id)
            raise error
        return responses[0]

    explicit_partition = request.partition
    explicit_gpu_type = request.gpu_type
    features = ControllerFeatures(address)
    channel: Any = None

    def call() -> Any:
        nonlocal session, channel
        # Connect to Controller
        try:
            with _channel(config) as channel:
                stub = execution_pb2_grpc.ExecutionServiceStub(channel)
                try:
                    response = attempt(stub, session)
                except grpc.RpcError as exc:
                    # Refused before anything ran, so one retry after signing in is safe.
                    if not (
                        cast(grpc.Call, exc).code() == grpc.StatusCode.UNAUTHENTICATED
                        and session is None
                        and config.auth_url is not None
                        and sys.stdin.isatty()
                    ):
                        raise
                    # Signing in prompts on the terminal: no spinner meanwhile.
                    progress.close()
                    session = _session(config, interactive=True)
                    response = attempt(stub, session)

                logger.debug("Result received result_bytes=%s", len(response.result))
                # Deserialize the result or raise the remote exception
                try:
                    return _decode_remote_result(response.result)
                except (RemoteExecutionError, ResultLoadError) as exc:
                    _attach_execution_id(exc, execution_id)
                    if (
                        offline
                        and isinstance(exc, RemoteExecutionError)
                        and nest_network.is_network_error_type(exc.remote_type)
                    ):
                        exc.add_note(nest_network.network_failure_hint(exc.remote_type))
                    # The worker ran: report the phases the polls missed before how
                    # the call ended, while the channel is still open (#320).
                    progress.catch_up()
                    raise

        except grpc.RpcError as exc:
            elapsed = time.monotonic() - sent_at if sent_at is not None else None
            # Errors raised by stub calls are also `grpc.Call`s, which carry the status.
            status = cast(grpc.Call, exc).code()
            learn(cast(grpc.Call, exc).trailing_metadata())
            project = choice.project_id if choice is not None else None
            logger.error("Controller RPC failed address=%s status=%s", address, status.name)
            if distributed and status == grpc.StatusCode.UNIMPLEMENTED:
                raise unsupported_features(
                    address, ("distributed",), "it answered ExecuteDistributed with UNIMPLEMENTED"
                ) from exc
            error = _controller_error(
                exc,
                address,
                timeout,
                auth_url=config.auth_url,
                hosted=config.profile == "hosted",
                tls=config.tls,
                elapsed=elapsed,
                execution_id=execution_id,
                execution_url=run_url(config.auth_url, project, execution_id)
                if execution_id is not None
                else None,
                project_id=project,
            )
            # The Execute was sent but no ID came back: say it may have arrived.
            unconfirmed = (
                execution_id is None
                and sent_at is not None
                and failed_rpc(exc) is None
                and _may_have_arrived(cast(grpc.Call, exc))
            )
            if error is None:
                if unconfirmed:
                    mark_unconfirmed(exc)
                    exc.add_note(
                        "Nest: no execution ID was received, so the Controller may or may not "
                        f"have received this call. {check_executions_hint(project)}"
                    )
                _attach_execution_id(exc, execution_id)
                raise
            if (
                isinstance(error, RemoteAccessDeniedError)
                and choice is not None
                and choice.source != "NEST_PROJECT_ID"
            ):
                forgotten = forget_refused(
                    config, session.user_id if session is not None else None, choice
                )
                error = RemoteAccessDeniedError(
                    f"{error} The Project was {choice.project_id} ({choice.source})"
                    + (
                        "; that saved choice was forgotten, so the next call chooses again."
                        if forgotten
                        else "."
                    )
                )
            if unconfirmed:
                mark_unconfirmed(error)
            _attach_execution_id(error, execution_id)
            raise error from exc

    # Progress (on stderr, see `progress`) ends with how the call ended.
    try:
        result = call()
        progress.finished()
        return result
    except BaseException as exc:
        progress.failed(exc)
        raise
    finally:
        progress.close()
        warn_rebuild(notice, execution_id)


def _decode_remote_result(data: bytes) -> Any:
    """
    Deserializes a trusted worker result and recognizes remote error records.

    Args:
        data (`bytes`): Cloudpickle-serialized return value or error record.

    Returns:
        `Any`: The deserialized value when it is not a complete error record.

    Raises:
        [`errors.RemoteExecutionError`]: If the value has the remote error marker and
            string values for its type, message, and traceback.
        [`errors.ResultLoadError`]: If the value cannot be unpickled here, such as
            a return value that refers to a module this Python lacks (#320).
    """
    try:
        result = cloudpickle.loads(data)
    except Exception as exc:
        # Any error unpickling is local: the worker already returned this value.
        raise ResultLoadError(exc) from exc

    if (
        isinstance(result, dict)
        and result.get("__nest_remote_error_v1__") is True
        and all(isinstance(result.get(key), str) for key in ("type", "message", "traceback"))
    ):
        raise RemoteExecutionError(
            remote_type=result["type"],
            remote_message=result["message"],
            remote_traceback=result["traceback"],
        )

    return result
