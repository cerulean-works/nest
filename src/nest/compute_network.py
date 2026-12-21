"""
Whether a Platform's compute nodes reach the network (#435).

An operator declares it per Platform with `NEST_PLATFORM_<ID>_COMPUTE_NETWORK`:
`full` (the default: compute nodes reach the Internet, as Nest has always assumed)
or `none` (they reach nothing outside the cluster, which is usually deliberate site
policy). The Controller records it with the Platform, and Nest tells users before
and during a run on a `none` Platform: the Console's Connect page and run page, a
one-time SDK warning, and a hint on a failure that a missing network explains.

Every classification here reads only data Nest recorded itself: the Platform's
setting, an attempt's `error_kind`, the exception type the worker's outcome record
names (see [`outcome`]) and the exit status Slurm accounting reports for an
environment build. None of it is read from log text a user's code can write.

This module needs only the standard library, so the SDK and the Controller share it.
"""

from __future__ import annotations

import re
from typing import Any

COMPUTE_NETWORK_MODES = ("full", "none")
"""Values of `NEST_PLATFORM_<ID>_COMPUTE_NETWORK`."""

DEFAULT_COMPUTE_NETWORK = "full"
"""What a Platform that sets nothing declares: compute nodes reach the network."""

NO_NETWORK = "none"

COMPUTE_NETWORK_METADATA = "nest-compute-network"
"""gRPC metadata a Controller sends with an admitted call's execution ID when the
call's Platform declares `none`. A Controller sends nothing for `full`, and an older
one never sends it."""

DOCS_URL = "https://docs.cerulean.works/nest/main/guide/offline-compute"
"""The user guide page on running where compute nodes have no network."""

NOTICE = "Compute nodes on this Platform have no internet access."
"""What the Console and the SDK say about a `none` Platform."""

ENV_BUILD_OFFLINE_EXIT = (5, 0)
"""The `ExitCode` of an environment build whose `uv sync` failed with the network
disabled: `scripts/environment-smoke.sbatch` exits 5 itself after `uv sync` fails
with `UV_OFFLINE=1` on a `none` Platform, and turns any other exit 5 (a dependency's
code, uv's own status) into 1, so no output of the build makes this status. It says
the offline sync failed, not why: a missing package is one cause among others."""

OFFLINE_BUILD_REASON = " (compute network: none)"
"""Ends the message of an environment build failure the Controller attributed to the
Platform's missing compute network, and so its recorded failure reason and error
message. Written only by [`backends.slurm.SlurmBackend`] from Slurm's exit code on a
`none` Platform, never read from the build log."""

OFFLINE_BUILD_MESSAGE = (
    "The environment build failed with the network disabled (a package missing from the "
    "deployment's uv cache is the usual cause, not the only one; the build log has uv's "
    f"error): this Platform's compute nodes have no network; see {DOCS_URL}"
)
"""The error of a build whose offline `uv sync` failed on a `none` Platform."""

REMOTE_APPLICATION_ERROR = "remote_application_error"
"""The `error_kind` of an attempt whose function raised (as [`admission`] records it)."""

_RAISED = re.compile(r"The remote function raised ([A-Za-z_][\w.<>-]{0,255}); ", re.ASCII)
"""The Controller's own message for an attempt whose function raised: the type comes
from the worker's outcome record, validated by [`outcome`]."""

NETWORK_ERROR_TYPES = frozenset(
    {
        # The standard library.
        "builtins.ConnectionError",
        "builtins.ConnectionRefusedError",
        "builtins.ConnectionResetError",
        "builtins.ConnectionAbortedError",
        "socket.gaierror",
        "socket.timeout",
        "urllib.error.URLError",
        "http.client.RemoteDisconnected",
        "ssl.SSLError",
        # requests and urllib3.
        "requests.exceptions.ConnectionError",
        "requests.exceptions.ConnectTimeout",
        "requests.exceptions.ProxyError",
        "requests.exceptions.SSLError",
        "urllib3.exceptions.NewConnectionError",
        "urllib3.exceptions.MaxRetryError",
        "urllib3.exceptions.ConnectTimeoutError",
        "urllib3.exceptions.NameResolutionError",
        # httpx, httpcore and aiohttp.
        "httpx.ConnectError",
        "httpx.ConnectTimeout",
        "httpcore.ConnectError",
        "httpcore.ConnectTimeout",
        "aiohttp.client_exceptions.ClientConnectorError",
        # Libraries that download models, datasets or report to a tracker.
        "huggingface_hub.errors.LocalEntryNotFoundError",
        "huggingface_hub.utils._errors.LocalEntryNotFoundError",
        "wandb.errors.errors.CommError",
        "wandb.errors.CommError",
    }
)
"""Exception types, as the outcome record names them (`module.qualname`), that a call
raises when it cannot reach the network."""


def check_compute_network(value: str) -> str:
    """
    `value` if it is one of [`compute_network.COMPUTE_NETWORK_MODES`].

    Raises:
        `ValueError`: Otherwise.
    """
    if value not in COMPUTE_NETWORK_MODES:
        raise ValueError(
            f"compute_network must be one of {', '.join(COMPUTE_NETWORK_MODES)}, got {value!r}"
        )
    return value


def is_network_error_type(error_type: str | None) -> bool:
    """Whether an exception type (`module.qualname`) is one a missing network raises."""
    return bool(error_type) and error_type in NETWORK_ERROR_TYPES


def raised_type(error_kind: str | None, error_message: str | None) -> str | None:
    """
    The exception type of an attempt whose function raised, from what the Controller
    recorded: `error_kind` `remote_application_error` and its own message, whose type
    the worker's outcome record named. `None` for any other failure.
    """
    if error_kind != REMOTE_APPLICATION_ERROR or not error_message:
        return None
    match = _RAISED.match(error_message)
    return match.group(1) if match else None


def network_failure_hint(error_type: str | None) -> str:
    """What a user is told when a call on a `none` Platform raised `error_type`."""
    return (
        f"The function raised {error_type}, a network error, and compute nodes on this "
        "Platform have no internet access. Pre-stage data and model weights on shared "
        "storage, use offline modes (such as HF_HUB_OFFLINE=1), and sync results "
        f"afterwards; see {DOCS_URL}"
    )


def failure_hint(
    compute_network: str | None, error_kind: str | None, error_message: str | None
) -> str | None:
    """
    The hint for a failed attempt on a Platform declaring `compute_network`: why it
    failed when the Platform has no network and the attempt's recorded failure is a
    network error ([`compute_network.network_failure_hint`]) or an environment build
    whose offline `uv sync` failed ([`compute_network.OFFLINE_BUILD_MESSAGE`]); `None`
    otherwise. It follows the Platform's current setting, not the one a past attempt
    ran under: after an operator changes it, older runs are labelled by the new one.
    """
    if compute_network != NO_NETWORK:
        return None
    if offline_build_failure(error_message):
        return OFFLINE_BUILD_MESSAGE
    error_type = raised_type(error_kind, error_message)
    return network_failure_hint(error_type) if is_network_error_type(error_type) else None


def offline_build_failure(reason: str | None) -> bool:
    """
    Whether an environment build's failure reason (or the attempt's error message) is
    one the Controller attributed to the Platform's missing compute network
    ([`compute_network.OFFLINE_BUILD_REASON`]).
    """
    return bool(reason) and reason.endswith(OFFLINE_BUILD_REASON)


class NoComputeNetworkWarning(UserWarning):
    """A call runs on a Platform whose compute nodes have no internet access."""


SDK_WARNING = (
    f"{NOTICE} Code that downloads at run time (model weights, datasets, pip install, "
    "an online experiment tracker) fails there. Pre-stage data on shared storage, use "
    f"offline modes such as HF_HUB_OFFLINE=1, and sync results afterwards; see {DOCS_URL}"
)
"""The SDK's warning, given once per Controller in a process."""


def offline_in(metadata: Any) -> bool:
    """Whether gRPC metadata says the call's Platform has no compute network."""
    try:
        return any(
            key == COMPUTE_NETWORK_METADATA and value == NO_NETWORK for key, value in metadata or ()
        )
    except TypeError, ValueError:
        return False
