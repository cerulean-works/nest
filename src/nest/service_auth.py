"""
The SDK's CI service identity (D10): calls that authenticate as a service
principal instead of a signed-in User, with no browser.

Two ways, both configured through [`config.ClientConfig`]:

- `NEST_SERVICE_TOKEN`: a `nest_svc_...` service session token the job already
  holds, such as one an earlier step exchanged and masked.
- `NEST_SERVICE_PRINCIPAL_ID` with `NEST_WORKLOAD_AUDIENCE`: the SDK requests the
  GitHub Actions job's OIDC token for that audience and exchanges it at the sign-in
  origin's `/auth/workload/token` for a service session itself.

Either token is sent only to the Controller that `NEST_AUTH_URL` (or the hosted
profile) pairs with that Nest, exactly as a User session would be. It is held in
this process's memory only: never written to a file or the credentials store,
never logged, and never refreshed. An exchanged session is reused until shortly
before it expires and then exchanged again with a fresh OIDC token.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from . import no_redirect
from ._logging import get_logger
from .config import ClientConfig
from .errors import AuthenticationRequiredError

logger = get_logger("nest.service_auth")

__all__ = ["ServiceCredential", "service_credential"]

WORKLOAD_TOKEN_PATH = "/auth/workload/token"
"""Where the Nest auth listener exchanges a workload token (B09)."""

_RENEW_MARGIN = 60.0
"""Seconds before expiry at which an exchanged session is replaced."""

_MAX_RESPONSE_BYTES = 64 * 1024

_cache: dict[tuple[str, str, str], tuple[str, float]] = {}
_lock = threading.Lock()


@dataclass(frozen=True)
class ServiceCredential:
    """
    A service session's bearer token, in memory. Shaped like a User session for
    the SDK's call path, but with no User: `user_id` is always `None`, so no
    Project preference is read or saved for it.

    Attributes:
        access_token (`str`): The bearer token; never printed.
    """

    access_token: str = field(repr=False)
    user_id: None = None


def _read_json(request: urllib.request.Request, timeout: float, what: str, setting: str) -> dict:
    """The JSON answer of `what`, whose address comes from `setting`. Follows no redirect."""
    try:
        response = no_redirect.opener().open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc
    except (OSError, ValueError) as exc:
        raise AuthenticationRequiredError(
            f"Cannot reach {what} for the CI service session: {type(exc).__name__}"
        ) from None
    with response:
        status = int(response.status or 0)
        if 300 <= status < 400:
            raise AuthenticationRequiredError(
                f"{what} answered the CI service session request with a redirect "
                f"(HTTP {status}), which is not followed. Check the address in {setting}."
            )
        raw = response.read(_MAX_RESPONSE_BYTES)
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if status != 200:
        reason = body.get("error")
        reason = reason if isinstance(reason, str) and reason.isidentifier() else None
        raise AuthenticationRequiredError(
            f"{what} refused the CI service session request (HTTP {status}"
            + (f", {reason}" if reason else "")
            + "). Check the service principal's trust policy and NEST_WORKLOAD_AUDIENCE."
        )
    return body


def _exchange(config: ClientConfig, timeout: float) -> tuple[str, float]:
    """Requests the job's OIDC token and exchanges it; returns the token and its lifetime."""
    assert config.github_oidc is not None and config.auth_url is not None
    assert config.service_principal_id is not None and config.workload_audience is not None
    url, request_token = config.github_oidc
    separator = "&" if "?" in url else "?"
    oidc_request = urllib.request.Request(
        url + separator + urllib.parse.urlencode({"audience": config.workload_audience}),
        headers={"Authorization": f"bearer {request_token}", "Accept": "application/json"},
    )
    oidc = _read_json(oidc_request, timeout, "GitHub Actions", "ACTIONS_ID_TOKEN_REQUEST_URL").get(
        "value"
    )
    if not isinstance(oidc, str) or not oidc:
        raise AuthenticationRequiredError("GitHub Actions returned no OIDC token")
    exchange_request = urllib.request.Request(
        config.auth_url + WORKLOAD_TOKEN_PATH,
        data=json.dumps(
            {"token": oidc, "service_principal_id": config.service_principal_id}
        ).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "nest-sdk",
        },
    )
    body = _read_json(exchange_request, timeout, f"Nest at {config.auth_url}", "NEST_AUTH_URL")
    token = body.get("access_token")
    lifetime = body.get("expires_in")
    if not isinstance(token, str) or not token.startswith("nest_svc_"):
        raise AuthenticationRequiredError(
            f"Nest at {config.auth_url} returned no service session token"
        )
    if not isinstance(lifetime, int | float) or isinstance(lifetime, bool) or lifetime <= 0:
        lifetime = 0.0
    return token, float(lifetime)


def service_credential(config: ClientConfig, *, timeout: float = 30.0) -> ServiceCredential | None:
    """
    The CI service credential `config` names, or `None` when it names none (the
    SDK then uses the signed-in User's session as before).

    Raises:
        [`errors.AuthenticationRequiredError`]: If GitHub or Nest refuses the
            exchange. Nothing is retried with any other identity.
    """
    if config.service_token is not None:
        return ServiceCredential(config.service_token)
    if config.service_principal_id is None:
        return None
    assert config.auth_url is not None and config.workload_audience is not None
    key = (config.auth_url, config.service_principal_id, config.workload_audience)
    with _lock:
        cached = _cache.get(key)
        if cached is not None and cached[1] - _RENEW_MARGIN > time.monotonic():
            return ServiceCredential(cached[0])
        token, lifetime = _exchange(config, timeout)
        _cache[key] = (token, time.monotonic() + lifetime)
    logger.info(
        "CI service session obtained service_principal_id=%s auth_url=%s expires_in=%g",
        config.service_principal_id,
        config.auth_url,
        lifetime,
    )
    return ServiceCredential(token)


def forget() -> None:
    """Drops every exchanged service session held in memory (for tests)."""
    with _lock:
        _cache.clear()
