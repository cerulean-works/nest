"""
The browser Management Console (G02a), served same-origin by the auth listener.

The Console is a SvelteKit app built ahead of time (`console/` at the repository root) into
`console_assets/app/`: one page and its hashed files, with no Node at run time. It holds no
secret of its own: it calls the same JSON routes as the CLI (`/auth/session*`,
`/api/projects`, `/api/invitations` and, when the server has it, `/api/admin`) with the
browser's `HttpOnly` session cookies, and every authorization decision stays on the server.
Its pages render only the actions a caller's role allows, but a refused request is always
answered by the server.

| Route | Serves |
| --- | --- |
| `GET /console` | The Console page |
| `GET /console/_app/...` | Its script, stylesheet and fonts (hashed, cached for good) |
| `GET /console/favicon.svg`, `/console/favicon.ico` | Nest's mark (tab icon, listener's pages) |
| `GET /console/cerulean-mark.png` | Cerulean's mark |
| `GET /api/connect` | Connection profiles and the caller's Project eligibility (G02c) |

Its Content Security Policy admits only the listener's own scripts, stylesheets, fonts and
JSON routes (`'self'`) plus, by their hashes, the page's two inline scripts (the theme, set
before the first paint, and SvelteKit's start) and the one fixed `style` attribute in its
templates (SvelteKit's route announcer), so no other inline script or style, no framing and
no cross-origin request; the other routes keep their own stricter policy. The sign-in, CLI
approval and invitation pages link the Console's own stylesheet ([`CONSOLE_STYLESHEET`]),
under [`PAGE_CSP`], which runs no script.

The *Connect to Project* commands are built here, on the server, from the
operator's [`config.ConsoleConnectConfig`] and this listener's own origin, every
value quoted for a POSIX shell. The browser only adds a Project ID it has checked
is a UUID; no name, label or other free text ever enters a command.

On Cerulean-hosted Nest ([`config.HOSTED_AUTH_URL`]) the sign-in step needs no
`NEST_AUTH_URL`, which is already the CLI's default. The hosted pilot profile is
offered only to a User the operator approved for it (`nest-db pilot`, see
[`db.HostedPilotStore`]), asked on every request: default deny, and a revocation
applies from the next page load. That is visibility only; the Controller
authorizes every call either way.
"""

from __future__ import annotations

import base64
import hashlib
import re
import shlex
from collections.abc import Iterable, Iterator
from importlib.resources import files
from importlib.resources.abc import Traversable
from typing import NamedTuple

from .. import config as _config
from ..config import (
    CONSOLE_LOCALES,
    CONSOLE_PATH,
    HOSTED_AUTH_URL,
    HOSTED_SESSION_ORIGINS,
    MAIN_AUTH_URL,
    MAIN_GRPC_ADDRESS,
    ConsoleConnectConfig,
    hosted_deployment,
    hosted_session_refusal,
)

__all__ = [
    "CONSOLE_ASSETS",
    "CONSOLE_CSP",
    "CONSOLE_HEADERS",
    "CONSOLE_INDEX_PATHS",
    "CONSOLE_STYLESHEET",
    "INSTALL_COMMAND",
    "LOCALE_COOKIE",
    "PAGE_CSP",
    "ConsoleAsset",
    "connect_payload",
    "connection_profiles",
    "console_asset",
    "console_locale",
    "console_page",
    "console_route",
    "install_command",
    "missing_profile",
]

CONSOLE_INDEX_PATHS = (CONSOLE_PATH, CONSOLE_PATH + "/")
"""Paths that serve the Console page."""

CONSOLE_ASSETS = {
    "cerulean-mark.png": "image/png",
    "favicon.svg": "image/svg+xml",
    "favicon.ico": "image/x-icon",
}
"""The static files under `CONSOLE_PATH/` outside the built app (the mark, which the listener's
pages and the Console's icon use), with their content types."""

_PACKAGE = files(__package__).joinpath("console_assets")
_APP = _PACKAGE.joinpath("app")

_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}


def _walk(folder: Traversable, prefix: str) -> Iterator[tuple[str, Traversable]]:
    for entry in folder.iterdir():
        if entry.is_dir():
            yield from _walk(entry, f"{prefix}{entry.name}/")
        else:
            yield f"{prefix}{entry.name}", entry


_APP_FILES = {
    name: entry
    for name, entry in _walk(_APP.joinpath("_app"), "_app/")
    if entry.name[entry.name.rfind(".") :] in _TYPES
}
"""The built app's files, by their path under `CONSOLE_PATH/`; nothing else is served."""

_INDEX = _APP.joinpath("index.html").read_text(encoding="utf-8")


def _source(text: str) -> str:
    """The CSP source that admits exactly `text` inline: `'sha256-...'`."""
    return f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'"


def _stylesheet(index: str) -> str:
    links = re.findall(r'<link href="([^"]+)" rel="stylesheet">', index)
    if len(links) != 1 or not re.fullmatch(
        r"/console/_app/immutable/assets/[\w.-]+\.css", links[0]
    ):
        raise RuntimeError(f"the built Console must link one hashed stylesheet, not {links}")
    return links[0]


CONSOLE_STYLESHEET = _stylesheet(_INDEX)
"""The Console's one stylesheet, by its hashed path: the listener's own pages link it too, so they
take the Console's tokens and components from the same build."""

_SCRIPTS = re.findall(r"<script>(.*?)</script>", _INDEX, flags=re.DOTALL)
"""The page's inline scripts: the theme, applied before the first paint, and SvelteKit's start."""

_STYLE_ATTRIBUTES = sorted(
    {
        value
        for name, entry in _APP_FILES.items()
        if name.endswith(".js")
        for value in re.findall(r'style="([^"]*)"', entry.read_text(encoding="utf-8"))
    }
)
"""The fixed `style` attributes in the app's templates: SvelteKit's visually hidden route
announcer. Styles the app sets while it runs go through the CSSOM, which the CSP allows."""

CONSOLE_CSP = (
    "default-src 'none'; script-src 'self' "
    + " ".join(_source(script) for script in _SCRIPTS)
    + "; style-src 'self'; style-src-attr 'unsafe-hashes' "
    + " ".join(_source(value) for value in _STYLE_ATTRIBUTES)
    + "; font-src 'self'; connect-src 'self'; img-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
"""The Console page's Content Security Policy: same-origin script, style, font and fetch, and
the page's own inline scripts and fixed style attributes by their hashes."""

PAGE_CSP = (
    "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
"""The Content Security Policy of the listener's own HTML pages (sign-in results, CLI
approval, invitations): the Console's stylesheet, its self-hosted fonts and the mark, and no
script at all (the invitation page adds the hash of its one script)."""


GIT_ONLY_TAGS = frozenset(f"v0.1.0a{n}" for n in range(1, 6))
"""Release tags from before Nest was published to PyPI as `cerulean-nest`. They build a
distribution named `nest`, so they install only from Git."""


def install_command(ref: str = "main") -> str:
    """The one-time install step the Console shows, pinned to `ref`: the release tag
    (`NEST_CONSOLE_INSTALL_REF`) on a Release deployment, else the commit the Controller
    was built from (`NEST_BUILD_REVISION`), else `main` (see
    [`config.ConsoleConnectConfig.install_pin`]). A release installs from PyPI
    (`cerulean-nest==<version>`); a commit, `main` and the tags in [`GIT_ONLY_TAGS`]
    install from Git. `ref` is validated by [`config.load_controller_config`] and quoted
    here anyway."""
    if ref in GIT_ONLY_TAGS:
        spec = f"nest @ git+https://github.com/cerulean-works/nest@{ref}"
    elif ref.startswith("v"):
        spec = f"cerulean-nest=={ref.removeprefix('v')}"
    else:
        spec = f"cerulean-nest @ git+https://github.com/cerulean-works/nest@{ref}"
    return shlex.join(["uv", "add", spec])


INSTALL_COMMAND = install_command()
"""The install step with the fallback ref: the development build (`@main`), shown only
when the Controller does not know the commit it was built from. A Release deployment
sets `NEST_CONSOLE_INSTALL_REF` to its tag (gate G6(d) in `docs/release-notes/`)."""

_SETUP_COMMANDS = (
    ("Sign in", "uv run nest login"),
    ("Check the sign-in", "uv run nest auth status --check"),
)

_HEADERS = {
    # A same-origin fetch POST from a `no-referrer` page carries `Origin: null`,
    # which the API's same-origin check refuses. `same-origin` still sends no
    # referrer to any other site.
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}

CONSOLE_HEADERS = {"Content-Security-Policy": CONSOLE_CSP, **_HEADERS}
"""Headers added to the Console's responses, over the listener's security headers."""

IMMUTABLE = "public, max-age=31536000, immutable"
"""The cache policy of the built app's hashed files: a change gives a file a new name."""


class ConsoleAsset(NamedTuple):
    """A static Console file."""

    content: bytes
    content_type: str
    immutable: bool
    """Named by its content's hash, so a browser may keep it for good."""


def console_page(
    *, privileged_api: bool, locale: str = "en", locales: tuple[str, ...] = ("en",)
) -> str:
    """
    The Console page.

    Args:
        privileged_api (`bool`): Whether this server serves the privileged management
            API (`/api/admin`, G03). Without it the Console shows no platform-admin
            feature at all; with it, the Console still asks the server whether the
            caller is a platform admin before showing one.
        locale (`str`): The page's language ([`console_locale`]), its `<html lang>`.
        locales (`tuple[str, ...]`): The languages offered
            ([`config.ConsoleConnectConfig.languages`]); with one, the Console shows no
            language choice.
    """
    if locale not in locales or not set(locales) <= set(CONSOLE_LOCALES):
        raise ValueError("the Console's locale must be one it offers")
    return (
        _INDEX.replace('lang="en"', f'lang="{locale}"', 1)
        .replace("{privileged_api}", _privileged(privileged_api), 1)
        .replace("{locales}", " ".join(locales), 1)
    )


LOCALE_COOKIE = "nest-locale"
"""The language chosen in the Console, kept for the page's next render: the account menu's
choice (also stored in the User's profile) or the sign-in page's."""

_LANGUAGE_RANGE = re.compile(r"([A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*|\*)(?:;q=([0-9.]{1,5}))?")

_ZH_TW = ("zh-tw", "zh-hant", "zh-hk", "zh-mo")
"""Tags Traditional Chinese is chosen for: Taiwan's and the other Traditional script ones."""


def _match(tag: str, offered: tuple[str, ...]) -> str | None:
    tag = tag.lower()
    for locale in offered:
        if tag == locale.lower() or tag.startswith(locale.lower() + "-"):
            return locale
    if "zh-TW" in offered and any(tag == t or tag.startswith(t + "-") for t in _ZH_TW):
        return "zh-TW"
    return None


def console_locale(
    offered: tuple[str, ...], *, cookie: str | None, accept_language: str | None
) -> str:
    """
    The Console page's language: the one chosen before (`cookie`), else the browser's
    first acceptable one (`Accept-Language`), else English. With English alone offered
    (`NEST_CONSOLE_LANGUAGES=en`) it is always English, whatever either says.
    """
    if len(offered) <= 1:
        return "en"
    if cookie in offered:
        return cookie
    ranges: list[tuple[float, int, str]] = []
    for index, item in enumerate((accept_language or "")[:512].split(",")[:16]):
        found = _LANGUAGE_RANGE.fullmatch(item.strip().replace(" ", ""))
        if found is None or found.group(1) == "*":
            continue
        try:
            weight = float(found.group(2)) if found.group(2) else 1.0
        except ValueError:
            continue
        if 0 < weight <= 1:
            ranges.append((-weight, index, found.group(1)))
    for _, _, tag in sorted(ranges):
        locale = _match(tag, offered)
        if locale is not None:
            return locale
    return "en"


def _privileged(available: bool) -> str:
    return "available" if available else "unavailable"


_ROUTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:/[A-Za-z0-9_-]+)*/?")


def console_route(name: str) -> str | None:
    """
    Where a Console page's address without its hash goes: `connect` under
    `CONSOLE_PATH/` is the page at `CONSOLE_PATH#/connect`. `None` for anything
    that could be a file (a dot), the built app's own `_app/`, or any character
    outside letters, digits, `-`, `_` and `/`, so the redirect only ever names a
    page of this Console; the Console says *Page not found* for one it lacks.
    """
    if not _ROUTE.fullmatch(name):
        return None
    return f"{CONSOLE_PATH}#/{name.rstrip('/')}"


def console_asset(name: str) -> ConsoleAsset | None:
    """A static Console file by its path under `CONSOLE_PATH/`, or `None` if there is none."""
    entry = _APP_FILES.get(name)
    if entry is not None:
        kind = _TYPES[entry.name[entry.name.rfind(".") :]]
        return ConsoleAsset(entry.read_bytes(), kind, name.startswith("_app/immutable/"))
    content_type = CONSOLE_ASSETS.get(name)
    if content_type is None:
        return None
    return ConsoleAsset(_PACKAGE.joinpath(name).read_bytes(), content_type, False)


def _exports(settings: Iterable[tuple[str, str]]) -> list[str]:
    return [f"export {name}={shlex.quote(value)}" for name, value in settings]


def connection_profiles(
    connect: ConsoleConnectConfig, origin: str, *, pilot_approved: bool = False
) -> list[dict[str, object]]:
    """
    The connection profiles the Console offers, private network first.

    Each profile has the `settings` a user exports (already validated by
    [`config.load_controller_config`]) and the same as shell lines in `exports`.
    The hosted profile appears only with `NEST_CONSOLE_HOSTED_PROFILE=pilot` on the
    canonical hosted sign-in origin ([`config.HOSTED_AUTH_URL`]). While it is a
    pilot it is offered only to a caller the operator approved (`pilot_approved`).
    With [`config.HOSTED_PROFILE_DEFAULT`] on (since v0.1.0a5, H09) it is the SDK's
    `default` and needs no setting at all, but it is still offered only to an
    approved caller: the H09 approval covers the trusted pilot cohort only. Others
    are answered exactly as with the default off. Visibility only: the Controller
    authorizes every call.

    Args:
        connect ([`config.ConsoleConnectConfig`]): The operator's settings.
        origin (`str`): This listener's sign-in origin.
        pilot_approved (`bool`): Whether the caller is in the approved hosted pilot
            cohort. Defaults to not (deny).
    """
    profiles: list[dict[str, object]] = []
    address = connect.controller_address
    if address is not None:
        # The SDK sends a session to a private Controller only for a named origin.
        settings = [
            ("NEST_AUTH_URL", origin),
            ("NEST_CONTROLLER_ADDRESS", address),
            ("NEST_CONTROLLER_TLS", "true" if connect.controller_tls else "false"),
        ]
        if (
            origin in HOSTED_SESSION_ORIGINS
            and hosted_session_refusal(origin, address, bool(connect.controller_tls)) is not None
        ):
            # A custom address receives the hosted session only when named twice.
            settings.append(("NEST_HOSTED_SESSION_ADDRESS", address))
        private = not connect.controller_tls
        own = hosted_deployment(origin=origin)
        gateway = (
            not private
            and own is not None
            and any(_config._same_address(address, known) for known in own.tls_addresses)
        )
        if private:
            profile_id = "private"
            label = "Private network"
            summary = (
                f"Connect to {address} over your organization's private network "
                "(for example its Tailnet). The connection is plaintext gRPC that only "
                "the private network encrypts: use it only from a device on that network."
            )
        elif gateway:
            # This deployment's own public gateway, such as Main's grpc.main name.
            profile_id = "public-gateway"
            label = "Public gateway"
            summary = (
                f"Connect to {address}, this Nest's public gateway, over verified TLS, "
                "without a private network."
            )
        else:
            profile_id = "direct-tls"
            label = "Direct (TLS)"
            summary = f"Connect to {address} over verified TLS."
        profiles.append(
            {
                "id": profile_id,
                "label": label,
                "status": "available",
                "transport": "private-network" if private else "tls",
                "summary": summary,
                "settings": [list(pair) for pair in settings],
                "exports": _exports(settings),
            }
        )
    if connect.hosted_profile == "pilot" and origin == HOSTED_AUTH_URL:
        # Read at call time: H09 activation is the one reviewed change of this flag.
        default = _config.HOSTED_PROFILE_DEFAULT
        if not pilot_approved:  # the trusted pilot cohort only, default or not (H09)
            return profiles
        settings = [] if default else [("NEST_PROFILE", "hosted")]
        profiles.append(
            {
                "id": "hosted",
                "label": "Hosted gateway",
                "status": "default" if default else "pilot",
                "transport": "tls",
                "summary": (
                    "Connect through the Cerulean-hosted public gateway over verified TLS, "
                    "without a private network. "
                    + (
                        "It is the SDK's default: no setting is needed."
                        if default
                        else "It is a pilot your operator approved you for."
                    )
                ),
                "settings": [list(pair) for pair in settings],
                "exports": _exports(settings),
            }
        )
    return profiles


def missing_profile(
    connect: ConsoleConnectConfig, origin: str, *, pilot_approved: bool | None = False
) -> dict[str, object] | None:
    """
    Why the caller is offered no connection profile, or `None` when they are offered one.

    `pilot_approved` is the caller's hosted pilot approval, or `None` when it could not
    be checked (the database did not answer): no pilot profile is offered then either.

    `reason` is one of:

    - `pilot_unavailable`: the hosted pilot is offered here, but the caller's approval
      could not be checked just now, and nothing else is set. Not a refusal: try again.
    - `pilot_not_approved`: the hosted pilot is offered here, but not to this caller
      (the operator approves Users with `nest-db pilot`), and nothing else is set.
    - `pilot_elsewhere`: `NEST_CONSOLE_HOSTED_PROFILE=pilot` is set on a sign-in origin
      other than [`config.HOSTED_AUTH_URL`], where the hosted profile never applies
      (its session is Release's), such as Main.
    - `unpublished`: the operator set no connection profile.

    `operator_settings` are the `NEST_CONSOLE_*` settings that would publish one,
    each `[name, value]` with `value` `None` where only the operator knows it. A
    value is filled in only for this deployment's own public gateway, so Main is
    never told Release's names, nor the reverse.
    """
    if connection_profiles(connect, origin, pilot_approved=pilot_approved is True):
        return None
    if connect.hosted_profile == "pilot" and origin == HOSTED_AUTH_URL:
        reason = "pilot_unavailable" if pilot_approved is None else "pilot_not_approved"
        return {"reason": reason, "operator_settings": []}
    if origin == MAIN_AUTH_URL:
        settings: list[list[str | None]] = [
            ["NEST_CONSOLE_CONTROLLER_ADDRESS", MAIN_GRPC_ADDRESS],
            ["NEST_CONSOLE_CONTROLLER_TLS", "true"],
        ]
    else:
        # Release included: its hosted profile is offered only once the operator sets
        # NEST_CONSOLE_HOSTED_PROFILE, so only a private address can be suggested.
        settings = [
            ["NEST_CONSOLE_CONTROLLER_ADDRESS", None],
            ["NEST_CONSOLE_CONTROLLER_TLS", None],
        ]
    reason = "pilot_elsewhere" if connect.hosted_profile == "pilot" else "unpublished"
    return {"reason": reason, "operator_settings": settings}


def connect_payload(
    connect: ConsoleConnectConfig,
    origin: str,
    eligibility: list[dict[str, object]] | None,
    *,
    pilot_approved: bool | None = False,
    operator: bool = False,
    compute_network: str | None = None,
) -> dict[str, object]:
    """
    The `GET /api/connect` answer: install and sign-in steps, connection profiles,
    and, when this server can evaluate it, the caller's Projects with their
    default-execution eligibility (`None` when it cannot).

    `auth_export` is the `NEST_AUTH_URL` line that names this Nest for sign-in, or
    `None` on Cerulean-hosted Nest, whose origin the CLI already defaults to.
    `pilot_approved` is the caller's hosted pilot approval, `None` when it could not
    be checked, which offers no pilot profile (see [`auth.connection_profiles`]).
    `missing_profile` says why no profile is offered
    (see [`auth.missing_profile`]), or is `None`. Its `operator_settings` are
    given only to an `operator` (an active platform admin); everyone else gets
    an empty list, as the operator's settings are not theirs to change.

    `install` names [`config.ConsoleConnectConfig.install_pin`]; `install_ref` says
    which: `tag` (the release tag), `revision` (`build_revision`, the commit this
    Controller was built from) or `main` (the build recorded no commit, so the
    development build, which can be newer than this Controller, is installed).

    `compute_network` is whether the compute nodes of this Controller's Platform
    reach the network (`full` or `none`, #435), `None` where this server cannot say.
    """
    missing = missing_profile(connect, origin, pilot_approved=pilot_approved)
    if missing is not None and not operator:
        missing = {**missing, "operator_settings": []}
    return {
        "auth_url": origin,
        "auth_export": (
            None if origin == HOSTED_AUTH_URL else _exports([("NEST_AUTH_URL", origin)])[0]
        ),
        "install": install_command(connect.install_pin),
        "install_ref": connect.install_source,
        "build_revision": connect.build_revision,
        "setup": [{"label": label, "command": command} for label, command in _SETUP_COMMANDS],
        "profiles": connection_profiles(connect, origin, pilot_approved=pilot_approved is True),
        "missing_profile": missing,
        "eligibility": {
            "evaluated": eligibility is not None,
            "projects": eligibility or [],
        },
        "compute_network": compute_network,
    }
