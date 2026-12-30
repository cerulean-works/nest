"""
Environment-variable configuration contract for the Controller, client, and workers.

Every Nest entry point reads its settings through this module. Native processes and
Docker Compose deployments use the same variable names; no project checkout, config
file, or `.env` file is required.

HPC Platforms: the Controller bootstraps one [`config.PlatformProfile`] per HPC
Platform listed in `NEST_PLATFORMS`, from `NEST_PLATFORM_<ID>_*` settings. The
Platform ID is the immutable identity that namespaces Slurm accounts and job records;
the operator label, approved login nodes, and Slurm defaults are separate fields of
the profile. The older `NEST_PROVIDERS` / `NEST_PROVIDER_<ID>_*` (Compute Provider)
and single-cluster `NEST_SLURM_*` forms remain supported and define the same
profiles; `NEST_PROVIDERS` is deprecated. Loaders validate the whole environment at once and
raise one [`config.ConfigError`] that lists every problem by variable name. Secret
values never appear in error messages, `repr()`, or [`config.ControllerConfig.summary`].

SSH modes:

- **Mode A, trusted operator SSH**: `ssh <host>` resolves through the Controller
  user's own SSH configuration, so aliases, `ProxyCommand`, and the optional
  Tailscale sidecar work. Legacy `NEST_SLURM_*` settings create a Mode A profile.
- **Mode B, managed SSH**: the Controller builds the whole SSH command line from
  environment variables (`-F none`, `StrictHostKeyChecking=yes`, an explicit
  `known_hosts` and key) and connects only to the profile's approved login nodes.
  Mode B reads no SSH configuration file and no `NEST_TAILSCALE_*` setting.

Email delivery is opt-in too: with `NEST_EMAIL_ENABLED=true` the Controller sends
queued messages (such as Project invitations) from a persistent outbox over SMTP
with verified TLS (see [`mail`]). Without it no SMTP setting is read or validated,
and nothing else in Nest depends on mail.

Google sign-in is opt-in as well: setting `NEST_GOOGLE_CLIENT_ID` enables the OAuth
authorization code flow with PKCE and OIDC ID-token verification (see [`auth`]), served
on a small HTTP listener at `NEST_AUTH_HTTP_BIND`. Without it no `NEST_GOOGLE_*` setting
is read.

With a database, the gRPC execution service authenticates every call by its Nest CLI
session and authorizes it with the same Project policy as the Projects API
(`NEST_CONTROLLER_AUTH=session`, see [`authz.ExecutionAccess`]). Session tokens are
sent only over TLS, unless `NEST_CONTROLLER_ALLOW_PLAINTEXT=true` approves an
already-encrypted network such as a Tailnet.

Persistence is opt-in: with `NEST_DATABASE_URL` set, the Controller stores Platform
Profiles and job records in an externally managed PostgreSQL database (see
[`db.Database`]). Without it the Controller is stateless, unless
`NEST_DATABASE_REQUIRED=true` makes the database mandatory.
"""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import re
import stat
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from email.headerregistry import Address
from email.utils import parseaddr
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from types import MappingProxyType
from typing import Any
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit, urlunsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import interconnect
from ._logging import LOG_LEVELS, MASKED_LENGTH, parse_log_level, register_secret
from .compute_network import COMPUTE_NETWORK_MODES, DEFAULT_COMPUTE_NETWORK, NO_NETWORK
from .gpu_types import PlatformCapabilities, parse_gpu_type, parse_inventory
from .runtime_files import (
    RuntimeFileError,
    check_ssh_config,
    normalize_content,
    private_directory,
    write_private_file,
)
from .slurm_options import DEFAULT_PROFILES as DEFAULT_SLURM_PROFILES
from .slurm_options import NodeSize, SlurmProfiles
from .slurm_options import parse_profiles as parse_slurm_profiles

DEFAULT_CONTROLLER_BIND = "127.0.0.1:50051"
"""Listener address used when `NEST_CONTROLLER_BIND` is unset."""

DEFAULT_CONTROLLER_ADDRESS = "127.0.0.1:50051"
"""Client address used when `NEST_CONTROLLER_ADDRESS` is unset."""

HOSTED_AUTH_URL = "https://nest.cerulean.works"
"""Canonical Web Console and sign-in origin of Cerulean-hosted Nest, served by the
Release deployment. `nest login` uses it when neither `--url` nor `NEST_AUTH_URL`
names another Nest. Its session goes only to Release's own Controllers (see
[`config.HOSTED_DEPLOYMENTS`]): the public gateway (the hosted profile), Release's
Tailnet name when `NEST_AUTH_URL` names this origin, or an unlisted address also
named in `NEST_HOSTED_SESSION_ADDRESS` over TLS."""

MAIN_AUTH_URL = "https://main.nest.cerulean.works"
"""Sign-in origin of the Main (development and staging) deployment, its own name
(#118). Main has its own database, so its sessions are not Release's."""

LEGACY_HOSTED_AUTH_URLS = ("https://auth.nest.cerulean.works",)
"""Retired sign-in origins of Cerulean-hosted Nest. `auth.nest.cerulean.works` was
the Main deployment's origin, with Main's database, until the maintainer retired it
(#152). A session stored for it is still Main's and stays bound to Main's
Controllers. It is never moved to [`config.HOSTED_AUTH_URL`] (a fresh Release
database), and the hosted profile refuses it: sign in again at
[`config.HOSTED_AUTH_URL`], or at [`config.MAIN_AUTH_URL`] for Main."""

RELEASE_TAILNET_ADDRESS = "nest-controller-release.tail8e5ba1.ts.net:50051"
"""Release's private Tailnet name (MagicDNS), for internal and operator access."""

MAIN_TAILNET_ADDRESS = "nest-controller.tail8e5ba1.ts.net:50051"
"""Main's private Tailnet name (MagicDNS): the `nest-controller` node Main kept (#118)."""

MAIN_GRPC_ADDRESS = "grpc.main.nest.cerulean.works:443"
"""Main's public gRPC gateway (#118), verified TLS only."""


@dataclass(frozen=True)
class HostedDeployment:
    """
    One Cerulean-hosted deployment, with its own database, and the exact
    Controllers its sessions may reach.

    Attributes:
        name (`str`): `Release` or `Main`.
        origins (`tuple[str, ...]`): Sign-in origins issuing its sessions.
        private_addresses (`tuple[str, ...]`): Its Tailnet names. They receive its
            session also in plaintext, which only the access-controlled Tailnet
            encrypts.
        tls_addresses (`tuple[str, ...]`): Its public gateways, verified TLS only.
    """

    name: str
    origins: tuple[str, ...]
    private_addresses: tuple[str, ...] = ()
    tls_addresses: tuple[str, ...] = ()

    def owns(self, address: str) -> bool:
        """Whether `address` is one of this deployment's Controllers."""
        return any(
            _same_address(address, known)
            for known in (*self.private_addresses, *self.tls_addresses)
        )


HOSTED_DEPLOYMENTS = (
    HostedDeployment(
        "Release",
        (HOSTED_AUTH_URL,),
        (RELEASE_TAILNET_ADDRESS,),
        ("grpc.nest.cerulean.works:443",),
    ),
    HostedDeployment(
        "Main",
        # The retired origin stays listed so its stored sessions reach only Main (#152).
        (*LEGACY_HOSTED_AUTH_URLS, MAIN_AUTH_URL),
        (MAIN_TAILNET_ADDRESS,),
        (MAIN_GRPC_ADDRESS,),
    ),
)
"""The Cerulean-hosted deployments (#118), each with its own database, so a session
from one is never sent to the other's Controllers (review of #122)."""

HOSTED_SESSION_ORIGINS = tuple(o for d in HOSTED_DEPLOYMENTS for o in d.origins)
"""Sign-in origins whose sessions are hosted Nest credentials, bound to their own
deployment's Controllers only (see [`config.load_client_config`])."""

HOSTED_CONTROLLER_ADDRESS = "nest.cerulean.works:50051"
"""Retired gRPC address of the Cerulean-hosted Controller. `nest.cerulean.works` is
now the hosted Web Console origin, a public name, so plaintext gRPC to it could
leave the private network: the SDK refuses this address instead of sending it a
session. Use the hosted profile, or a deployment's Tailnet name."""

HOSTED_CONTROLLER_ALIASES = tuple(a for d in HOSTED_DEPLOYMENTS for a in d.private_addresses)
"""Every hosted deployment's private Tailnet names. Each receives only its own
deployment's sessions (see [`config.HOSTED_DEPLOYMENTS`])."""


def hosted_deployment(*, origin: str | None = None, address: str | None = None):
    """The [`config.HostedDeployment`] issuing sessions at `origin`, or owning the
    Controller at `address`, or `None`."""
    for deployment in HOSTED_DEPLOYMENTS:
        if origin is not None and origin in deployment.origins:
            return deployment
        if address is not None and deployment.owns(address):
            return deployment
    return None


def hosted_session_refusal(origin: str, address: str, tls: bool) -> str | None:
    """
    Why the session of the hosted `origin` may not go to `address`, or `None` when it
    may without naming the address again: one of its deployment's Tailnet names, or
    over TLS one of its gateways. Otherwise `plaintext` (its gateway without TLS),
    `cross` (another deployment's Controller, never) or `unbound` (any other address,
    which `NEST_HOSTED_SESSION_ADDRESS` may name over TLS).
    """
    own = hosted_deployment(origin=origin)
    if own is not None:
        if any(_same_address(address, known) for known in own.private_addresses):
            return None
        if any(_same_address(address, known) for known in own.tls_addresses):
            return None if tls else "plaintext"
    owner = hosted_deployment(address=address)
    if owner is not None and owner is not own:
        return "cross"
    return "unbound"


HOSTED_GRPC_ADDRESS = "grpc.nest.cerulean.works:443"
"""Public gRPC address of Cerulean-hosted Nest (H08): the Envoy gateway, reached over
verified TLS with the system's public roots. The SDK uses it under the hosted
connection profile (see [`config.HostedProfile`]), which is the default when nothing
names a Controller ([`config.HOSTED_PROFILE_DEFAULT`])."""

HOSTED_PROFILE_DEFAULT = True
"""Whether the hosted connection profile applies when nothing names a Controller.

`True` since v0.1.0a5 (H09, approved for the trusted Early Access pilot in #90): with
no `NEST_PROFILE`, `NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS` or
`NEST_CONTROLLER_TLS_CA_FILE`, the SDK connects to [`config.HOSTED_GRPC_ADDRESS`]
over verified TLS with the session of [`config.HOSTED_AUTH_URL`]. `NEST_PROFILE=local`
or an explicit `NEST_CONTROLLER_ADDRESS` selects the local or a private Controller
instead. Earlier SDKs keep the local default and need `NEST_PROFILE=hosted`. Rolling
the switch back is setting it to `False`."""

CONNECTION_PROFILES = ("hosted", "local")
"""`NEST_PROFILE` values: `hosted` (Cerulean-hosted Nest over its public gateway) or
`local` (the local Controller, or the one `NEST_CONTROLLER_ADDRESS` names). Either
name, or a profile of the client configuration file ([`config.apply_client_profile`])."""

CLIENT_PROFILE_KEYS = MappingProxyType(
    {
        "controller_address": "NEST_CONTROLLER_ADDRESS",
        "controller_tls": "NEST_CONTROLLER_TLS",
        "controller_tls_ca_file": "NEST_CONTROLLER_TLS_CA_FILE",
        "auth_url": "NEST_AUTH_URL",
        "project_id": "NEST_PROJECT_ID",
        "rpc_timeout": "NEST_RPC_TIMEOUT",
        "partition": "NEST_PARTITION",
        "gpu_type": "NEST_GPU_TYPE",
        "progress": "NEST_PROGRESS",
    }
)
"""The keys a profile of `~/.config/nest/config.toml` may set, each the setting it
replaces. Secrets such as `NEST_SERVICE_TOKEN` stay in the environment."""

_ENDPOINT_PROFILE_KEYS = (
    "controller_address",
    "controller_tls",
    "controller_tls_ca_file",
    "auth_url",
)
_PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")

PROGRESS_MODES = ("auto", "plain", "off")
"""`NEST_PROGRESS` values: how a blocking remote call reports its progress on
stderr (see [`progress`]). `auto` (the default) draws one updating line on a
terminal and prints plain lines elsewhere, `plain` always prints plain lines, and
`off` prints nothing."""


DEFAULT_HOSTED_KEEPALIVE = 30.0
"""Seconds between HTTP/2 keepalive PINGs on a connection through a Cerulean-hosted
public gateway (H06 contract: 30 to 60 seconds; the Controller accepts one every 20
seconds)."""

MIN_KEEPALIVE = 20.0
MAX_KEEPALIVE = 300.0

DEFAULT_KEEPALIVE_TIMEOUT = 10.0
"""Seconds the SDK waits for the answer to a keepalive PING before it closes the
connection, failing the calls on it with `UNAVAILABLE`; the next call reconnects."""

MIN_KEEPALIVE_TIMEOUT = 5.0
MAX_KEEPALIVE_TIMEOUT = 60.0


@dataclass(frozen=True)
class HostedProfile:
    """
    The first-party hosted connection profile (E08). Fixed in code: no environment
    variable changes where it connects, which roots it trusts, or which sign-in
    origin's session it sends, so a hosted session can only reach the hosted
    Controller over verified TLS.

    Attributes:
        address (`str`): The public gateway, [`config.HOSTED_GRPC_ADDRESS`].
        auth_url (`str`): The only sign-in origin whose session it sends,
            [`config.HOSTED_AUTH_URL`].
        keepalive (`float`): Default keepalive PING interval, in seconds.
        root_certificates (`bytes | None`): PEM roots; `None` uses the system's
            public roots. Only tests replace it, never configuration.
    """

    address: str = HOSTED_GRPC_ADDRESS
    auth_url: str = HOSTED_AUTH_URL
    keepalive: float = DEFAULT_HOSTED_KEEPALIVE
    root_certificates: bytes | None = field(default=None, repr=False)


HOSTED_PROFILE = HostedProfile()
"""The hosted connection profile [`config.load_client_config`] applies."""

AUTH_URL_SOURCES = ("--url", "NEST_AUTH_URL", "hosted default", "hosted profile")
"""Where [`config.resolve_auth_url`] found the sign-in origin, highest precedence first;
`hosted profile` is the SDK's hosted connection profile."""

CLIENT_PROFILE_SOURCES = ("hosted", "local", "custom")
"""[`config.ClientConfig.profile`]: the hosted profile, the default local
Controller, or a Controller named by `NEST_CONTROLLER_ADDRESS`."""

DEFAULT_RPC_TIMEOUT = 900.0
DEFAULT_SSH_TIMEOUT = 60.0
DEFAULT_RESULT_TIMEOUT = 600.0
DEFAULT_ENVIRONMENT_TIMEOUT = 1800.0
DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_PENDING_BLOCKED_TIMEOUT = 120.0
DEFAULT_PARTITION = "h200_256gpu"
ENVIRONMENT_BUILD_TIME = "00:10:00"
"""Time limit of the environment build: `scripts/environment-smoke.sbatch`'s own
`#SBATCH --time`, which the Controller never overrides."""
DEFAULT_TIME = "00:05:00"
LEGACY_PROVIDER_ID = "default"
"""Platform Profile created from the `NEST_SLURM_*` settings."""
LEGACY_PLATFORM_ID = LEGACY_PROVIDER_ID

SHAPE_FIELDS = (
    "CPUS_PER_NODE",
    "MEMORY_PER_GPU",
    "MEMORY_PER_CPU",
    "CPU_PARTITION",
    "CPU_ONLY_ON_GPU_PARTITION",
    "DISTRIBUTED_CPUS",
    "MAX_GPUS",
    "MAX_NODES",
    "ENV_BUILD_GPUS",
    "ENV_BUILD_CPUS",
    "ENV_BUILD_PARTITION",
    "ENV_LINK_MODE",
    "ENV_BUILD_APPTAINER",
    "ENV_BUILD_EXCLUDE",
    "ENV_BUILD_CONSTRAINT",
    "WORKER_EXCLUDE",
)
"""Suffixes of a Platform's optional site values for job shapes; see `PlatformProfile`."""

PLATFORM_FIELDS = (
    "SSH_MODE",
    "LOGIN_NODES",
    "SSH_USER",
    "ACCOUNT",
    "PARTITION",
    "TIME",
    "WORKDIR",
    "OPERATOR",
    "NAME",
    "COMPUTE_NETWORK",
    "CONTAINER_EXECUTABLE",
    "GPU",
    "PARTITIONS",
    "GPU_TYPES",
    "GPU_TYPES_FILE",
    "SLURM_PROFILES",
    "SLURM_PROFILES_FILE",
    *SHAPE_FIELDS,
)
"""Suffixes of the `NEST_PLATFORM_<ID>_*` settings that define one HPC Platform. A
listed partition's own `PARTITION_<KEY>_*` settings (see
[`config.PARTITION_SHAPE_SETTINGS`]) are checked with `PARTITIONS`."""

WHEEL_STORE_SUFFIX = "WHEEL_STORE"
"""Platform setting suffix of the planned wheel store, refused in this release (#435)."""

PLATFORM_GPU_MODES = ("available", "none")
"""Values of `<prefix>GPU`: `available` (the default) when the Platform's nodes have
GPUs, `none` for a CPU-only Platform (a Slurm cluster with no GPUs at all)."""
DEFAULT_PLATFORM_GPU = "available"
NO_PLATFORM_GPU = "none"

EXECUTORS = ("local", "slurm")
SSH_MODES = ("A", "B")

DATABASE_SCHEMES = ("postgresql", "postgres")
DATABASE_SSLMODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
DEFAULT_DATABASE_POOL_MIN_SIZE = 1
DEFAULT_DATABASE_POOL_MAX_SIZE = 10
DEFAULT_DATABASE_CONNECT_TIMEOUT = 10.0
DEFAULT_DATABASE_POOL_TIMEOUT = 30.0

DATABASE_SETTINGS = (
    "NEST_DATABASE_URL",
    "NEST_DATABASE_REQUIRED",
    "NEST_DATABASE_TLS_REQUIRED",
    "NEST_DATABASE_PASSWORD",
    "NEST_DATABASE_PASSWORD_FILE",
    "NEST_DATABASE_SSLMODE",
    "NEST_DATABASE_SSLROOTCERT",
    "NEST_DATABASE_SSLROOTCERT_DATA",
    "NEST_DATABASE_SSLCERT",
    "NEST_DATABASE_SSLCERT_DATA",
    "NEST_DATABASE_SSLKEY",
    "NEST_DATABASE_SSLKEY_DATA",
    "NEST_DATABASE_INTERNAL_CA_FILE",
    "NEST_DATABASE_POOL_MIN_SIZE",
    "NEST_DATABASE_POOL_MAX_SIZE",
    "NEST_DATABASE_CONNECT_TIMEOUT",
    "NEST_DATABASE_POOL_TIMEOUT",
)
"""Controller database settings, all read by [`config.load_database_config`]."""

LIBPQ_TLS_ENVIRONMENT = (
    "PGSSLMODE",
    "PGREQUIRESSL",
    "PGSSLROOTCERT",
    "PGSSLNEGOTIATION",
    "PGGSSENCMODE",
)
"""libpq's own TLS variables. With `NEST_DATABASE_TLS_REQUIRED=true` they must be
unset, so the `NEST_DATABASE_*` settings are the only source of the TLS policy."""

EMAIL_PROVIDERS = ("smtp",)
SMTP_TLS_MODES = ("starttls", "implicit")
DEFAULT_SMTP_STARTTLS_PORT = 587
DEFAULT_SMTP_IMPLICIT_TLS_PORT = 465
DEFAULT_SMTP_TIMEOUT = 30.0
DEFAULT_EMAIL_MAX_ATTEMPTS = 5
DEFAULT_EMAIL_RETRY_DELAY = 60.0
DEFAULT_EMAIL_RETRY_MAX_DELAY = 3600.0
DEFAULT_EMAIL_POLL_INTERVAL = 15.0
DEFAULT_EMAIL_TIMEZONE = "UTC"

EMAIL_SETTINGS = (
    "NEST_EMAIL_ENABLED",
    "NEST_EMAIL_PROVIDER",
    "NEST_EMAIL_FROM",
    "NEST_EMAIL_MAX_ATTEMPTS",
    "NEST_EMAIL_RETRY_DELAY",
    "NEST_EMAIL_RETRY_MAX_DELAY",
    "NEST_EMAIL_POLL_INTERVAL",
    "NEST_EMAIL_TIMEZONE",
    "NEST_SMTP_HOST",
    "NEST_SMTP_PORT",
    "NEST_SMTP_STARTTLS",
    "NEST_SMTP_IMPLICIT_TLS",
    "NEST_SMTP_USERNAME",
    "NEST_SMTP_PASSWORD",
    "NEST_SMTP_PASSWORD_FILE",
    "NEST_SMTP_CA",
    "NEST_SMTP_CA_FILE",
    "NEST_SMTP_TIMEOUT",
)
"""Email delivery settings, read by [`config.load_controller_config`] only when
`NEST_EMAIL_ENABLED=true`."""

DEFAULT_AUTH_HTTP_BIND = "127.0.0.1:8080"

DEFAULT_ACCESS_TOKEN_TTL = 900.0
"""Seconds a browser access token is accepted: 15 minutes."""

DEFAULT_REFRESH_TTL = 2_592_000.0
"""Seconds a refresh session stays usable without being refreshed: 30 days, or the
session lifetime when that is set shorter."""

DEFAULT_SESSION_MAX_LIFETIME = 2_592_000.0
"""Seconds from sign-in after which a session family ends, however often it is
refreshed: 30 days."""

MAX_SESSION_LIFETIME = 7_776_000.0
"""Longest accepted `NEST_AUTH_SESSION_MAX_LIFETIME`: 90 days."""

AUTH_SESSION_PATHS = ("/auth/session", "/auth/session/refresh", "/auth/session/logout")
"""Browser session routes served by the auth listener."""

AUTH_CLI_PREFIX = "/auth/cli/"
"""Prefix of the CLI sign-in and CLI session routes served by the auth listener."""

PROJECTS_API_PATH = "/api/projects"
"""Root of the Projects API served by the auth listener."""

INVITATIONS_API_PATH = "/api/invitations"
"""Root of the signed-in User's own invitations API served by the auth listener."""

PLATFORMS_API_PATH = "/api/platforms"
"""Root of the HPC Platform discovery API served by the auth listener."""

ORGANIZATIONS_API_PATH = "/api/organizations"
"""Root of the Organizations API served by the auth listener."""

USAGE_API_PATH = "/api/usage"
"""The signed-in User's own GPU-hours (#456), served by the auth listener."""

ACCOUNT_API_PATH = "/api/account"
"""Root of the signed-in User's own account API, such as their personal API tokens
(#457), served by the auth listener."""

ACCOUNT_LOCALE_PATH = ACCOUNT_API_PATH + "/locale"
"""The signed-in User's own Console language (#466): `GET`, and `POST {"locale": ...}`."""

API_V1_PATH = "/api/v1"
"""Root of the versioned integrator API, called with a personal API token (#457)."""

USAGE_V1_API_PATH = API_V1_PATH + "/usage"
"""The Usage API (#457): GPU-hours for internal services, read with a personal API
token as a Bearer token."""

ADMIN_API_PATH = "/api/admin"
"""Root of the privileged management API (platform administrators only) served by
the auth listener."""

INVITATION_PAGE_PATH = "/invitations/accept"
"""Browser page where a signed-in User reviews and accepts an invitation link."""

CONSOLE_PATH = "/console"
"""Root of the browser Management Console served by the auth listener."""

CONNECT_API_PATH = "/api/connect"
"""The Console's *Connect to Project* answer (G02c): the operator's connection
profiles and the caller's Projects with their compute eligibility."""

CONSOLE_HOSTED_PROFILES = ("off", "pilot")
"""`NEST_CONSOLE_HOSTED_PROFILE` values: whether the Console offers the hosted
connection profile (`NEST_PROFILE=hosted`), and only as a pilot until H09."""

CONSOLE_SETTINGS = (
    "NEST_CONSOLE_CONTROLLER_ADDRESS",
    "NEST_CONSOLE_CONTROLLER_TLS",
    "NEST_CONSOLE_HOSTED_PROFILE",
    "NEST_CONSOLE_INSTALL_REF",
    "NEST_CONSOLE_LANGUAGES",
)
"""Settings of the Console's connection profiles and languages; see
[`config.ConsoleConnectConfig`]."""

CONSOLE_LOCALES = ("en", "zh-TW")
"""The languages the Console has messages for, English (the source and fallback) first.
`console/project.inlang/settings.json` lists the same ones; a test keeps them equal."""

CLI_SCOPES: dict[str, str] = {
    "jobs:run": "Run and manage jobs in your Projects",
    "projects:read": "See your Projects and their members",
}
"""Scopes a CLI session can be granted, with the description shown on approval."""

DEFAULT_CLI_SCOPE = "jobs:run projects:read"
"""Scope `nest login` asks for."""

CLIENT_AUTH_SETTINGS = ("NEST_AUTH_URL", "NEST_CLI_CREDENTIALS_FILE")
"""CLI sign-in settings, read by [`config.load_cli_auth_config`]."""

CONTROLLER_AUTH_MODES = ("session", "none")
"""`NEST_CONTROLLER_AUTH` values: `session` authenticates every gRPC call with a Nest
CLI session; `none` accepts any caller that can reach the listener."""

CONTROLLER_AUTH_SETTINGS = (
    "NEST_CONTROLLER_AUTH",
    "NEST_CONTROLLER_ALLOW_PLAINTEXT",
    "NEST_PROVIDER_ALLOWED_PROJECTS",
    "NEST_PROVIDER_APPROVALS",
    "NEST_EXECUTION_REGISTRY",
    "NEST_EXECUTION_AUTHORITIES",
)
"""gRPC authentication, transport and Provider approval settings, read by
[`config.load_controller_config`]."""

PROVIDER_APPROVAL_MODES = ("database", "environment")
"""`NEST_PROVIDER_APPROVALS` values: `database` reads Provider approvals from
PostgreSQL at every submission (`nest-db provider`, or the privileged management
API), so they change without a redeploy; `environment` keeps the startup-only list in
`NEST_PROVIDER_ALLOWED_PROJECTS`. The default is `environment` while
`NEST_PROVIDER_ALLOWED_PROJECTS` is set, so an existing deployment keeps its
approvals unchanged until the operator cuts over, and `database` otherwise."""

EXECUTION_REGISTRY_MODES = ("required", "legacy")
"""`NEST_EXECUTION_REGISTRY` values: `required` admits every Slurm submission through
the durable Execution Registry (the default with `NEST_CONTROLLER_AUTH=session`);
`legacy` keeps the trusted Mode A path that records only the `jobs` table (the only
choice without session authentication)."""

LEGACY_WORKER_POLICIES = ("refuse", "allow")
"""`NEST_LEGACY_WORKERS` values: `refuse` (the default) refuses an `Execute` whose
Platform's worker script predates the outcome record (worker protocol 1), before
anything is submitted; `allow` admits it during a rollout, and its completion is
recorded as an unverified success (see [`admission.completion`])."""

EXECUTION_AUTHORITIES = ("controller_owned", "user_owned")
"""`NEST_EXECUTION_AUTHORITIES` values, the deployment layer of execution authority
(D01): `controller_owned` (Mode A, Controller SSH, trusted deployments only) and
`user_owned` (Mode B, the User's own HPC account). The default permits only
`controller_owned`. The Platform and Project policies in the database must permit an
authority too (see [`authz.AuthorityResolver`])."""

ALL_PROJECTS = "*"
"""`NEST_PROVIDER_ALLOWED_PROJECTS` value that approves every Project."""

GOOGLE_SETTINGS = (
    "NEST_GOOGLE_CLIENT_ID",
    "NEST_GOOGLE_CLIENT_SECRET",
    "NEST_GOOGLE_CLIENT_SECRET_FILE",
    "NEST_GOOGLE_REDIRECT_URL",
    "NEST_AUTH_HTTP_BIND",
    "NEST_AUTH_ACCESS_TOKEN_TTL",
    "NEST_AUTH_REFRESH_TTL",
    "NEST_AUTH_SESSION_MAX_LIFETIME",
    "NEST_AUTH_LEGACY_ORIGINS",
)
"""Google sign-in settings, read by [`config.load_controller_config`] when any of the
`NEST_GOOGLE_*` settings is set."""

WORKLOAD_SETTINGS = (
    "NEST_WORKLOAD_OIDC_AUDIENCE",
    "NEST_WORKLOAD_TOKEN_TTL",
    "NEST_SERVICE_EXECUTION",
    "NEST_SERVICE_SESSION_LIMIT_MAX",
)
"""CI workload identity settings (B09, D10), read by [`config.load_controller_config`].
`NEST_WORKLOAD_OIDC_AUDIENCE` enables the exchange; it needs Google sign-in (the
auth listener), the database and `NEST_CONTROLLER_AUTH=session`.
`NEST_SERVICE_EXECUTION=enabled` additionally lets granted service principals run
CI Executions (D10); it is off by default."""

SERVICE_EXECUTION_MODES = ("disabled", "enabled")
"""Values of `NEST_SERVICE_EXECUTION`; `disabled` is the default."""

DEFAULT_WORKLOAD_TOKEN_TTL = 600.0
"""Seconds a service session lasts by default: ten minutes."""

MAX_WORKLOAD_TOKEN_TTL = 3600.0
"""Longest service session `NEST_WORKLOAD_TOKEN_TTL` may set: an hour."""

DEFAULT_SERVICE_SESSION_LIMIT_MAX = 20
"""Default of `NEST_SERVICE_SESSION_LIMIT_MAX`."""

MAX_SERVICE_SESSION_LIMIT = 100
"""Largest `max_active_sessions` a service principal may have (the schema's bound)."""

BOOTSTRAP_SETTINGS = ("NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL",)
"""The one-time platform administrator bootstrap, read by
[`config.load_controller_config`]. Needs `NEST_DATABASE_URL`."""

RESERVED_SETTINGS = (
    "NEST_AUTH_TOKEN_FILE",
    "NEST_INTEGRATIONS",
)
"""Settings reserved by the contract for features that do not exist yet."""

SECRET_SETTINGS = (
    "NEST_DATABASE_URL",
    "NEST_DATABASE_PASSWORD",
    "NEST_DATABASE_SSLKEY_DATA",
    "NEST_SSH_PRIVATE_KEY",
    "NEST_TLS_KEY",
    "NEST_SMTP_PASSWORD",
    "NEST_GOOGLE_CLIENT_SECRET",
    "NEST_TAILSCALE_AUTHKEY",
    "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY",
    "NEST_FILES_S3_SECRET_ACCESS_KEY",
)
"""Variables whose values are never echoed in errors or logs, and never passed to
SSH, local workers, or other child processes (see [`config.child_environ`])."""

SECRET_FILE_SETTINGS = (
    "NEST_DATABASE_PASSWORD_FILE",
    "NEST_DATABASE_SSLKEY",
    "NEST_SSH_IDENTITY_FILE",
    "NEST_TLS_KEY_FILE",
    "NEST_SMTP_PASSWORD_FILE",
    "NEST_GOOGLE_CLIENT_SECRET_FILE",
    "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE",
    "NEST_FILES_S3_SECRET_ACCESS_KEY_FILE",
)
"""The settings that name a file with a secret. Errors name the setting and leave its value
out, because the value can be the secret itself, set in the wrong variable."""

CERTIFICATE_FILE_SETTINGS = ("NEST_DATABASE_SSLCERT", "NEST_TLS_CERT_FILE")
"""The settings that name a file with a certificate that has a private key of its own."""

HIDDEN_FILE_SETTINGS = SECRET_FILE_SETTINGS + CERTIFICATE_FILE_SETTINGS
"""The settings whose value no message shows. A private key can be in the certificate's place."""

PLATFORMS_ENV = "NEST_PLATFORMS_ENV"
"""Inline HPC Platform settings: the lines of a `platforms.env` file in one value."""

_PLATFORMS_ENV_KEY = re.compile(
    r"NEST_PLATFORMS|NEST_DEFAULT_PLATFORM|NEST_PLATFORM_[A-Z][A-Z0-9_]*"
)

_PROVIDER_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")

_WORKDIR_PART = re.compile(r"[A-Za-z0-9_.-]+")
"""One component of an HPC work directory, as an `sbatch --output` path below it
allows ([`backends.slurm`])."""
_PLATFORM_ID = _PROVIDER_ID
_OPERATOR = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?")
_DISPLAY_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,100}")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_SLURM_TIME = re.compile(r"\d+(?::\d{1,2}){0,2}|\d+-\d+(?::\d{1,2}){0,2}")
_SLURM_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_SSH_USER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
_EMAIL_ADDRESS = re.compile(r"[^@\s<>,;\"]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


class ConfigError(ValueError):
    """
    Reports every invalid or missing setting found while loading configuration.

    Attributes:
        problems (`tuple[str, ...]`): One actionable message per problem, each naming
            the variable to change. Messages never contain secret values.
    """

    def __init__(self, problems: list[str]):
        self.problems = tuple(problems)
        super().__init__(
            "Invalid Nest configuration:\n" + "\n".join(f"  - {p}" for p in self.problems)
        )


class Secret:
    """
    Holds a secret string that never appears in `str()`, `repr()`, or logs.

    Args:
        value (`str`): The secret value. Read it with [`config.Secret.reveal`].
    """

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        """Returns the secret value. Never log the result."""
        return self._value

    def __repr__(self) -> str:
        return "Secret('***')"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)


def database_url_secrets(url: str) -> dict[str, str]:
    """
    The `password` and `sslpassword` that libpq takes from a connection URL: decoded, and
    the last one if there are several. Empty if libpq can't read the URL.
    """
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    try:
        found = conninfo_to_dict(url)
    except psycopg.Error:
        return {}
    return {key: str(found[key]) for key in ("password", "sslpassword") if found.get(key)}


def redact_url(url: str) -> str:
    """
    Replaces the password and query string of a URL with `***`.

    Args:
        url (`str`): URL such as `postgresql://user:pass@db/nest`.

    Returns:
        `str`: The URL with any password and query values masked.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "***"
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        user = userinfo.split(":", 1)[0]
        netloc = f"{user}:***@{host}" if ":" in userinfo else f"{user}@{host}"
    query = "***" if parts.query else ""
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


@dataclass(frozen=True)
class LoginNode:
    """
    Approved SSH endpoint of an HPC Platform.

    Attributes:
        host (`str`): Host name or address. In Mode A it may be an SSH alias.
        port (`int`, *optional*): SSH port. `None` uses SSH's own default (Mode A)
            or 22 (Mode B).
    """

    host: str
    port: int | None = None

    def __str__(self) -> str:
        return self.host if self.port is None else f"{self.host}:{self.port}"


DEFAULT_DISTRIBUTED_CPUS = 1
"""CPUs per rank of a distributed call when the Platform sets no `DISTRIBUTED_CPUS`."""
DEFAULT_ENV_BUILD_GPUS = 0
"""GPUs per node of an environment build when the Platform sets no `ENV_BUILD_GPUS`."""
DEFAULT_ENV_BUILD_CPUS = 4
"""CPUs per task of an environment build when the Platform sets no `ENV_BUILD_CPUS`."""
ENV_LINK_MODES = ("hardlink", "copy")
"""How an environment build puts packages from the uv cache into a venv."""
DEFAULT_ENV_LINK_MODE = "copy"
"""`ENV_LINK_MODE` when the Platform sets none. `hardlink` is the operator's opt-in
until it is verified on the Platform's filesystem."""
DEFAULT_ENV_BUILD_APPTAINER = "apptainer"
"""The executable an environment build runs when neither `ENV_BUILD_APPTAINER` nor
`CONTAINER_EXECUTABLE` is set: `apptainer` found on the build node's `PATH`."""
CONTAINER_PROGRAMS = ("apptainer", "singularity")
"""The container programs a Platform's `CONTAINER_EXECUTABLE` may name: Apptainer, or
SingularityCE (#485)."""
DEFAULT_CONTAINER_EXECUTABLE = "apptainer"
"""`CONTAINER_EXECUTABLE` when the Platform sets none: `apptainer` found on each
node's `PATH`, as before the setting existed."""
_CONTAINER_PATH = re.compile(r"(?:/[A-Za-z0-9_.+-]{1,255}){1,64}")
"""An absolute `CONTAINER_EXECUTABLE`: `/`-separated components of characters a shell
never interprets, so the batch scripts can pass it on without quoting tricks."""


def container_executable(value: str) -> bool:
    """
    Whether `value` is a valid `CONTAINER_EXECUTABLE`: `apptainer`, `singularity`, or
    an absolute path to one of them (its last component is `apptainer` or
    `singularity`), without `.` or `..` components and at most 1024 characters.
    `scripts/worker.sbatch` checks the same rule before it runs anything.
    """
    if value in CONTAINER_PROGRAMS:
        return True
    if len(value) > 1024 or not _CONTAINER_PATH.fullmatch(value):
        return False
    parts = value.split("/")[1:]
    return parts[-1] in CONTAINER_PROGRAMS and not {".", ".."} & set(parts)


_APPTAINER_COMMAND = re.compile(r"/[A-Za-z0-9._+/-]+|[A-Za-z0-9_][A-Za-z0-9._+-]*")
"""An `ENV_BUILD_APPTAINER`: an absolute path, or a bare command name looked up on
`PATH`, of characters safe to pass to the build script."""


def _apptainer_command(value: str) -> bool:
    """Whether `value` is a valid `ENV_BUILD_APPTAINER` (see `_APPTAINER_COMMAND`)."""
    return bool(_APPTAINER_COMMAND.fullmatch(value)) and ".." not in value.split("/")


_HOSTLIST_ITEM = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]|\[[0-9,-]+\])*")
_HOSTLIST_RANGES = re.compile(r"\[([0-9,-]+)\]")
"""An `ENV_BUILD_EXCLUDE`: a Slurm hostlist such as `gpu[01-04,07],cpu12`."""
_FEATURE_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_FEATURE_COUNT = re.compile(r"\*[1-9][0-9]{0,5}")
_FEATURE_OPERATORS = "&|^"
_MAX_PLACEMENT_LENGTH = 1024


def _split_hostlist(value: str) -> list[str] | None:
    """The comma-separated items of a hostlist, not splitting inside `[...]`."""
    items, depth, start = [], 0, 0
    for index, char in enumerate(value):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        if depth < 0 or depth > 1:
            return None
        if char == "," and depth == 0:
            items.append(value[start:index])
            start = index + 1
    if depth != 0:
        return None
    items.append(value[start:])
    return items


def _hostlist_ranges(item: str) -> list[tuple[int, int]] | None:
    """The `(low, high)` numeric ranges in `item`'s brackets, or `None` if one is invalid."""
    ranges = []
    for body in _HOSTLIST_RANGES.findall(item):
        for part in body.split(","):
            low, sep, high = part.partition("-")
            if not low.isdigit() or (sep and not high.isdigit()):
                return None
            if int(low) > int(high or low):
                return None
            ranges.append((int(low), int(high or low)))
    return ranges


def _hostlist(value: str) -> bool:
    """Whether `value` is a valid `ENV_BUILD_EXCLUDE` (see `_HOSTLIST_ITEM`)."""
    if len(value) > _MAX_PLACEMENT_LENGTH:
        return False
    items = _split_hostlist(value)
    return bool(items) and all(
        _HOSTLIST_ITEM.fullmatch(item) and _hostlist_ranges(item) is not None for item in items
    )


def hostlist_contains(value: str, node: str) -> bool:
    """Whether the valid hostlist `value` names `node` (numeric ranges are expanded)."""
    for item in _split_hostlist(value) or ():
        pattern, position = "", 0
        for match in _HOSTLIST_RANGES.finditer(item):
            pattern += re.escape(item[position : match.start()]) + r"(\d+)"
            position = match.end()
        found = re.fullmatch(pattern + re.escape(item[position:]), node)
        if found is None:
            continue
        brackets = _HOSTLIST_RANGES.findall(item)
        if all(
            any(low <= int(digits) <= high for low, high in _hostlist_ranges(f"[{body}]") or ())
            for digits, body in zip(found.groups(), brackets, strict=True)
        ):
            return True
    return False


def _feature_expression(value: str) -> bool:
    """
    Whether `value` is a valid `ENV_BUILD_CONSTRAINT`, a Slurm feature expression:

    ```
    constraint := '[' expr ']' | expr
    expr       := term (('&' | '|' | '^') term)*
    term       := (name | '(' expr ')') ('*' count)?
    ```

    with `name` letters, digits, `_`, `.` and `-`, and a positive `count`. Nothing a
    shell treats specially is accepted.
    """
    if not value or len(value) > _MAX_PLACEMENT_LENGTH:
        return False
    if value[0] == "[" and value[-1] == "]":
        value = value[1:-1]
    position = 0

    def expression(depth: int) -> bool:
        nonlocal position
        if not term(depth):
            return False
        while position < len(value) and value[position] in _FEATURE_OPERATORS:
            position += 1
            if not term(depth):
                return False
        return True

    def term(depth: int) -> bool:
        nonlocal position
        if position < len(value) and value[position] == "(":
            if depth >= 8:
                return False
            position += 1
            if not expression(depth + 1) or position >= len(value) or value[position] != ")":
                return False
            position += 1
        else:
            name = _FEATURE_NAME.match(value, position)
            if name is None:
                return False
            position = name.end()
        count = _FEATURE_COUNT.match(value, position)
        if count is not None:
            position = count.end()
        return True

    return expression(0) and position == len(value)


CPU_ONLY_POLICIES = ("refuse", "hold_gpu")
"""Values of `<prefix>CPU_ONLY_ON_GPU_PARTITION`: what a CPU-only call (`gpu=0`) gets
on a partition other than the Platform's `CPU_PARTITION`."""
DEFAULT_CPU_ONLY_POLICY = "hold_gpu"
"""`<prefix>CPU_ONLY_ON_GPU_PARTITION` when unset: a CPU-only call off the CPU partition
holds the worker's default GPU, as before `CPU_PARTITION` existed."""


@dataclass(frozen=True)
class JobShapePolicy:
    """
    A Platform's site values for job shapes: what one node offers and what Slurm will
    ever start on the default partition. Operator settings, never hard-coded, since
    they differ by site and partition. Every value is optional: an unset ceiling is
    not checked, an unset default leaves Slurm's or the worker script's own.

    These are validity checks, not quotas: they refuse only a request Slurm would
    accept but never start (for example a job above the account's GPU cap, which
    pends forever instead of being rejected). How much may run at once is left to
    Slurm's account and QoS limits.

    Attributes:
        cpus_per_node (`int | None`): `<prefix>CPUS_PER_NODE`: usable CPUs per node
            (Slurm's `CPUEfctv`). A request whose tasks on one node need more is
            refused.
        memory_per_gpu_mb (`int | None`): `<prefix>MEMORY_PER_GPU` (a Slurm size such
            as `200G`), in MiB. Each node of an execution requests `--mem` of its GPU
            count times this, for partitions with no memory default.
        memory_per_cpu_mb (`int | None`): `<prefix>MEMORY_PER_CPU` (a Slurm size such
            as `4G`), in MiB. Each node of a CPU-only execution (`gpu=0`) without
            `memory=` requests `--mem` of its CPUs on the node times this, in place of
            `MEMORY_PER_GPU`. Unset keeps the earlier memory: `MEMORY_PER_GPU` times
            the worker's default GPU count, even on the CPU partition.
        cpu_partition (`str | None`): `<prefix>CPU_PARTITION`: the Platform's partition
            for CPU-only calls, the default partition or one listed in `PARTITIONS`. A
            CPU-only call that names no partition runs there, holding no GPU, and any
            Project may use it for CPU-only calls. Unset, CPU-only calls run on the
            default partition under `cpu_only_on_gpu_partition`. Needs the Execution
            Registry when it isn't the default partition.
        cpu_only_on_gpu_partition (`str`): `<prefix>CPU_ONLY_ON_GPU_PARTITION`: what a
            CPU-only call gets on any other partition, where the worker script's
            default GPU applies: `hold_gpu` (default, the earlier behavior) submits it
            holding that GPU, which is reserved and charged; `refuse` refuses it
            (`cpu_only_on_gpu_partition`).
        gpu_free (`bool`): Whether this shape is the `cpu_partition`'s: a CPU-only job
            on it is submitted with `--gpus-per-node=0` and holds no GPU. Derived from
            `CPU_PARTITION`, never set directly.
        no_gpus (`bool`): Whether the Platform has no GPUs at all
            (`<prefix>GPU=none`): every worker job is submitted with
            `--gpus-per-node=0` (so `gpu_free` too), and admission refuses a call
            with GPUs (`platform_has_no_gpu`). Derived from `GPU`, never set directly.
        distributed_cpus (`int`): `<prefix>DISTRIBUTED_CPUS`: CPUs per rank of a
            distributed call that leaves `cpu` unset. Defaults to 1.
        max_gpus (`int | None`): `<prefix>MAX_GPUS`: most GPUs one job can hold, such
            as the account's QoS `MaxTRESPA` cap. A larger request is refused.
        max_nodes (`int | None`): `<prefix>MAX_NODES`: nodes in the partition. A
            request for more is refused.
        interconnect_preflight (`str`): `<prefix>INTERCONNECT_PREFLIGHT`: `warn`
            (default) checks each node's GPU and high-speed network stack before
            every GPU call's function or ranks start and records the result; `fail`
            also refuses to start them unless it passes; `off` skips the check. See
            [`interconnect`].
        interconnect_preflight_timeout (`int`): `<prefix>INTERCONNECT_PREFLIGHT_TIMEOUT`:
            seconds each of the per-node probe step and the summary step may take
            (1 to 600, default 60); each step has its own limit.
        env_build_gpus (`int`): `<prefix>ENV_BUILD_GPUS`: GPUs per node of an
            environment build job (`uv sync`, which needs no GPU). Defaults to `0`,
            which passes no GPU flag; set `1` on a site whose partition refuses a job
            without a GPU.
        env_build_cpus (`int`): `<prefix>ENV_BUILD_CPUS`: CPUs per task of an
            environment build job, always passed as `--cpus-per-task`. Defaults to 4,
            or `cpus_per_node` when that is smaller.
        env_build_partition (`str | None`): `<prefix>ENV_BUILD_PARTITION`: partition
            for environment build jobs, such as a CPU partition the call's account may
            use. Unset submits the build to the call's own partition.
        env_link_mode (`str`): `<prefix>ENV_LINK_MODE`: `copy` (default) gives every
            venv its own copy, about twice the disk of one; `hardlink` stores each
            package once, shared by the uv cache and the venvs, and uv copies where
            the filesystem cannot hardlink.
        env_build_apptainer (`str | None`): `<prefix>ENV_BUILD_APPTAINER`: the
            container executable environment builds run, an absolute path or a command
            name looked up on the build node's `PATH`. It overrides the Platform's
            `CONTAINER_EXECUTABLE` for environment builds only; unset (the default),
            builds run `CONTAINER_EXECUTABLE` like every other job. The build fails
            before `uv sync`, naming the node, when it is not found there.
        env_build_exclude (`str | None`): `<prefix>ENV_BUILD_EXCLUDE`: a Slurm
            hostlist passed to the environment build job only, as `--exclude`.
        env_build_constraint (`str | None`): `<prefix>ENV_BUILD_CONSTRAINT`: a Slurm
            feature expression passed to the environment build job only, as
            `--constraint`.
        worker_exclude (`str | None`): `<prefix>WORKER_EXCLUDE`: a Slurm hostlist
            passed to every worker job, as `--exclude`, for nodes where a worker
            cannot run (for example, no `apptainer`). A user's options never add to
            or override it. Environment builds use `ENV_BUILD_EXCLUDE` instead.
    """

    cpus_per_node: int | None = None
    memory_per_gpu_mb: int | None = None
    distributed_cpus: int = DEFAULT_DISTRIBUTED_CPUS
    max_gpus: int | None = None
    max_nodes: int | None = None
    interconnect_preflight: str = interconnect.DEFAULT_MODE
    interconnect_preflight_timeout: int = interconnect.DEFAULT_TIMEOUT
    env_build_gpus: int = DEFAULT_ENV_BUILD_GPUS
    env_build_cpus: int = DEFAULT_ENV_BUILD_CPUS
    env_build_partition: str | None = None
    env_link_mode: str = DEFAULT_ENV_LINK_MODE
    env_build_apptainer: str | None = None
    env_build_exclude: str | None = None
    env_build_constraint: str | None = None
    worker_exclude: str | None = None
    memory_per_cpu_mb: int | None = None
    cpu_partition: str | None = None
    cpu_only_on_gpu_partition: str = DEFAULT_CPU_ONLY_POLICY
    gpu_free: bool = False
    no_gpus: bool = False

    def __post_init__(self):
        if self.env_build_gpus < 0 or self.env_build_cpus < 1:
            raise ValueError("Environment build needs no negative GPUs and at least one CPU")
        if self.env_link_mode not in ENV_LINK_MODES:
            raise ValueError(f"env_link_mode must be one of {', '.join(ENV_LINK_MODES)}")
        if self.env_build_apptainer is not None and not _apptainer_command(
            self.env_build_apptainer
        ):
            raise ValueError(
                "env_build_apptainer must be an absolute path or a command name, got "
                f"{self.env_build_apptainer!r}"
            )
        if self.env_build_exclude is not None and not _hostlist(self.env_build_exclude):
            raise ValueError(
                f"env_build_exclude must be a Slurm node list, got {self.env_build_exclude!r}"
            )
        if self.env_build_constraint is not None and not _feature_expression(
            self.env_build_constraint
        ):
            raise ValueError(
                "env_build_constraint must be a Slurm feature expression, got "
                f"{self.env_build_constraint!r}"
            )
        if self.worker_exclude is not None and not _hostlist(self.worker_exclude):
            raise ValueError(
                f"worker_exclude must be a Slurm node list, got {self.worker_exclude!r}"
            )
        if self.cpu_only_on_gpu_partition not in CPU_ONLY_POLICIES:
            raise ValueError(
                f"cpu_only_on_gpu_partition must be one of {', '.join(CPU_ONLY_POLICIES)}"
            )

    def summary(self) -> dict[str, int | str | None]:
        return {
            "cpus_per_node": self.cpus_per_node,
            "memory_per_gpu_mb": self.memory_per_gpu_mb,
            "distributed_cpus": self.distributed_cpus,
            "max_gpus": self.max_gpus,
            "max_nodes": self.max_nodes,
            "interconnect_preflight": self.interconnect_preflight,
            "interconnect_preflight_timeout": self.interconnect_preflight_timeout,
            "env_build_gpus": self.env_build_gpus,
            "env_build_cpus": self.env_build_cpus,
            "env_build_partition": self.env_build_partition,
            "env_link_mode": self.env_link_mode,
            "env_build_apptainer": self.env_build_apptainer,
            "env_build_exclude": self.env_build_exclude,
            "env_build_constraint": self.env_build_constraint,
            "worker_exclude": self.worker_exclude,
            "memory_per_cpu_mb": self.memory_per_cpu_mb,
            "cpu_partition": self.cpu_partition,
            "cpu_only_on_gpu_partition": self.cpu_only_on_gpu_partition,
            "gpu_free": self.gpu_free,
            "no_gpus": self.no_gpus,
        }


PARTITION_SHAPE_SETTINGS = (
    "CPUS_PER_NODE",
    "MEMORY_PER_GPU",
    "MEMORY_PER_CPU",
    "DISTRIBUTED_CPUS",
    "MAX_GPUS",
    "MAX_NODES",
)
"""The job-shape settings a selectable partition may set for itself
(`<prefix>PARTITION_<KEY>_<SETTING>`); any it leaves unset are the Platform's."""


@dataclass(frozen=True)
class PartitionPolicy:
    """
    A Slurm partition that a call may select explicitly on a Platform
    (`@nest.remote(partition=...)`), as the operator lists it in `<prefix>PARTITIONS`.

    Listing a partition is the operator's statement that its nodes share the
    Platform's CPU architecture, shared work directory, worker runtime and
    environment cache. Nest can't verify that from configuration alone. Listing a
    partition doesn't let any Project use it: each one also needs the Project's
    Slurm account entitled to it in the database (`nest-db account allow-partition`).

    Attributes:
        name (`str`): The Slurm partition name, exactly as `sbatch --partition` takes it.
        shape ([`config.JobShapePolicy`]): The partition's node size and job-size
            ceilings: the Platform's, overridden by its own
            `<prefix>PARTITION_<KEY>_CPUS_PER_NODE`, `_MEMORY_PER_GPU`,
            `_DISTRIBUTED_CPUS`, `_MAX_GPUS` and `_MAX_NODES`. Its environment-build
            settings are always the Platform's.
        max_time (`str | None`): `<prefix>PARTITION_<KEY>_MAX_TIME`: the longest
            Slurm time limit a job may ask for on the partition (its `MaxTime`). A
            call whose time limit is longer, including the Platform default when
            the call sets none, is refused, never shortened. Unset checks nothing,
            and Slurm's own limit still applies.
    """

    name: str
    shape: JobShapePolicy = field(default_factory=JobShapePolicy)
    max_time: str | None = None

    @property
    def max_time_seconds(self) -> int | None:
        """`max_time` in seconds, or `None` when it is unset."""
        return slurm_time_seconds(self.max_time) if self.max_time is not None else None

    def summary(self) -> dict[str, object]:
        return {"name": self.name, "shape": self.shape.summary(), "max_time": self.max_time}


def environment_build_problem(
    selected: PartitionPolicy, lookup: Callable[[str], PartitionPolicy | None]
) -> str | None:
    """
    Why a cold-cache environment build of a call on `selected` could not run, or
    `None`. The build runs on the Platform's `ENV_BUILD_PARTITION` when it is set,
    otherwise on the call's partition, with the Platform's `ENV_BUILD_CPUS`,
    `ENV_BUILD_GPUS` and the build script's own time limit
    ([`config.ENVIRONMENT_BUILD_TIME`]). When that target partition has a policy
    here (`lookup`: the Platform's default or a listed partition), the build must
    fit its CPUs per node, GPUs and maximum time. A build partition with no policy
    here is the operator's own verified target (`ENV_BUILD_PARTITION`), and nothing
    more is known to check.
    """
    shape = selected.shape
    target_name = shape.env_build_partition or selected.name
    target = lookup(target_name)
    if target is None:
        return None
    where = (
        f"the environment build of calls on {selected.name!r} runs on partition "
        f"{target_name!r}" + (" (ENV_BUILD_PARTITION)" if shape.env_build_partition else "")
    )
    if target.shape.cpus_per_node is not None and shape.env_build_cpus > target.shape.cpus_per_node:
        return (
            f"{where}, whose CPUS_PER_NODE ({target.shape.cpus_per_node}) is below the build's "
            f"ENV_BUILD_CPUS ({shape.env_build_cpus}); lower ENV_BUILD_CPUS or set "
            "ENV_BUILD_PARTITION to a partition that fits"
        )
    if target.shape.max_gpus is not None and shape.env_build_gpus > target.shape.max_gpus:
        return (
            f"{where}, whose MAX_GPUS ({target.shape.max_gpus}) is below the build's "
            f"ENV_BUILD_GPUS ({shape.env_build_gpus}); set ENV_BUILD_PARTITION to a partition "
            "that fits"
        )
    ceiling = target.max_time_seconds
    build = slurm_time_seconds(ENVIRONMENT_BUILD_TIME) or 0
    if ceiling is not None and ceiling < build:
        return (
            f"{where}, whose MAX_TIME ({target.max_time}) is shorter than the build's time "
            f"limit ({ENVIRONMENT_BUILD_TIME}); raise that MAX_TIME or set ENV_BUILD_PARTITION "
            "to a partition that fits"
        )
    return None


def partition_setting_key(name: str) -> str:
    """
    The `<KEY>` of a partition's `<prefix>PARTITION_<KEY>_*` settings: its name in
    upper case, with `-` and `.` written as `_`. For example, `gpu-h100.long` becomes
    `GPU_H100_LONG`.
    """
    return re.sub(r"[-.]", "_", name).upper()


@dataclass(frozen=True)
class PlatformProfile:
    """
    Operator-controlled settings for one HPC Platform (a Slurm cluster).

    The profile is immutable. Its `id` is the Platform's identity: it namespaces the
    Slurm account and the job records, and does not change when the operator,
    login nodes, or defaults do. Use a new ID for a different cluster.

    Attributes:
        id (`str`): Lowercase Platform ID from `NEST_PLATFORMS` (or `NEST_PROVIDERS`,
            or `default` for the `NEST_SLURM_*` settings).
        ssh_mode (`str`): `"A"` (trusted operator SSH) or `"B"` (managed SSH).
        login_nodes (`tuple[LoginNode, ...]`): Approved login nodes. The Controller
            connects only to these, using the first.
        account (`str`): Default Slurm account, within this Platform's namespace.
        partition (`str`): Default Slurm partition.
        time (`str`): Default Slurm time limit.
        workdir (`str | None`): Absolute shared HPC directory. Required for execution.
        ssh_user (`str | None`): Remote user. Required in Mode B.
        operator (`str | None`): `NEST_PLATFORM_<ID>_OPERATOR`: label of the
            organization that operates the Platform. Metadata only; it never selects
            a login node or account.
        display_name (`str | None`): `NEST_PLATFORM_<ID>_NAME`: human-readable name.
        compute_network (`str`): `<prefix>COMPUTE_NETWORK`: `full` (the
            default) when the compute nodes reach the network, `none` when they do not
            (see [`compute_network`]). On `none`, environment builds run `uv sync`
            offline and fail fast when that fails, and users are told.
        container_executable (`str`): `<prefix>CONTAINER_EXECUTABLE`: the container
            program every job on the Platform runs (worker, distributed ranks and
            environment builds): `apptainer` (the default), `singularity`
            (SingularityCE), or an absolute path whose last component is one of them.
            Only the operator sets it; `ENV_BUILD_APPTAINER` still overrides it for
            environment builds.
        gpu (`str`): `<prefix>GPU`: `available` (the default) or `none` for a
            CPU-only Platform, whose nodes have no GPUs; see
            [`config.PlatformProfile.cpu_only`].
        shape ([`config.JobShapePolicy`]): The site's node size and job-size ceilings
            for the default partition, from the `<prefix>CPUS_PER_NODE`,
            `MEMORY_PER_GPU`, `DISTRIBUTED_CPUS`, `MAX_GPUS` and `MAX_NODES` settings.
        partitions (`tuple[config.PartitionPolicy, ...]`): `<prefix>PARTITIONS`:
            the partitions besides `partition` that a call may select explicitly.
            Empty (the default) means a call can only name the default partition.
        gpu_types ([`gpu_types.PlatformCapabilities`] or `None`): The operator's
            verified GPU type inventory, from `<prefix>GPU_TYPES` (inline JSON) or
            `<prefix>GPU_TYPES_FILE`. `None` (the default) refuses every explicit
            `gpu_type`, as before. Listing a type entitles no Project to it: each
            needs a grant in the database (`nest-db account allow-gpu-type`).
        slurm_profiles ([`slurm_options.SlurmProfiles`]): The Platform's versioned
            Slurm profiles, from `<prefix>SLURM_PROFILES` (inline JSON) or
            `<prefix>SLURM_PROFILES_FILE` (see [`slurm_options.parse_profiles`]).
            Unset leaves only the `native` profile, which sets nothing and permits no
            allocation option, as before.
        wheel_store (`str | None`): Directory of the Platform's wheel store (#435 Phase
            2). No setting sets it yet: `<prefix>WHEEL_STORE` is refused.
    """

    id: str
    ssh_mode: str
    login_nodes: tuple[LoginNode, ...]
    account: str
    partition: str = DEFAULT_PARTITION
    time: str = DEFAULT_TIME
    workdir: str | None = None
    ssh_user: str | None = None
    operator: str | None = None
    display_name: str | None = None
    compute_network: str = DEFAULT_COMPUTE_NETWORK
    container_executable: str = DEFAULT_CONTAINER_EXECUTABLE
    gpu: str = DEFAULT_PLATFORM_GPU
    shape: JobShapePolicy = field(default_factory=JobShapePolicy)
    partitions: tuple[PartitionPolicy, ...] = ()
    gpu_types: PlatformCapabilities | None = None
    slurm_profiles: SlurmProfiles = DEFAULT_SLURM_PROFILES
    wheel_store: str | None = None

    def partition_policy(self, name: str) -> PartitionPolicy | None:
        """
        The policy of partition `name` on this Platform: the default partition with
        the Platform's own shape, a listed partition, or `None` when it is neither.
        """
        if name == self.partition:
            return PartitionPolicy(self.partition, self.shape)
        return next((p for p in self.partitions if p.name == name), None)

    @property
    def cpu_only(self) -> bool:
        """Whether the Platform has no GPUs (`<prefix>GPU=none`)."""
        return self.gpu == NO_PLATFORM_GPU

    @property
    def slurm_account(self) -> tuple[str, str]:
        """The default Slurm account qualified by its Platform: `(platform_id, account)`."""
        return (self.id, self.account)


ProviderProfile = PlatformProfile
"""Deprecated alias of [`config.PlatformProfile`], kept for compatibility."""


@dataclass(frozen=True)
class SSHPolicy:
    """
    Controller-wide SSH policy and Mode B credentials.

    Attributes:
        allowed_modes (`tuple[str, ...]`): Modes that profiles may use.
        known_hosts_file (`str | None`): Mode B host-key file.
        known_hosts_data (`str | None`): Mode B host keys given inline. Host keys are
            public, so this is not treated as a secret.
        identity_file (`str | None`): Mode B private key file.
        private_key (`Secret | None`): Mode B private key given inline.
    """

    allowed_modes: tuple[str, ...] = SSH_MODES
    known_hosts_file: str | None = None
    known_hosts_data: str | None = None
    identity_file: str | None = None
    private_key: Secret | None = None


def read_secret_file(setting: str, path: str) -> bytes:
    """
    Reads the file that `setting`, one of [`config.HIDDEN_FILE_SETTINGS`], names.

    Raises:
        `OSError`: If it can't be read. The message names the setting, not the path.
    """
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError as exc:
        message = f"{setting}: the file cannot be read: {exc.strerror}"
        raise OSError(exc.errno, message) from None


def read_secret_line(setting: str, path: str) -> str:
    """[`config.read_secret_file`] for a one-line secret: its text, without blank space around it."""
    try:
        return read_secret_file(setting, path).decode().strip()
    except UnicodeDecodeError:
        raise OSError(errno.EINVAL, f"{setting}: the file is not UTF-8 text") from None


@dataclass(frozen=True)
class TLSConfig:
    """
    Controller TLS server credentials, each from a file or given inline.

    Attributes:
        cert_file (`str | None`): PEM certificate chain file (`NEST_TLS_CERT_FILE`).
        key_file (`str | None`): PEM private key file (`NEST_TLS_KEY_FILE`). The path
            is logged; the contents never are.
        cert_pem (`str | None`): The certificate chain given inline (`NEST_TLS_CERT`).
        key_pem (`Secret | None`): The private key given inline (`NEST_TLS_KEY`).
    """

    cert_file: str | None = None
    key_file: str | None = None
    cert_pem: str | None = None
    key_pem: Secret | None = None

    def credentials(self) -> tuple[bytes, bytes]:
        """Returns `(private_key, certificate_chain)` as PEM bytes. Never log them."""
        if self.key_pem is not None:
            key = self.key_pem.reveal().encode()
        else:
            key = read_secret_file("NEST_TLS_KEY_FILE", str(self.key_file))
        if self.cert_pem is not None:
            cert = self.cert_pem.encode()
        else:
            cert = read_secret_file("NEST_TLS_CERT_FILE", str(self.cert_file))
        return key, cert


@dataclass(frozen=True)
class DatabaseConfig:
    """
    Connection and pool settings for the Controller's PostgreSQL database.

    The database is always externally managed: Nest never creates a server or a
    database, and never falls back to another store when this one is unavailable.

    Attributes:
        url (`Secret`): libpq connection URL. It may hold a password, so it is
            wrapped; log [`config.DatabaseConfig.redacted_url`] instead.
        password (`Secret | None`): The password given directly in
            `NEST_DATABASE_PASSWORD`. It is passed to libpq as its own keyword, never
            spliced into the URL, so any character is safe.
        password_file (`str | None`): File whose contents are the password.
        sslmode (`str | None`): libpq `sslmode` from `NEST_DATABASE_SSLMODE`. `None`
            keeps the URL's own `sslmode`, or libpq's default (`prefer`). Defaults to
            `verify-full` when only a CA file is given.
        sslrootcert (`str | None`): CA bundle used to verify the server certificate:
            `NEST_DATABASE_SSLROOTCERT`, or else `NEST_DATABASE_INTERNAL_CA_FILE` when
            that file exists.
        sslcert (`str | None`): Client certificate for certificate authentication.
        sslkey (`str | None`): Client private key. Must not be readable by others.
        sslrootcert_data, sslcert_data (`str | None`): The CA bundle and client
            certificate given inline. libpq needs files, so [`db.Database`] writes them
            to a private runtime directory.
        sslkey_data (`Secret | None`): The client private key given inline, written
            the same way with mode `0600`.
        tls_required (`bool`): `NEST_DATABASE_TLS_REQUIRED`: only a verified, encrypted
            connection is acceptable. Configuration then requires `sslmode=verify-full`
            and an explicit CA, and [`db.Database`] refuses any connection that
            `pg_stat_ssl` does not report as encrypted. Defaults to `False`.
        pool_min_size (`int`): Connections the pool keeps open.
        pool_max_size (`int`): Most connections the pool opens.
        connect_timeout (`float`): Seconds to wait for a new connection.
        pool_timeout (`float`): Seconds a request waits for a free pooled connection.
    """

    url: Secret
    password_file: str | None = None
    sslmode: str | None = None
    sslrootcert: str | None = None
    sslcert: str | None = None
    sslkey: str | None = None
    password: Secret | None = None
    sslrootcert_data: str | None = None
    sslcert_data: str | None = None
    sslkey_data: Secret | None = None
    tls_required: bool = False
    pool_min_size: int = DEFAULT_DATABASE_POOL_MIN_SIZE
    pool_max_size: int = DEFAULT_DATABASE_POOL_MAX_SIZE
    connect_timeout: float = DEFAULT_DATABASE_CONNECT_TIMEOUT
    pool_timeout: float = DEFAULT_DATABASE_POOL_TIMEOUT

    @property
    def redacted_url(self) -> str:
        """The URL with its password and query string replaced by `***`."""
        return redact_url(self.url.reveal())

    @property
    def effective_sslmode(self) -> str | None:
        """The `sslmode` libpq will use, or `None` for libpq's default."""
        if self.sslmode is not None:
            return self.sslmode
        values = parse_qs(urlsplit(self.url.reveal()).query).get("sslmode")
        return values[-1] if values else None

    def summary(self) -> dict[str, object]:
        """
        Returns a log-safe description of the database settings.

        Returns:
            `dict[str, object]`: Settings with the password and query masked.
        """
        return {
            "url": self.redacted_url,
            "password": "***" if self.password else None,
            "password_file": self.password_file,
            "sslmode": self.effective_sslmode,
            "sslrootcert": "inline" if self.sslrootcert_data else self.sslrootcert,
            "sslcert": "inline" if self.sslcert_data else self.sslcert,
            "tls_required": self.tls_required,
            "pool_min_size": self.pool_min_size,
            "pool_max_size": self.pool_max_size,
        }


@dataclass(frozen=True)
class SMTPConfig:
    """
    SMTP transport settings. Every connection is encrypted and the server
    certificate and host name are always verified; there is no plaintext mode.

    Attributes:
        host (`str`): SMTP server (relay or submission) host name. Certificates are
            checked against this name.
        port (`int`): Server port: 587 for STARTTLS or 465 for implicit TLS by default.
        tls_mode (`str`): `"starttls"` (upgrade a plain connection, and fail when the
            server does not offer STARTTLS) or `"implicit"` (TLS from the first byte).
        username (`str | None`): Login name, or `None` for a relay that needs no
            authentication.
        password (`Secret | None`): Inline password from `NEST_SMTP_PASSWORD`.
        password_file (`str | None`): File holding the password, re-read on each
            connection so a rotated secret applies without a restart.
        ca_file (`str | None`): PEM CA bundle that replaces the system roots, for a
            relay with a private CA. Verification is never disabled.
        ca_data (`str | None`): The same CA bundle given inline in `NEST_SMTP_CA`.
        timeout (`float`): Seconds for the connection and each SMTP command.
    """

    host: str
    port: int
    tls_mode: str = "starttls"
    username: str | None = None
    password: Secret | None = None
    password_file: str | None = None
    ca_file: str | None = None
    timeout: float = DEFAULT_SMTP_TIMEOUT
    ca_data: str | None = None

    def read_password(self) -> str | None:
        """Returns the current password, reading the file when one is set. Never log it."""
        if self.password_file is not None:
            return read_secret_line("NEST_SMTP_PASSWORD_FILE", self.password_file)
        return self.password.reveal() if self.password is not None else None


@dataclass(frozen=True)
class EmailConfig:
    """
    Optional outbound email delivery. Present only when `NEST_EMAIL_ENABLED=true`.

    Attributes:
        provider (`str`): Transport; only `"smtp"`.
        sender (`str`): `NEST_EMAIL_FROM`, such as `Nest <nest@example.com>`. Used as
            the `From` header and the envelope sender. It must be an address the SMTP
            account may send as and whose domain publishes SPF/DKIM/DMARC.
        sender_address (`str`): The bare address part of `sender`.
        public_url (`str`): `NEST_PUBLIC_URL`, the base of every link in a message.
        smtp (`SMTPConfig`): Transport settings.
        max_attempts (`int`): Delivery attempts per message before it is `failed`.
        retry_delay (`float`): Seconds before the first retry; doubles per attempt.
        retry_max_delay (`float`): Longest wait between attempts.
        poll_interval (`float`): Seconds between outbox scans.
        timezone (`ZoneInfo`): `NEST_EMAIL_TIMEZONE`, the IANA zone every time in a
            message is printed in, next to UTC ([`mail.email_time`]).
    """

    sender: str
    sender_address: str
    public_url: str
    smtp: SMTPConfig
    provider: str = "smtp"
    max_attempts: int = DEFAULT_EMAIL_MAX_ATTEMPTS
    retry_delay: float = DEFAULT_EMAIL_RETRY_DELAY
    retry_max_delay: float = DEFAULT_EMAIL_RETRY_MAX_DELAY
    poll_interval: float = DEFAULT_EMAIL_POLL_INTERVAL
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo(DEFAULT_EMAIL_TIMEZONE))

    def summary(self) -> dict[str, object]:
        """
        Returns a log-safe description of the email settings.

        Returns:
            `dict[str, object]`: Settings with the password replaced by `***`.
        """
        return {
            "provider": self.provider,
            "from": self.sender_address,
            "public_url": self.public_url,
            "smtp_host": self.smtp.host,
            "smtp_port": self.smtp.port,
            "smtp_tls": self.smtp.tls_mode,
            "smtp_username": self.smtp.username,
            "smtp_password": "***" if self.smtp.password else None,
            "smtp_password_file": self.smtp.password_file,
            "smtp_ca_file": "inline" if self.smtp.ca_data else self.smtp.ca_file,
            "max_attempts": self.max_attempts,
            "timezone": self.timezone.key,
        }


@dataclass(frozen=True)
class SessionPolicy:
    """
    Lifetimes of browser sessions, in seconds.

    Attributes:
        access_token_ttl (`float`): `NEST_AUTH_ACCESS_TOKEN_TTL`, how long an access
            token is accepted. Short, because it is presented on every request.
        refresh_ttl (`float`): `NEST_AUTH_REFRESH_TTL`, how long a refresh session
            stays usable without being refreshed. Each refresh rotates it and starts
            this period again.
        max_lifetime (`float`): `NEST_AUTH_SESSION_MAX_LIFETIME`, how long after
            sign-in the session ends however often it is refreshed. The User then
            signs in again.
    """

    access_token_ttl: float = DEFAULT_ACCESS_TOKEN_TTL
    refresh_ttl: float = DEFAULT_REFRESH_TTL
    max_lifetime: float = DEFAULT_SESSION_MAX_LIFETIME

    def __post_init__(self):
        if not 0 < self.access_token_ttl <= self.refresh_ttl <= self.max_lifetime:
            raise ValueError(
                "Session lifetimes must satisfy 0 < access_token_ttl <= refresh_ttl <= max_lifetime"
            )

    def summary(self) -> dict[str, float]:
        """Returns the lifetimes for logging."""
        return {
            "access_token_ttl": self.access_token_ttl,
            "refresh_ttl": self.refresh_ttl,
            "max_lifetime": self.max_lifetime,
        }


@dataclass(frozen=True)
class ConsoleConnectConfig:
    """
    The connection profiles the Management Console's *Connect to Project* panel
    offers (G02c), set by the operator; a user can never enter an endpoint there.

    Without any setting the panel offers no profile: it explains how to install the
    SDK and sign in, and that the operator has not published connection settings.

    Attributes:
        controller_address (`str | None`): `NEST_CONSOLE_CONTROLLER_ADDRESS`, the
            Controller's `host:port` on the private network its users reach it on
            (such as the Tailnet MagicDNS name), shown first.
        controller_tls (`bool | None`): `NEST_CONSOLE_CONTROLLER_TLS`, whether that
            address serves TLS. Required with a non-loopback address; `false` only for
            an encrypted, access-controlled private network such as a Tailnet.
        hosted_profile (`str`): `NEST_CONSOLE_HOSTED_PROFILE`: `off` (the default) or
            `pilot`, which also offers `NEST_PROFILE=hosted`, labelled as a pilot. Only
            for the hosted sign-in origin, and only once the operator has approved the
            gateway pilot, and only to Users it approved (`nest-db pilot`). With
            [`config.HOSTED_PROFILE_DEFAULT`] on (since v0.1.0a5) it is labelled as
            the SDK's default, which needs no setting; this setting never changes
            the SDK.
        install_ref (`str`): `NEST_CONSOLE_INSTALL_REF`, the Git ref of the install
            command the panel shows: `main` (the default, for a Main deployment) or a
            release tag such as `v0.1.0a5` (for a Release deployment). Unset, it is the
            release tag the image was built from (`NEST_BUILD_TAG`), else on the
            `release` build channel `v` plus the package version (#424), else `main`.
        build_revision (`str | None`): `NEST_BUILD_REVISION`, the full commit the
            Controller image was built from (set by the image build, not by the
            operator), or `None` when the build did not record it. With
            `install_ref` left at `main`, the panel installs this commit instead.
        languages (`tuple[str, ...]`): `NEST_CONSOLE_LANGUAGES`, the Console's
            languages, from [`config.CONSOLE_LOCALES`]: all of them by default
            (`en,zh-TW`), or `en` alone. English is always offered. With English alone
            the Console shows no language choice and ignores the browser's
            `Accept-Language`.
    """

    controller_address: str | None = None
    controller_tls: bool | None = None
    hosted_profile: str = "off"
    install_ref: str = "main"
    build_revision: str | None = None
    languages: tuple[str, ...] = CONSOLE_LOCALES

    @property
    def install_pin(self) -> str:
        """
        The Git ref the panel's install command names: the release tag when
        `install_ref` is one, else the Controller's own `build_revision`, else
        `main` (the development build, which can be newer than this Controller).
        """
        if self.install_ref != "main":
            return self.install_ref
        return self.build_revision or "main"

    @property
    def install_source(self) -> str:
        """What [`config.ConsoleConnectConfig.install_pin`] is: `tag`, `revision` or `main`."""
        if self.install_ref != "main":
            return "tag"
        return "revision" if self.build_revision else "main"

    def summary(self) -> dict[str, object]:
        """Returns a log-safe description of the Console's connection profiles."""
        return {
            "controller_address": self.controller_address,
            "controller_tls": self.controller_tls,
            "hosted_profile": self.hosted_profile,
            "install_ref": self.install_ref,
            "build_revision": self.build_revision,
            "languages": list(self.languages),
        }


@dataclass(frozen=True)
class GoogleAuthConfig:
    """
    Google sign-in settings. Present only when `NEST_GOOGLE_CLIENT_ID` is set.

    Attributes:
        client_id (`str`): OAuth client ID from the Google Cloud console. ID tokens
            must name it as their audience.
        client_secret (`Secret | None`): Inline secret from `NEST_GOOGLE_CLIENT_SECRET`.
        client_secret_file (`str | None`): File holding the secret, re-read on each
            code exchange so a rotated secret applies without a restart.
        redirect_url (`str`): `NEST_GOOGLE_REDIRECT_URL`, the exact callback URL
            registered with Google. The auth listener serves its path.
        http_bind (`str`): `NEST_AUTH_HTTP_BIND`, the auth listener's `host:port`.
        sessions ([`config.SessionPolicy`]): Browser session lifetimes.
        console ([`config.ConsoleConnectConfig`]): The connection profiles the
            Management Console offers.
        legacy_origins (`tuple[str, ...]`): `NEST_AUTH_LEGACY_ORIGINS`, earlier
            sign-in origins this listener still answers during an origin migration
            (see *Move the sign-in origin*). Their browser pages redirect to the
            canonical origin (the redirect URL's) by `GET` only, their session
            cookies are never accepted for the API or refreshed, and the CLI's JSON
            routes keep working for older clients.
    """

    client_id: str
    redirect_url: str
    client_secret: Secret | None = None
    client_secret_file: str | None = None
    http_bind: str = DEFAULT_AUTH_HTTP_BIND
    sessions: SessionPolicy = field(default_factory=SessionPolicy)
    console: ConsoleConnectConfig = field(default_factory=ConsoleConnectConfig)
    legacy_origins: tuple[str, ...] = ()

    @property
    def origin(self) -> str:
        """The sign-in origin: the scheme and host of the redirect URL."""
        parts = urlsplit(self.redirect_url)
        return f"{parts.scheme}://{parts.netloc}"

    def read_client_secret(self) -> str:
        """Returns the current client secret, reading the file when one is set. Never log it."""
        if self.client_secret_file is not None:
            return read_secret_line("NEST_GOOGLE_CLIENT_SECRET_FILE", self.client_secret_file)
        assert self.client_secret is not None
        return self.client_secret.reveal()

    @property
    def secure_cookies(self) -> bool:
        """Whether cookies get the `Secure` attribute: `True` for an `https://` redirect URL."""
        return self.redirect_url.startswith("https://")

    def summary(self) -> dict[str, object]:
        """
        Returns a log-safe description of the Google sign-in settings.

        Returns:
            `dict[str, object]`: Settings with the client secret replaced by `***`.
        """
        return {
            "client_id": self.client_id,
            "client_secret": "***" if self.client_secret else None,
            "client_secret_file": self.client_secret_file,
            "redirect_url": self.redirect_url,
            "http_bind": self.http_bind,
            "sessions": self.sessions.summary(),
            "console": self.console.summary(),
            "legacy_origins": list(self.legacy_origins),
        }


@dataclass(frozen=True)
class WorkloadIdentityConfig:
    """
    CI workload identity (B09). Present only when `NEST_WORKLOAD_OIDC_AUDIENCE` is set.

    The auth listener then exchanges a GitHub Actions OIDC token for a short-lived
    service session, when the token matches a service principal's trust policy
    (see *CI workload identity*). Which repositories, refs, workflows and
    environments are trusted is the operator's, in the database; nothing here
    widens it.

    Attributes:
        audience (`str`): `NEST_WORKLOAD_OIDC_AUDIENCE`: the exact `aud` a workload
            token must carry, and every trust policy must name. Choose one unique to
            this deployment, such as its auth URL.
        token_ttl (`float`): `NEST_WORKLOAD_TOKEN_TTL`: seconds a service session
            lasts, 60 to 3600. It is never refreshed.
        service_execution (`bool`): `NEST_SERVICE_EXECUTION=enabled`: whether a
            service principal's `run.*` grants are honoured on this Controller (D10).
            Off by default, so grants recorded before an operator opts in (B09 took
            `run.*` as "recorded only") give no HPC authority; every execution RPC
            then refuses a service session with `noninteractive_auth_unavailable`.
        session_limit_max (`int`): `NEST_SERVICE_SESSION_LIMIT_MAX`: the most
            `max_active_sessions` a Project's Owners and Admins may give a service
            principal from the Console, 1 to 100. `nest-db` is not bound by it.
    """

    audience: str
    token_ttl: float = DEFAULT_WORKLOAD_TOKEN_TTL
    service_execution: bool = False
    session_limit_max: int = DEFAULT_SERVICE_SESSION_LIMIT_MAX

    def summary(self) -> dict[str, object]:
        """Returns a log-safe description; nothing here is secret."""
        return {
            "audience": self.audience,
            "token_ttl": self.token_ttl,
            "service_execution": self.service_execution,
            "session_limit_max": self.session_limit_max,
        }


DEFAULT_GRPC_MAX_WORKERS = 4
DEFAULT_GRPC_MAX_CONCURRENT_RPCS = 32
DEFAULT_GRPC_MAX_MESSAGE_BYTES = 4 * 1024 * 1024
"""gRPC's own default receive limit, which the SDK also uses (see the H06 contract)."""
MAX_GRPC_MESSAGE_BYTES = 64 * 1024 * 1024
DEFAULT_GRPC_MAX_METADATA_BYTES = 16 * 1024
DEFAULT_GRPC_PEER_RATE = 600
DEFAULT_GRPC_USER_RATE = 300


def default_grpc_burst(rate: int) -> int:
    """
    The token-bucket burst a gRPC rate limit of `rate` calls a minute has without
    `NEST_GRPC_RATE_BURST_PER_*`: a tenth of a minute's worth, and at least 5.
    """
    return max(5, rate // 10)


MAX_LIMIT = 1_000_000
"""Upper bound of every count limit: a limit is always bounded, never unlimited."""

DEFAULT_LIMIT_ACTIVE_PER_USER = 8
DEFAULT_LIMIT_ACTIVE_PER_PROJECT = 32
DEFAULT_LIMIT_ACTIVE_PER_PLATFORM = 128
# The size limits default to MAX_LIMIT: Nest adds no usage cap stricter than Slurm's own
# account and QoS limits unless the operator sets one. A request Slurm could never start
# is refused by the Platform's shape checks instead (see `PlatformProfile`).
DEFAULT_LIMIT_CPU_PER_REQUEST = MAX_LIMIT
DEFAULT_LIMIT_GPU_PER_REQUEST = MAX_LIMIT
DEFAULT_LIMIT_NODES_PER_REQUEST = MAX_LIMIT
DEFAULT_LIMIT_CPU_PER_PROJECT = MAX_LIMIT
DEFAULT_LIMIT_GPU_PER_PROJECT = MAX_LIMIT
DEFAULT_LIMIT_WALLTIME = "1-00:00:00"
MAX_CALL_MEMORY_MB = MAX_LIMIT * 100
"""Largest memory per node, in MiB (about 95 TiB), a call may ask for or
`NEST_LIMIT_MEMORY_PER_NODE` may be set to: a request is always bounded."""
DEFAULT_LIMIT_MEMORY_PER_NODE_MB = MAX_CALL_MEMORY_MB
DEFAULT_LIMIT_SUBMISSIONS_PER_MINUTE = 30
DEFAULT_LIMIT_ENVIRONMENT_BUILDS = 2
DEFAULT_LIMIT_PACKAGE_DOWNLOADS = 4
MAX_LIMIT_PACKAGE_DOWNLOADS = 64
"""Largest `NEST_LIMIT_PACKAGE_DOWNLOADS`: each download holds a thread."""
PACKAGE_SLOT_SECONDS = 600.0
"""How long an admitted run waits for a package download slot. No setting changes it."""
DEFAULT_PACKAGE_DOWNLOAD_TIMEOUT = 7200.0
MIN_PACKAGE_DOWNLOAD_TIMEOUT = 2 * PACKAGE_SLOT_SECONDS
"""Smallest `NEST_PACKAGE_DOWNLOAD_TIMEOUT`. It covers the wait for a slot too, and a
shorter one would end that wait early, as if a download had taken too long."""
MAX_PACKAGE_DOWNLOAD_TIMEOUT = 86400.0
MIN_SUBMISSION_WITH_STORE = 600.0
"""With a wheel store, the least time in seconds that restart recovery allows for the
environment build ([`controller.recovery_threshold`]): checking one large wheel takes up to
this long, whatever `NEST_ENVIRONMENT_TIMEOUT` is."""
BATCH_SCRIPT_MODES = ("trusted", "refuse")
ADMISSION_POLICIES = ("bounded", "slurm")
"""`NEST_ADMISSION_POLICY`: whether Nest enforces its own compute quotas (`bounded`)
or leaves compute allocation to Slurm's associations, QoS and partitions (`slurm`)."""
COMPUTE_QUOTAS = (
    "active_per_user",
    "active_per_project",
    "active_per_platform",
    "cpu_per_request",
    "gpu_per_request",
    "nodes_per_request",
    "cpu_per_project",
    "gpu_per_project",
    "walltime_seconds",
    "memory_per_node_mb",
)
"""The Nest compute quotas `NEST_ADMISSION_POLICY=slurm` does not enforce. The other
limits (`submissions_per_minute`, `environment_builds`, `batch_scripts`) protect the
Controller and apply under either policy."""
COMPUTE_QUOTA_SETTINGS = (
    "NEST_LIMIT_ACTIVE_PER_USER",
    "NEST_LIMIT_ACTIVE_PER_PROJECT",
    "NEST_LIMIT_ACTIVE_PER_PLATFORM",
    "NEST_LIMIT_CPU_PER_REQUEST",
    "NEST_LIMIT_GPU_PER_REQUEST",
    "NEST_LIMIT_NODES_PER_REQUEST",
    "NEST_LIMIT_CPU_PER_PROJECT",
    "NEST_LIMIT_GPU_PER_PROJECT",
    "NEST_LIMIT_WALLTIME",
    "NEST_LIMIT_MEMORY_PER_NODE",
)

PUBLIC_GATEWAY_IDLE_TIMEOUT = 1200.0
"""Seconds the public gateway (`deploy/public-grpc/envoy.yaml`, `stream_idle_timeout`)
lets a call send nothing. A pilot `Execute` must answer before it (H06)."""

PUBLIC_GATEWAY_DEADLINE_MAX = 1200.0
"""The longest deadline, in seconds, the public gateway honors
(`deploy/public-grpc/envoy.yaml`, `max_stream_duration.grpc_timeout_header_max`).
A call with a longer `grpc-timeout` is still ended at this limit, with time left,
so the SDK refuses a longer `NEST_RPC_TIMEOUT` for the Cerulean-hosted gateways
(see [`config.is_public_gateway`])."""
"""`NEST_LIMIT_BATCH_SCRIPTS`: how admission treats `SubmitJob` scripts, whose own
`#SBATCH` directives Nest cannot bound."""


def slurm_time_seconds(value: str) -> int | None:
    """
    The length of a Slurm `--time` value in seconds, or `None` if it is not one.

    Accepts Slurm's forms `M`, `M:S`, `H:M:S`, `D-H`, `D-H:M` and `D-H:M:S`.
    `UNLIMITED`, `INFINITE` and anything else are not a bounded time, so `None`.
    """
    value = value.strip()
    if not _SLURM_TIME.fullmatch(value):
        return None
    days = 0
    if "-" in value:
        day_text, value = value.split("-", 1)
        days = int(day_text)
        parts = [int(p) for p in value.split(":")]
        hours, minutes, seconds = (parts + [0, 0])[:3]
    else:
        parts = [int(p) for p in value.split(":")]
        if len(parts) == 1:
            hours, minutes, seconds = 0, parts[0], 0
        elif len(parts) == 2:
            hours, minutes, seconds = 0, parts[0], parts[1]
        else:
            hours, minutes, seconds = parts
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


CALL_TIME_MAX_LENGTH = 32
"""Longest per-call time string a Controller accepts (`ExecuteRequest.time`)."""


def check_call_time(value: str) -> str:
    """
    Validates the Slurm time limit asked for one function call (`@nest.remote(time=...)`,
    `ExecuteRequest.time`) and returns it unchanged.

    It must be a bounded, positive Slurm `--time` value in ASCII digits, such as
    `120` (minutes), `2:00:00` or `1-00:00:00`. `0`, `UNLIMITED` and `INFINITE`
    mean no limit in Slurm and are refused: a call always runs bounded.

    Raises:
        `ValueError`: If it is not such a value.
    """
    if (
        not value
        or len(value) > CALL_TIME_MAX_LENGTH
        or not value.isascii()
        or value != value.strip()
    ):
        raise ValueError(
            f"time must be a Slurm time limit such as '2:00:00', '120' (minutes) or "
            f"'1-00:00:00', got {value!r}"
        )
    seconds = slurm_time_seconds(value)
    if seconds is None:
        raise ValueError(
            f"time must be a Slurm time limit such as '2:00:00', '120' (minutes) or "
            f"'1-00:00:00', got {value!r}; UNLIMITED is not accepted"
        )
    if seconds <= 0:
        raise ValueError("time must be positive; 0 (no time limit) is not accepted")
    return value


CALL_MEMORY_MAX_LENGTH = 16
"""Longest per-call memory string a Controller accepts (`ExecuteRequest.memory`)."""

_CALL_MEMORY = re.compile(r"([0-9]{1,12})([MGT]?)", re.IGNORECASE)
_CALL_MEMORY_MIB = {"": 1, "M": 1, "G": 1024, "T": 1024 * 1024}


def call_memory_mb(value: str, name: str = "memory") -> int:
    """
    The memory per node, in MiB, of a Slurm `--mem` size asked for one function
    call (`@nest.remote(memory=...)`, `ExecuteRequest.memory`).

    It must be a positive whole number of MiB in ASCII digits with an optional
    `M`, `G` or `T` suffix (either case; no suffix means MiB, as in `sbatch
    --mem`), such as `4096M`, `32G` or `1T`, and at most
    [`config.MAX_CALL_MEMORY_MB`]. `0` (all of a node's memory in Slurm), `K`
    sizes, fractions, spaces and Slurm's `mem-per-cpu`/`mem-per-gpu` forms are
    refused.

    Args:
        value (`str`): The size.
        name (`str`, *optional*, defaults to `"memory"`): What it is, for the error.

    Raises:
        `ValueError`: If it is not such a size.
    """
    match = (
        _CALL_MEMORY.fullmatch(value)
        if value and len(value) <= CALL_MEMORY_MAX_LENGTH and value.isascii()
        else None
    )
    if match is None:
        raise ValueError(
            f"{name} must be a Slurm memory size per node such as '32G', '4096M' or '1T', "
            f"got {value!r}"
        )
    mib = int(match.group(1)) * _CALL_MEMORY_MIB[match.group(2).upper()]
    if mib <= 0:
        raise ValueError(f"{name} must be positive; 0 (all of a node's memory) is not accepted")
    if mib > MAX_CALL_MEMORY_MB:
        raise ValueError(f"{name} must be at most {MAX_CALL_MEMORY_MB}M, got {value!r}")
    return mib


def check_call_memory(value: str) -> str:
    """
    Validates the memory per node asked for one function call (see
    [`config.call_memory_mb`]) and returns it unchanged.

    Raises:
        `ValueError`: If it is not a positive, bounded Slurm memory size.
    """
    call_memory_mb(value)
    return value


JOB_NAME_PREFIX = "nest-"
"""Prefix of every worker job's Slurm name, so operators can tell Nest jobs apart in
`squeue`. A call's own `job_name` cannot remove it."""

WORKER_JOB_NAME = "nest-worker"
"""Slurm name of a worker job whose call sets no `job_name` (the worker script's own
`#SBATCH --job-name`)."""

CALL_JOB_NAME_MAX_LENGTH = 64
"""Most characters of a call's own `job_name`, not counting [`config.JOB_NAME_PREFIX`]."""

_CALL_JOB_NAME = re.compile(rf"[A-Za-z0-9._-]{{1,{CALL_JOB_NAME_MAX_LENGTH}}}")


def slurm_job_name(value: str, name: str = "job_name") -> str:
    """
    The Slurm job name (`sbatch --job-name`) of a worker job whose call asks for
    `value` (`@nest.remote(job_name=...)`, `ExecuteRequest.job_name`).

    The name is always [`config.JOB_NAME_PREFIX`] followed by the caller's part.
    A `value` that already starts with `nest-` is that name as written, so
    `"train"` and `"nest-train"` both name the job `nest-train`; the prefix is
    never doubled and never removed. The caller's part (`value` without a leading
    `nest-`) must be 1 to [`config.CALL_JOB_NAME_MAX_LENGTH`] ASCII letters,
    digits, `.`, `_` or `-`, so the name is safe on the `sbatch` command line and in
    `squeue` output.

    Args:
        value (`str`): The name the call asks for.
        name (`str`, *optional*, defaults to `"job_name"`): What it is, for the error.

    Returns:
        `str`: The Slurm job name, starting with `nest-`.

    Raises:
        `ValueError`: If the caller's part is empty, too long or has another character.
    """
    part = value.removeprefix(JOB_NAME_PREFIX) if isinstance(value, str) else value
    if not isinstance(part, str) or _CALL_JOB_NAME.fullmatch(part) is None:
        raise ValueError(
            f"{name} must be 1-{CALL_JOB_NAME_MAX_LENGTH} ASCII letters, digits, '.', '_' "
            f"or '-' (Nest adds the {JOB_NAME_PREFIX!r} prefix), got {value!r}"
        )
    return JOB_NAME_PREFIX + part


def check_call_job_name(value: str) -> str:
    """
    Validates the Slurm job name asked for one function call (see
    [`config.slurm_job_name`]) and returns it unchanged.

    Raises:
        `ValueError`: If it is not a valid job name.
    """
    slurm_job_name(value)
    return value


CALL_PARTITION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
"""A Slurm partition name a call may select (`ExecuteRequest.partition`): up to 64
ASCII letters, digits, `_`, `.` and `-`, starting with a letter or digit. A list
(`a,b`) is not a name: one call selects one partition."""

AUTO_PARTITION = "auto"
"""The partition value that asks the Controller to place a call itself. The SDK sends
it only to a Controller whose `GetCapabilities` lists `partition_auto` (one that
admits through the Execution Registry against a verified capability inventory);
anywhere else the call is refused before anything is sent, never run on the default
partition instead."""


def check_call_partition(value: str) -> str:
    """
    Checks the syntax of the Slurm partition selected for one function call
    (`@nest.remote(partition=...)`, `ExecuteRequest.partition`) and returns it
    unchanged. Whether the partition exists, and whether the caller may use it,
    is for the Controller to decide.

    Raises:
        `ValueError`: If it is not a single partition name (see
            [`config.CALL_PARTITION`]).
    """
    if not value.isascii() or not CALL_PARTITION.fullmatch(value):
        raise ValueError(
            "partition must be one Slurm partition name: 1 to 64 ASCII letters, digits, "
            f"'_', '.' or '-', starting with a letter or digit; got {value[:80]!r}"
        )
    return value


Network = IPv4Network | IPv6Network


@dataclass(frozen=True)
class RpcPolicy:
    """
    Bounds and abuse controls of the gRPC listener (H07). See *Public API security*.

    Attributes:
        max_workers (`int`): `NEST_GRPC_MAX_WORKERS`: RPC worker threads.
        max_concurrent_rpcs (`int`): `NEST_GRPC_MAX_CONCURRENT_RPCS`: RPCs running
            or queued at once; more are refused with `RESOURCE_EXHAUSTED`. At least
            `max_workers`.
        max_message_bytes (`int`): `NEST_GRPC_MAX_MESSAGE_BYTES`: largest request or
            response message, after decompression.
        max_metadata_bytes (`int`): `NEST_GRPC_MAX_METADATA_BYTES`: largest request
            metadata.
        peer_rate (`int`): `NEST_GRPC_RATE_LIMIT_PER_PEER`: calls per minute from one
            client address, before authentication. `0` turns it off.
        user_rate (`int`): `NEST_GRPC_RATE_LIMIT_PER_USER`: calls per minute by one
            authenticated Nest User. `0` turns it off.
        peer_burst (`int | None`): `NEST_GRPC_RATE_BURST_PER_PEER`: calls one client
            address may send back to back before the rate applies. `None` is
            [`config.default_grpc_burst`] of `peer_rate`.
        user_burst (`int | None`): `NEST_GRPC_RATE_BURST_PER_USER`: the same for one
            authenticated Nest User.
        allowed_peers (`tuple[Network, ...]`): `NEST_GRPC_ALLOWED_PEERS`: when set,
            only connections from these networks (the gateway's) are served.
        trusted_proxies (`tuple[Network, ...]`): `NEST_GRPC_TRUSTED_PROXIES`: the
            gateways whose `x-forwarded-for` names the client address. Without
            one, `x-forwarded-for` is ignored.
        local_execution (`bool`): `NEST_CONTROLLER_LOCAL_EXECUTION`: whether an
            authenticated Controller with `NEST_EXECUTOR=local` may deserialize and
            run calls in its own process. Defaults to true only on a loopback
            listener.
    """

    max_workers: int = DEFAULT_GRPC_MAX_WORKERS
    max_concurrent_rpcs: int = DEFAULT_GRPC_MAX_CONCURRENT_RPCS
    max_message_bytes: int = DEFAULT_GRPC_MAX_MESSAGE_BYTES
    max_metadata_bytes: int = DEFAULT_GRPC_MAX_METADATA_BYTES
    peer_rate: int = DEFAULT_GRPC_PEER_RATE
    user_rate: int = DEFAULT_GRPC_USER_RATE
    peer_burst: int | None = None
    user_burst: int | None = None
    allowed_peers: tuple[Network, ...] = ()
    trusted_proxies: tuple[Network, ...] = ()
    local_execution: bool = True

    def summary(self) -> dict[str, object]:
        return {
            "max_workers": self.max_workers,
            "max_concurrent_rpcs": self.max_concurrent_rpcs,
            "max_message_bytes": self.max_message_bytes,
            "max_metadata_bytes": self.max_metadata_bytes,
            "peer_rate": self.peer_rate,
            "user_rate": self.user_rate,
            "peer_burst": self.peer_burst or default_grpc_burst(self.peer_rate),
            "user_burst": self.user_burst or default_grpc_burst(self.user_rate),
            "allowed_peers": [str(n) for n in self.allowed_peers],
            "trusted_proxies": [str(n) for n in self.trusted_proxies],
            "local_execution": self.local_execution,
        }


@dataclass(frozen=True)
class AdmissionLimits:
    """
    Server-enforced trusted-pilot admission limits (F02a), checked by the Execution
    Registry in the transaction that records each attempt. See *Admission limits*.

    Every limit is a positive bound. Under `policy="slurm"` the compute quotas
    ([`config.COMPUTE_QUOTAS`]) are not enforced; the rest still are.

    Attributes:
        policy (`str`): `NEST_ADMISSION_POLICY`. `bounded` (the default) enforces
            every limit below. `slurm` leaves compute allocation to Slurm's
            associations, QoS and partition limits: it skips the active-attempt,
            per-request and per-Project CPU/GPU quotas, and still enforces
            `submissions_per_minute`, `environment_builds` and `batch_scripts`,
            and still records every attempt's reservation. Trusted deployments only.
        active_per_user, active_per_project, active_per_platform (`int`):
            `NEST_LIMIT_ACTIVE_PER_USER`, `_PER_PROJECT`, `_PER_PLATFORM`: live
            attempts (submitting, submitted, running or unknown) at once.
        cpu_per_request, gpu_per_request (`int`): `NEST_LIMIT_CPU_PER_REQUEST`,
            `NEST_LIMIT_GPU_PER_REQUEST`: most CPUs and GPUs one request reserves in
            total, across all its nodes and tasks.
        nodes_per_request (`int`): `NEST_LIMIT_NODES_PER_REQUEST`: most nodes one
            request asks for.
        cpu_per_project, gpu_per_project (`int`): `NEST_LIMIT_CPU_PER_PROJECT`,
            `NEST_LIMIT_GPU_PER_PROJECT`: CPUs and GPUs reserved by a Project's live
            attempts together.

        The size limits (CPU, GPU and nodes) default to [`config.MAX_LIMIT`], so
        Nest leaves usage to Slurm's account and QoS limits unless the operator
        sets a stricter bound.
        walltime_seconds (`int`): `NEST_LIMIT_WALLTIME` (a Slurm time): longest
            `--time` an attempt may run with.
        memory_per_node_mb (`int`): `NEST_LIMIT_MEMORY_PER_NODE` (a Slurm memory
            size), in MiB: most `--mem` a worker job may ask for on each node,
            whether the call set `memory=` or the Platform's `MEMORY_PER_GPU`
            supplied it. Defaults to [`config.MAX_CALL_MEMORY_MB`]: no Nest cap,
            so Slurm's partition and QoS memory limits decide.
        submissions_per_minute (`int`): `NEST_LIMIT_SUBMISSIONS_PER_MINUTE`: new
            attempts one User may start in any 60 seconds, across replicas.
        environment_builds (`int`): `NEST_LIMIT_ENVIRONMENT_BUILDS`: environment
            builds one Controller runs at once.
        batch_scripts (`str`): `NEST_LIMIT_BATCH_SCRIPTS`. A `SubmitJob` script's own
            `#SBATCH` directives (nodes, tasks, `--gres`, arrays, ...) can allocate
            more than the request says, and Nest does not read them, so its
            allocation cannot be bounded. `trusted` (the default, as before F02a)
            admits batch jobs, counts them against the active-attempt limits, and
            records their reservation as not quota-enforced (`bounded=false`);
            `refuse` refuses every `SubmitJob`, for a bounded pilot.
    """

    active_per_user: int = DEFAULT_LIMIT_ACTIVE_PER_USER
    active_per_project: int = DEFAULT_LIMIT_ACTIVE_PER_PROJECT
    active_per_platform: int = DEFAULT_LIMIT_ACTIVE_PER_PLATFORM
    cpu_per_request: int = DEFAULT_LIMIT_CPU_PER_REQUEST
    gpu_per_request: int = DEFAULT_LIMIT_GPU_PER_REQUEST
    nodes_per_request: int = DEFAULT_LIMIT_NODES_PER_REQUEST
    cpu_per_project: int = DEFAULT_LIMIT_CPU_PER_PROJECT
    gpu_per_project: int = DEFAULT_LIMIT_GPU_PER_PROJECT
    walltime_seconds: int = slurm_time_seconds(DEFAULT_LIMIT_WALLTIME) or 86_400
    memory_per_node_mb: int = DEFAULT_LIMIT_MEMORY_PER_NODE_MB
    submissions_per_minute: int = DEFAULT_LIMIT_SUBMISSIONS_PER_MINUTE
    environment_builds: int = DEFAULT_LIMIT_ENVIRONMENT_BUILDS
    batch_scripts: str = "trusted"
    policy: str = "bounded"

    def __post_init__(self) -> None:
        for name, value in self.bounds().items():
            if not isinstance(value, int) or not 1 <= value <= MAX_LIMIT * 100:
                raise ValueError(f"Admission limit {name} must be a positive bound, got {value!r}")
        if self.batch_scripts not in BATCH_SCRIPT_MODES:
            raise ValueError(f"batch_scripts must be one of {', '.join(BATCH_SCRIPT_MODES)}")
        if self.policy not in ADMISSION_POLICIES:
            raise ValueError(f"policy must be one of {', '.join(ADMISSION_POLICIES)}")

    @property
    def compute_quotas(self) -> bool:
        """Whether Nest enforces its compute quotas (`policy="bounded"`)."""
        return self.policy == "bounded"

    def summary(self) -> dict[str, object]:
        """The policy and the limits it enforces, for the start and audit records."""
        enforced = {
            name: value
            for name, value in self.bounds().items()
            if self.compute_quotas or name not in COMPUTE_QUOTAS
        }
        return {"policy": self.policy, **enforced, "batch_scripts": self.batch_scripts}

    def bounds(self) -> dict[str, int]:
        """The numeric limits by name."""
        return {
            "active_per_user": self.active_per_user,
            "active_per_project": self.active_per_project,
            "active_per_platform": self.active_per_platform,
            "cpu_per_request": self.cpu_per_request,
            "gpu_per_request": self.gpu_per_request,
            "nodes_per_request": self.nodes_per_request,
            "cpu_per_project": self.cpu_per_project,
            "gpu_per_project": self.gpu_per_project,
            "walltime_seconds": self.walltime_seconds,
            "memory_per_node_mb": self.memory_per_node_mb,
            "submissions_per_minute": self.submissions_per_minute,
            "environment_builds": self.environment_builds,
        }


DEFAULT_ACCOUNTING_INTERVAL = 60.0
"""Seconds between a Platform's Slurm accounting (`sacct`) batch queries (#263)."""
DEFAULT_ACCOUNTING_BATCH = 100
"""Most jobs one Slurm accounting batch query names."""
MAX_ACCOUNTING_BATCH = 500
DEFAULT_ACCOUNTING_DEADLINE = 86400.0
"""Seconds after a job ends that its accounting is retried before it is `unavailable`."""
MIN_OBSERVE_INTERVAL = 10
"""Smallest `NEST_OBSERVE_INTERVAL`, in whole seconds: the shortest wait between two
batched Slurm queries of a Platform's live attempts (#462)."""
MAX_OBSERVE_INTERVAL = 86400
"""Largest `NEST_OBSERVE_INTERVAL`, in whole seconds: a day. Past it the pass is
slower than the recovery sweep, which asks for an idle attempt after 13 minutes."""
DEFAULT_ADMISSION_ABANDON_AFTER = 86400.0
"""
Seconds a `pending` execution without an attempt stays unchanged before the
recovery sweep settles it `failed` (`admission_abandoned`, #349).
"""
MIN_ADMISSION_ABANDON_AFTER = 3600.0
DEFAULT_ARCHIVE_INTERVAL = 60.0
"""Seconds between the run archiver's batches (#392)."""
DEFAULT_ARCHIVE_BATCH = 20
"""Most final attempts one run archive batch archives."""
MAX_ARCHIVE_BATCH = 500
MAX_RETENTION_DAYS = 36500
"""Largest `NEST_RETENTION_DAYS`: a hundred years."""
MAX_ADMISSION_ABANDON_AFTER = 30 * 86400.0
DEFAULT_DISK_HIGH_PERCENT = 85
DEFAULT_DISK_CRITICAL_PERCENT = 95
DEFAULT_SCRATCH_INTERVAL = 600.0
"""Seconds between scratch maintenance passes (#431 Phase 2)."""
MAX_ENV_GC_DAYS = 3650
MIN_SESSION_CLEANUP_INTERVAL = 60.0
"""Shortest `NEST_AUTH_SESSION_CLEANUP_INTERVAL`: a minute."""
MAX_SESSION_CLEANUP_INTERVAL = 30 * 86400.0
"""Longest `NEST_AUTH_SESSION_CLEANUP_INTERVAL`: 30 days."""

_S3_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_S3_REGION = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


DEFAULT_FILES_LINK_SECONDS = 900
"""Seconds a file transfer link works (`NEST_FILES_LINK_SECONDS`): the design of #527
promises at most 15 minutes."""
MIN_FILES_LINK_SECONDS = 60
MAX_FILES_LINK_SECONDS = 900
_FILES_BACKENDS = ("none", "s3")
"""The values `NEST_FILES_BACKEND` takes: `none` and `s3`. The one list of the backends of
file transfer."""

DEFAULT_FILES_PROJECT_BYTES = 500 * 10**9
"""The most bytes the file sets of a Project hold together (`NEST_FILES_PROJECT_BYTES`):
the files and the pages of their manifests. 500 GB is 500 × 10^9 bytes."""
MIN_FILES_PROJECT_BYTES = 1
DEFAULT_FILES_RETENTION_DAYS = 30
"""Days a sealed file set that is not kept stays (`NEST_FILES_RETENTION_DAYS`)."""
MIN_FILES_RETENTION_DAYS = 1
MAX_FILES_RETENTION_DAYS = 90


@dataclass(frozen=True)
class ArchiveS3Config:
    """
    The S3 run archive backend's settings (`NEST_ARCHIVE_S3_*`; see
    [`archive.S3ArchiveStore`]).

    Attributes:
        bucket (`str`), region (`str`): `NEST_ARCHIVE_S3_BUCKET` and `_REGION`.
        endpoint_url (`str | None`): `NEST_ARCHIVE_S3_ENDPOINT`, an `https://` URL of
            an S3-compatible service (`http://` only to a loopback address); AWS
            when unset.
        path_style (`bool`): `NEST_ARCHIVE_S3_PATH_STYLE`.
        prefix (`str | None`): `NEST_ARCHIVE_S3_PREFIX`, a key prefix in the bucket.
        access_key_id (`str`): `NEST_ARCHIVE_S3_ACCESS_KEY_ID`.
        secret_access_key (`Secret`): `NEST_ARCHIVE_S3_SECRET_ACCESS_KEY`, or the
            file named by `NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE`. Never logged.
    """

    bucket: str
    region: str
    access_key_id: str
    secret_access_key: Secret
    endpoint_url: str | None = None
    path_style: bool = False
    prefix: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """The settings without the credentials."""
        return {
            "bucket": self.bucket,
            "region": self.region,
            "endpoint_url": self.endpoint_url,
            "path_style": self.path_style,
            "prefix": self.prefix,
        }


@dataclass(frozen=True)
class ControllerConfig:
    """
    Validated Controller configuration.

    Attributes:
        bind (`str`): Listener address.
        executor (`str`): `"local"` or `"slurm"`.
        log_level (`str`): Logging level name.
        ssh_timeout, result_timeout, environment_timeout, poll_interval (`float`):
            Deadlines in seconds.
        pending_blocked_timeout (`float`): Seconds a job may stay pending for a
            reason it cannot outwait before the Controller stops waiting. `0` stops
            at the first such observation.
        pending_limit_timeout (`float | None`): Seconds a job may stay pending on a
            QoS or association limit before the Controller stops waiting. `0` stops
            at the first such observation; `None` waits until the polling deadline.
        cancel_blocked_jobs (`bool`): Whether to cancel a job the Controller stopped
            waiting for because of its pending reason.
        package_downloads (`int`): `NEST_LIMIT_PACKAGE_DOWNLOADS`: package downloads one
            Controller runs at once for Platforms with a wheel store. One User may lead
            half of them, at least one. Has no effect without a wheel store.
        package_download_timeout (`float`): `NEST_PACKAGE_DOWNLOAD_TIMEOUT`: seconds a run
            may wait for its packages, from its admission, 1,200 to 86,400. Has no effect
            without a wheel store.
        platforms (`Mapping[str, PlatformProfile]`): HPC Platform Profiles by
            Platform ID, read-only.
        default_platform (`str | None`): Platform used for Slurm calls.
        warnings (`tuple[str, ...]`): Deprecated or ignored settings, one message
            each, logged at startup.
        ssh (`SSHPolicy`): SSH policy and Mode B credentials.
        tls (`TLSConfig | None`): Server TLS, or `None` for plaintext.
        public_url (`str | None`): Advertised service URL, logged at startup.
        database (`DatabaseConfig | None`): PostgreSQL settings, or `None` when the
            Controller is stateless.
        email (`EmailConfig | None`): Email delivery settings, or `None` when
            `NEST_EMAIL_ENABLED` is not `true`.
        google (`GoogleAuthConfig | None`): Google sign-in settings, or `None` when
            `NEST_GOOGLE_CLIENT_ID` is unset.
        workload (`WorkloadIdentityConfig | None`): CI workload identity settings,
            or `None` when `NEST_WORKLOAD_OIDC_AUDIENCE` is unset.
        bootstrap_admin_email (`str | None`): `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL`,
            trimmed and lowercased: the Google account that becomes the first
            `platform_admin` at its first verified sign-in. Has no effect once the
            bootstrap has completed.
        auth (`str`): `NEST_CONTROLLER_AUTH`: `session` (the default with a
            database) or `none` (the default without one).
        allow_plaintext (`bool`): `NEST_CONTROLLER_ALLOW_PLAINTEXT`: the operator
            approves plaintext gRPC on a network that is already encrypted, so
            session tokens may be accepted without TLS.
        allowed_projects (`frozenset[str]`): `NEST_PROVIDER_ALLOWED_PROJECTS`:
            Project IDs whose members' Runs the Controller's Provider accepts, or
            `{"*"}` for every Project. Empty, the default, accepts none. Used only
            with `provider_approvals="environment"`.
        provider_approvals (`str`): `NEST_PROVIDER_APPROVALS`: `database` (durable
            approvals read at every submission; see
            [`authz.DatabaseProviderApprovals`]) or `environment`
            (`allowed_projects`, read at start). See [`config.PROVIDER_APPROVAL_MODES`].
        execution_registry (`str`): `NEST_EXECUTION_REGISTRY`: `required` (every
            Slurm submission is admitted through the Execution Registry; see
            [`admission.RegistryAdmission`]) or `legacy` (the trusted Mode A path that
            records only the `jobs` table). `required` is the default with session
            authentication, and the only choice for a Mode B Platform under it;
            `legacy` is the only choice without session authentication.
        legacy_workers (`str`): `NEST_LEGACY_WORKERS`: `refuse` (the default) or
            `allow` a registry-backed `Execute` on a worker script that predates the
            outcome record. See [`config.LEGACY_WORKER_POLICIES`].
        rpc ([`config.RpcPolicy`]): gRPC listener bounds and abuse controls (H07).
        limits ([`config.AdmissionLimits`]): Admission limits the Execution
            Registry enforces (F02a); unused on the legacy path.
        execution_authorities (`tuple[str, ...]`): `NEST_EXECUTION_AUTHORITIES`: the
            execution authorities this deployment permits (D01), in canonical order.
            Only `controller_owned` by default, and on the legacy path.
        public_pilot (`bool`): `NEST_PUBLIC_PILOT`: this Controller is the origin of
            the public gRPC gateway's bounded trusted pilot (H08). Loading the
            configuration then fails unless every pilot requirement holds (see
            [`config.PUBLIC_PILOT_REQUIREMENTS`]).

        worker_bundle (`str | None`): `NEST_WORKER_BUNDLE`: the worker bundle
            directory the Controller delivers to its Platforms (see
            [`worker_bundle.WorkerBundle`]). Unset runs the Platforms' legacy
            `project/` checkouts.
        archive_backend (`str`): `NEST_ARCHIVE_BACKEND`: `none` (the default: no
            run archive, every log is read from the cluster), `s3` (see
            [`archive.S3ArchiveStore`]) or `local` (see
            [`archive.LocalArchiveStore`]; development and tests only).
        archive_local_dir (`str | None`): `NEST_ARCHIVE_LOCAL_DIR`, the local
            backend's directory.
        archive_s3 ([`config.ArchiveS3Config`] | `None`): The S3 backend's settings.
        files_backend (`str`): `NEST_FILES_BACKEND`: `none` (the default) or `s3`, which
            is refused until file transfer is complete (#527).
        files_link_seconds (`int`): `NEST_FILES_LINK_SECONDS`, how long a file transfer
            link works.
        files_project_bytes (`int`): `NEST_FILES_PROJECT_BYTES`, the most bytes the
            file sets of a Project hold together.
        files_retention_days (`int`): `NEST_FILES_RETENTION_DAYS`, the days a sealed
            file set that is not kept stays when its Project sets none.
        archive_interval (`float`), archive_batch (`int`): `NEST_ARCHIVE_INTERVAL`
            and `NEST_ARCHIVE_BATCH` (see [`archive.RunArchiver`]).
        archive_sweep (`bool`): `NEST_ARCHIVE_SWEEP`: delete verified cluster
            copies of archived files (see [`archive.RunSweeper`]). Off by default.
        retention_days (`int | None`): `NEST_RETENTION_DAYS`: days after an attempt
            ended and was archived before the sweep deletes its cluster copies.
            Has an effect only with `archive_sweep`, which requires it.
        input_delete_at_terminal (`bool`): `NEST_INPUT_DELETE_AT_TERMINAL`: delete
            each final attempt's `input.pkl` (see [`scratch.ScratchMaintainer`]).
            Off by default.
        env_gc_days (`int | None`): `NEST_ENV_GC_DAYS`: remove environments unused
            for that many days and stale runtimes; unset (the default) is off.
        disk_check (`bool`): `NEST_DISK_CHECK`: report how full the work file
            systems are. Off by default.
        disk_high_percent (`int`), disk_critical_percent (`int`):
            `NEST_DISK_HIGH_PERCENT` and `NEST_DISK_CRITICAL_PERCENT`, the disk
            check's levels; 85 and 95.
        scratch_interval (`float`): `NEST_SCRATCH_INTERVAL`, seconds between
            scratch maintenance passes; 600.
        session_cleanup_interval (`float | None`): `NEST_AUTH_SESSION_CLEANUP_INTERVAL`,
            seconds between passes that delete the sessions of ended logins (see
            [`session_cleanup.SessionCleaner`]); unset is off.
        observe_interval (`int | None`): `NEST_OBSERVE_INTERVAL`, seconds between
            the batched Slurm queries of the served Platform's live attempts (#462);
            unset (the default) is off. Needs the Execution Registry.

    `providers`, `default_provider`, and `provider` are deprecated read-only aliases
    of `platforms`, `default_platform`, and `platform`.
    """

    bind: str = DEFAULT_CONTROLLER_BIND
    executor: str = "local"
    log_level: str = "INFO"
    ssh_timeout: float = DEFAULT_SSH_TIMEOUT
    result_timeout: float = DEFAULT_RESULT_TIMEOUT
    environment_timeout: float = DEFAULT_ENVIRONMENT_TIMEOUT
    poll_interval: float = DEFAULT_POLL_INTERVAL
    pending_blocked_timeout: float = DEFAULT_PENDING_BLOCKED_TIMEOUT
    pending_limit_timeout: float | None = None
    cancel_blocked_jobs: bool = False
    package_downloads: int = DEFAULT_LIMIT_PACKAGE_DOWNLOADS
    package_download_timeout: float = DEFAULT_PACKAGE_DOWNLOAD_TIMEOUT
    platforms: Mapping[str, PlatformProfile] = field(default_factory=lambda: MappingProxyType({}))
    default_platform: str | None = None
    ssh: SSHPolicy = field(default_factory=SSHPolicy)
    tls: TLSConfig | None = None
    public_url: str | None = None
    database: DatabaseConfig | None = None
    email: EmailConfig | None = None
    google: GoogleAuthConfig | None = None
    workload: WorkloadIdentityConfig | None = None
    bootstrap_admin_email: str | None = None
    auth: str = "none"
    allow_plaintext: bool = False
    allowed_projects: frozenset[str] = frozenset()
    provider_approvals: str = "environment"
    execution_registry: str = "legacy"
    legacy_workers: str = "refuse"
    rpc: RpcPolicy = field(default_factory=RpcPolicy)
    limits: AdmissionLimits = field(default_factory=AdmissionLimits)
    execution_authorities: tuple[str, ...] = ("controller_owned",)
    public_pilot: bool = False
    worker_bundle: str | None = None
    accounting_interval: float = DEFAULT_ACCOUNTING_INTERVAL
    accounting_batch: int = DEFAULT_ACCOUNTING_BATCH
    accounting_deadline: float = DEFAULT_ACCOUNTING_DEADLINE
    observe_interval: int | None = None
    submission_reconcile: bool = True
    admission_abandon_after: float = DEFAULT_ADMISSION_ABANDON_AFTER
    files_backend: str = "none"
    archive_backend: str = "none"
    archive_local_dir: str | None = None
    archive_s3: ArchiveS3Config | None = None
    files_link_seconds: int = DEFAULT_FILES_LINK_SECONDS
    files_project_bytes: int = DEFAULT_FILES_PROJECT_BYTES
    files_retention_days: int = DEFAULT_FILES_RETENTION_DAYS
    archive_interval: float = DEFAULT_ARCHIVE_INTERVAL
    archive_batch: int = DEFAULT_ARCHIVE_BATCH
    archive_sweep: bool = False
    retention_days: int | None = None
    input_delete_at_terminal: bool = False
    env_gc_days: int | None = None
    disk_check: bool = False
    disk_high_percent: int = DEFAULT_DISK_HIGH_PERCENT
    disk_critical_percent: int = DEFAULT_DISK_CRITICAL_PERCENT
    scratch_interval: float = DEFAULT_SCRATCH_INTERVAL
    session_cleanup_interval: float | None = None
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.platforms, MappingProxyType):
            object.__setattr__(self, "platforms", MappingProxyType(dict(self.platforms)))

    @property
    def platform(self) -> PlatformProfile | None:
        """The default Platform Profile, or `None` when no Platform is configured."""
        return self.platforms.get(self.default_platform) if self.default_platform else None

    @property
    def providers(self) -> Mapping[str, PlatformProfile]:
        """Deprecated alias of `platforms`."""
        return self.platforms

    @property
    def default_provider(self) -> str | None:
        """Deprecated alias of `default_platform`."""
        return self.default_platform

    @property
    def provider(self) -> PlatformProfile | None:
        """Deprecated alias of `platform`."""
        return self.platform

    def summary(self) -> dict[str, object]:
        """
        Returns a log-safe description of the configuration.

        Returns:
            `dict[str, object]`: Settings with secrets replaced by `***`.
        """
        return {
            "bind": self.bind,
            "executor": self.executor,
            "log_level": self.log_level,
            "tls": self.tls is not None,
            "public_url": self.public_url,
            "default_platform": self.default_platform,
            "platforms": {
                p.id: {
                    "operator": p.operator,
                    "name": p.display_name,
                    "ssh_mode": p.ssh_mode,
                    "login_nodes": [str(n) for n in p.login_nodes],
                    "account": p.account,
                    "partition": p.partition,
                    "time": p.time,
                    "gpu": p.gpu,
                    "container_executable": p.container_executable,
                    "workdir": p.workdir,
                    "ssh_user": p.ssh_user,
                    "shape": p.shape.summary(),
                    "partitions": [q.summary() for q in p.partitions],
                }
                for p in self.platforms.values()
            },
            "ssh_modes_allowed": list(self.ssh.allowed_modes),
            "ssh_private_key": "***" if self.ssh.private_key else None,
            "ssh_identity_file": self.ssh.identity_file,
            "ssh_known_hosts_file": self.ssh.known_hosts_file,
            "database": self.database.summary() if self.database else None,
            "email": self.email.summary() if self.email else None,
            "google": self.google.summary() if self.google else None,
            "workload": self.workload.summary() if self.workload else None,
            # The address is personal data, so only whether it is set is logged.
            "bootstrap_admin_configured": self.bootstrap_admin_email is not None,
            "auth": self.auth,
            "allow_plaintext": self.allow_plaintext,
            "allowed_projects": sorted(self.allowed_projects),
            "provider_approvals": self.provider_approvals,
            "accounting_interval": self.accounting_interval,
            "accounting_batch": self.accounting_batch,
            "accounting_deadline": self.accounting_deadline,
            "observe_interval": self.observe_interval,
            "submission_reconcile": self.submission_reconcile,
            "admission_abandon_after": self.admission_abandon_after,
            "files_backend": self.files_backend,
            "files_link_seconds": self.files_link_seconds,
            "files_project_bytes": self.files_project_bytes,
            "files_retention_days": self.files_retention_days,
            "archive_backend": self.archive_backend,
            "archive_local_dir": self.archive_local_dir,
            "archive_s3": self.archive_s3.as_dict() if self.archive_s3 else None,
            "archive_interval": self.archive_interval,
            "archive_batch": self.archive_batch,
            "archive_sweep": self.archive_sweep,
            "retention_days": self.retention_days,
            "input_delete_at_terminal": self.input_delete_at_terminal,
            "env_gc_days": self.env_gc_days,
            "disk_check": self.disk_check,
            "disk_high_percent": self.disk_high_percent,
            "disk_critical_percent": self.disk_critical_percent,
            "scratch_interval": self.scratch_interval,
            "session_cleanup_interval": self.session_cleanup_interval,
            "execution_registry": self.execution_registry,
            "legacy_workers": self.legacy_workers,
            "execution_authorities": list(self.execution_authorities),
            "rpc": self.rpc.summary(),
            "limits": self.limits.summary(),
            "public_pilot": self.public_pilot,
        }


@dataclass(frozen=True)
class ClientConfig:
    """
    Validated SDK client configuration.

    Attributes:
        address (`str`): Controller `host:port`.
        rpc_timeout (`float`): `Execute` deadline in seconds.
        tls (`bool`): Whether to use a TLS channel.
        tls_ca_file (`str | None`): PEM roots for TLS. `None` uses gRPC's default roots.
        project_id (`str | None`): `NEST_PROJECT_ID`, the Project calls run in, for
            a Controller with session authentication.
        auth_url (`str | None`): The Nest origin whose stored session (see
            [`login.ensure_session`]) the SDK sends with each call: `NEST_AUTH_URL`,
            or [`config.HOSTED_AUTH_URL`] for the hosted Controller. `None` sends no
            session and never starts a sign-in.
        auth_url_source (`str | None`): Where `auth_url` came from, one of
            [`config.AUTH_URL_SOURCES`].
        profile (`str`): One of [`config.CLIENT_PROFILE_SOURCES`].
        keepalive (`float`): Seconds between HTTP/2 keepalive PINGs; `0` sends none.
            `NEST_CONTROLLER_KEEPALIVE`, else [`config.DEFAULT_HOSTED_KEEPALIVE`]
            for the hosted profile or a public gateway the SDK knows
            ([`config.is_public_gateway`]) and `0` otherwise.
        keepalive_timeout (`float`): `NEST_CONTROLLER_KEEPALIVE_TIMEOUT`, seconds to
            wait for a PING's answer before the connection counts as dead, by
            default [`config.DEFAULT_KEEPALIVE_TIMEOUT`].
        keepalive_without_calls (`bool`): Whether PINGs continue while the channel
            has no open call. Only through the hosted profile or a public gateway
            the SDK knows ([`config.is_public_gateway`]), whose Envoy answers them;
            a Controller reached directly refuses them (H06), and a staging gateway
            named only in `NEST_HOSTED_SESSION_ADDRESS` is treated as direct.
        tls_root_certificates (`bytes | None`): PEM roots of the hosted profile
            (see [`config.HostedProfile`]); `None` everywhere else.
        preferences_file (`str | None`): `NEST_PREFERENCES_FILE`, where the SDK
            keeps each account's chosen Project (no secrets), by default
            `$XDG_CONFIG_HOME/nest/preferences.json`. Saved partition choices
            (`nest partitions use`) live beside it in `partitions.json`, and saved
            GPU type choices (`nest gpu-types use`) in `gpu-types.json`.
        partition (`str | None`): `NEST_PARTITION`, the Slurm partition (or
            [`config.AUTO_PARTITION`]) a call that names none in `@nest.remote`
            runs on; it overrides the saved choice. See
            [`partition_selection.resolve_partition`].
        gpu_type (`str | None`): `NEST_GPU_TYPE`, the GPU type a call that names
            none in `@nest.remote` requires; it overrides the saved choice. See
            [`gpu_type_selection.resolve_gpu_type_choice`].
        service_token (`str | None`): `NEST_SERVICE_TOKEN`, a CI service session
            token (`nest_svc_...`) issued by `auth_url`'s Nest (D10). Sent instead of
            any stored User session, never written anywhere, never refreshed.
        service_principal_id (`str | None`): `NEST_SERVICE_PRINCIPAL_ID`: with
            `workload_audience`, the SDK exchanges the GitHub Actions job's OIDC
            token for a service session itself, held in memory only.
        workload_audience (`str | None`): `NEST_WORKLOAD_AUDIENCE`, the audience
            the Controller's `NEST_WORKLOAD_OIDC_AUDIENCE` names.
        github_oidc (`tuple[str, str] | None`): The GitHub Actions runtime's
            `ACTIONS_ID_TOKEN_REQUEST_URL` and `ACTIONS_ID_TOKEN_REQUEST_TOKEN`, read
            only for the exchange.
        progress (`str`): `NEST_PROGRESS`, one of [`config.PROGRESS_MODES`]: how a
            blocking remote call reports its progress on stderr.
    """

    address: str = DEFAULT_CONTROLLER_ADDRESS
    rpc_timeout: float = DEFAULT_RPC_TIMEOUT
    tls: bool = False
    tls_ca_file: str | None = None
    project_id: str | None = None
    auth_url: str | None = None
    auth_url_source: str | None = None
    profile: str = "local"
    keepalive: float = 0.0
    keepalive_timeout: float = DEFAULT_KEEPALIVE_TIMEOUT
    keepalive_without_calls: bool = False
    tls_root_certificates: bytes | None = field(default=None, repr=False)
    preferences_file: str | None = None
    partition: str | None = None
    gpu_type: str | None = None
    service_token: str | None = field(default=None, repr=False)
    service_principal_id: str | None = None
    workload_audience: str | None = None
    github_oidc: tuple[str, str] | None = field(default=None, repr=False)
    progress: str = "auto"

    @property
    def service_identity(self) -> bool:
        """Whether calls authenticate as a CI service principal, never a User."""
        return self.service_token is not None or self.service_principal_id is not None


SERVICE_TOKEN_PATTERN = re.compile(r"nest_svc_[A-Za-z0-9_-]{16,200}")
"""What `NEST_SERVICE_TOKEN` must look like: a Nest service session token."""


def _service_identity(
    reader: _Reader, auth_url: str | None
) -> tuple[str | None, str | None, str | None, tuple[str, str] | None]:
    """
    The CI service identity settings (D10): `NEST_SERVICE_TOKEN`, or
    `NEST_SERVICE_PRINCIPAL_ID` with `NEST_WORKLOAD_AUDIENCE` for the SDK's own
    GitHub Actions exchange. Either needs a sign-in origin (`auth_url`), the Nest
    that issues and accepts the token, exactly as a User session does. No message
    ever repeats a token.
    """
    token = reader.get("NEST_SERVICE_TOKEN")
    principal = reader.get("NEST_SERVICE_PRINCIPAL_ID")
    audience = reader.get("NEST_WORKLOAD_AUDIENCE")
    if token is None and principal is None and audience is None:
        return None, None, None, None
    if token is not None and (principal is not None or audience is not None):
        reader.fail(
            "Set NEST_SERVICE_TOKEN or NEST_SERVICE_PRINCIPAL_ID with NEST_WORKLOAD_AUDIENCE, "
            "not both"
        )
        return None, None, None, None
    if auth_url is None:
        reader.fail(
            "A CI service identity needs NEST_AUTH_URL naming the Nest that issues its "
            "service sessions (or NEST_PROFILE=hosted); the token is sent only to that "
            "Nest's Controller"
        )
    if token is not None:
        if not SERVICE_TOKEN_PATTERN.fullmatch(token):
            reader.fail("NEST_SERVICE_TOKEN is not a Nest service session token (nest_svc_...)")
            return None, None, None, None
        return token, None, None, None
    if principal is None or audience is None:
        reader.fail("NEST_SERVICE_PRINCIPAL_ID and NEST_WORKLOAD_AUDIENCE must be set together")
        return None, None, None, None
    try:
        principal = str(UUID(principal))
    except ValueError:
        reader.fail("NEST_SERVICE_PRINCIPAL_ID must be a service principal ID (a UUID)")
        return None, None, None, None
    if not re.fullmatch(r"[\x21-\x7e]{1,255}", audience):
        reader.fail("NEST_WORKLOAD_AUDIENCE must be 1 to 255 printable ASCII characters")
        return None, None, None, None
    url = reader.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    request_token = reader.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if url is None or request_token is None:
        reader.fail(
            "NEST_SERVICE_PRINCIPAL_ID exchanges the GitHub Actions OIDC token, which this "
            "job cannot request: give the job `permissions: id-token: write`"
        )
        return None, None, None, None
    if not url.startswith("https://"):
        reader.fail("ACTIONS_ID_TOKEN_REQUEST_URL must be an https:// URL")
        return None, None, None, None
    return None, principal, audience, (url, request_token)


class _Reader:
    """Reads stripped values from an environment and collects problems."""

    def __init__(self, environ: Mapping[str, str] | None):
        self.environ = os.environ if environ is None else environ
        self.problems: list[str] = []
        self.warnings: list[str] = []

    def get(self, name: str) -> str | None:
        value = self.environ.get(name, "").strip()
        return value or None

    def fail(self, message: str) -> None:
        self.problems.append(message)

    def seconds(self, name: str, default: float, *, allow_zero: bool = False) -> float:
        raw = self.get(name)
        if raw is None:
            return default
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if allow_zero and 0 <= value < math.inf:
            return value
        if not 0 < value < math.inf:
            kind = "nonnegative" if allow_zero else "positive"
            self.fail(f"{name} must be a {kind} number of seconds, got {raw!r}")
            return default
        return value

    def boolean(self, name: str, default: bool = False) -> bool:
        raw = self.get(name)
        if raw is None:
            return default
        lowered = raw.lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
        self.fail(f"{name} must be true or false, got {raw!r}")
        return default

    def choice(
        self, name: str, options: tuple[str, ...], default: str, *, upper=False, lower=False
    ) -> str:
        raw = self.get(name)
        if raw is None:
            return default
        value = raw.upper() if upper else raw.lower() if lower else raw
        if value not in options:
            self.fail(f"{name} must be one of {', '.join(options)}, got {raw!r}")
            return default
        return value

    def readable_file(self, name: str) -> str | None:
        path = self.get(name)
        if path is None:
            return None
        if not os.path.isabs(path):
            shown = " (value not shown)" if name in HIDDEN_FILE_SETTINGS else f", got {path!r}"
            self.fail(f"{name} must be an absolute path{shown}")
        elif not os.path.isfile(path) or not os.access(path, os.R_OK):
            self._not_readable(name, path)
        return path

    def _not_readable(self, name: str, path: str) -> None:
        shown = "a path (not shown)" if name in HIDDEN_FILE_SETTINGS else repr(path)
        self.fail(f"{name} points to {shown}, which is not a readable file")

    @staticmethod
    def _file(name: str, path: str) -> str:
        """The file that setting `name` names, for a message: a hidden one without the path."""
        return f"The file of {name}" if name in HIDDEN_FILE_SETTINGS else f"{name} {path!r}"

    def warn_if_short(self, what: str, secret: str) -> None:
        """Warns, without the secret or its length, that the log handler can't mask it."""
        if len(secret.strip()) < MASKED_LENGTH:
            self.warnings.append(f"{what} is too short to be masked in the logs; use a longer one")

    def integer(self, name: str, default: int, minimum: int) -> int:
        raw = self.get(name)
        if raw is None:
            return default
        if not raw.isdecimal() or int(raw) < minimum:
            self.fail(f"{name} must be a whole number of at least {minimum}, got {raw!r}")
            return default
        return int(raw)

    def private_file(self, name: str) -> str | None:
        path = self.readable_file(name)
        if path and os.path.isfile(path):
            try:
                mode = os.stat(path).st_mode
            except OSError:  # Removed since.
                self._not_readable(name, path)
                return path
            if mode & (stat.S_IRWXG | stat.S_IRWXO):
                self.fail(f"{self._file(name, path)} is readable by other users; chmod 600 it")
        return path

    def _file_text(self, name: str, path: str) -> str | None:
        """Reads a file named by setting `name`; reports it, without its contents, if unusable."""
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        except OSError, UnicodeDecodeError:
            self.fail(f"{self._file(name, path)} cannot be read as UTF-8 text")
            return None
        if not text.strip():
            self.fail(f"{self._file(name, path)} is empty")
            return None
        return text

    def secret_value(self, direct: str, file: str) -> tuple[str | None, bool]:
        """[`secret_source`] for a secret that is used right away: its text, whichever setting
        has it, and whether either was set. A file is read once."""
        raw, _, text, given = self._secret(direct, file)
        return (raw if text is None else text.strip()), given

    def secret_source(self, direct: str, file: str) -> tuple[str | None, str | None, bool]:
        """
        Reads a one-line secret given directly in `direct` or in the file named by `file`.

        Unset and blank values mean unset; surrounding blank space is trimmed. Setting
        both is an error, as is an empty file or a value with a line break. Messages
        name the variables, never a value or a path. A secret too short to be masked in
        the logs is a warning.

        Returns:
            `tuple[str | None, str | None, bool]`: The direct value, the file path, and
                whether either was set (even if invalid), for "needs a secret" checks.
        """
        raw, path, _, given = self._secret(direct, file)
        return raw, path, given

    def _secret(self, direct: str, file: str) -> tuple[str | None, str | None, str | None, bool]:
        """The direct value, the file's path and text, and whether either was set."""
        raw = self.get(direct)
        file_set = self.get(file) is not None
        if raw is not None and file_set:
            self.fail(f"Set only one of {direct} and {file}")
            return None, None, None, True
        if raw is not None:
            if "\n" in raw or "\r" in raw:
                self.fail(f"{direct} must be a single line; remove the line break")
                return None, None, None, True
            self.warn_if_short(direct, raw)
            return raw, None, None, True
        if not file_set:
            return None, None, None, False
        before = len(self.problems)
        path = self.readable_file(file)
        if path is None or len(self.problems) > before:
            return None, None, None, True
        text = self._file_text(file, path)
        if text is not None and "\n" in text.strip():
            self.fail(f"{self._file(file, path)} must hold the secret on one line")
        elif text is not None:
            self.warn_if_short(f"The secret in the file of {file}", text)
        if len(self.problems) > before:
            return None, None, None, True
        return None, path, text, True

    def content_source(
        self, direct: str, file: str, *, kind: str | None = None, private: bool = False
    ) -> tuple[str | None, str | None, bool]:
        """
        Reads multiline content (PEM, `known_hosts`) given inline in `direct` or as a file.

        Inline content may use real line breaks or the two characters `\\n`; it is
        normalized by [`runtime_files.normalize_content`]. `kind` (`"certificate"` or
        `"private key"`) checks inline content for the matching PEM marker. With
        `private`, the file must not be readable by group or others. Setting both is
        an error.

        Returns:
            `tuple[str | None, str | None, bool]`: The inline content, the file path,
                and whether either was set.
        """
        raw = self.get(direct)
        file_set = self.get(file) is not None
        if raw is not None and file_set:
            self.fail(f"Set only one of {direct} and {file}")
            return None, None, True
        if raw is not None:
            content = normalize_content(raw)
            marker = _PEM_MARKERS.get(kind or "")
            if marker is not None and marker not in content:
                self.fail(f"{direct} does not look like a PEM {kind}")
                return None, None, True
            return content, None, True
        if not file_set:
            return None, None, False
        before = len(self.problems)
        path = self.private_file(file) if private else self.readable_file(file)
        if path is None or len(self.problems) > before:
            return None, None, True
        return None, path, True

    def address(self, name: str, default: str) -> str:
        raw = self.get(name) or default
        host, sep, port = raw.rpartition(":")
        if not sep or not host or not port.isdecimal() or not 0 <= int(port) <= 65535:
            self.fail(f"{name} must be host:port, got {raw!r}")
        return raw


_PEM_MARKERS = {"certificate": "-----BEGIN CERTIFICATE-----", "private key": "PRIVATE KEY-----"}


def _login_nodes(reader: _Reader, name: str, raw: str) -> tuple[LoginNode, ...]:
    nodes = []
    invalid = False
    for entry in (item.strip() for item in raw.split(",")):
        if not entry:
            continue
        host, sep, port = entry.rpartition(":") if entry.count(":") == 1 else (entry, "", "")
        if not _HOST.fullmatch(host):
            reader.fail(f"{name} has an invalid host {host!r}; use host or host:port")
            invalid = True
            continue
        if sep and not (port.isdecimal() and 0 < int(port) <= 65535):
            reader.fail(f"{name} has an invalid port in {entry!r}")
            invalid = True
            continue
        nodes.append(LoginNode(host, int(port) if sep else None))
    if not nodes and not invalid:
        reader.fail(f"{name} must list at least one login node")
    return tuple(nodes)


def _slurm_fields(reader: _Reader, *, account: str, partition: str, time: str, workdir: str):
    account_value = reader.get(account)
    if account_value is not None and not _SLURM_NAME.fullmatch(account_value):
        reader.fail(f"{account} has unsupported characters: {account_value!r}")
    partition_value = reader.get(partition) or DEFAULT_PARTITION
    if not _SLURM_NAME.fullmatch(partition_value):
        reader.fail(f"{partition} has unsupported characters: {partition_value!r}")
    time_value = reader.get(time) or DEFAULT_TIME
    if not _SLURM_TIME.fullmatch(time_value):
        reader.fail(
            f"{time} must be a Slurm time such as 30, 00:05:00 or 1-00:00:00, got {time_value!r}"
        )
    workdir_value = reader.get(workdir)
    if workdir_value is not None and not workdir_value.startswith("/"):
        reader.fail(f"{workdir} must be an absolute HPC path, got {workdir_value!r}")
    elif workdir_value is not None and not all(
        _WORKDIR_PART.fullmatch(part) and part not in (".", "..")
        for part in workdir_value.rstrip("/").split("/")[1:]
    ):
        # Every attempt's `sbatch --output` is a path below it, and only these
        # characters pass that check (#431): refused here, not at each submission.
        reader.fail(
            f"{workdir} may use only letters, digits, '_', '.' and '-' in each path "
            f"component (no empty, '.' or '..' component), got {workdir_value!r}"
        )
    return account_value, partition_value, time_value, workdir_value


def _profile(
    reader: _Reader,
    provider_id: str,
    executor: str,
    *,
    legacy: bool = False,
    prefix: str | None = None,
) -> PlatformProfile | None:
    """
    Reads one Platform Profile from `<prefix>*` settings.

    The `default` profile uses the `NEST_SLURM_` prefix, accepts `NEST_SLURM_HOST` as
    a one-entry login-node list, and is optional in local mode. Only profiles under
    the `NEST_PLATFORM_<ID>_` prefix read the `OPERATOR` and `NAME` metadata.
    """
    if prefix is None:
        prefix = "NEST_SLURM_" if legacy else f"NEST_PROVIDER_{provider_id.upper()}_"
    platform = prefix.startswith("NEST_PLATFORM_")
    before = len(reader.problems)
    mode = reader.choice(prefix + "SSH_MODE", SSH_MODES, "A", upper=True)
    nodes_name = prefix + "LOGIN_NODES"
    nodes_raw = reader.get(nodes_name)
    if legacy and reader.get("NEST_SLURM_HOST") is not None:
        if nodes_raw is not None:
            reader.fail("Set only one of NEST_SLURM_HOST and NEST_SLURM_LOGIN_NODES")
        nodes_name, nodes_raw = "NEST_SLURM_HOST", reader.get("NEST_SLURM_HOST")
    account, partition, time, workdir = _slurm_fields(
        reader,
        account=prefix + "ACCOUNT",
        partition=prefix + "PARTITION",
        time=prefix + "TIME",
        workdir=prefix + "WORKDIR",
    )
    user = reader.get(prefix + "SSH_USER")
    shape = _shape_policy(reader, prefix)
    partitions = _partition_policies(reader, prefix, partition, shape)
    shape, partitions = _cpu_partition(reader, prefix, partition, shape, partitions)
    gpu = reader.choice(prefix + "GPU", PLATFORM_GPU_MODES, DEFAULT_PLATFORM_GPU, lower=True)
    if gpu == NO_PLATFORM_GPU:
        shape, partitions = _no_gpu_platform(reader, prefix, shape, partitions)
    gpu_types = _gpu_type_inventory(
        reader, prefix, provider_id, partition, partitions, shape.env_build_partition
    )
    slurm_profiles = _slurm_profiles(reader, prefix, partition, partitions, gpu_types)
    if gpu == NO_PLATFORM_GPU:
        _no_gpu_slurm_profiles(reader, prefix, slurm_profiles)

    if legacy and executor != "slurm" and (nodes_raw is None or account is None):
        # Without both a host and an account there is no backend, as before.
        return None
    if legacy and executor == "slurm":
        missing = [
            name
            for name, value in (
                ("NEST_SLURM_HOST", nodes_raw),
                ("NEST_SLURM_ACCOUNT", account),
                ("NEST_SLURM_WORKDIR", workdir),
            )
            if value is None
        ]
        if missing:
            reader.fail(
                "Slurm execution requires: "
                + ", ".join(missing)
                + " (or define HPC Platforms with NEST_PLATFORMS)"
            )
            return None

    if nodes_raw is None:
        reader.fail(f"{nodes_name} is required: list approved login nodes as host[:port]")
        nodes: tuple[LoginNode, ...] = ()
    else:
        nodes = _login_nodes(reader, nodes_name, nodes_raw)
    if account is None:
        reader.fail(f"{prefix}ACCOUNT is required")
    if executor == "slurm" and workdir is None:
        reader.fail(f"{prefix}WORKDIR is required for Slurm execution")
    if user is not None and not _SSH_USER.fullmatch(user):
        reader.fail(f"{prefix}SSH_USER is not a valid user name: {user!r}")
    if mode == "B" and user is None:
        reader.fail(f"{prefix}SSH_USER is required when {prefix}SSH_MODE=B")
    compute_network = reader.choice(
        prefix + "COMPUTE_NETWORK", COMPUTE_NETWORK_MODES, DEFAULT_COMPUTE_NETWORK, lower=True
    )
    container = reader.get(prefix + "CONTAINER_EXECUTABLE") or DEFAULT_CONTAINER_EXECUTABLE
    if not container_executable(container):
        reader.fail(
            f"{prefix}CONTAINER_EXECUTABLE must be apptainer, singularity, or an absolute "
            "path whose last component is one of them (such as /usr/bin/singularity), "
            f"got {container[:120]!r}"
        )
    operator = display_name = None
    if platform:
        operator = reader.get(prefix + "OPERATOR")
        if operator is not None:
            operator = operator.lower()
            if not _OPERATOR.fullmatch(operator):
                reader.fail(
                    f"{prefix}OPERATOR must be a label of lowercase letters, digits, '.', "
                    f"'-' and '_' (at most 64), got {operator[:70]!r}"
                )
        display_name = reader.get(prefix + "NAME")
        if display_name is not None and not _DISPLAY_NAME.fullmatch(display_name):
            reader.fail(f"{prefix}NAME must be 1 to 100 printable characters")
    if len(reader.problems) > before or account is None:
        return None
    return PlatformProfile(
        id=provider_id,
        ssh_mode=mode,
        login_nodes=nodes,
        account=account,
        partition=partition,
        time=time,
        workdir=workdir,
        ssh_user=user,
        operator=operator,
        display_name=display_name,
        compute_network=compute_network,
        container_executable=container,
        gpu=gpu,
        shape=shape,
        partitions=partitions,
        gpu_types=gpu_types,
        slurm_profiles=slurm_profiles,
    )


def _slurm_profiles(
    reader: _Reader,
    prefix: str,
    default: str,
    partitions: tuple[PartitionPolicy, ...],
    gpu_types: PlatformCapabilities | None = None,
) -> SlurmProfiles:
    """
    Reads the Platform's Slurm profiles from `<prefix>SLURM_PROFILES` (inline JSON) or
    the JSON file named by `<prefix>SLURM_PROFILES_FILE`; see
    [`slurm_options.parse_profiles`]. A profile's exclusive node sizes may describe
    only partitions a call can run on (the default or one in `<prefix>PARTITIONS`).
    Read once at startup: restart the Controller after a change. Unset leaves only
    the `native` profile.

    An exclusive node size bounds what admission reserves and counts for a whole
    node, so it must be one physical fact: every profile declaring a partition's
    node size declares the same one, and, where the GPU type inventory describes
    the partition, its GPUs are at least the largest `max_gpus_per_node` of the
    partition's types. Otherwise startup fails rather than undercount.
    """
    inline, file = prefix + "SLURM_PROFILES", prefix + "SLURM_PROFILES_FILE"
    raw, path = reader.get(inline), reader.get(file)
    if raw is not None and path is not None:
        reader.fail(f"Set only one of {inline} and {file}")
        return DEFAULT_SLURM_PROFILES
    name = inline
    if path is not None:
        name = file
        raw = reader._file_text(file, path)
    if raw is None:
        return DEFAULT_SLURM_PROFILES
    try:
        profiles = parse_slurm_profiles(json.loads(raw))
    except json.JSONDecodeError as exc:
        reader.fail(f"{name} is not valid JSON (line {exc.lineno}, column {exc.colno})")
        return DEFAULT_SLURM_PROFILES
    except (ValueError, TypeError) as exc:
        reader.fail(f"{name}: {exc}")
        return DEFAULT_SLURM_PROFILES
    known = {default, *(p.name for p in partitions)}
    unknown = sorted(
        {
            partition
            for profile in profiles.profiles
            for partition, _ in profile.exclusive_nodes
            if partition not in known
        }
    )
    if unknown:
        reader.fail(
            f"{name} declares exclusive node sizes for partition(s) {', '.join(unknown)}, "
            f"which are neither {prefix}PARTITION nor listed in {prefix}PARTITIONS"
        )
        return DEFAULT_SLURM_PROFILES
    sizes: dict[str, set[NodeSize]] = {}
    for profile in profiles.profiles:
        for partition, size in profile.exclusive_nodes:
            sizes.setdefault(partition, set()).add(size)
    problems = [
        f"profiles declare different exclusive node sizes for partition {partition!r}"
        for partition, declared in sorted(sizes.items())
        if len(declared) > 1
    ]
    for partition, declared in sorted(sizes.items()):
        capability = gpu_types.partition(partition) if gpu_types is not None else None
        if capability is None or not capability.gpu_types:
            continue
        verified = max(rule.max_gpus_per_node for _, rule in capability.gpu_types)
        if any(size.gpus < verified for size in declared):
            problems.append(
                f"the exclusive node size for partition {partition!r} declares fewer GPUs "
                f"than the GPU type inventory's {verified} per node"
            )
    if problems:
        reader.fail(f"{name}: {'; '.join(problems)}")
        return DEFAULT_SLURM_PROFILES
    return profiles


def _gpu_type_inventory(
    reader: _Reader,
    prefix: str,
    platform_id: str,
    default: str,
    partitions: tuple[PartitionPolicy, ...],
    build_partition: str | None = None,
) -> PlatformCapabilities | None:
    """
    Reads the Platform's GPU type inventory from `<prefix>GPU_TYPES` (inline JSON) or
    the JSON file named by `<prefix>GPU_TYPES_FILE`; see [`gpu_types.parse_inventory`].
    It may also describe the Platform's `<prefix>ENV_BUILD_PARTITION`, so a typed
    call's build there can be verified; describing it doesn't make it selectable.
    Every other partition it describes must be one a call can run on (the default or one in
    `<prefix>PARTITIONS`). Read once at startup: restart the Controller after a change.
    Unset means no inventory, so explicit GPU types stay refused.
    """
    inline, file = prefix + "GPU_TYPES", prefix + "GPU_TYPES_FILE"
    raw, path = reader.get(inline), reader.get(file)
    if raw is not None and path is not None:
        reader.fail(f"Set only one of {inline} and {file}")
        return None
    name = inline
    if path is not None:
        name = file
        raw = reader._file_text(file, path)
    if raw is None:
        return None
    try:
        inventory = parse_inventory(json.loads(raw), platform_id)
    except json.JSONDecodeError as exc:
        reader.fail(f"{name} is not valid JSON (line {exc.lineno}, column {exc.colno})")
        return None
    except ValueError as exc:
        reader.fail(f"{name}: {exc}")
        return None
    known = {default, *(p.name for p in partitions)}
    if build_partition is not None:
        known.add(build_partition)
    unknown = [p.name for p in inventory.partitions if p.name not in known]
    if unknown:
        reader.fail(
            f"{name} describes partition(s) {', '.join(unknown)}, which are neither "
            f"{prefix}PARTITION, {prefix}ENV_BUILD_PARTITION nor listed in {prefix}PARTITIONS"
        )
        return None
    selectable = [default, *(p.name for p in partitions)]
    uncovered = [p for p in selectable if inventory.partition(p) is None]
    if inventory.limits and uncovered:
        # A cap is enforced only where admission knows which types a partition can
        # allocate: one that isn't described could hand out a capped type uncounted.
        reader.fail(
            f"{name} sets gpu_type_limits but doesn't describe partition(s) "
            f"{', '.join(uncovered)} that calls can select; describe each (with "
            '"gpu_types": {} for one without GPUs of a listed type)'
        )
        return None
    architectures = sorted({p.architecture for p in inventory.partitions})
    if len(architectures) > 1:
        # One Platform has one worker runtime image and one environment cache, so
        # its partitions can't span CPU architectures; never let one share them.
        reader.fail(
            f"{name} mixes CPU architectures ({', '.join(architectures)}); a Platform has "
            "one runtime image and environment cache, so describe each architecture's "
            "partitions on their own Platform"
        )
        return None
    return inventory


_SLURM_SIZE = re.compile(r"([1-9][0-9]{0,9})([KMGT]?)", re.IGNORECASE)
_SIZE_MIB = {"K": 1 / 1024, "": 1, "M": 1, "G": 1024, "T": 1024 * 1024}


def _memory_size(reader: _Reader, name: str, example: str) -> int | None:
    """Reads an optional Slurm memory size setting, in MiB."""
    raw = reader.get(name)
    if raw is None:
        return None
    match = _SLURM_SIZE.fullmatch(raw.strip())
    mib = int(int(match.group(1)) * _SIZE_MIB[match.group(2).upper()]) if match else 0
    if mib < 1:
        reader.fail(f"{name} must be a Slurm memory size such as {example}, got {raw!r}")
        return None
    return mib


def _shape_policy(reader: _Reader, prefix: str) -> JobShapePolicy:
    """Reads a Platform's optional job-shape site values (`<prefix>CPUS_PER_NODE`, ...)."""

    def optional(name: str) -> int | None:
        raw = reader.get(prefix + name)
        if raw is None:
            return None
        return _bounded(reader, prefix + name, 1)

    memory_mb = _memory_size(reader, prefix + "MEMORY_PER_GPU", "204800M or 200G")
    memory_per_cpu_mb = _memory_size(reader, prefix + "MEMORY_PER_CPU", "4096M or 4G")
    cpus_per_node = optional("CPUS_PER_NODE")
    distributed = optional("DISTRIBUTED_CPUS") or DEFAULT_DISTRIBUTED_CPUS
    if cpus_per_node is not None and distributed > cpus_per_node:
        reader.fail(
            f"{prefix}DISTRIBUTED_CPUS ({distributed}) exceeds {prefix}CPUS_PER_NODE "
            f"({cpus_per_node})"
        )
    preflight = reader.choice(
        prefix + "INTERCONNECT_PREFLIGHT",
        interconnect.MODES,
        interconnect.DEFAULT_MODE,
        lower=True,
    )
    preflight_timeout = interconnect.DEFAULT_TIMEOUT
    if reader.get(prefix + "INTERCONNECT_PREFLIGHT_TIMEOUT") is not None:
        preflight_timeout = _bounded(
            reader, prefix + "INTERCONNECT_PREFLIGHT_TIMEOUT", interconnect.DEFAULT_TIMEOUT
        )
        if preflight_timeout > interconnect.MAX_TIMEOUT:
            reader.fail(
                f"{prefix}INTERCONNECT_PREFLIGHT_TIMEOUT must be at most "
                f"{interconnect.MAX_TIMEOUT} seconds, got {preflight_timeout}"
            )
            preflight_timeout = interconnect.DEFAULT_TIMEOUT
    max_gpus = optional("MAX_GPUS")
    build_gpus = _bounded(reader, prefix + "ENV_BUILD_GPUS", DEFAULT_ENV_BUILD_GPUS, minimum=0)
    if max_gpus is not None and build_gpus > max_gpus:
        reader.fail(f"{prefix}ENV_BUILD_GPUS ({build_gpus}) exceeds {prefix}MAX_GPUS ({max_gpus})")
        build_gpus = DEFAULT_ENV_BUILD_GPUS
    # The default fits a smaller node; only an explicit value can exceed CPUS_PER_NODE.
    default_build_cpus = min(DEFAULT_ENV_BUILD_CPUS, cpus_per_node or DEFAULT_ENV_BUILD_CPUS)
    build_cpus = _bounded(reader, prefix + "ENV_BUILD_CPUS", default_build_cpus)
    if cpus_per_node is not None and build_cpus > cpus_per_node:
        reader.fail(
            f"{prefix}ENV_BUILD_CPUS ({build_cpus}) exceeds {prefix}CPUS_PER_NODE ({cpus_per_node})"
        )
        build_cpus = default_build_cpus
    build_partition = reader.get(prefix + "ENV_BUILD_PARTITION")
    if build_partition is not None and not _SLURM_NAME.fullmatch(build_partition):
        reader.fail(f"{prefix}ENV_BUILD_PARTITION has unsupported characters: {build_partition!r}")
        build_partition = None
    link_mode = reader.choice(
        prefix + "ENV_LINK_MODE", ENV_LINK_MODES, DEFAULT_ENV_LINK_MODE, lower=True
    )
    apptainer = reader.get(prefix + "ENV_BUILD_APPTAINER") or None
    if apptainer is not None and not _apptainer_command(apptainer):
        reader.fail(
            f"{prefix}ENV_BUILD_APPTAINER must be an absolute path (such as "
            f"/usr/bin/apptainer) or a command name on the build node's PATH, got "
            f"{apptainer[:120]!r}"
        )
        apptainer = None
    build_exclude = reader.get(prefix + "ENV_BUILD_EXCLUDE")
    if build_exclude is not None and not _hostlist(build_exclude):
        reader.fail(
            f"{prefix}ENV_BUILD_EXCLUDE must be a Slurm node list such as gpu[01-04],cpu12, "
            f"got {build_exclude[:120]!r}"
        )
        build_exclude = None
    build_constraint = reader.get(prefix + "ENV_BUILD_CONSTRAINT")
    if build_constraint is not None and not _feature_expression(build_constraint):
        reader.fail(
            f"{prefix}ENV_BUILD_CONSTRAINT must be a Slurm feature expression such as "
            f"a100&ib, got {build_constraint[:120]!r}"
        )
        build_constraint = None
    worker_exclude = reader.get(prefix + "WORKER_EXCLUDE")
    if worker_exclude is not None and not _hostlist(worker_exclude):
        reader.fail(
            f"{prefix}WORKER_EXCLUDE must be a Slurm node list such as gpu[01-04],cpu12, "
            f"got {worker_exclude[:120]!r}"
        )
        worker_exclude = None
    return JobShapePolicy(
        cpus_per_node=cpus_per_node,
        memory_per_gpu_mb=memory_mb,
        distributed_cpus=distributed,
        max_gpus=max_gpus,
        max_nodes=optional("MAX_NODES"),
        interconnect_preflight=preflight,
        interconnect_preflight_timeout=preflight_timeout,
        env_build_gpus=build_gpus,
        env_build_cpus=build_cpus,
        env_build_partition=build_partition,
        env_link_mode=link_mode,
        env_build_apptainer=apptainer,
        env_build_exclude=build_exclude,
        env_build_constraint=build_constraint,
        worker_exclude=worker_exclude,
        memory_per_cpu_mb=memory_per_cpu_mb,
        cpu_only_on_gpu_partition=reader.choice(
            prefix + "CPU_ONLY_ON_GPU_PARTITION",
            CPU_ONLY_POLICIES,
            DEFAULT_CPU_ONLY_POLICY,
            lower=True,
        ),
    )


def _partition_policies(
    reader: _Reader, prefix: str, default: str, platform: JobShapePolicy
) -> tuple[PartitionPolicy, ...]:
    """
    Reads `<prefix>PARTITIONS` (comma-separated partition names) and each listed
    partition's own `<prefix>PARTITION_<KEY>_*` settings. Unset means none: a call
    may then select only the default partition, which is always allowed.
    """
    raw = reader.get(prefix + "PARTITIONS")
    names = [name.strip() for name in raw.split(",")] if raw is not None else []
    policies: list[PartitionPolicy] = []
    keys: dict[str, str] = {}
    for name in names:
        if not name.isascii() or not CALL_PARTITION.fullmatch(name):
            reader.fail(
                f"{prefix}PARTITIONS must list Slurm partition names (letters, digits, '_', "
                f"'.', '-'; at most 64), got {name[:80]!r}"
            )
            continue
        if name == AUTO_PARTITION:
            # The SDK reserves `auto` for automatic placement (partition_auto) and
            # never sends it as a name, so a listed `auto` could never be selected.
            # A default partition may still be called `auto`: calls on the default
            # send no partition at all.
            reader.fail(
                f"{prefix}PARTITIONS lists {name!r}, which Nest reserves for automatic "
                "placement, so calls could never select it; rename it in Slurm or leave it "
                "out"
            )
            continue
        if name == default:
            reader.fail(
                f"{prefix}PARTITIONS lists the default partition {name!r}, which is always "
                f"selectable with the Platform's own shape; list only the others"
            )
            continue
        key = partition_setting_key(name)
        if key in keys:
            reader.fail(
                f"{prefix}PARTITIONS lists {keys[key]!r} and {name!r}, whose settings would "
                f"both be {prefix}PARTITION_{key}_*"
                if keys[key] != name
                else f"{prefix}PARTITIONS lists {name!r} twice"
            )
            continue
        keys[key] = name
        policies.append(_partition_policy(reader, f"{prefix}PARTITION_{key}_", name, platform))
    settings = (*PARTITION_SHAPE_SETTINGS, "MAX_TIME")
    known = {f"{prefix}PARTITION_{key}_{setting}" for key in keys for setting in settings}
    stray = sorted(
        name
        for name, value in reader.environ.items()
        if name.startswith(prefix + "PARTITION_") and name not in known and value.strip()
    )
    if stray:
        reader.fail(
            ", ".join(stray)
            + f" match no partition in {prefix}PARTITIONS and setting "
            + "/".join(settings)
            + "; fix the name or unset it"
        )
    selectable = {default: PartitionPolicy(default, platform), **{p.name: p for p in policies}}
    reported: set[str] = set()
    for policy in selectable.values():
        problem = environment_build_problem(policy, selectable.get)
        if problem is not None and problem not in reported:
            reported.add(problem)
            reader.fail(problem)
    return tuple(policies)


def _cpu_partition(
    reader: _Reader,
    prefix: str,
    default: str,
    shape: JobShapePolicy,
    partitions: tuple[PartitionPolicy, ...],
) -> tuple[JobShapePolicy, tuple[PartitionPolicy, ...]]:
    """
    Reads `<prefix>CPU_PARTITION` and marks that partition's shape `gpu_free`: the
    Platform's (default) shape when it names the default partition, otherwise the
    listed partition's. Every shape records the name, so admission can route a
    CPU-only call there whichever partition it starts from.
    """
    name = reader.get(prefix + "CPU_PARTITION")
    if name is None:
        return shape, partitions
    if name != default and all(p.name != name for p in partitions):
        reader.fail(
            f"{prefix}CPU_PARTITION is {name[:80]!r}, which is neither {prefix}PARTITION nor "
            f"listed in {prefix}PARTITIONS; list it, with its own CPUS_PER_NODE, "
            "MEMORY_PER_CPU and MAX_TIME, so CPU-only calls are sized for its nodes"
        )
        return shape, partitions
    shape = replace(shape, cpu_partition=name, gpu_free=name == default)
    partitions = tuple(
        replace(p, shape=replace(p.shape, cpu_partition=name, gpu_free=p.name == name))
        for p in partitions
    )
    return shape, partitions


def _no_gpu_platform(
    reader: _Reader,
    prefix: str,
    shape: JobShapePolicy,
    partitions: tuple[PartitionPolicy, ...],
) -> tuple[JobShapePolicy, tuple[PartitionPolicy, ...]]:
    """
    Checks a CPU-only Platform's settings (`<prefix>GPU=none`) and marks every shape
    `no_gpus` and `gpu_free`, so each worker job is submitted with no GPU directive
    at all. Fails closed rather than ignore a setting that only makes
    sense with GPUs: GPU memory, GPU caps, a GPU type inventory (which per-type caps
    and `partition="auto"` placement need), the CPU partition and its policy, and
    GPUs for environment builds. `MEMORY_PER_CPU` is required, so CPU-only calls
    never fall back to a per-GPU memory size, and so is `PARTITION`: such a site
    may have no default partition, and Nest's built-in default names a GPU one.
    `ACCOUNT` is required for every Platform, and every job passes it, the
    partition and its time limit explicitly.
    """
    keys = [f"PARTITION_{partition_setting_key(p.name)}_" for p in partitions]
    gpu_settings = [
        prefix + name
        for name in (
            "MEMORY_PER_GPU",
            "MAX_GPUS",
            "GPU_TYPES",
            "GPU_TYPES_FILE",
            "CPU_PARTITION",
            "CPU_ONLY_ON_GPU_PARTITION",
            *(key + setting for key in keys for setting in ("MEMORY_PER_GPU", "MAX_GPUS")),
        )
        if reader.get(prefix + name) is not None
    ]
    if gpu_settings:
        reader.fail(
            f"{prefix}GPU=none declares a Platform without GPUs, but "
            + ", ".join(gpu_settings)
            + " only apply to GPUs (memory per GPU, GPU caps, the GPU type inventory "
            'that per-type caps and partition="auto" placement need, or the CPU '
            "partition of a GPU Platform); unset them"
        )
    if shape.env_build_gpus:
        reader.fail(
            f"{prefix}GPU=none declares a Platform without GPUs, but "
            f"{prefix}ENV_BUILD_GPUS is {shape.env_build_gpus}; unset it or set 0"
        )
    if reader.get(prefix + "PARTITION") is None:
        reader.fail(
            f"{prefix}GPU=none needs {prefix}PARTITION: every job names its partition, "
            "and the built-in default is a GPU partition"
        )
    if shape.memory_per_cpu_mb is None:
        reader.fail(
            f"{prefix}GPU=none needs {prefix}MEMORY_PER_CPU (a Slurm size such as 4G): "
            "every call on a Platform without GPUs is sized by CPU, with no per-GPU "
            "memory to fall back to"
        )
    marked = {"gpu_free": True, "no_gpus": True}
    return replace(shape, **marked), tuple(
        replace(p, shape=replace(p.shape, **marked)) for p in partitions
    )


def _no_gpu_slurm_profiles(reader: _Reader, prefix: str, profiles: SlurmProfiles) -> None:
    """
    Refuses a Slurm profile of a CPU-only Platform that declares an exclusive node
    with GPUs, whichever source (`SLURM_PROFILES`, `SLURM_PROFILES_FILE` or
    `nest.toml`) it came from: an exclusive call would reserve and count GPUs the
    Platform does not have.
    """
    with_gpus = sorted(
        f"profile {profile.id!r} exclusive_nodes.{partition}.gpus={size.gpus}"
        for profile in profiles.profiles
        for partition, size in profile.exclusive_nodes
        if size.gpus
    )
    if with_gpus:
        reader.fail(
            f"{prefix}GPU=none declares a Platform without GPUs, but its Slurm profiles "
            f"reserve GPUs ({', '.join(with_gpus)}); set them to 0"
        )


def _partition_policy(
    reader: _Reader, prefix: str, name: str, platform: JobShapePolicy
) -> PartitionPolicy:
    """One listed partition: the Platform's shape with the partition's own overrides."""

    def optional(setting: str) -> int | None:
        if reader.get(prefix + setting) is None:
            return None
        return _bounded(reader, prefix + setting, 1)

    overrides: dict[str, int | None] = {}
    for setting, attribute in (
        ("CPUS_PER_NODE", "cpus_per_node"),
        ("DISTRIBUTED_CPUS", "distributed_cpus"),
        ("MAX_GPUS", "max_gpus"),
        ("MAX_NODES", "max_nodes"),
    ):
        value = optional(setting)
        if value is not None:
            overrides[attribute] = value
    for setting, attribute, example in (
        ("MEMORY_PER_GPU", "memory_per_gpu_mb", "204800M or 200G"),
        ("MEMORY_PER_CPU", "memory_per_cpu_mb", "4096M or 4G"),
    ):
        mib = _memory_size(reader, prefix + setting, example)
        if mib is not None:
            overrides[attribute] = mib
    shape = replace(platform, **overrides)
    if shape.cpus_per_node is not None and shape.distributed_cpus > shape.cpus_per_node:
        reader.fail(
            f"Partition {name!r}: DISTRIBUTED_CPUS ({shape.distributed_cpus}) exceeds "
            f"CPUS_PER_NODE ({shape.cpus_per_node}); set {prefix}DISTRIBUTED_CPUS"
        )
    max_time = reader.get(prefix + "MAX_TIME")
    if max_time is not None:
        try:
            check_call_time(max_time)
        except ValueError:
            reader.fail(
                f"{prefix}MAX_TIME must be a bounded, positive Slurm time such as "
                f"'2-00:00:00', got {max_time[:40]!r}"
            )
            max_time = None
    return PartitionPolicy(name, shape, max_time)


def _ssh_policy(reader: _Reader, profiles: list[PlatformProfile]) -> SSHPolicy:
    allowed_raw = reader.get("NEST_SSH_MODES_ALLOWED")
    allowed = SSH_MODES
    if allowed_raw is not None:
        modes = tuple(dict.fromkeys(m.strip().upper() for m in allowed_raw.split(",") if m.strip()))
        bad = [m for m in modes if m not in SSH_MODES]
        if bad or not modes:
            reader.fail(f"NEST_SSH_MODES_ALLOWED must list A and/or B, got {allowed_raw!r}")
        else:
            allowed = modes
    for profile in profiles:
        if profile.ssh_mode not in allowed:
            reader.fail(
                f"Platform {profile.id!r} uses SSH mode {profile.ssh_mode}, which "
                f"NEST_SSH_MODES_ALLOWED={','.join(allowed)} does not allow"
            )

    known_hosts_data, known_hosts_file, known_hosts_set = reader.content_source(
        "NEST_SSH_KNOWN_HOSTS_DATA", "NEST_SSH_KNOWN_HOSTS"
    )
    private_key, identity_file, key_set = reader.content_source(
        "NEST_SSH_PRIVATE_KEY", "NEST_SSH_IDENTITY_FILE", private=True
    )
    if private_key is not None and "PRIVATE KEY-----" not in private_key:
        reader.fail("NEST_SSH_PRIVATE_KEY does not look like a PEM or OpenSSH private key")
    ssh_config = reader.get("NEST_SSH_CONFIG")
    if ssh_config is not None:
        try:
            check_ssh_config(normalize_content(ssh_config))
        except RuntimeFileError as exc:
            reader.fail(str(exc))

    if any(p.ssh_mode == "B" for p in profiles):
        if not known_hosts_set:
            reader.fail(
                "Mode B needs verified host keys: set NEST_SSH_KNOWN_HOSTS (file) or "
                "NEST_SSH_KNOWN_HOSTS_DATA (known_hosts lines)"
            )
        if not key_set:
            reader.fail(
                "Mode B needs a key: set NEST_SSH_IDENTITY_FILE (file) or "
                "NEST_SSH_PRIVATE_KEY (key contents)"
            )
    return SSHPolicy(
        allowed_modes=allowed,
        known_hosts_file=known_hosts_file,
        known_hosts_data=known_hosts_data,
        identity_file=identity_file,
        private_key=Secret(private_key) if private_key is not None else None,
    )


def _bootstrap_admin_email(reader: _Reader, database: DatabaseConfig | None) -> str | None:
    """Reads `NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL`. The value is never echoed in errors."""
    name = "NEST_BOOTSTRAP_ADMIN_GOOGLE_EMAIL"
    raw = reader.get(name)
    if raw is None:
        return None
    if not _EMAIL_ADDRESS.fullmatch(raw) or len(raw) > 320:
        reader.fail(f"{name} must be one Google account address, such as admin@example.com")
        return None
    if database is None and reader.get("NEST_DATABASE_URL") is None:
        reader.fail(
            f"{name} needs NEST_DATABASE_URL: the one-time bootstrap is recorded in the database"
        )
    if reader.get("NEST_GOOGLE_CLIENT_ID") is None:
        reader.fail(
            f"{name} has no effect without Google sign-in; set NEST_GOOGLE_CLIENT_ID or unset it"
        )
    return raw.lower()


def _reserved(reader: _Reader) -> None:
    for name in RESERVED_SETTINGS:
        if reader.get(name) is not None:
            reader.fail(f"{name} is reserved for a future release and not supported yet; unset it")


_DATABASE_URL_EXAMPLE = "postgresql://nest@db.example.internal:5432/nest"


def _database(reader: _Reader) -> DatabaseConfig | None:
    """
    Reads the `NEST_DATABASE_*` settings.

    Never echoes the URL: it can hold a password. Settings given both in the URL
    query and as their own variable are rejected so only one value can apply.
    """
    raw = reader.get("NEST_DATABASE_URL")
    required = reader.boolean("NEST_DATABASE_REQUIRED")
    if raw is None:
        if required:
            reader.fail(
                "NEST_DATABASE_REQUIRED=true but NEST_DATABASE_URL is unset; set it to the "
                f"externally managed PostgreSQL database, such as {_DATABASE_URL_EXAMPLE}"
            )
        # The internal CA path is set by compose.dokploy.yaml for every deployment.
        stray = [
            name
            for name in DATABASE_SETTINGS[2:]
            if name != "NEST_DATABASE_INTERNAL_CA_FILE" and reader.get(name) is not None
        ]
        if stray:
            reader.fail(
                ", ".join(stray) + " have no effect without NEST_DATABASE_URL; set or unset"
            )
        return None

    try:
        parts = urlsplit(raw)
        parts.port  # noqa: B018 - validates the port
        query = parse_qs(parts.query)
    except ValueError:
        reader.fail(f"NEST_DATABASE_URL is not a valid URL; use the form {_DATABASE_URL_EXAMPLE}")
        return None
    before = len(reader.problems)
    if parts.scheme not in DATABASE_SCHEMES:
        reader.fail(
            "NEST_DATABASE_URL must start with postgresql:// (Nest supports only PostgreSQL), "
            f"such as {_DATABASE_URL_EXAMPLE}"
        )
    # `host=` with no value would make libpq fall back to its default local socket.
    blank_hosts = parse_qs(parts.query, keep_blank_values=True).get("host", [])
    if any(not h.strip() for value in blank_hosts for h in value.split(",")):
        reader.fail(
            "NEST_DATABASE_URL has an empty host= in its query string; give the database host "
            "(or a Unix socket directory such as host=/var/run/postgresql) or remove it"
        )
    elif not parts.hostname and "host" not in query:
        reader.fail(
            "NEST_DATABASE_URL must name the database host; Nest never uses an implicit local "
            "server"
        )
    if not parts.path.strip("/") and "dbname" not in query:
        reader.fail("NEST_DATABASE_URL must name the database, such as .../nest")

    password, password_file, password_set = reader.secret_source(
        "NEST_DATABASE_PASSWORD", "NEST_DATABASE_PASSWORD_FILE"
    )
    if password_set and (parts.password or "password" in query):
        reader.fail(
            "Set the database password in only one of NEST_DATABASE_URL, "
            "NEST_DATABASE_PASSWORD and NEST_DATABASE_PASSWORD_FILE"
        )
    for key, secret in database_url_secrets(raw).items():
        reader.warn_if_short(f"The {key} in NEST_DATABASE_URL", secret)

    url_sslmode = query.get("sslmode", [None])[-1]
    if url_sslmode is not None and url_sslmode not in DATABASE_SSLMODES:
        # Query values are never echoed: the query string may carry secrets.
        reader.fail(
            "NEST_DATABASE_URL has an invalid sslmode in its query string (value not "
            "shown); use one of " + ", ".join(DATABASE_SSLMODES)
        )
    sslmode = reader.choice("NEST_DATABASE_SSLMODE", DATABASE_SSLMODES, "")
    files: dict[str, str | None] = {}
    inline: dict[str, str | None] = {}
    given: dict[str, bool] = {}
    for key, kind in (
        ("sslrootcert", "certificate"),
        ("sslcert", "certificate"),
        ("sslkey", "private key"),
    ):
        variable = f"NEST_DATABASE_{key.upper()}"
        inline[key], files[key], given[key] = reader.content_source(
            f"{variable}_DATA", variable, kind=kind, private=key == "sslkey"
        )
    for key, variable in (("sslmode", bool(sslmode)), *given.items()):
        if variable and key in query:
            reader.fail(
                f"{key} is set in both NEST_DATABASE_URL and NEST_DATABASE_{key.upper()}; keep one"
            )
    if given["sslcert"] != given["sslkey"]:
        reader.fail(
            "Set both NEST_DATABASE_SSLCERT and NEST_DATABASE_SSLKEY (or their _DATA forms), "
            "or neither"
        )
    if _use_internal_ca(reader, given["sslrootcert"], query, sslmode or url_sslmode):
        files["sslrootcert"] = reader.readable_file("NEST_DATABASE_INTERNAL_CA_FILE")
        given["sslrootcert"] = True
    if given["sslrootcert"] and not sslmode and url_sslmode is None:
        sslmode = "verify-full"
    effective = sslmode or url_sslmode
    if given["sslrootcert"] and effective in ("disable", "allow", "prefer"):
        reader.fail(
            f"NEST_DATABASE_SSLROOTCERT is not used with sslmode={effective}; "
            "use verify-full (recommended) or verify-ca"
        )
    tls_required = reader.boolean("NEST_DATABASE_TLS_REQUIRED")
    if tls_required:
        _require_verified_tls(reader, parts, query, effective, given["sslrootcert"])

    pool_min = reader.integer("NEST_DATABASE_POOL_MIN_SIZE", DEFAULT_DATABASE_POOL_MIN_SIZE, 0)
    pool_max = reader.integer("NEST_DATABASE_POOL_MAX_SIZE", DEFAULT_DATABASE_POOL_MAX_SIZE, 1)
    if pool_min > pool_max:
        reader.fail(
            f"NEST_DATABASE_POOL_MIN_SIZE ({pool_min}) exceeds NEST_DATABASE_POOL_MAX_SIZE "
            f"({pool_max})"
        )
    connect_timeout = reader.seconds(
        "NEST_DATABASE_CONNECT_TIMEOUT", DEFAULT_DATABASE_CONNECT_TIMEOUT
    )
    pool_timeout = reader.seconds("NEST_DATABASE_POOL_TIMEOUT", DEFAULT_DATABASE_POOL_TIMEOUT)
    if len(reader.problems) > before:
        return None
    return DatabaseConfig(
        url=Secret(raw),
        password=Secret(password) if password is not None else None,
        password_file=password_file,
        sslmode=sslmode or None,
        pool_min_size=pool_min,
        pool_max_size=pool_max,
        connect_timeout=connect_timeout,
        pool_timeout=pool_timeout,
        sslrootcert_data=inline["sslrootcert"],
        sslcert_data=inline["sslcert"],
        sslkey_data=Secret(inline["sslkey"]) if inline["sslkey"] is not None else None,
        tls_required=tls_required,
        **files,
    )


def _use_internal_ca(
    reader: _Reader, ca_given: bool, query: dict[str, list[str]], sslmode: str | None
) -> bool:
    """
    Whether to verify the server with `NEST_DATABASE_INTERNAL_CA_FILE`, the CA the
    local-db server's certificate comes from (#432, docs/source/database-tls.md).

    Only as a default: a CA set any other way (`NEST_DATABASE_SSLROOTCERT[_DATA]`, the
    URL's `sslrootcert`) or an explicit `sslmode` weaker than `verify-ca` wins, and a
    missing file (no local-db server, so no CA was written) is no CA.
    """
    path = reader.get("NEST_DATABASE_INTERNAL_CA_FILE")
    return (
        path is not None
        and not ca_given
        and "sslrootcert" not in query
        and sslmode in (None, "", "verify-ca", "verify-full")
        and os.path.isfile(path)
    )


def _require_verified_tls(
    reader: _Reader, parts, query: dict[str, list[str]], sslmode: str | None, ca_given: bool
) -> None:
    """
    Checks the settings `NEST_DATABASE_TLS_REQUIRED=true` needs: `verify-full`, a CA
    named by Nest's own settings, a TCP host, and no libpq TLS variable that could
    disagree. Nothing is defaulted: a missing piece is an error, never a weaker mode.
    """
    prefix = "NEST_DATABASE_TLS_REQUIRED=true requires"
    # An invalid URL sslmode is reported on its own and never echoed (the query may
    # carry secrets).
    shown = (
        sslmode
        if sslmode in DATABASE_SSLMODES
        else ("an invalid value (not shown)" if sslmode else "the libpq default (prefer)")
    )
    if sslmode != "verify-full":
        reader.fail(
            f"{prefix} sslmode=verify-full (server certificate and host name verified), "
            f"not {shown}; set NEST_DATABASE_SSLMODE=verify-full "
            "or set only NEST_DATABASE_SSLROOTCERT"
        )
    if not ca_given and not query.get("sslrootcert"):
        reader.fail(
            f"{prefix} the CA that signed the database server certificate: set "
            "NEST_DATABASE_SSLROOTCERT or NEST_DATABASE_SSLROOTCERT_DATA, or use the "
            "local-db server's internal CA"
        )
    # libpq lets the query's `host` override the URL's, so both are checked.
    # libpq percent-decodes the URL's host (`%2Fvar%2Frun%2Fpostgresql` is a socket).
    hosts = [unquote(parts.hostname)] if parts.hostname else []
    hosts += [h for value in query.get("host", []) for h in value.split(",")]
    if not hosts or any(not host or host.startswith(("/", "@")) for host in hosts):
        # libpq never uses TLS on a Unix-domain socket, whatever sslmode says.
        reader.fail(f"{prefix} a TCP host name in NEST_DATABASE_URL, not a Unix socket")
    if any(value != "disable" for value in query.get("gssencmode", [])):
        # GSSAPI encryption is not TLS: pg_stat_ssl would refuse the session anyway.
        reader.fail(f"{prefix} gssencmode=disable (or unset) in NEST_DATABASE_URL")
    stray = [name for name in LIBPQ_TLS_ENVIRONMENT if reader.get(name) is not None]
    if stray:
        reader.fail(
            f"{prefix} the NEST_DATABASE_SSL* settings to be the only TLS settings; unset "
            + ", ".join(stray)
        )


_SENDER_EXAMPLE = "Nest <nest@example.com>"


def _loopback_host(host: str) -> bool:
    return host == "localhost" or host.endswith(".localhost") or host in ("127.0.0.1", "::1")


def _sender(reader: _Reader) -> tuple[str, str] | None:
    raw = reader.get("NEST_EMAIL_FROM")
    if raw is None:
        reader.fail(
            "NEST_EMAIL_FROM is required when NEST_EMAIL_ENABLED=true; set it to the "
            f"verified sender, such as {_SENDER_EXAMPLE!r}"
        )
        return None
    name, address = parseaddr(raw, strict=True)
    try:
        if not address or "\r" in raw or "\n" in raw:
            raise ValueError
        parsed = Address(display_name=name, addr_spec=address)
        if not parsed.username or "." not in parsed.domain:
            raise ValueError
    except ValueError:
        reader.fail(f"NEST_EMAIL_FROM must be one address such as {_SENDER_EXAMPLE!r}, got {raw!r}")
        return None
    return str(parsed), parsed.addr_spec


def _email_public_url(reader: _Reader) -> str | None:
    raw = reader.get("NEST_PUBLIC_URL")
    if raw is None:
        reader.fail(
            "NEST_PUBLIC_URL is required when NEST_EMAIL_ENABLED=true: links in messages "
            "are built from it, such as https://nest.example.com"
        )
        return None
    parts = urlsplit(raw)
    hostname = parts.hostname or ""
    if parts.scheme != "https" and not (parts.scheme == "http" and _loopback_host(hostname)):
        reader.fail(
            "NEST_PUBLIC_URL must be an https:// URL when email is enabled, because "
            f"invitation links carry tokens; got {raw!r}"
        )
        return None
    if parts.fragment:
        reader.fail("NEST_PUBLIC_URL must not contain a fragment when email is enabled")
        return None
    return raw.rstrip("/")


def _email(reader: _Reader, database: DatabaseConfig | None) -> EmailConfig | None:
    """
    Reads the `NEST_EMAIL_*` and `NEST_SMTP_*` settings.

    Nothing is read unless `NEST_EMAIL_ENABLED=true`, so a deployment without mail
    never fails on a stale SMTP setting. When enabled, every required setting is
    validated and an insecure transport is never chosen silently.
    """
    if not reader.boolean("NEST_EMAIL_ENABLED"):
        return None
    before = len(reader.problems)
    provider = reader.choice("NEST_EMAIL_PROVIDER", EMAIL_PROVIDERS, "smtp")
    sender = _sender(reader)
    public_url = _email_public_url(reader)
    if database is None and reader.get("NEST_DATABASE_URL") is None:
        reader.fail(
            "NEST_EMAIL_ENABLED=true needs NEST_DATABASE_URL: queued messages and their "
            "delivery status are kept in the database outbox"
        )

    host = reader.get("NEST_SMTP_HOST")
    if host is None:
        reader.fail("NEST_SMTP_HOST is required when NEST_EMAIL_ENABLED=true")
    elif not _HOST.fullmatch(host):
        reader.fail(f"NEST_SMTP_HOST must be a host name, got {host!r}")

    starttls = reader.boolean("NEST_SMTP_STARTTLS", default=True)
    implicit = reader.boolean("NEST_SMTP_IMPLICIT_TLS", default=False)
    if implicit and reader.get("NEST_SMTP_STARTTLS") is None:
        starttls = False
    if starttls and implicit:
        reader.fail("Set only one of NEST_SMTP_STARTTLS=true and NEST_SMTP_IMPLICIT_TLS=true")
    elif not (starttls or implicit):
        reader.fail(
            "NEST_SMTP_STARTTLS=false needs NEST_SMTP_IMPLICIT_TLS=true: Nest never sends "
            "mail over an unencrypted connection"
        )
    tls_mode = "implicit" if implicit and not starttls else "starttls"
    default_port = (
        DEFAULT_SMTP_IMPLICIT_TLS_PORT if tls_mode == "implicit" else DEFAULT_SMTP_STARTTLS_PORT
    )
    port = reader.integer("NEST_SMTP_PORT", default_port, 1)
    if port > 65535:
        reader.fail(f"NEST_SMTP_PORT must be at most 65535, got {port}")

    username = reader.get("NEST_SMTP_USERNAME")
    password_raw, password_file, has_password = reader.secret_source(
        "NEST_SMTP_PASSWORD", "NEST_SMTP_PASSWORD_FILE"
    )
    if username is None and has_password:
        reader.fail("NEST_SMTP_PASSWORD needs NEST_SMTP_USERNAME")
    if username is not None and not has_password:
        reader.fail(
            "NEST_SMTP_USERNAME needs a password: set NEST_SMTP_PASSWORD_FILE (recommended) "
            "or NEST_SMTP_PASSWORD"
        )
    ca_data, ca_file, _ = reader.content_source(
        "NEST_SMTP_CA", "NEST_SMTP_CA_FILE", kind="certificate"
    )
    timeout = reader.seconds("NEST_SMTP_TIMEOUT", DEFAULT_SMTP_TIMEOUT)

    max_attempts = reader.integer("NEST_EMAIL_MAX_ATTEMPTS", DEFAULT_EMAIL_MAX_ATTEMPTS, 1)
    if max_attempts > 100:
        reader.fail(f"NEST_EMAIL_MAX_ATTEMPTS must be at most 100, got {max_attempts}")
    retry_delay = reader.seconds("NEST_EMAIL_RETRY_DELAY", DEFAULT_EMAIL_RETRY_DELAY)
    retry_max_delay = reader.seconds("NEST_EMAIL_RETRY_MAX_DELAY", DEFAULT_EMAIL_RETRY_MAX_DELAY)
    if retry_max_delay < retry_delay:
        reader.fail("NEST_EMAIL_RETRY_MAX_DELAY must be at least NEST_EMAIL_RETRY_DELAY")
    poll_interval = reader.seconds("NEST_EMAIL_POLL_INTERVAL", DEFAULT_EMAIL_POLL_INTERVAL)
    timezone = _email_timezone(reader)

    if len(reader.problems) > before or sender is None or public_url is None or host is None:
        return None
    return EmailConfig(
        provider=provider,
        sender=sender[0],
        sender_address=sender[1],
        public_url=public_url,
        smtp=SMTPConfig(
            host=host,
            port=port,
            tls_mode=tls_mode,
            username=username,
            password=Secret(password_raw) if password_raw is not None else None,
            password_file=password_file,
            ca_file=ca_file,
            ca_data=ca_data,
            timeout=timeout,
        ),
        max_attempts=max_attempts,
        retry_delay=retry_delay,
        retry_max_delay=retry_max_delay,
        poll_interval=poll_interval,
        timezone=timezone,
    )


def _email_timezone(reader: _Reader) -> ZoneInfo:
    """`NEST_EMAIL_TIMEZONE`: an IANA zone name such as `Asia/Taipei`, `UTC` by default."""
    raw = reader.get("NEST_EMAIL_TIMEZONE")
    try:
        # ZoneInfo refuses absolute and escaping paths; a non-TZif file is a ValueError.
        return ZoneInfo(raw or DEFAULT_EMAIL_TIMEZONE)
    except ValueError, OSError, ZoneInfoNotFoundError:
        reader.fail(
            f"NEST_EMAIL_TIMEZONE must be an IANA time zone name such as Asia/Taipei or "
            f"UTC, got {raw!r}"
        )
        return ZoneInfo(DEFAULT_EMAIL_TIMEZONE)


_REDIRECT_EXAMPLE = "https://nest.example.com/auth/google/callback"
_GOOGLE_CLIENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")


def _google_redirect_url(reader: _Reader) -> str | None:
    raw = reader.get("NEST_GOOGLE_REDIRECT_URL")
    if raw is None:
        reader.fail(
            "NEST_GOOGLE_REDIRECT_URL is required with NEST_GOOGLE_CLIENT_ID; set it to the "
            f"callback URL registered with Google, such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    try:
        parts = urlsplit(raw)
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError:
        reader.fail(f"NEST_GOOGLE_REDIRECT_URL must be a URL, got {raw!r}")
        return None
    hostname = parts.hostname or ""
    if parts.scheme != "https" and not (parts.scheme == "http" and _loopback_host(hostname)):
        reader.fail(
            "NEST_GOOGLE_REDIRECT_URL must be an https:// URL (http:// only for localhost), "
            f"because it receives authorization codes; got {raw!r}"
        )
        return None
    if not hostname or parts.username or parts.password:
        reader.fail("NEST_GOOGLE_REDIRECT_URL must name a host and contain no credentials")
        return None
    if parts.query or parts.fragment or "#" in raw:
        reader.fail("NEST_GOOGLE_REDIRECT_URL must not contain a query string or fragment")
        return None
    if not parts.path.startswith("/") or parts.path == "/":
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must have a callback path, such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path == "/auth/google/login":
        reader.fail(
            "NEST_GOOGLE_REDIRECT_URL must not use /auth/google/login, which starts a "
            f"sign-in; use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path.startswith(AUTH_CLI_PREFIX):
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, a CLI sign-in route; "
            f"use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path == PROJECTS_API_PATH or parts.path.startswith(PROJECTS_API_PATH + "/"):
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, a Projects API route; "
            f"use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path == ADMIN_API_PATH or parts.path.startswith(ADMIN_API_PATH + "/"):
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, a privileged management API "
            f"route; use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path == PLATFORMS_API_PATH or parts.path.startswith(PLATFORMS_API_PATH + "/"):
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, a Platforms API route; "
            f"use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    for root, what in ((ACCOUNT_API_PATH, "an account API"), (API_V1_PATH, "a Usage API")):
        if parts.path == root or parts.path.startswith(root + "/"):
            reader.fail(
                f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, {what} route; "
                f"use a callback path such as {_REDIRECT_EXAMPLE!r}"
            )
            return None
    if parts.path == USAGE_API_PATH or parts.path.startswith(USAGE_API_PATH + "/"):
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, a usage API route; "
            f"use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path in (INVITATIONS_API_PATH, INVITATION_PAGE_PATH) or parts.path.startswith(
        INVITATIONS_API_PATH + "/"
    ):
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, an invitation route; "
            f"use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path == CONNECT_API_PATH or parts.path.startswith(CONNECT_API_PATH + "/"):
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, a Management Console API "
            f"route; use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path == CONSOLE_PATH or parts.path.startswith(CONSOLE_PATH + "/"):
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, a Management Console route; "
            f"use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    if parts.path in AUTH_SESSION_PATHS:
        reader.fail(
            f"NEST_GOOGLE_REDIRECT_URL must not use {parts.path}, a browser session route; "
            f"use a callback path such as {_REDIRECT_EXAMPLE!r}"
        )
        return None
    return raw


def _session_policy(reader: _Reader) -> SessionPolicy:
    """Reads the `NEST_AUTH_*` session lifetimes and checks that they nest."""
    before = len(reader.problems)
    access = reader.seconds("NEST_AUTH_ACCESS_TOKEN_TTL", DEFAULT_ACCESS_TOKEN_TTL)
    lifetime = reader.seconds("NEST_AUTH_SESSION_MAX_LIFETIME", DEFAULT_SESSION_MAX_LIFETIME)
    # Unset, it follows a shorter session lifetime, so setting only that one is valid.
    refresh = reader.seconds("NEST_AUTH_REFRESH_TTL", min(DEFAULT_REFRESH_TTL, lifetime))
    if not 60 <= access <= 3600:
        reader.fail(
            f"NEST_AUTH_ACCESS_TOKEN_TTL must be between 60 and 3600 seconds, got {access:g}"
        )
    elif refresh < access:
        # An unset refresh lifetime is only this short because the session's is.
        given = reader.get("NEST_AUTH_REFRESH_TTL") is not None
        name = "NEST_AUTH_REFRESH_TTL" if given else "NEST_AUTH_SESSION_MAX_LIFETIME"
        reader.fail(
            f"{name} ({refresh:.0f} seconds) must be at least "
            f"NEST_AUTH_ACCESS_TOKEN_TTL ({access:.0f} seconds)"
        )
    elif lifetime < refresh:
        reader.fail(
            f"NEST_AUTH_SESSION_MAX_LIFETIME ({lifetime:.0f} seconds) must be at least "
            f"NEST_AUTH_REFRESH_TTL ({refresh:.0f} seconds)"
        )
    if lifetime > MAX_SESSION_LIFETIME:
        reader.fail(
            f"NEST_AUTH_SESSION_MAX_LIFETIME must be at most {MAX_SESSION_LIFETIME:.0f} seconds "
            f"(90 days), got {lifetime:.0f}"
        )
    if len(reader.problems) > before:
        return SessionPolicy()
    return SessionPolicy(access, refresh, lifetime)


def _google(reader: _Reader, database: DatabaseConfig | None) -> GoogleAuthConfig | None:
    """
    Reads the `NEST_GOOGLE_*` settings and `NEST_AUTH_HTTP_BIND`.

    Google sign-in is enabled by `NEST_GOOGLE_CLIENT_ID`. A secret or redirect URL
    without a client ID is reported rather than ignored, so a half-configured
    deployment fails at startup instead of silently running without sign-in.
    """
    client_id = reader.get("NEST_GOOGLE_CLIENT_ID")
    if client_id is None:
        stray = [
            n
            for n in (*GOOGLE_SETTINGS, *CONSOLE_SETTINGS)
            if n != "NEST_GOOGLE_CLIENT_ID" and reader.get(n)
        ]
        if stray:
            reader.fail(f"{', '.join(stray)} needs NEST_GOOGLE_CLIENT_ID")
        return None
    before = len(reader.problems)
    if not _GOOGLE_CLIENT_ID.fullmatch(client_id):
        reader.fail(
            "NEST_GOOGLE_CLIENT_ID must be the OAuth client ID, such as "
            "'1234-abc.apps.googleusercontent.com'"
        )
    secret_raw, secret_file, secret_set = reader.secret_source(
        "NEST_GOOGLE_CLIENT_SECRET", "NEST_GOOGLE_CLIENT_SECRET_FILE"
    )
    if not secret_set:
        reader.fail(
            "NEST_GOOGLE_CLIENT_ID needs a client secret: set NEST_GOOGLE_CLIENT_SECRET_FILE "
            "(recommended) or NEST_GOOGLE_CLIENT_SECRET"
        )
    redirect_url = _google_redirect_url(reader)
    http_bind = reader.address("NEST_AUTH_HTTP_BIND", DEFAULT_AUTH_HTTP_BIND)
    sessions = _session_policy(reader)
    if database is None and reader.get("NEST_DATABASE_URL") is None:
        reader.fail(
            "NEST_GOOGLE_CLIENT_ID needs NEST_DATABASE_URL: Users, their Google identities, "
            "sessions and pending sign-ins are stored in the database"
        )
    console = _console_connect(reader, redirect_url)
    legacy = _legacy_origins(reader, redirect_url)
    if len(reader.problems) > before or redirect_url is None:
        return None
    return GoogleAuthConfig(
        client_id=client_id,
        redirect_url=redirect_url,
        client_secret=Secret(secret_raw) if secret_raw is not None else None,
        client_secret_file=secret_file,
        http_bind=http_bind,
        sessions=sessions,
        console=console,
        legacy_origins=legacy,
    )


MAX_LEGACY_ORIGINS = 4
"""Most entries `NEST_AUTH_LEGACY_ORIGINS` may list."""


def _legacy_origins(reader: _Reader, redirect_url: str | None) -> tuple[str, ...]:
    """
    Reads `NEST_AUTH_LEGACY_ORIGINS`: comma-separated exact `https://` origins (no
    path, no wildcard) that this listener answered before the sign-in origin moved
    to the redirect URL's. Never the canonical origin itself.
    """
    raw = reader.get("NEST_AUTH_LEGACY_ORIGINS")
    if raw is None:
        return ()
    canonical = None
    if redirect_url is not None:
        parts = urlsplit(redirect_url)
        canonical = f"{parts.scheme}://{parts.netloc}".lower()
    found: list[str] = []
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        if "*" in item:
            reader.fail("NEST_AUTH_LEGACY_ORIGINS lists exact origins; wildcards are refused")
            return ()
        try:
            origin = normalize_auth_url(item)
        except ValueError as exc:
            reader.fail(f"NEST_AUTH_LEGACY_ORIGINS entry {exc}; got {item!r}")
            return ()
        if not origin.startswith("https://"):
            reader.fail(f"NEST_AUTH_LEGACY_ORIGINS entries must be https:// origins; got {item!r}")
            return ()
        if origin == canonical:
            reader.fail(
                f"NEST_AUTH_LEGACY_ORIGINS must not list {origin}, the sign-in origin of "
                "NEST_GOOGLE_REDIRECT_URL"
            )
            return ()
        if origin not in found:
            found.append(origin)
    if len(found) > MAX_LEGACY_ORIGINS:
        reader.fail(f"NEST_AUTH_LEGACY_ORIGINS lists at most {MAX_LEGACY_ORIGINS} origins")
        return ()
    return tuple(found)


def _console_connect(reader: _Reader, redirect_url: str | None) -> ConsoleConnectConfig:
    """
    Reads the `NEST_CONSOLE_*` connection profiles (G02c).

    The values end up in commands users copy into a shell, so the address must be a
    plain `host:port` and nothing else is free text. The rules are the SDK's own: a
    non-loopback address needs an explicit TLS choice, the hosted public gateway is
    offered only as the hosted profile, and the hosted session is offered to a
    custom address only over TLS (the SDK would refuse the copied settings otherwise).
    """
    before = len(reader.problems)
    address = reader.get("NEST_CONSOLE_CONTROLLER_ADDRESS")
    tls_set = reader.get("NEST_CONSOLE_CONTROLLER_TLS") is not None
    tls = reader.boolean("NEST_CONSOLE_CONTROLLER_TLS") if tls_set else None
    hosted = (reader.get("NEST_CONSOLE_HOSTED_PROFILE") or "off").lower()
    if hosted not in CONSOLE_HOSTED_PROFILES:
        reader.fail(
            f"NEST_CONSOLE_HOSTED_PROFILE must be one of {', '.join(CONSOLE_HOSTED_PROFILES)}"
        )
    origin = None
    if redirect_url is not None:
        parts = urlsplit(redirect_url)
        origin = f"{parts.scheme}://{parts.netloc}"
    if address is not None:
        host, sep, port = address.rpartition(":")
        if not (
            sep
            and _HOST.fullmatch(host)
            and port.isdecimal()
            and port.isascii()
            and 0 < int(port) <= 65535
        ):
            reader.fail(
                "NEST_CONSOLE_CONTROLLER_ADDRESS must be the Controller's host:port, such as "
                f"'nest-controller.example.ts.net:50051'; got {address!r}"
            )
        elif is_hosted_gateway(address):
            reader.fail(
                "NEST_CONSOLE_CONTROLLER_ADDRESS names the hosted public gateway; offer it with "
                "NEST_CONSOLE_HOSTED_PROFILE=pilot instead"
            )
        elif _same_address(address, HOSTED_CONTROLLER_ADDRESS):
            reader.fail(
                f"NEST_CONSOLE_CONTROLLER_ADDRESS {address} is retired (the SDK refuses it); "
                "offer this deployment's Tailnet name, such as "
                f"{RELEASE_TAILNET_ADDRESS} (Release) or {MAIN_TAILNET_ADDRESS} (Main)"
            )
        elif tls is None and not _loopback_host(host):
            reader.fail(
                "NEST_CONSOLE_CONTROLLER_ADDRESS needs an explicit NEST_CONSOLE_CONTROLLER_TLS "
                "(true, or false only on an encrypted, access-controlled private network)"
            )
        elif origin in HOSTED_SESSION_ORIGINS and (
            refusal := hosted_session_refusal(origin, address, bool(tls))
        ) in ("cross", "plaintext") + (() if tls else ("unbound",)):
            if refusal == "cross":
                owner = hosted_deployment(address=address)
                assert owner is not None
                reader.fail(
                    f"NEST_CONSOLE_CONTROLLER_ADDRESS {address} is the {owner.name} "
                    f"deployment's Controller, which never accepts sessions from this "
                    f"Nest's sign-in origin {origin}; offer this deployment's own Tailnet name"
                )
            else:
                reader.fail(
                    f"NEST_CONSOLE_CONTROLLER_ADDRESS {address} is not this deployment's "
                    "Tailnet Controller, so the SDK sends it the hosted session only over "
                    "TLS; set NEST_CONSOLE_CONTROLLER_TLS=true"
                )
    elif tls_set:
        reader.fail("NEST_CONSOLE_CONTROLLER_TLS needs NEST_CONSOLE_CONTROLLER_ADDRESS")
    # On an earlier hosted origin the pilot is accepted (so an upgrade before the
    # origin move still starts) but not offered: the hosted profile sends only the
    # session of HOSTED_AUTH_URL.
    if hosted == "pilot" and origin is not None and origin not in HOSTED_SESSION_ORIGINS:
        reader.fail(
            "NEST_CONSOLE_HOSTED_PROFILE=pilot offers the Cerulean-hosted profile, which "
            f"sends only the session of {HOSTED_AUTH_URL}; this Nest signs in at {origin}"
        )
    install_ref = reader.get("NEST_CONSOLE_INSTALL_REF")
    if not install_ref:
        install_ref = _image_install_ref(
            reader.get("NEST_BUILD_TAG") or "", reader.get("NEST_BUILD_CHANNEL") or ""
        )
    if not _INSTALL_REF.fullmatch(install_ref):
        reader.fail(
            "NEST_CONSOLE_INSTALL_REF must be main or a release tag such as v0.1.0a5; "
            f"got {install_ref!r}"
        )
    build_revision = reader.get("NEST_BUILD_REVISION")
    if build_revision is not None and not _BUILD_REVISION.fullmatch(build_revision):
        reader.fail(
            "NEST_BUILD_REVISION must be the full 40-character commit the image was built "
            f"from, or empty; got {build_revision[:48]!r}"
        )
    languages = _console_languages(reader)
    if len(reader.problems) > before:
        return ConsoleConnectConfig()
    return ConsoleConnectConfig(
        address,
        tls if address is not None else None,
        hosted,
        install_ref=install_ref,
        build_revision=build_revision,
        languages=languages,
    )


def console_connect_from_environ(
    environ: Mapping[str, str], redirect_url: str | None
) -> tuple[ConsoleConnectConfig, list[str]]:
    """
    Builds the Console connection settings from an effective environment (env and
    file merged with a stored document, when one applies), using the same reader
    and checks as startup. Returns the settings and any problems; on problems the
    settings are the empty default and must not be served.
    """
    reader = _Reader(environ)
    config = _console_connect(reader, redirect_url)
    return config, list(reader.problems)


def _console_languages(reader: _Reader) -> tuple[str, ...]:
    """`NEST_CONSOLE_LANGUAGES`: a comma-separated list from [`config.CONSOLE_LOCALES`],
    matched without regard to case, in their canonical order with English always first.
    Unset, every language the Console has (#466); `en` alone turns the others off."""
    raw = reader.get("NEST_CONSOLE_LANGUAGES")
    if raw is None:
        return CONSOLE_LOCALES
    known = {locale.lower(): locale for locale in CONSOLE_LOCALES}
    chosen = {"en"}
    for item in raw.split(","):
        locale = known.get(item.strip().lower())
        if locale is None:
            reader.fail(
                f"NEST_CONSOLE_LANGUAGES lists {item.strip()[:16]!r}; the Console's languages "
                f"are {', '.join(CONSOLE_LOCALES)}"
            )
            return ("en",)
        chosen.add(locale)
    return tuple(locale for locale in CONSOLE_LOCALES if locale in chosen)


def _image_install_ref(build_tag: str, channel: str) -> str:
    """
    The install ref an image defaults to when none is set (#424). On the `release`
    channel (`NEST_BUILD_CHANNEL`) it is `v` plus the package version, which must be
    a final or pre-release; a recorded `NEST_BUILD_TAG` counts only when it equals
    that ref. Any other version (`.dev`, local, post) warns and gives `main`, so the
    Console keeps the revision pin. On other channels it is the recorded release
    tag, else `main`. An invalid record is ignored.
    """
    tagged = build_tag if build_tag != "main" and _INSTALL_REF.fullmatch(build_tag) else None
    if channel != "release":
        return tagged or "main"
    from . import __version__

    ref = f"v{__version__}"
    if ref == "vmain" or not _INSTALL_REF.fullmatch(ref):
        logging.getLogger(__name__).warning(
            "NEST_BUILD_CHANNEL=release, but version %r is not a release; "
            "the Console install command keeps the build's commit",
            __version__,
        )
        return "main"
    if tagged and tagged != ref:
        logging.getLogger(__name__).warning(
            "NEST_BUILD_TAG %s is not this build's version %s; using %s", tagged, __version__, ref
        )
    return ref


_INSTALL_REF = re.compile(r"main|v\d{1,4}\.\d{1,4}\.\d{1,4}(?:(?:a|b|rc)\d{1,4})?")
"""`NEST_CONSOLE_INSTALL_REF`: `main` or a release tag. Nothing else can reach the
copied install command."""

_BUILD_REVISION = re.compile(r"[0-9a-f]{40}")
"""`NEST_BUILD_REVISION`: a full lowercase commit ID, the only other ref the copied
install command can name."""


def load_database_config(environ: Mapping[str, str] | None = None) -> DatabaseConfig:
    """
    Reads and validates the `NEST_DATABASE_*` settings for `nest-db`.

    Args:
        environ (`Mapping[str, str]`, *optional*): Environment. Defaults to `os.environ`.

    Returns:
        [`config.DatabaseConfig`]: The validated settings.

    Raises:
        [`config.ConfigError`]: If `NEST_DATABASE_URL` is unset or a setting is invalid.
    """
    reader = _Reader(environ)
    database = _database(reader)
    if database is None and not reader.problems:
        reader.fail(
            "NEST_DATABASE_URL is required; set it to the externally managed PostgreSQL "
            f"database, such as {_DATABASE_URL_EXAMPLE}"
        )
    if reader.problems or database is None:
        raise ConfigError(reader.problems)
    return database


def load_log_level(environ: Mapping[str, str] | None = None) -> tuple[str, bool]:
    """
    Reads `NEST_LOG_LEVEL`.

    Args:
        environ (`Mapping[str, str]`, *optional*): Environment. Defaults to `os.environ`.

    Returns:
        `tuple[str, bool]`: The level name and whether the requested value was valid.
            Invalid values fall back to `INFO` so workers never fail on logging.
    """
    return parse_log_level((os.environ if environ is None else environ).get("NEST_LOG_LEVEL"))


def load_executor(environ: Mapping[str, str] | None = None) -> str:
    """
    Reads and validates `NEST_EXECUTOR`.

    Raises:
        [`config.ConfigError`]: If the value is neither `local` nor `slurm`.
    """
    reader = _Reader(environ)
    executor = reader.choice("NEST_EXECUTOR", EXECUTORS, "local")
    if reader.problems:
        raise ConfigError(reader.problems)
    return executor


def load_controller_config(environ: Mapping[str, str] | None = None) -> ControllerConfig:
    """
    Reads and validates every Controller setting.

    Args:
        environ (`Mapping[str, str]`, *optional*): Environment. Defaults to `os.environ`.

    Returns:
        [`config.ControllerConfig`]: The validated configuration.

    Raises:
        [`config.ConfigError`]: Listing every missing or invalid setting.
    """
    reader = _Reader(environ)
    _merge_platforms_env(reader)
    executor = reader.choice("NEST_EXECUTOR", EXECUTORS, "local")
    bind = reader.address("NEST_CONTROLLER_BIND", DEFAULT_CONTROLLER_BIND)
    level, valid_level = load_log_level(reader.environ)
    if not valid_level:
        reader.fail(f"NEST_LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}")
    timeouts = {
        "ssh_timeout": reader.seconds("NEST_SSH_TIMEOUT", DEFAULT_SSH_TIMEOUT),
        "result_timeout": reader.seconds("NEST_RESULT_TIMEOUT", DEFAULT_RESULT_TIMEOUT),
        "environment_timeout": reader.seconds(
            "NEST_ENVIRONMENT_TIMEOUT", DEFAULT_ENVIRONMENT_TIMEOUT
        ),
        "poll_interval": reader.seconds("NEST_POLL_INTERVAL", DEFAULT_POLL_INTERVAL),
        "pending_blocked_timeout": reader.seconds(
            "NEST_PENDING_BLOCKED_TIMEOUT", DEFAULT_PENDING_BLOCKED_TIMEOUT, allow_zero=True
        ),
        "pending_limit_timeout": (
            reader.seconds("NEST_PENDING_LIMIT_TIMEOUT", 0, allow_zero=True)
            if reader.get("NEST_PENDING_LIMIT_TIMEOUT") is not None
            else None
        ),
        "cancel_blocked_jobs": reader.boolean("NEST_CANCEL_BLOCKED_JOBS"),
    }
    package_download_timeout = _package_download_timeout(reader)
    accounting_interval = reader.seconds("NEST_ACCOUNTING_INTERVAL", DEFAULT_ACCOUNTING_INTERVAL)
    accounting_batch = reader.integer("NEST_ACCOUNTING_BATCH", DEFAULT_ACCOUNTING_BATCH, 1)
    if accounting_batch > MAX_ACCOUNTING_BATCH:
        reader.fail(
            f"NEST_ACCOUNTING_BATCH must be at most {MAX_ACCOUNTING_BATCH}, got {accounting_batch}"
        )
    accounting_deadline = reader.seconds("NEST_ACCOUNTING_DEADLINE", DEFAULT_ACCOUNTING_DEADLINE)
    submission_reconcile = reader.boolean("NEST_SUBMISSION_RECONCILE", True)
    admission_abandon_after = reader.seconds(
        "NEST_ADMISSION_ABANDON_AFTER", DEFAULT_ADMISSION_ABANDON_AFTER
    )
    if not MIN_ADMISSION_ABANDON_AFTER <= admission_abandon_after <= MAX_ADMISSION_ABANDON_AFTER:
        reader.fail(
            f"NEST_ADMISSION_ABANDON_AFTER must be between {MIN_ADMISSION_ABANDON_AFTER:.0f} and "
            f"{MAX_ADMISSION_ABANDON_AFTER:.0f} seconds, got {admission_abandon_after:g}"
        )

    platforms, default_platform, platform_warnings = _platforms(reader, executor)

    ssh = _ssh_policy(reader, list(platforms.values()))

    cert_pem, cert_file, cert_set = reader.content_source(
        "NEST_TLS_CERT", "NEST_TLS_CERT_FILE", kind="certificate"
    )
    key_pem, key_file, key_set = reader.content_source(
        "NEST_TLS_KEY", "NEST_TLS_KEY_FILE", kind="private key"
    )
    if cert_set != key_set:
        reader.fail(
            "Set both NEST_TLS_CERT_FILE and NEST_TLS_KEY_FILE (or NEST_TLS_CERT and "
            "NEST_TLS_KEY), or neither"
        )
    tls = (
        TLSConfig(
            cert_file=cert_file,
            key_file=key_file,
            cert_pem=cert_pem,
            key_pem=Secret(key_pem) if key_pem is not None else None,
        )
        if (cert_file or cert_pem) and (key_file or key_pem)
        else None
    )

    public_url = reader.get("NEST_PUBLIC_URL")
    if public_url is not None:
        parts = urlsplit(public_url)
        if parts.scheme not in ("grpc", "grpcs", "http", "https") or not parts.hostname:
            reader.fail(
                f"NEST_PUBLIC_URL must be a grpc(s):// or http(s):// URL, got {public_url!r}"
            )
        elif parts.password or parts.query:
            reader.fail("NEST_PUBLIC_URL must not contain credentials or a query string")

    database = _database(reader)
    email = _email(reader, database)
    google = _google(reader, database)
    bootstrap_admin_email = _bootstrap_admin_email(reader, database)
    auth, allow_plaintext, allowed_projects = _controller_auth(reader, database, bind, tls)
    workload = _workload(reader, database, google, auth)
    provider_approvals = _provider_approvals(reader, auth)
    execution_registry = _execution_registry(
        reader, auth, platforms.get(default_platform) if default_platform else None
    )
    execution_authorities = _execution_authorities(reader, execution_registry)
    legacy_workers = reader.choice("NEST_LEGACY_WORKERS", LEGACY_WORKER_POLICIES, "refuse")
    rpc = _rpc_policy(reader, bind, auth, executor)
    limits = _admission_limits(reader, execution_registry)
    package_downloads = _bounded(
        reader, "NEST_LIMIT_PACKAGE_DOWNLOADS", DEFAULT_LIMIT_PACKAGE_DOWNLOADS
    )
    if package_downloads > MAX_LIMIT_PACKAGE_DOWNLOADS:
        reader.fail(
            f"NEST_LIMIT_PACKAGE_DOWNLOADS must be at most {MAX_LIMIT_PACKAGE_DOWNLOADS}, "
            f"got {package_downloads}"
        )
    for platform in platforms.values():
        _check_wheel_store(
            reader,
            platform,
            ssh_timeout=float(timeouts["ssh_timeout"] or 0),
            execution_registry=execution_registry,
        )
    _check_stores_apart(reader, list(platforms.values()))
    capped = sorted(
        platform.id
        for platform in platforms.values()
        if platform.gpu_types is not None and platform.gpu_types.limits
    )
    if capped and execution_registry != "required":
        # Per-type caps are counted only from the registry's reservations: the
        # legacy path would run every untyped call (and batch script) uncounted.
        reader.fail(
            f"gpu_type_limits in the GPU type inventory of {', '.join(capped)} need "
            "NEST_EXECUTION_REGISTRY=required: only registry-backed admission counts them, "
            "and the legacy path would run calls past them"
        )
    public_pilot = reader.boolean("NEST_PUBLIC_PILOT")
    worker_bundle = reader.get("NEST_WORKER_BUNDLE")
    if worker_bundle is not None and not (
        os.path.isabs(worker_bundle) and os.path.isdir(worker_bundle)
    ):
        reader.fail(f"NEST_WORKER_BUNDLE must name an existing directory, got {worker_bundle!r}")
    if public_pilot and not reader.problems:
        _check_public_pilot(
            reader,
            auth=auth,
            executor=executor,
            execution_registry=execution_registry,
            limits=limits,
            rpc=rpc,
            allowed_projects=allowed_projects,
            provider_approvals=provider_approvals,
            tls=tls,
            allow_plaintext=allow_plaintext,
            environment_timeout=float(timeouts["environment_timeout"] or 0),
            result_timeout=float(timeouts["result_timeout"] or 0),
        )
    archive = _archive(reader, execution_registry, database)
    files = _files(reader, archive)
    scratch = _scratch(reader, execution_registry, database)
    session_cleanup_interval = _session_cleanup(reader, database)
    observe_interval = _observe_interval(reader, execution_registry, database)
    _reserved(reader)

    if reader.problems:
        raise ConfigError(reader.problems)
    return ControllerConfig(
        bind=bind,
        executor=executor,
        log_level=level,
        platforms=platforms,
        default_platform=default_platform,
        warnings=(*platform_warnings, *reader.warnings),
        ssh=ssh,
        tls=tls,
        public_url=public_url,
        database=database,
        email=email,
        google=google,
        workload=workload,
        bootstrap_admin_email=bootstrap_admin_email,
        auth=auth,
        allow_plaintext=allow_plaintext,
        allowed_projects=allowed_projects,
        provider_approvals=provider_approvals,
        execution_registry=execution_registry,
        legacy_workers=legacy_workers,
        rpc=rpc,
        limits=limits,
        package_downloads=package_downloads,
        package_download_timeout=package_download_timeout,
        execution_authorities=execution_authorities,
        public_pilot=public_pilot,
        worker_bundle=worker_bundle,
        accounting_interval=accounting_interval,
        accounting_batch=accounting_batch,
        accounting_deadline=accounting_deadline,
        observe_interval=observe_interval,
        submission_reconcile=submission_reconcile,
        admission_abandon_after=admission_abandon_after,
        **archive,
        **files,
        **scratch,
        **timeouts,
        session_cleanup_interval=session_cleanup_interval,
    )


def _archive(
    reader: _Reader, execution_registry: str, database: DatabaseConfig | None
) -> dict[str, Any]:
    """
    Reads the run archive's settings (#392, #431): `NEST_ARCHIVE_BACKEND` (`none`,
    the default, `s3` or `local`), the S3 backend's `NEST_ARCHIVE_S3_*` and the
    local backend's `NEST_ARCHIVE_LOCAL_DIR` (an existing absolute directory), the
    archiver's interval and batch, and the verified sweep (`NEST_ARCHIVE_SWEEP`,
    off by default, which needs `NEST_RETENTION_DAYS`). An archive needs the
    Execution Registry, whose final attempts it archives.

    `local` is refused unless `NEST_ARCHIVE_ALLOW_UNSAFE` is set, for development
    and test deployments only: it is not a durable deployment archive. `s3`, the
    durable backend, needs no override (Commander decision on #452).

    The sweep is refused unless `NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE` is set, whatever
    the backend, until its enablement gates are resolved (#453 review).

    Returns:
        `dict[str, Any]`: The `archive_*` and `retention_days` fields of
            [`config.ControllerConfig`].
    """
    from .archive import ARCHIVE_BACKENDS, check_key

    backend = reader.choice("NEST_ARCHIVE_BACKEND", ARCHIVE_BACKENDS, "none")
    local_dir = reader.get("NEST_ARCHIVE_LOCAL_DIR")
    interval = reader.seconds("NEST_ARCHIVE_INTERVAL", DEFAULT_ARCHIVE_INTERVAL)
    batch = reader.integer("NEST_ARCHIVE_BATCH", DEFAULT_ARCHIVE_BATCH, 1)
    if batch > MAX_ARCHIVE_BATCH:
        reader.fail(f"NEST_ARCHIVE_BATCH must be at most {MAX_ARCHIVE_BATCH}, got {batch}")
    if backend == "local":
        if local_dir is None:
            reader.fail("NEST_ARCHIVE_BACKEND=local needs NEST_ARCHIVE_LOCAL_DIR")
        elif not (os.path.isabs(local_dir) and os.path.isdir(local_dir)):
            reader.fail(
                f"NEST_ARCHIVE_LOCAL_DIR must name an existing absolute directory, got {local_dir!r}"
            )
    elif local_dir is not None:
        reader.fail("NEST_ARCHIVE_LOCAL_DIR needs NEST_ARCHIVE_BACKEND=local")
    s3 = _archive_s3(reader, check_key) if backend == "s3" else None
    if backend != "s3":
        for name in _ARCHIVE_S3_SETTINGS:
            if reader.get(name) is not None:
                reader.fail(f"{name} needs NEST_ARCHIVE_BACKEND=s3")
    if backend != "none" and (execution_registry != "required" or database is None):
        reader.fail(
            f"NEST_ARCHIVE_BACKEND={backend} needs NEST_EXECUTION_REGISTRY=required and "
            "a database: the run archive archives the registry's final attempts"
        )
    allow_unsafe = reader.boolean("NEST_ARCHIVE_ALLOW_UNSAFE")
    if backend == "local" and not allow_unsafe:
        reader.fail(
            "NEST_ARCHIVE_BACKEND=local is a local directory for development and tests, not "
            "a durable deployment archive. Use NEST_ARCHIVE_BACKEND=s3 on a deployment; only "
            "on a development or test deployment, set NEST_ARCHIVE_ALLOW_UNSAFE=1"
        )
    sweep = reader.boolean("NEST_ARCHIVE_SWEEP")
    retention: int | None = None
    raw = reader.get("NEST_RETENTION_DAYS")
    if raw is not None:
        if not raw.isdecimal() or not 1 <= int(raw) <= MAX_RETENTION_DAYS:
            reader.fail(
                f"NEST_RETENTION_DAYS must be a whole number of days from 1 to "
                f"{MAX_RETENTION_DAYS}, got {raw!r}"
            )
        else:
            retention = int(raw)
    if sweep and backend == "none":
        reader.fail("NEST_ARCHIVE_SWEEP needs a run archive: set NEST_ARCHIVE_BACKEND")
    if sweep and raw is None:
        reader.fail(
            "NEST_ARCHIVE_SWEEP needs NEST_RETENTION_DAYS: how many days after an attempt "
            "ended and was archived its cluster copies are kept. There is no default"
        )
    if sweep and not reader.boolean("NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE"):
        reader.fail(
            "NEST_ARCHIVE_SWEEP deletes cluster files and is not yet safe to enable: its "
            "enablement gates are open (see the run archive documentation). Only on a "
            "development or test deployment, set NEST_ARCHIVE_SWEEP_ALLOW_UNSAFE=1"
        )
    return {
        "archive_backend": backend,
        "archive_local_dir": local_dir,
        "archive_s3": s3,
        "archive_interval": interval,
        "archive_batch": batch,
        "archive_sweep": sweep,
        "retention_days": retention,
    }


def _observe_interval(
    reader: _Reader, execution_registry: str, database: DatabaseConfig | None
) -> int | None:
    """
    Reads `NEST_OBSERVE_INTERVAL` (#462; see [`observation.AttemptObserver`]): the
    seconds between the batched Slurm queries of the served Platform's live
    attempts, as a whole number from [`config.MIN_OBSERVE_INTERVAL`] to
    [`config.MAX_OBSERVE_INTERVAL`]. Unset or empty is off. It needs the Execution
    Registry, whose attempts it observes.

    Returns:
        `int | None`: The interval in seconds, or `None` when the pass is off.
    """
    raw = reader.get("NEST_OBSERVE_INTERVAL")
    if raw is None:
        return None
    if not raw.isdecimal() or not MIN_OBSERVE_INTERVAL <= int(raw) <= MAX_OBSERVE_INTERVAL:
        reader.fail(
            "NEST_OBSERVE_INTERVAL must be a whole number of seconds, at least "
            f"{MIN_OBSERVE_INTERVAL} and at most {MAX_OBSERVE_INTERVAL}, or unset to leave "
            f"the batched Slurm observation off, got {raw!r}"
        )
        return None
    if execution_registry != "required" or database is None:
        reader.fail(
            "NEST_OBSERVE_INTERVAL needs NEST_EXECUTION_REGISTRY=required and a database: "
            "the registry holds the attempts whose Slurm state is observed"
        )
        return None
    return int(raw)


def _scratch(
    reader: _Reader, execution_registry: str, database: DatabaseConfig | None
) -> dict[str, Any]:
    """
    Reads scratch maintenance's settings (#431 Phase 2, PR C; see
    [`scratch.ScratchMaintainer`]): `NEST_INPUT_DELETE_AT_TERMINAL`,
    `NEST_ENV_GC_DAYS` (unset is off), `NEST_DISK_CHECK` with
    `NEST_DISK_HIGH_PERCENT` and `NEST_DISK_CRITICAL_PERCENT`, and
    `NEST_SCRATCH_INTERVAL`. Each is off by default and needs the Execution
    Registry, which decides what is final or unused. Input deletion and
    environment GC are refused unless `NEST_MAINTENANCE_ALLOW_UNSAFE` is set,
    while their enablement gate (no-requeue) is open; the archive and sweep
    overrides do not cover them.

    Returns:
        `dict[str, Any]`: The matching fields of [`config.ControllerConfig`].
    """
    delete_inputs = reader.boolean("NEST_INPUT_DELETE_AT_TERMINAL")
    disk_check = reader.boolean("NEST_DISK_CHECK")
    high = reader.integer("NEST_DISK_HIGH_PERCENT", DEFAULT_DISK_HIGH_PERCENT, 1)
    critical = reader.integer("NEST_DISK_CRITICAL_PERCENT", DEFAULT_DISK_CRITICAL_PERCENT, 1)
    if not high <= critical <= 100:
        reader.fail(
            "NEST_DISK_HIGH_PERCENT must be at most NEST_DISK_CRITICAL_PERCENT, which must be "
            f"at most 100, got {high} and {critical}"
        )
    interval = reader.seconds("NEST_SCRATCH_INTERVAL", DEFAULT_SCRATCH_INTERVAL)
    gc_days: int | None = None
    raw = reader.get("NEST_ENV_GC_DAYS")
    if raw is not None:
        if not raw.isdecimal() or not 1 <= int(raw) <= MAX_ENV_GC_DAYS:
            reader.fail(
                f"NEST_ENV_GC_DAYS must be a whole number of days from 1 to {MAX_ENV_GC_DAYS}, "
                f"got {raw!r}"
            )
        else:
            gc_days = int(raw)
    enabled = [
        name
        for name, on in (
            ("NEST_INPUT_DELETE_AT_TERMINAL", delete_inputs),
            ("NEST_ENV_GC_DAYS", gc_days is not None),
            ("NEST_DISK_CHECK", disk_check),
        )
        if on
    ]
    destructive = [name for name in enabled if name != "NEST_DISK_CHECK"]
    if destructive and not reader.boolean("NEST_MAINTENANCE_ALLOW_UNSAFE"):
        reader.fail(
            f"{', '.join(destructive)} deletes cluster files and is not yet safe to enable: "
            "Slurm can requeue a job after the registry shows it final, and nothing yet "
            "prevents that (see scratch maintenance in the run documentation). Only on a "
            "development or test deployment, set NEST_MAINTENANCE_ALLOW_UNSAFE=1"
        )
    if enabled and (execution_registry != "required" or database is None):
        reader.fail(
            f"{', '.join(enabled)} needs NEST_EXECUTION_REGISTRY=required and a database: "
            "the registry decides which runs are final and which environments are unused"
        )
    return {
        "input_delete_at_terminal": delete_inputs,
        "env_gc_days": gc_days,
        "disk_check": disk_check,
        "disk_high_percent": high,
        "disk_critical_percent": critical,
        "scratch_interval": interval,
    }


def _session_cleanup(reader: _Reader, database: DatabaseConfig | None) -> float | None:
    """
    Reads `NEST_AUTH_SESSION_CLEANUP_INTERVAL`: seconds between passes that delete the
    sessions of ended logins (see [`session_cleanup.SessionCleaner`]); unset is
    off. It needs the database, where the sessions are.
    """
    if reader.get("NEST_AUTH_SESSION_CLEANUP_INTERVAL") is None:
        return None
    before = len(reader.problems)
    interval = reader.seconds("NEST_AUTH_SESSION_CLEANUP_INTERVAL", 0.0)
    if len(reader.problems) == before and not (
        MIN_SESSION_CLEANUP_INTERVAL <= interval <= MAX_SESSION_CLEANUP_INTERVAL
    ):
        reader.fail(
            "NEST_AUTH_SESSION_CLEANUP_INTERVAL must be a number of seconds from "
            f"{MIN_SESSION_CLEANUP_INTERVAL:.0f} to {MAX_SESSION_CLEANUP_INTERVAL:.0f}, got "
            f"{reader.get('NEST_AUTH_SESSION_CLEANUP_INTERVAL')!r}"
        )
        return None
    if database is None:
        reader.fail(
            "NEST_AUTH_SESSION_CLEANUP_INTERVAL needs NEST_DATABASE_URL: sessions are stored "
            "in the database"
        )
        return None
    return interval


def _endpoint_port_is_usable(endpoint: str) -> bool:
    """
    Whether the port an S3 endpoint names can be used: a number from 1 to 65535,
    or no port. [`urlsplit`]'s `port` raises on any other value (`:0`, `:99999`,
    `:abc`), and [`urlsplit`] itself on a host in brackets that is not closed
    (`https://[::1`), so both are read here, where the problem is reported and
    the start does not fail on the exception. The reader of the settings reports
    the host in brackets with the same message as the port.
    """
    try:
        port = urlsplit(endpoint).port
    except ValueError:
        return False
    return port is None or port >= 1


def _s3(
    reader: _Reader,
    owner: str,
    names: Mapping[str, str],
    check_key: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """
    Reads one S3 backend's settings from the environment variables `names` names
    for `bucket`, `region`, `endpoint`, `path_style`, `access_key_id`,
    `secret_access_key` and `secret_access_key_file`, and for `prefix` when
    `names` has it. Bucket, region and both credentials are required; the secret
    key comes from the environment or a file, no message shows it, and it is
    registered with the log filter. The `s3` extra must be installed. Problems
    name the setting and `owner`, which says which backend needs them. Returns
    `None` when any problem was found.
    """
    import importlib.util

    before = len(reader.problems)
    bucket = reader.get(names["bucket"])
    region = reader.get(names["region"])
    endpoint = reader.get(names["endpoint"])
    path_style = reader.boolean(names["path_style"])
    prefix = reader.get(names["prefix"]) if "prefix" in names else None
    access_key_id = reader.get(names["access_key_id"])
    secret, has_secret = reader.secret_value(
        names["secret_access_key"], names["secret_access_key_file"]
    )
    if bucket is None:
        reader.fail(f"{owner} needs {names['bucket']}")
    elif not _S3_BUCKET.fullmatch(bucket) or ".." in bucket:
        reader.fail(f"{names['bucket']} is not a valid bucket name, got {bucket!r}")
    if region is None:
        reader.fail(f"{owner} needs {names['region']}")
    elif not _S3_REGION.fullmatch(region):
        reader.fail(f"{names['region']} is not a valid region, got {region!r}")
    port_problem = (
        f"{names['endpoint']} must be an https:// URL with no path, user or query "
        "(http:// only to a loopback address), and must name a port from 1 to 65535"
    )
    if endpoint is not None:
        try:
            parsed: SplitResult | None = urlsplit(endpoint)
        except ValueError:
            # A host in brackets that is not closed (`https://[::1`). It is
            # reported with the problem of the port, as [`config._endpoint_port_is_usable`]
            # reports it for the archive's endpoint.
            parsed = None
        if parsed is None:
            reader.fail(port_problem)
        else:
            loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
            if (
                parsed.scheme not in ("https", "http")
                or (parsed.scheme == "http" and not loopback)
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                reader.fail(
                    f"{names['endpoint']} must be an https:// URL with no path, user or query "
                    "(http:// only to a loopback address)"
                )
            elif not _endpoint_port_is_usable(endpoint):
                reader.fail(port_problem)
    if prefix is not None and check_key is not None:
        try:
            check_key(prefix)
        except ValueError:
            reader.fail(
                f"{names['prefix']} must be a relative path of letters, digits, '_', '-' "
                "and '.' (no component starting with '.')"
            )
    if access_key_id is None or not has_secret:
        reader.fail(
            f"{owner} needs {names['access_key_id']} and "
            f"{names['secret_access_key_file']} (recommended) or {names['secret_access_key']}"
        )
    if importlib.util.find_spec("boto3") is None:
        reader.fail(f"{owner} needs the s3 extra: install cerulean-nest[s3]")
    if len(reader.problems) > before:
        return None
    if secret is None or bucket is None or region is None or access_key_id is None:
        return None
    register_secret(secret)
    return {
        "bucket": bucket,
        "region": region,
        "access_key_id": access_key_id,
        "secret_access_key": Secret(secret),
        "endpoint_url": endpoint.rstrip("/") if endpoint else None,
        "path_style": path_style,
        "prefix": prefix,
    }


_ARCHIVE_S3_NAMES = {
    "bucket": "NEST_ARCHIVE_S3_BUCKET",
    "region": "NEST_ARCHIVE_S3_REGION",
    "endpoint": "NEST_ARCHIVE_S3_ENDPOINT",
    "path_style": "NEST_ARCHIVE_S3_PATH_STYLE",
    "prefix": "NEST_ARCHIVE_S3_PREFIX",
    "access_key_id": "NEST_ARCHIVE_S3_ACCESS_KEY_ID",
    "secret_access_key": "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY",
    "secret_access_key_file": "NEST_ARCHIVE_S3_SECRET_ACCESS_KEY_FILE",
}
"""The S3 run archive backend's settings."""


def _archive_s3(reader: _Reader, check_key: Callable[[str], str]) -> ArchiveS3Config | None:
    """Reads `NEST_ARCHIVE_S3_*` (see [`config._s3`])."""
    settings = _s3(reader, "NEST_ARCHIVE_BACKEND=s3", _ARCHIVE_S3_NAMES, check_key)
    if settings is None:
        return None
    return ArchiveS3Config(**settings)


_ARCHIVE_S3_SETTINGS = tuple(_ARCHIVE_S3_NAMES.values())
"""The S3 run archive backend's settings."""

_FILES_S3_NAMES = {
    "bucket": "NEST_FILES_S3_BUCKET",
    "region": "NEST_FILES_S3_REGION",
    "endpoint": "NEST_FILES_S3_ENDPOINT",
    "path_style": "NEST_FILES_S3_PATH_STYLE",
    "access_key_id": "NEST_FILES_S3_ACCESS_KEY_ID",
    "secret_access_key": "NEST_FILES_S3_SECRET_ACCESS_KEY",
    "secret_access_key_file": "NEST_FILES_S3_SECRET_ACCESS_KEY_FILE",
}
"""The file store's S3 settings besides `NEST_FILES_S3_ENCRYPTION_AT_REST`."""

_FILES_S3_SETTINGS = (*_FILES_S3_NAMES.values(), "NEST_FILES_S3_ENCRYPTION_AT_REST")


def _files(reader: _Reader, archive: dict[str, Any]) -> dict[str, Any]:
    """
    Reads the file transfer's settings (#527): `NEST_FILES_BACKEND` (`none`, the
    default, or `s3`), `NEST_FILES_LINK_SECONDS`, the limit of a Project and its
    days of retention, and the S3 store's `NEST_FILES_S3_*`. The store must not be
    the run archive's: another bucket, whatever the endpoint, and another access
    key ID.

    `NEST_FILES_PROJECT_BYTES` and `NEST_FILES_RETENTION_DAYS` are read with
    either backend: they limit what the Controller's database holds about the
    files of a Project.

    With `s3` the Controller refuses to start until the feature is complete,
    and there is no setting that turns the refusal off: merged code turns nothing
    on. Every setting is still checked first, so that an operator sees all the
    problems at once.
    """
    backend = reader.choice("NEST_FILES_BACKEND", _FILES_BACKENDS, "none")
    seconds = reader.integer(
        "NEST_FILES_LINK_SECONDS", DEFAULT_FILES_LINK_SECONDS, MIN_FILES_LINK_SECONDS
    )
    if seconds > MAX_FILES_LINK_SECONDS:
        reader.fail(
            f"NEST_FILES_LINK_SECONDS must be at most {MAX_FILES_LINK_SECONDS}, got {seconds}"
        )
    project_bytes = reader.integer(
        "NEST_FILES_PROJECT_BYTES", DEFAULT_FILES_PROJECT_BYTES, MIN_FILES_PROJECT_BYTES
    )
    days = reader.integer(
        "NEST_FILES_RETENTION_DAYS", DEFAULT_FILES_RETENTION_DAYS, MIN_FILES_RETENTION_DAYS
    )
    if days > MAX_FILES_RETENTION_DAYS:
        reader.fail(
            f"NEST_FILES_RETENTION_DAYS must be at most {MAX_FILES_RETENTION_DAYS}, got {days}"
        )
    limits = {"files_project_bytes": project_bytes, "files_retention_days": days}
    if backend != "s3":
        for name in _FILES_S3_SETTINGS:
            if reader.get(name) is not None:
                reader.fail(f"{name} needs NEST_FILES_BACKEND=s3")
        return limits | {"files_backend": backend, "files_link_seconds": seconds}
    if not reader.boolean("NEST_FILES_S3_ENCRYPTION_AT_REST"):
        reader.fail(
            "NEST_FILES_BACKEND=s3 needs NEST_FILES_S3_ENCRYPTION_AT_REST=true: the "
            "operator's statement that the storage service encrypts stored data at rest, "
            "which no API call can show"
        )
    settings = _s3(reader, "NEST_FILES_BACKEND=s3", _FILES_S3_NAMES)
    other = archive["archive_s3"]
    if settings is not None and other is not None:
        # The bucket names are compared alone, whatever the endpoints are: two
        # names that are the same can be one store written another way.
        if settings["bucket"] == other.bucket:
            reader.fail(
                "NEST_FILES_S3_BUCKET must differ from NEST_ARCHIVE_S3_BUCKET: the file store "
                "needs a bucket name of its own, whatever the endpoint"
            )
        if settings["access_key_id"] == other.access_key_id:
            reader.fail(
                "NEST_FILES_S3_ACCESS_KEY_ID is the run archive's: user files need "
                "credentials of their own"
            )
    reader.fail("NEST_FILES_BACKEND=s3 is refused until file transfer is complete (PR 9 of #527)")
    return limits | {"files_backend": backend, "files_link_seconds": seconds}


def _merge_platforms_env(reader: _Reader) -> None:
    """
    Applies `NEST_PLATFORMS_ENV`: the lines of a `platforms.env` file in one value.

    Lines are `NAME=value` with blank lines and `#` comments ignored. Values are
    literal: one pair of matching surrounding quotes is removed and nothing is
    expanded. Only `NEST_PLATFORMS`, `NEST_DEFAULT_PLATFORM` and
    `NEST_PLATFORM_<ID>_<FIELD>` may appear, so no credential can be smuggled in, and
    a name also set as its own variable is an error rather than silently overridden.
    """
    raw = reader.environ.get(PLATFORMS_ENV, "")
    if not raw.strip():
        return
    merged = dict(reader.environ)
    seen: set[str] = set()
    for number, line in enumerate(normalize_content(raw).splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, sep, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not _PLATFORMS_ENV_KEY.fullmatch(name):
            # The line is not echoed: a misplaced line could be a credential.
            reader.fail(
                f"{PLATFORMS_ENV} line {number} must be NEST_PLATFORMS=..., "
                "NEST_DEFAULT_PLATFORM=... or NEST_PLATFORM_<ID>_<FIELD>=..."
            )
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name in seen:
            reader.fail(f"{name} appears more than once in {PLATFORMS_ENV}")
        elif reader.get(name) is not None:
            reader.fail(f"{name} is set both in {PLATFORMS_ENV} and as its own variable; keep one")
        seen.add(name)
        merged[name] = value
    reader.environ = merged


def _set_names(reader: _Reader, prefix: str, *, exclude: tuple[str, ...] = ()) -> list[str]:
    """Names of the non-empty settings starting with `prefix`, sorted."""
    return sorted(
        name
        for name in reader.environ
        if name.startswith(prefix) and name not in exclude and reader.get(name)
    )


def _platforms(
    reader: _Reader, executor: str
) -> tuple[dict[str, PlatformProfile], str | None, tuple[str, ...]]:
    """
    Reads the HPC Platform Profiles and the default Platform.

    Three forms are accepted, and exactly one may be used:

    - `NEST_PLATFORMS` with `NEST_PLATFORM_<ID>_*` (current);
    - `NEST_PROVIDERS` with `NEST_PROVIDER_<ID>_*` (deprecated, same fields);
    - `NEST_SLURM_*`, which defines the Platform `default`.
    """
    platforms: dict[str, PlatformProfile] = {}
    slurm = _set_names(reader, "NEST_SLURM_")
    slurm_wheel_store = f"NEST_SLURM_{WHEEL_STORE_SUFFIX}"
    if slurm_wheel_store in slurm:
        slurm.remove(slurm_wheel_store)
        _refuse_wheel_store(reader, slurm_wheel_store)
    provider_fields = _set_names(
        reader, "NEST_PROVIDER_", exclude=("NEST_PROVIDER_ALLOWED_PROJECTS",)
    )
    platform_fields = _set_names(reader, "NEST_PLATFORM_")
    if reader.get("NEST_PLATFORMS") is not None:
        notes: tuple[str, ...] = ()
        mode_only = slurm == ["NEST_SLURM_SSH_MODE"]
        if mode_only and (reader.get("NEST_SLURM_SSH_MODE") or "").upper() == "B":
            # compose.managed-ssh.yaml always sets it; each Platform sets its own mode.
            slurm = []
            notes = (
                "NEST_SLURM_SSH_MODE=B is ignored with NEST_PLATFORMS; set "
                + "NEST_PLATFORM_<ID>_SSH_MODE for each Platform",
            )
        clash = [
            name
            for name in ("NEST_PROVIDERS", "NEST_DEFAULT_PROVIDER")
            if reader.get(name) is not None
        ]
        clash += provider_fields + slurm
        if clash:
            reader.fail(
                "NEST_PLATFORMS replaces the Compute Provider and single-cluster settings; "
                "unset " + ", ".join(clash)
            )
        ids = _platform_ids(reader, "NEST_PLATFORMS")
        for platform_id in ids:
            profile = _profile(
                reader, platform_id, executor, prefix=f"NEST_PLATFORM_{platform_id.upper()}_"
            )
            if profile is not None:
                platforms[platform_id] = profile
        _check_platform_names(reader, platform_fields, ids)
        _check_distinct_login_nodes(reader, platforms)
        default = _default_platform(reader, "NEST_DEFAULT_PLATFORM", "NEST_PLATFORMS", ids)
        return platforms, default, notes

    stray = platform_fields + (
        ["NEST_DEFAULT_PLATFORM"] if reader.get("NEST_DEFAULT_PLATFORM") is not None else []
    )
    if stray:
        reader.fail(", ".join(stray) + " need NEST_PLATFORMS, which lists the Platform IDs")
    if reader.get("NEST_PROVIDERS") is not None:
        if slurm:
            reader.fail("NEST_PROVIDERS replaces the legacy settings; unset " + ", ".join(slurm))
        ids = _platform_ids(reader, "NEST_PROVIDERS")
        for provider_id in ids:
            profile = _profile(reader, provider_id, executor)
            if profile is not None:
                platforms[provider_id] = profile
        default = _default_platform(reader, "NEST_DEFAULT_PROVIDER", "NEST_PROVIDERS", ids)
        deprecation = (
            "NEST_PROVIDERS, NEST_DEFAULT_PROVIDER and NEST_PROVIDER_<ID>_* are deprecated: "
            "rename them to NEST_PLATFORMS, NEST_DEFAULT_PLATFORM and NEST_PLATFORM_<ID>_*"
        )
        return platforms, default, (deprecation,)

    if reader.get("NEST_DEFAULT_PROVIDER"):
        reader.fail("NEST_DEFAULT_PROVIDER needs NEST_PROVIDERS")
    profile = _profile(reader, LEGACY_PLATFORM_ID, executor, legacy=True)
    if profile is None:
        return platforms, None, ()
    platforms[profile.id] = profile
    return platforms, profile.id, ()


def _platform_ids(reader: _Reader, name: str) -> list[str]:
    """Reads a comma-separated list of Platform IDs, reporting invalid and repeated ones."""
    entries = [i.strip() for i in (reader.get(name) or "").split(",") if i.strip()]
    if not entries:
        reader.fail(f"{name} must list at least one ID")
    ids: list[str] = []
    for platform_id in entries:
        if not _PLATFORM_ID.fullmatch(platform_id):
            reader.fail(
                f"{name} has invalid ID {platform_id[:40]!r}; use lowercase letters, "
                "digits and _, starting with a letter (at most 32)"
            )
        elif platform_id in ids:
            reader.fail(f"{name} lists {platform_id!r} twice")
        else:
            ids.append(platform_id)
    return ids


def _default_platform(reader: _Reader, name: str, list_name: str, ids: list[str]) -> str | None:
    default = reader.get(name)
    if default is None:
        return ids[0] if ids else None
    if default not in ids:
        reader.fail(f"{name} {default[:40]!r} is not in {list_name}")
    return default


def _refuse_wheel_store(reader: _Reader, name: str) -> None:
    """Reports a `WHEEL_STORE` setting, which this release does not support."""
    reader.fail(
        f"{name} is not available in this release: Nest can't download packages for a "
        "Platform without a compute network yet; unset it"
    )


def _check_wheel_store(
    reader: _Reader, profile: PlatformProfile, *, ssh_timeout: float, execution_registry: str
) -> None:
    """Reports what keeps a Platform's wheel store from working, as far as the settings
    show it. What the login node says about the directory is checked before each use."""
    if profile.wheel_store is None:
        return
    from .wheel_store import SLICE_MARGIN, check_store_path

    name = f"The wheel store of Platform {profile.id}"
    try:
        store = check_store_path(profile.wheel_store)
    except ValueError as error:
        reader.fail(f"{name}: {error}")
    else:
        workdir = os.path.normpath(profile.workdir or "/")
        if os.path.commonpath((store, workdir)) in (store, workdir):
            reader.fail(
                f"{name} must be outside the Platform's WORKDIR and must not contain it: every "
                "function can change that directory"
            )
    if profile.compute_network != NO_NETWORK:
        reader.fail(f"{name} needs COMPUTE_NETWORK=none")
    if execution_registry != "required":
        reader.fail(f"{name} needs NEST_EXECUTION_REGISTRY=required")
    if int(ssh_timeout - SLICE_MARGIN) < 1:
        reader.fail(
            f"{name} needs a NEST_SSH_TIMEOUT of at least {SLICE_MARGIN + 1} seconds, got "
            f"{ssh_timeout:g}: a download step ends {SLICE_MARGIN} seconds before it"
        )


def _check_stores_apart(reader: _Reader, profiles: list[PlatformProfile]) -> None:
    """
    Reports Platforms that would share a wheel store. Each needs its own: a store's limit,
    cleanup and build jobs belong to one Platform.

    The same path is another directory on another cluster, so only Platforms with a login
    node in common are compared. The store's own marker catches what this can't see, such
    as two names of one login node.
    """

    def hosts(profile: PlatformProfile) -> set[str]:
        return {node.host.lower().rstrip(".") for node in profile.login_nodes}

    stores = [(p, os.path.normpath(p.wheel_store)) for p in profiles if p.wheel_store]
    for index, (one, path) in enumerate(stores):
        for other, second in stores[index + 1 :]:
            if not hosts(one) & hosts(other):
                continue
            if f"{path}/".startswith(f"{second}/") or f"{second}/".startswith(f"{path}/"):
                reader.fail(
                    f"The wheel stores of Platforms {one.id} and {other.id} must be separate "
                    "directories, neither inside the other: a store belongs to one Platform"
                )


def _check_platform_names(reader: _Reader, names: list[str], ids: list[str]) -> None:
    """Reports `NEST_PLATFORM_*` settings that belong to no listed Platform or field."""
    known = {f"NEST_PLATFORM_{i.upper()}_{f}" for i in ids for f in PLATFORM_FIELDS}
    refused = {f"NEST_PLATFORM_{i.upper()}_{WHEEL_STORE_SUFFIX}" for i in ids}
    for name in names:
        if name in refused:
            _refuse_wheel_store(reader, name)
    # A listed Platform's PARTITION_<KEY>_* settings are checked against its PARTITIONS.
    partition_prefixes = tuple(f"NEST_PLATFORM_{i.upper()}_PARTITION_" for i in ids)
    unknown = [
        name
        for name in names
        if name not in known and name not in refused and not name.startswith(partition_prefixes)
    ]
    if unknown:
        reader.fail(
            ", ".join(unknown)
            + " match no Platform in NEST_PLATFORMS and field "
            + "/".join(PLATFORM_FIELDS)
            + "; fix the name or unset it"
        )


def _check_distinct_login_nodes(reader: _Reader, platforms: Mapping[str, PlatformProfile]) -> None:
    """Reports a login-node endpoint approved for more than one Platform."""
    owners: dict[tuple[str, int | None], str] = {}
    for profile in platforms.values():
        for node in profile.login_nodes:
            # An omitted port is SSH's default, 22, so `host` and `host:22` are one endpoint.
            key = (node.host.lower(), node.port if node.port is not None else 22)
            owner = owners.setdefault(key, profile.id)
            if owner != profile.id:
                reader.fail(
                    f"Login node {node} is approved for both Platforms {owner!r} and "
                    f"{profile.id!r}; each endpoint belongs to one Platform"
                )


def _controller_auth(
    reader: _Reader, database: DatabaseConfig | None, bind: str, tls: TLSConfig | None
) -> tuple[str, bool, frozenset[str]]:
    """
    Reads `NEST_CONTROLLER_AUTH`, `NEST_CONTROLLER_ALLOW_PLAINTEXT` and
    `NEST_PROVIDER_ALLOWED_PROJECTS`.

    Session authentication needs the database, and its bearer tokens travel only
    over TLS, a loopback listener, or a network the operator has approved with
    `NEST_CONTROLLER_ALLOW_PLAINTEXT=true`.
    """
    auth = reader.choice(
        "NEST_CONTROLLER_AUTH", CONTROLLER_AUTH_MODES, "session" if database else "none"
    )
    allow_plaintext = reader.boolean("NEST_CONTROLLER_ALLOW_PLAINTEXT")
    raw = reader.get("NEST_PROVIDER_ALLOWED_PROJECTS")
    projects: set[str] = set()
    for item in (raw or "").split(","):
        item = item.strip().lower()
        if not item:
            continue
        if item == ALL_PROJECTS:
            projects.add(ALL_PROJECTS)
            continue
        try:
            projects.add(str(UUID(item)))
        except ValueError:
            reader.fail(
                f"NEST_PROVIDER_ALLOWED_PROJECTS has {item[:40]!r}, which is not a Project "
                "ID; list Project UUIDs separated by commas, or '*' for every Project"
            )
    if ALL_PROJECTS in projects and len(projects) > 1:
        reader.fail("NEST_PROVIDER_ALLOWED_PROJECTS cannot combine '*' with Project IDs")
    if auth == "session":
        if database is None:
            reader.fail(
                "NEST_CONTROLLER_AUTH=session needs NEST_DATABASE_URL, where Nest sessions "
                "and Project memberships are stored"
            )
        if tls is None and not allow_plaintext and not _is_loopback_address(bind):
            reader.fail(
                "NEST_CONTROLLER_AUTH=session sends Nest session tokens with every call: set "
                "NEST_TLS_CERT_FILE and NEST_TLS_KEY_FILE, or set "
                "NEST_CONTROLLER_ALLOW_PLAINTEXT=true only when the network to the listener is "
                "already encrypted and access-controlled, such as a Tailnet"
            )
    else:
        # Without authentication it would restrict nothing, so it is refused rather
        # than suggesting otherwise. NEST_CONTROLLER_ALLOW_PLAINTEXT only loosens a
        # check that does not apply then, so it is ignored.
        if raw is not None:
            reader.fail("NEST_PROVIDER_ALLOWED_PROJECTS needs NEST_CONTROLLER_AUTH=session")
        allow_plaintext = False
    return auth, allow_plaintext, frozenset(projects)


def _workload(
    reader: _Reader,
    database: DatabaseConfig | None,
    google: GoogleAuthConfig | None,
    auth: str,
) -> WorkloadIdentityConfig | None:
    """
    Reads `NEST_WORKLOAD_OIDC_AUDIENCE`, `NEST_WORKLOAD_TOKEN_TTL` (B09) and
    `NEST_SERVICE_EXECUTION` (D10) and `NEST_SERVICE_SESSION_LIMIT_MAX`.

    The exchange is served by the auth listener, stores principals and sessions in
    the database, and is meaningless without session authentication, so each is
    required rather than silently leaving the exchange off.
    """
    audience = reader.get("NEST_WORKLOAD_OIDC_AUDIENCE")
    # Validated either way: the Compose files forward `disabled` by default, and
    # that (the rollback value) needs no audience; `enabled` does.
    service_execution = (
        reader.choice("NEST_SERVICE_EXECUTION", SERVICE_EXECUTION_MODES, "disabled") == "enabled"
    )
    if audience is None:
        if reader.get("NEST_WORKLOAD_TOKEN_TTL"):
            reader.fail("NEST_WORKLOAD_TOKEN_TTL needs NEST_WORKLOAD_OIDC_AUDIENCE")
        if service_execution:
            reader.fail("NEST_SERVICE_EXECUTION=enabled needs NEST_WORKLOAD_OIDC_AUDIENCE")
        if reader.get("NEST_SERVICE_SESSION_LIMIT_MAX"):
            reader.fail("NEST_SERVICE_SESSION_LIMIT_MAX needs NEST_WORKLOAD_OIDC_AUDIENCE")
        return None
    before = len(reader.problems)
    if not re.fullmatch(r"[\x21-\x7e]{1,255}", audience):
        reader.fail("NEST_WORKLOAD_OIDC_AUDIENCE must be 1 to 255 printable ASCII characters")
    ttl = reader.seconds("NEST_WORKLOAD_TOKEN_TTL", DEFAULT_WORKLOAD_TOKEN_TTL)
    if not 60 <= ttl <= MAX_WORKLOAD_TOKEN_TTL:
        reader.fail(f"NEST_WORKLOAD_TOKEN_TTL must be between 60 and 3600 seconds, got {ttl:g}")
    session_limit_max = reader.integer(
        "NEST_SERVICE_SESSION_LIMIT_MAX", DEFAULT_SERVICE_SESSION_LIMIT_MAX, 1
    )
    if session_limit_max > MAX_SERVICE_SESSION_LIMIT:
        reader.fail(
            f"NEST_SERVICE_SESSION_LIMIT_MAX must be at most {MAX_SERVICE_SESSION_LIMIT}, "
            f"got {session_limit_max}"
        )
    if database is None and reader.get("NEST_DATABASE_URL") is None:
        reader.fail(
            "NEST_WORKLOAD_OIDC_AUDIENCE needs NEST_DATABASE_URL: service principals and "
            "their sessions are stored in the database"
        )
    if google is None and reader.get("NEST_GOOGLE_CLIENT_ID") is None:
        reader.fail(
            "NEST_WORKLOAD_OIDC_AUDIENCE needs NEST_GOOGLE_CLIENT_ID: the token exchange is "
            "served by the auth listener"
        )
    if auth != "session":
        reader.fail("NEST_WORKLOAD_OIDC_AUDIENCE needs NEST_CONTROLLER_AUTH=session")
    if len(reader.problems) > before:
        return None
    return WorkloadIdentityConfig(
        audience=audience,
        token_ttl=ttl,
        service_execution=service_execution,
        session_limit_max=session_limit_max,
    )


def _provider_approvals(reader: _Reader, auth: str) -> str:
    """
    Reads `NEST_PROVIDER_APPROVALS`.

    Never imports `NEST_PROVIDER_ALLOWED_PROJECTS` into the database, and never
    combines the two: with `database`, a leftover list is refused rather than
    silently ignored or treated as approved.
    """
    listed = reader.get("NEST_PROVIDER_ALLOWED_PROJECTS") is not None
    raw = reader.get("NEST_PROVIDER_APPROVALS")
    if auth != "session":
        if raw is not None:
            reader.fail("NEST_PROVIDER_APPROVALS needs NEST_CONTROLLER_AUTH=session")
        return "environment"
    mode = reader.choice(
        "NEST_PROVIDER_APPROVALS", PROVIDER_APPROVAL_MODES, "environment" if listed else "database"
    )
    if mode == "database" and listed:
        reader.fail(
            "NEST_PROVIDER_APPROVALS=database reads approvals from the database and never "
            "from NEST_PROVIDER_ALLOWED_PROJECTS: import the listed Projects with "
            "`nest-db provider import`, then unset NEST_PROVIDER_ALLOWED_PROJECTS"
        )
    return mode


def _execution_registry(reader: _Reader, auth: str, platform: PlatformProfile | None) -> str:
    """
    Reads `NEST_EXECUTION_REGISTRY`.

    The registry needs an authenticated Nest User to own each execution, so it
    requires session authentication. Under session authentication the legacy path
    is an explicit, Mode A-only choice: Mode B must never run a User's job with the
    Controller's own credentials. A registry-backed Mode A Platform must name the
    operator's UNIX user (`SSH_USER`), which every attempt records as its effective
    HPC identity.
    """
    mode = reader.choice(
        "NEST_EXECUTION_REGISTRY",
        EXECUTION_REGISTRY_MODES,
        "required" if auth == "session" else "legacy",
    )
    if mode == "required" and auth != "session":
        reader.fail(
            "NEST_EXECUTION_REGISTRY=required needs NEST_CONTROLLER_AUTH=session: every "
            "registry-backed execution is owned by an authenticated Nest User"
        )
    if platform is None or auth != "session":
        return mode
    prefix = f"the {platform.id!r} Platform"
    if mode == "legacy" and platform.ssh_mode == "B":
        reader.fail(
            f"NEST_EXECUTION_REGISTRY=legacy cannot serve {prefix} in Mode B with session "
            "authentication: Mode B never falls back to the Controller's credentials; use "
            "NEST_EXECUTION_REGISTRY=required"
        )
    if mode == "required" and platform.ssh_mode == "A" and platform.ssh_user is None:
        reader.fail(
            f"NEST_EXECUTION_REGISTRY=required needs the operator's UNIX user for {prefix}: "
            "set its SSH_USER (such as NEST_PLATFORM_<ID>_SSH_USER or NEST_SLURM_SSH_USER), "
            "which every execution attempt records as its HPC identity"
        )
    return mode


def _execution_authorities(reader: _Reader, execution_registry: str) -> tuple[str, ...]:
    """
    Reads `NEST_EXECUTION_AUTHORITIES`, a comma-separated list of execution
    authorities this deployment permits. Only the Execution Registry resolves
    authority, so the legacy path accepts only the default, `controller_owned`.
    """
    raw = reader.get("NEST_EXECUTION_AUTHORITIES")
    if raw is None:
        return ("controller_owned",)
    items = [item.strip().lower() for item in raw.split(",") if item.strip()]
    unknown = [item for item in items if item not in EXECUTION_AUTHORITIES]
    if not items or unknown or len(set(items)) != len(items):
        reader.fail(
            "NEST_EXECUTION_AUTHORITIES must list controller_owned and/or user_owned once "
            f"each, got {raw[:80]!r}"
        )
        return ("controller_owned",)
    authorities = tuple(a for a in EXECUTION_AUTHORITIES if a in items)
    if execution_registry != "required" and authorities != ("controller_owned",):
        reader.fail(
            "NEST_EXECUTION_AUTHORITIES other than controller_owned needs "
            "NEST_EXECUTION_REGISTRY=required: only the Execution Registry resolves "
            "execution authority, and the legacy path runs every job as the Controller"
        )
    return authorities


IPV4_MAPPED_NETWORK = IPv6Network("::ffff:0:0/96")
"""The IPv4-mapped IPv6 addresses (RFC 4291, section 2.5.5.2)."""


def _networks(reader: _Reader, name: str) -> tuple[Network, ...]:
    """
    Reads a comma-separated list of IP addresses or CIDR networks.

    An IPv4 range written in IPv4-mapped IPv6 form (`::ffff:10.0.0.0/104`) is
    refused: the gRPC guard compares a mapped peer as its IPv4 address, so such an
    entry would match nothing. Accepting it as an IPv4 range instead would hide
    that range (`::ffff:0:0/96` is every IPv4 address) from the checks that only
    look at IPv4 networks and prefix lengths (#109).
    """
    networks: list[Network] = []
    for item in (reader.get(name) or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            network = ip_network(item, strict=False)
        except ValueError:
            reader.fail(f"{name} has {item[:60]!r}, which is not an IP address or CIDR network")
            continue
        if isinstance(network, IPv6Network) and network.subnet_of(IPV4_MAPPED_NETWORK):
            reader.fail(
                f"{name} has {item[:60]!r}, an IPv4-mapped IPv6 network; write the IPv4 "
                "address or CIDR network instead (mapped peers are compared as IPv4)"
            )
            continue
        networks.append(network)
    return tuple(networks)


def _bounded(reader: _Reader, name: str, default: int, *, minimum: int = 1) -> int:
    value = reader.integer(name, default, minimum)
    if value > MAX_LIMIT:
        reader.fail(f"{name} must be at most {MAX_LIMIT}, got {value}")
        return default
    return value


def _package_download_timeout(reader: _Reader) -> float:
    name = "NEST_PACKAGE_DOWNLOAD_TIMEOUT"
    raw = reader.get(name)
    if raw is None:
        return DEFAULT_PACKAGE_DOWNLOAD_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if MIN_PACKAGE_DOWNLOAD_TIMEOUT <= value <= MAX_PACKAGE_DOWNLOAD_TIMEOUT:
        return value
    reader.fail(
        f"{name} must be from {MIN_PACKAGE_DOWNLOAD_TIMEOUT:g} to "
        f"{MAX_PACKAGE_DOWNLOAD_TIMEOUT:g} seconds, got {raw!r}"
    )
    return DEFAULT_PACKAGE_DOWNLOAD_TIMEOUT


def _burst(reader: _Reader, name: str, rate_name: str, rate: int) -> int | None:
    """
    `name`, the calls a rate limit allows back to back, or `None` when unset (the
    default formula applies). A whole number from 1 up to one minute's worth of
    the limit (`rate`): a larger burst is no rate limit at all.
    """
    if reader.get(name) is None:
        return None
    burst = _bounded(reader, name, 1)
    if rate == 0:
        reader.fail(f"{name} needs {rate_name} above 0 (the limit is off)")
    elif burst > rate:
        reader.fail(f"{name} must be at most {rate_name} ({rate}), got {burst}")
    return burst


def _rpc_policy(reader: _Reader, bind: str, auth: str, executor: str) -> RpcPolicy:
    """Reads the `NEST_GRPC_*` listener bounds and `NEST_CONTROLLER_LOCAL_EXECUTION`."""
    workers = _bounded(reader, "NEST_GRPC_MAX_WORKERS", DEFAULT_GRPC_MAX_WORKERS)
    if workers > 256:
        reader.fail(f"NEST_GRPC_MAX_WORKERS must be at most 256, got {workers}")
    concurrent = _bounded(
        reader, "NEST_GRPC_MAX_CONCURRENT_RPCS", max(DEFAULT_GRPC_MAX_CONCURRENT_RPCS, workers)
    )
    if concurrent < workers:
        reader.fail(
            f"NEST_GRPC_MAX_CONCURRENT_RPCS ({concurrent}) must be at least "
            f"NEST_GRPC_MAX_WORKERS ({workers})"
        )
    message = reader.integer("NEST_GRPC_MAX_MESSAGE_BYTES", DEFAULT_GRPC_MAX_MESSAGE_BYTES, 1024)
    if message > MAX_GRPC_MESSAGE_BYTES:
        reader.fail(
            f"NEST_GRPC_MAX_MESSAGE_BYTES must be at most {MAX_GRPC_MESSAGE_BYTES}, got {message}"
        )
    metadata = reader.integer("NEST_GRPC_MAX_METADATA_BYTES", DEFAULT_GRPC_MAX_METADATA_BYTES, 1024)
    if metadata > 64 * 1024:
        reader.fail(f"NEST_GRPC_MAX_METADATA_BYTES must be at most 65536, got {metadata}")
    local_raw = reader.get("NEST_CONTROLLER_LOCAL_EXECUTION")
    local = reader.boolean(
        "NEST_CONTROLLER_LOCAL_EXECUTION", auth != "session" or _is_loopback_address(bind)
    )
    if local_raw is not None and executor != "local":
        reader.fail("NEST_CONTROLLER_LOCAL_EXECUTION applies only to NEST_EXECUTOR=local")
    peer_rate = _bounded(reader, "NEST_GRPC_RATE_LIMIT_PER_PEER", DEFAULT_GRPC_PEER_RATE, minimum=0)
    user_rate = _bounded(reader, "NEST_GRPC_RATE_LIMIT_PER_USER", DEFAULT_GRPC_USER_RATE, minimum=0)
    return RpcPolicy(
        max_workers=workers,
        max_concurrent_rpcs=concurrent,
        max_message_bytes=message,
        max_metadata_bytes=metadata,
        peer_rate=peer_rate,
        user_rate=user_rate,
        peer_burst=_burst(
            reader,
            "NEST_GRPC_RATE_BURST_PER_PEER",
            "NEST_GRPC_RATE_LIMIT_PER_PEER",
            peer_rate,
        ),
        user_burst=_burst(
            reader,
            "NEST_GRPC_RATE_BURST_PER_USER",
            "NEST_GRPC_RATE_LIMIT_PER_USER",
            user_rate,
        ),
        allowed_peers=_networks(reader, "NEST_GRPC_ALLOWED_PEERS"),
        trusted_proxies=_networks(reader, "NEST_GRPC_TRUSTED_PROXIES"),
        local_execution=local,
    )


PUBLIC_PILOT_REQUIREMENTS = (
    "NEST_CONTROLLER_AUTH=session",
    "NEST_EXECUTOR=slurm",
    "NEST_EXECUTION_REGISTRY=required",
    "NEST_LIMIT_BATCH_SCRIPTS=refuse",
    "NEST_ADMISSION_POLICY=bounded (Nest compute quotas)",
    "NEST_GRPC_ALLOWED_PEERS set to the gateway's private network (no default route)",
    "NEST_GRPC_TRUSTED_PROXIES set, inside NEST_GRPC_ALLOWED_PEERS",
    "NEST_GRPC_RATE_LIMIT_PER_PEER and NEST_GRPC_RATE_LIMIT_PER_USER above 0",
    "NEST_GRPC_MAX_MESSAGE_BYTES at most the gateway's 4 MiB",
    "no wildcard NEST_PROVIDER_ALLOWED_PROJECTS",
    "TLS, or NEST_CONTROLLER_ALLOW_PLAINTEXT=true for the gateway's private network",
    "NEST_ENVIRONMENT_TIMEOUT plus NEST_RESULT_TIMEOUT under the gateway idle timeout",
)
"""What `NEST_PUBLIC_PILOT=true` requires (H08); each unmet one is a configuration error."""


def _network_inside(network: Network, networks: tuple[Network, ...]) -> bool:
    """Whether `network` lies within one of `networks` of the same IP version."""
    for outer in networks:
        if isinstance(network, IPv4Network) and isinstance(outer, IPv4Network):
            if network.subnet_of(outer):
                return True
        elif (
            isinstance(network, IPv6Network)
            and isinstance(outer, IPv6Network)
            and network.subnet_of(outer)
        ):
            return True
    return False


def _check_public_pilot(
    reader: _Reader,
    *,
    auth: str,
    executor: str,
    execution_registry: str,
    limits: AdmissionLimits,
    rpc: RpcPolicy,
    allowed_projects: frozenset[str],
    provider_approvals: str,
    tls: TLSConfig | None,
    allow_plaintext: bool,
    environment_timeout: float,
    result_timeout: float,
) -> None:
    """
    Fails closed unless the Controller is fit to be the public gateway's origin for
    the bounded trusted pilot (H08): every call is authenticated and admitted
    through the Execution Registry under its limits, batch scripts are refused,
    only the gateway's network may connect and its `x-forwarded-for` alone is
    trusted, rate limits are on, no Project is approved by wildcard, and a blocking
    `Execute` ends before the gateway's idle timeout cuts it.
    """
    prefix = "NEST_PUBLIC_PILOT=true requires"
    if auth != "session":
        reader.fail(f"{prefix} NEST_CONTROLLER_AUTH=session")
    if executor != "slurm":
        reader.fail(f"{prefix} NEST_EXECUTOR=slurm")
    if execution_registry != "required":
        reader.fail(f"{prefix} NEST_EXECUTION_REGISTRY=required (registry-backed admission)")
    if limits.batch_scripts != "refuse":
        reader.fail(f"{prefix} NEST_LIMIT_BATCH_SCRIPTS=refuse")
    if limits.policy != "bounded":
        reader.fail(
            f"{prefix} NEST_ADMISSION_POLICY=bounded: the public pilot's H09 contract relies "
            "on Nest compute quotas until a Slurm-authoritative hosted policy is approved"
        )
    if not rpc.allowed_peers:
        reader.fail(f"{prefix} NEST_GRPC_ALLOWED_PEERS (the gateway's private network)")
    elif any(network.prefixlen == 0 for network in rpc.allowed_peers):
        reader.fail(f"{prefix} NEST_GRPC_ALLOWED_PEERS without a default route such as 0.0.0.0/0")
    if not rpc.trusted_proxies:
        reader.fail(f"{prefix} NEST_GRPC_TRUSTED_PROXIES (the gateway's address)")
    elif not all(_network_inside(proxy, rpc.allowed_peers) for proxy in rpc.trusted_proxies):
        reader.fail(
            f"{prefix} every NEST_GRPC_TRUSTED_PROXIES network inside NEST_GRPC_ALLOWED_PEERS"
        )
    if rpc.peer_rate <= 0 or rpc.user_rate <= 0:
        reader.fail(
            f"{prefix} NEST_GRPC_RATE_LIMIT_PER_PEER and NEST_GRPC_RATE_LIMIT_PER_USER above 0"
        )
    if rpc.max_message_bytes > DEFAULT_GRPC_MAX_MESSAGE_BYTES:
        reader.fail(
            f"{prefix} NEST_GRPC_MAX_MESSAGE_BYTES at most {DEFAULT_GRPC_MAX_MESSAGE_BYTES}, "
            "the gateway's message limit"
        )
    if provider_approvals == "environment" and ALL_PROJECTS in allowed_projects:
        reader.fail(f"{prefix} explicit NEST_PROVIDER_ALLOWED_PROJECTS, not '*'")
    if tls is None and not allow_plaintext:
        reader.fail(
            f"{prefix} TLS, or NEST_CONTROLLER_ALLOW_PLAINTEXT=true on the gateway's private network"
        )
    longest = environment_timeout + result_timeout
    if longest >= PUBLIC_GATEWAY_IDLE_TIMEOUT:
        reader.fail(
            f"{prefix} NEST_ENVIRONMENT_TIMEOUT plus NEST_RESULT_TIMEOUT below "
            f"{PUBLIC_GATEWAY_IDLE_TIMEOUT:g} seconds, the gateway's idle timeout "
            f"(now {longest:g})"
        )


def _admission_limits(reader: _Reader, execution_registry: str) -> AdmissionLimits:
    """
    Reads `NEST_ADMISSION_POLICY` and the `NEST_LIMIT_*` admission limits (F02a);
    every limit is a positive bound.

    `NEST_ADMISSION_POLICY=slurm` needs the Execution Registry, which still records
    every reservation, and refuses an explicit compute quota it would not enforce.
    """
    policy = reader.choice("NEST_ADMISSION_POLICY", ADMISSION_POLICIES, "bounded")
    if policy == "slurm":
        if execution_registry != "required":
            reader.fail(
                "NEST_ADMISSION_POLICY=slurm requires NEST_EXECUTION_REGISTRY=required: "
                "admission, reservations and reconciliation stay registry-backed"
            )
        for name in COMPUTE_QUOTA_SETTINGS:
            if reader.get(name) is not None:
                reader.fail(
                    f"{name} is a Nest compute quota, which NEST_ADMISSION_POLICY=slurm does "
                    "not enforce; unset it, or use NEST_ADMISSION_POLICY=bounded"
                )
    walltime_raw = reader.get("NEST_LIMIT_WALLTIME") or DEFAULT_LIMIT_WALLTIME
    walltime = slurm_time_seconds(walltime_raw)
    if walltime is None or walltime <= 0:
        reader.fail(
            "NEST_LIMIT_WALLTIME must be a bounded Slurm time such as 04:00:00 or 1-00:00:00, "
            f"got {walltime_raw!r}"
        )
        walltime = AdmissionLimits.walltime_seconds
    memory = DEFAULT_LIMIT_MEMORY_PER_NODE_MB
    memory_raw = reader.get("NEST_LIMIT_MEMORY_PER_NODE")
    if memory_raw is not None:
        try:
            memory = call_memory_mb(memory_raw.strip(), "NEST_LIMIT_MEMORY_PER_NODE")
        except ValueError as exc:
            reader.fail(str(exc))
    return AdmissionLimits(
        active_per_user=_bounded(
            reader, "NEST_LIMIT_ACTIVE_PER_USER", DEFAULT_LIMIT_ACTIVE_PER_USER
        ),
        active_per_project=_bounded(
            reader, "NEST_LIMIT_ACTIVE_PER_PROJECT", DEFAULT_LIMIT_ACTIVE_PER_PROJECT
        ),
        active_per_platform=_bounded(
            reader, "NEST_LIMIT_ACTIVE_PER_PLATFORM", DEFAULT_LIMIT_ACTIVE_PER_PLATFORM
        ),
        cpu_per_request=_bounded(
            reader, "NEST_LIMIT_CPU_PER_REQUEST", DEFAULT_LIMIT_CPU_PER_REQUEST
        ),
        gpu_per_request=_bounded(
            reader, "NEST_LIMIT_GPU_PER_REQUEST", DEFAULT_LIMIT_GPU_PER_REQUEST
        ),
        nodes_per_request=_bounded(
            reader, "NEST_LIMIT_NODES_PER_REQUEST", DEFAULT_LIMIT_NODES_PER_REQUEST
        ),
        cpu_per_project=_bounded(
            reader, "NEST_LIMIT_CPU_PER_PROJECT", DEFAULT_LIMIT_CPU_PER_PROJECT
        ),
        gpu_per_project=_bounded(
            reader, "NEST_LIMIT_GPU_PER_PROJECT", DEFAULT_LIMIT_GPU_PER_PROJECT
        ),
        walltime_seconds=walltime,
        memory_per_node_mb=memory,
        submissions_per_minute=_bounded(
            reader, "NEST_LIMIT_SUBMISSIONS_PER_MINUTE", DEFAULT_LIMIT_SUBMISSIONS_PER_MINUTE
        ),
        environment_builds=_bounded(
            reader, "NEST_LIMIT_ENVIRONMENT_BUILDS", DEFAULT_LIMIT_ENVIRONMENT_BUILDS
        ),
        batch_scripts=reader.choice("NEST_LIMIT_BATCH_SCRIPTS", BATCH_SCRIPT_MODES, "trusted"),
        policy=policy,
    )


def _is_loopback_address(address: str) -> bool:
    host, _, _ = address.rpartition(":")
    if host.lower().removesuffix(".") == "localhost":
        return True
    try:
        return ip_address(host.removeprefix("[").removesuffix("]")).is_loopback
    except ValueError:
        return False


def load_client_config(environ: Mapping[str, str] | None = None) -> ClientConfig:
    """
    Reads and validates the SDK client settings.

    The Controller is chosen in this order:

    1. `NEST_PROFILE=hosted`: the hosted connection profile ([`config.HostedProfile`]),
       verified TLS to [`config.HOSTED_GRPC_ADDRESS`] with the hosted session. It
       cannot be combined with `NEST_CONTROLLER_ADDRESS`, `NEST_CONTROLLER_TLS`,
       `NEST_CONTROLLER_TLS_CA_FILE` or another `NEST_AUTH_URL`.
    2. `NEST_CONTROLLER_ADDRESS`: a custom (self-hosted or local) Controller, as
       before. A non-loopback address needs an explicit `NEST_CONTROLLER_TLS` or
       CA file. Naming the hosted gateway's address applies the hosted profile's
       rules: TLS with public roots only, and only the hosted session.
    3. Otherwise the hosted profile when [`config.HOSTED_PROFILE_DEFAULT`] is on
       (since v0.1.0a5, H09) and `NEST_PROFILE` is not `local`, else
       [`config.DEFAULT_CONTROLLER_ADDRESS`]. Under that default a `NEST_AUTH_URL`
       other than [`config.HOSTED_AUTH_URL`] is refused, never redirected to another
       Controller, and a CI service identity still needs `NEST_PROFILE=hosted` or
       `NEST_AUTH_URL` naming the hosted origin: its token is never sent by default.

    Args:
        environ (`Mapping[str, str]`, *optional*): Environment. Defaults to `os.environ`.

    Returns:
        [`config.ClientConfig`]: The validated configuration.

    Raises:
        [`config.ConfigError`]: Listing every invalid setting.
    """
    reader = _Reader(apply_client_profile(environ))
    profile_choice = reader.get("NEST_PROFILE")
    if profile_choice is not None:
        profile_choice = profile_choice.lower()
        if profile_choice not in CONNECTION_PROFILES:
            reader.fail(f"NEST_PROFILE must be one of {', '.join(CONNECTION_PROFILES)}")
            profile_choice = None
    endpoint_settings = [
        name
        for name in (
            "NEST_CONTROLLER_ADDRESS",
            "NEST_CONTROLLER_TLS",
            "NEST_CONTROLLER_TLS_CA_FILE",
        )
        if reader.get(name) is not None
    ]
    hosted = HOSTED_PROFILE
    address_is_valid = True
    timeout = reader.seconds("NEST_RPC_TIMEOUT", DEFAULT_RPC_TIMEOUT)
    project_id = reader.get("NEST_PROJECT_ID")
    if project_id is not None:
        try:
            project_id = str(UUID(project_id))
        except ValueError:
            reader.fail("NEST_PROJECT_ID must be a Project ID (a UUID)")
            project_id = None
    preferences = reader.get("NEST_PREFERENCES_FILE") or default_preferences_file(reader.environ)
    if not os.path.isabs(preferences):
        reader.fail(f"NEST_PREFERENCES_FILE must be an absolute path, got {preferences!r}")
    partition = reader.get("NEST_PARTITION")
    if partition is not None:
        try:
            check_call_partition(partition)
        except ValueError as exc:
            reader.fail(f"NEST_PARTITION: {exc}")
            partition = None
    gpu_type = reader.get("NEST_GPU_TYPE")
    if gpu_type is not None:
        try:
            parse_gpu_type(gpu_type)
        except ValueError as exc:
            reader.fail(f"NEST_GPU_TYPE: {exc}")
            gpu_type = None
    progress = reader.choice("NEST_PROGRESS", PROGRESS_MODES, "auto", lower=True)

    by_default = HOSTED_PROFILE_DEFAULT and profile_choice is None and not endpoint_settings
    use_hosted = profile_choice == "hosted" or by_default
    if use_hosted:
        if profile_choice == "hosted" and endpoint_settings:
            reader.fail(
                "NEST_PROFILE=hosted fixes the Controller and its TLS settings; unset "
                f"{', '.join(endpoint_settings)}, or unset NEST_PROFILE to use a custom "
                "Controller"
            )
        address, tls, ca_file, roots = hosted.address, True, None, hosted.root_certificates
        profile = "hosted"
    else:
        before = len(reader.problems)
        address = reader.address("NEST_CONTROLLER_ADDRESS", DEFAULT_CONTROLLER_ADDRESS)
        address_is_valid = len(reader.problems) == before
        ca_file = reader.readable_file("NEST_CONTROLLER_TLS_CA_FILE")
        tls = reader.boolean("NEST_CONTROLLER_TLS", default=ca_file is not None)
        roots = None
        if (
            address_is_valid
            and ca_file is None
            and reader.get("NEST_CONTROLLER_TLS") is None
            and not _is_loopback_address(address)
        ):
            reader.fail(
                "Non-loopback NEST_CONTROLLER_ADDRESS requires an explicit NEST_CONTROLLER_TLS "
                "setting (true or false) or NEST_CONTROLLER_TLS_CA_FILE"
            )
        if ca_file and not tls:
            reader.fail("NEST_CONTROLLER_TLS_CA_FILE is set but NEST_CONTROLLER_TLS is false")
        profile = "custom" if reader.get("NEST_CONTROLLER_ADDRESS") is not None else "local"
        if address_is_valid and _same_address(address, HOSTED_CONTROLLER_ADDRESS):
            address_is_valid = False
            reader.fail(
                f"NEST_CONTROLLER_ADDRESS {address} is retired: nest.cerulean.works is now "
                "the hosted Web Console origin, not a gRPC endpoint, and Nest never sends a "
                "session there in plaintext. Use NEST_PROFILE=hosted (verified TLS), or on "
                f"the Tailnet {RELEASE_TAILNET_ADDRESS} (Release) or {MAIN_TAILNET_ADDRESS} "
                "(Main) with NEST_CONTROLLER_TLS=false and that deployment's NEST_AUTH_URL"
            )
        if address_is_valid and is_hosted_gateway(address):
            # The hosted gateway by name: the hosted profile's transport rules hold.
            if not tls:
                reader.fail(
                    f"{hosted.address} serves only verified TLS: set NEST_CONTROLLER_TLS=true "
                    "(Nest never sends a session to it in plaintext)"
                )
            if ca_file is not None:
                reader.fail(
                    f"{hosted.address} is verified with the system's public roots; unset "
                    "NEST_CONTROLLER_TLS_CA_FILE"
                )
            address, roots, profile = hosted.address, hosted.root_certificates, "hosted"

    if profile == "hosted":
        explicit = reader.get("NEST_AUTH_URL")
        if explicit:
            try:
                normalized = normalize_auth_url(explicit)
                other = hosted_deployment(origin=normalized)
                # Under the zero-env default, say how to reach the Nest the user named.
                elsewhere = (
                    f" Cerulean-hosted Nest is the SDK's default: to use {normalized}, name "
                    "its Controller with NEST_CONTROLLER_ADDRESS and NEST_CONTROLLER_TLS"
                    if by_default
                    else ""
                )
                if other is not None and normalized != hosted.auth_url:
                    reader.fail(
                        f"NEST_AUTH_URL {normalized} signs in to the {other.name} deployment, "
                        "which has its own database; Cerulean-hosted Nest's profile sends only "
                        f"the session of {hosted.auth_url}. Unset NEST_AUTH_URL and run "
                        "`nest login` again." + elsewhere
                    )
                elif normalized != hosted.auth_url:
                    reader.fail(
                        f"The hosted Controller accepts only sessions from {hosted.auth_url}; "
                        "unset NEST_AUTH_URL, or name your own Controller with "
                        "NEST_CONTROLLER_ADDRESS (NEST_PROFILE=local for the local one)"
                    )
            except ValueError as exc:
                reader.fail(f"NEST_AUTH_URL {exc}; got {explicit!r}")
        auth_url, source = hosted.auth_url, "hosted profile"
    else:
        auth_url, source = resolve_auth_url(
            reader, hosted=address_is_valid and is_hosted_controller(address)
        )
        if address_is_valid and auth_url in HOSTED_SESSION_ORIGINS:
            _require_hosted_session_binding(reader, address, tls, auth_url)
    if reader.get("NEST_HOSTED_SESSION_ADDRESS") is not None and (
        profile == "hosted" or auth_url not in HOSTED_SESSION_ORIGINS
    ):
        reader.fail(
            "NEST_HOSTED_SESSION_ADDRESS applies only to a custom NEST_CONTROLLER_ADDRESS "
            f"with NEST_AUTH_URL={HOSTED_AUTH_URL}; unset it"
        )
    if timeout > PUBLIC_GATEWAY_DEADLINE_MAX and (
        profile == "hosted" or (address_is_valid and _through_public_gateway(reader, address))
    ):
        reader.fail(
            f"NEST_RPC_TIMEOUT must be at most {PUBLIC_GATEWAY_DEADLINE_MAX:g} seconds with "
            f"{address}, a Cerulean-hosted public gateway, which ends every call after "
            f"{PUBLIC_GATEWAY_DEADLINE_MAX:g} seconds even with time left (got {timeout:g})"
            + (
                "; Cerulean-hosted Nest is the SDK's default: set NEST_PROFILE=local "
                "for the local Controller"
                if by_default
                else ""
            )
        )
    # Only a gateway known to be Envoy answers PINGs with no call open. A staging
    # gateway named in NEST_HOSTED_SESSION_ADDRESS binds the session, not that.
    envoy = profile == "hosted" or (address_is_valid and _known_public_gateway(address))
    keepalive = _keepalive(reader, hosted.keepalive if envoy else 0.0)
    keepalive_timeout = _keepalive_timeout(reader)
    # A CI token goes only to a Nest named explicitly, never to the zero-env default.
    service_origin = None if by_default and reader.get("NEST_AUTH_URL") is None else auth_url
    service_token, service_principal, audience, github_oidc = _service_identity(
        reader, service_origin
    )
    if reader.problems:
        raise ConfigError(reader.problems)
    return ClientConfig(
        address=address,
        rpc_timeout=timeout,
        tls=tls,
        tls_ca_file=ca_file,
        project_id=project_id,
        auth_url=auth_url,
        auth_url_source=source,
        profile=profile,
        keepalive=keepalive,
        keepalive_timeout=keepalive_timeout,
        keepalive_without_calls=envoy and keepalive > 0,
        tls_root_certificates=roots,
        preferences_file=preferences,
        partition=partition,
        gpu_type=gpu_type,
        service_token=service_token,
        service_principal_id=service_principal,
        workload_audience=audience,
        github_oidc=github_oidc,
        progress=progress,
    )


def _keepalive(reader: _Reader, default: float) -> float:
    """Reads `NEST_CONTROLLER_KEEPALIVE`: `0`, or 20 to 300 seconds."""
    raw = reader.get("NEST_CONTROLLER_KEEPALIVE")
    if raw is None:
        return default
    value = reader.seconds("NEST_CONTROLLER_KEEPALIVE", default, allow_zero=True)
    if value and not MIN_KEEPALIVE <= value <= MAX_KEEPALIVE:
        reader.fail(
            f"NEST_CONTROLLER_KEEPALIVE must be 0 (off) or {MIN_KEEPALIVE:g} to "
            f"{MAX_KEEPALIVE:g} seconds: the Controller refuses PINGs more often than every "
            "20 seconds"
        )
        return default
    return value


def _keepalive_timeout(reader: _Reader) -> float:
    """Reads `NEST_CONTROLLER_KEEPALIVE_TIMEOUT`: 5 to 60 seconds."""
    value = reader.seconds("NEST_CONTROLLER_KEEPALIVE_TIMEOUT", DEFAULT_KEEPALIVE_TIMEOUT)
    if not MIN_KEEPALIVE_TIMEOUT <= value <= MAX_KEEPALIVE_TIMEOUT:
        reader.fail(
            f"NEST_CONTROLLER_KEEPALIVE_TIMEOUT must be {MIN_KEEPALIVE_TIMEOUT:g} to "
            f"{MAX_KEEPALIVE_TIMEOUT:g} seconds, got {value:g}"
        )
        return DEFAULT_KEEPALIVE_TIMEOUT
    return value


def default_preferences_file(environ: Mapping[str, str] | None = None) -> str:
    """Returns `$XDG_CONFIG_HOME/nest/preferences.json`, or under `~/.config`."""
    return os.path.join(os.path.dirname(default_credentials_file(environ)), "preferences.json")


def default_client_config_file(environ: Mapping[str, str] | None = None) -> str:
    """Returns `$XDG_CONFIG_HOME/nest/config.toml`, or under `~/.config`."""
    return os.path.join(os.path.dirname(default_credentials_file(environ)), "config.toml")


@dataclass(frozen=True)
class ClientProfiles:
    """
    The client configuration file: named connection profiles and the selected one.

    Attributes:
        path (`str`): The file read, which need not exist.
        selected (`str | None`): Its top-level `profile`, set by `nest profile use`.
        profiles (`Mapping[str, Mapping[str, str]]`): Each profile's settings, by
            environment variable name.
    """

    path: str
    selected: str | None
    profiles: Mapping[str, Mapping[str, str]]


def load_client_profiles(environ: Mapping[str, str] | None = None) -> ClientProfiles:
    """
    Reads and validates `~/.config/nest/config.toml` ([`config.default_client_config_file`]).

    A missing file has no profiles. Unknown keys, a profile named `hosted` or `local`
    (built in) and a selection naming no profile are errors.

    Raises:
        [`config.ConfigError`]: Listing every problem, each naming the file.
    """
    path = default_client_config_file(environ)
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        return ClientProfiles(path, None, MappingProxyType({}))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError([f"{path}: {exc}"]) from None
    problems: list[str] = []
    for key in sorted(set(data) - {"profile", "profiles"}):
        problems.append(f"{path}: unknown key {key!r}; only profile and [profiles.<name>]")
    selected = data.get("profile")
    if selected is not None and not isinstance(selected, str):
        problems.append(f"{path}: profile must be a string")
        selected = None
    tables = data.get("profiles", {})
    if not isinstance(tables, dict):
        problems.append(f"{path}: profiles must be tables, as [profiles.<name>]")
        tables = {}
    profiles: dict[str, Mapping[str, str]] = {}
    for name, table in tables.items():
        where = f"{path}: [profiles.{name}]"
        if not _PROFILE_NAME.fullmatch(name):
            problems.append(f"{where}: a name is lowercase letters, digits, - and _")
            continue
        if name in CONNECTION_PROFILES:
            problems.append(f"{where}: {name} is built in and cannot be redefined")
            continue
        if not isinstance(table, dict):
            problems.append(f"{where} must be a table")
            continue
        settings: dict[str, str] = {}
        for key, value in table.items():
            env = CLIENT_PROFILE_KEYS.get(key)
            if env is None:
                problems.append(
                    f"{where}: unknown key {key!r}; one of {', '.join(CLIENT_PROFILE_KEYS)}"
                )
            elif isinstance(value, bool):
                settings[env] = "true" if value else "false"
            elif isinstance(value, (str, int, float)):
                settings[env] = str(value)
            else:
                problems.append(f"{where}: {key} must be a string, number or boolean")
        profiles[name] = MappingProxyType(settings)
    if selected is not None:
        selected = selected.strip().lower()
        if selected not in profiles and selected not in CONNECTION_PROFILES:
            problems.append(
                f"{path}: profile {selected!r} is not hosted, local or a defined profile"
            )
    if problems:
        raise ConfigError(problems)
    return ClientProfiles(path, selected or None, MappingProxyType(profiles))


def save_client_profile(path: str, name: str) -> None:
    """
    Sets the top-level `profile` of the client configuration file to `name`.

    Only that line changes. The file is created (in a directory only its owner can
    read) when missing, written through a symlink with its mode kept, and replaced
    atomically only once the result reads back with `name` selected.

    Raises:
        [`config.ConfigError`]: The edited file would not select `name`.
    """
    target = os.path.realpath(path)
    try:
        with open(target, encoding="utf-8") as handle:
            lines = handle.read().splitlines(keepends=True)
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except FileNotFoundError:
        lines, mode = [], None
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n"
    entry = f'profile = "{name}"\n'
    for index, line in enumerate(lines):
        if line.lstrip().startswith("["):
            lines.insert(index, entry)
            break
        if re.match(r"\s*profile\s*=", line):
            lines[index] = entry
            break
    else:
        lines.append(entry)
    text = "".join(lines)
    try:
        selected = tomllib.loads(text).get("profile")
    except tomllib.TOMLDecodeError as exc:
        selected = exc
    if selected != name:
        raise ConfigError(
            [f"{path}: could not set profile = {name!r} without changing the rest; edit it by hand"]
        )
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    temporary = f"{target}.{os.getpid()}.tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(text)
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def apply_client_profile(environ: Mapping[str, str] | None = None) -> Mapping[str, str]:
    """
    Returns the environment with the selected client profile's settings filled in.

    `NEST_PROFILE` selects a profile, else the file's `profile` (saved by `nest
    profile use`), which then counts as `NEST_PROFILE`. `hosted` and `local` are
    built in. A defined profile's settings fill each setting the environment leaves
    blank, so the environment overrides it key by key, but never mixes Controllers:
    when the profile sets the Controller or sign-in origin, any of those settings in
    the environment too is an error. No file, or no selection, changes nothing.

    Raises:
        [`config.ConfigError`]: The file is invalid, or the selection names no profile.
    """
    environ = os.environ if environ is None else environ
    reader = _Reader(environ)
    file = load_client_profiles(environ)
    chosen = reader.get("NEST_PROFILE")
    if chosen is None and file.selected is not None:
        # `nest profile use` saved it: the same as NEST_PROFILE.
        chosen = file.selected
        environ = {**environ, "NEST_PROFILE": chosen}
    if chosen is None or chosen.lower() in CONNECTION_PROFILES:
        return environ
    name = chosen.lower()
    profile = file.profiles.get(name)
    if profile is None:
        defined = ", ".join(["hosted", "local", *file.profiles])
        raise ConfigError(
            [f"NEST_PROFILE must be one of {defined}, got {chosen!r} (profiles: {file.path})"]
        )
    endpoint = [CLIENT_PROFILE_KEYS[key] for key in _ENDPOINT_PROFILE_KEYS]
    in_env = [env for env in endpoint if reader.get(env) is not None]
    if in_env and any(env in profile for env in endpoint):
        message = (
            f"Profile {name} sets the Controller and sign-in origin; unset "
            f"{', '.join(in_env)}, or choose another profile"
        )
        raise ConfigError([message])
    merged = {key: value for key, value in environ.items() if key != "NEST_PROFILE"}
    for env, value in profile.items():
        if reader.get(env) is None:
            merged[env] = value
    return merged


def is_hosted_gateway(address: str) -> bool:
    """Whether `address` (`host:port`) names the hosted public gateway of
    [`config.HostedProfile`]."""
    return _same_address(address, HOSTED_PROFILE.address)


def is_public_gateway(address: str) -> bool:
    """Whether `address` (`host:port`) names a Cerulean-hosted public gateway: the
    hosted profile's, or one of [`config.HOSTED_DEPLOYMENTS`]' `tls_addresses`.
    Each ends a call after [`config.PUBLIC_GATEWAY_DEADLINE_MAX`]. A Tailnet name
    reaches its Controller directly, and the SDK cannot tell whether any other
    address is behind such a gateway."""
    return is_hosted_gateway(address) or any(
        _same_address(address, known) for d in HOSTED_DEPLOYMENTS for known in d.tls_addresses
    )


def _known_public_gateway(address: str) -> bool:
    """Whether `address` is a Cerulean-hosted public gateway the SDK knows
    ([`config.is_public_gateway`]) and none of the Tailnet names that reach a
    Controller directly ([`config.HOSTED_CONTROLLER_ALIASES`]), which win."""
    if any(_same_address(address, alias) for alias in HOSTED_CONTROLLER_ALIASES):
        return False
    return is_public_gateway(address)


def _through_public_gateway(reader: _Reader, address: str) -> bool:
    """Whether calls to the custom `address` go through a Cerulean-hosted public
    gateway: one [`config.is_public_gateway`] names, or the hosted staging gateway
    `NEST_HOSTED_SESSION_ADDRESS` names (see
    [`config._require_hosted_session_binding`])."""
    if is_public_gateway(address):
        return True
    bound = reader.get("NEST_HOSTED_SESSION_ADDRESS")
    return bound is not None and _same_address(address, bound.lower().removesuffix("."))


def _same_address(address: str, expected: str) -> bool:
    host, _, port = address.strip().rpartition(":")
    expected_host, _, expected_port = expected.rpartition(":")
    return host.lower().removesuffix(".") == expected_host and port == expected_port


def _require_hosted_session_binding(
    reader: _Reader, address: str, tls: bool, auth_url: str = HOSTED_AUTH_URL
) -> None:
    """
    Fails unless the hosted session may go to `address`. A hosted session is a
    credential for one Cerulean-hosted deployment, so an explicit `NEST_AUTH_URL`
    naming a hosted sign-in origin ([`config.HOSTED_SESSION_ORIGINS`]) is not enough:
    a leftover setting would otherwise hand it to any custom Controller, or to the
    other deployment's. It goes to its own deployment's Tailnet names or, over TLS,
    gateways ([`config.HOSTED_DEPLOYMENTS`]), never to the other deployment's, or to
    an unlisted address the user names again in `NEST_HOSTED_SESSION_ADDRESS`, such
    as a staging gateway, and then only over TLS. Checked before any credential is
    read.
    """
    refusal = hosted_session_refusal(auth_url, address, tls)
    if refusal is None:
        return
    if refusal == "plaintext":
        reader.fail(
            f"The hosted session is never sent in plaintext; set NEST_CONTROLLER_TLS=true "
            f"for {address}"
        )
        return
    if refusal == "cross":
        owner = hosted_deployment(address=address)
        own = hosted_deployment(origin=auth_url)
        assert owner is not None and own is not None
        reader.fail(
            f"{address} is the {owner.name} deployment's Controller, which has its own "
            f"database and never accepts {own.name} sessions from NEST_AUTH_URL={auth_url}. "
            f"Set NEST_AUTH_URL to "
            f"{' or '.join(o for o in owner.origins if o not in LEGACY_HOSTED_AUTH_URLS)} "
            f"(the {owner.name} deployment's sign-in origin) and run `nest login` for it"
        )
        return
    bound = reader.get("NEST_HOSTED_SESSION_ADDRESS")
    if bound is None:
        reader.fail(
            f"NEST_AUTH_URL={auth_url} sends the hosted Nest session, which only "
            f"Cerulean-hosted Controllers may receive, and {address} is not one. Unset "
            "NEST_AUTH_URL (or set your own Nest's sign-in origin) to call this Controller "
            "without it, or, if this is a hosted staging gateway you trust with it, set "
            f"NEST_HOSTED_SESSION_ADDRESS={address}"
        )
        return
    if not _same_address(address, bound.lower().removesuffix(".")):
        reader.fail(
            f"NEST_HOSTED_SESSION_ADDRESS is {bound!r}, not NEST_CONTROLLER_ADDRESS "
            f"{address!r}; the hosted session goes only to the address named in both"
        )
    elif not tls:
        reader.fail(
            f"The hosted session is never sent in plaintext; set NEST_CONTROLLER_TLS=true "
            f"for {address}"
        )


def is_hosted_controller(address: str) -> bool:
    """Whether `address` (`host:port`) names the Cerulean-hosted Controller that
    receives the hosted session without `NEST_AUTH_URL`: the public gateway of
    [`config.HostedProfile`], over verified TLS. The retired
    [`config.HOSTED_CONTROLLER_ADDRESS`] is not one (the SDK refuses it), and the
    Tailnet [`config.HOSTED_CONTROLLER_ALIASES`] receive it only when `NEST_AUTH_URL`
    names a hosted sign-in origin."""
    return is_hosted_gateway(address)


def resolve_auth_url(
    reader: _Reader, *, url: str | None = None, hosted: bool
) -> tuple[str | None, str | None]:
    """
    Resolves the Nest sign-in origin, for the CLI and the SDK alike.

    Precedence: `url` (the CLI's `--url`), then `NEST_AUTH_URL`, then, only when
    `hosted`, [`config.HOSTED_AUTH_URL`]. Empty or blank values count as unset. An
    invalid explicit value is reported to `reader` and never replaced by the hosted
    default.

    Args:
        reader (`_Reader`): The environment being validated.
        url (`str`, *optional*): An explicit origin, such as from `--url`.
        hosted (`bool`): Whether the hosted default applies: always for the CLI, and
            for the SDK only when it calls the hosted Controller, so a custom or
            local Controller never receives a hosted session.

    Returns:
        `tuple[str | None, str | None]`: The normalized origin and its source (one of
            [`config.AUTH_URL_SOURCES`]), or `(None, None)` when none applies.
    """
    candidates = (
        (url.strip() if url else None, "--url"),
        (reader.get("NEST_AUTH_URL"), "NEST_AUTH_URL"),
    )
    for raw, source in candidates:
        if raw:
            try:
                return normalize_auth_url(raw), source
            except ValueError as exc:
                reader.fail(f"{source} {exc}; got {raw!r}")
                return None, None
    if hosted:
        return HOSTED_AUTH_URL, "hosted default"
    return None, None


@dataclass(frozen=True)
class CLIAuthConfig:
    """
    Where `nest login` signs in and keeps its Nest session.

    Attributes:
        url (`str`): The origin serving Nest's sign-in, such as
            `https://nest.example.com`: the origin of `NEST_GOOGLE_REDIRECT_URL`.
            `--url`, then `NEST_AUTH_URL`, then [`config.HOSTED_AUTH_URL`].
        credentials_file (`str`): `NEST_CLI_CREDENTIALS_FILE`, where CLI sessions
            are kept, one per sign-in origin, readable only by their owner. Defaults
            to `$XDG_CONFIG_HOME/nest/credentials.json` (`~/.config/nest/...`).
        url_source (`str`): Where `url` came from, one of
            [`config.AUTH_URL_SOURCES`].
    """

    url: str
    credentials_file: str
    url_source: str = "NEST_AUTH_URL"


def default_credentials_file(environ: Mapping[str, str] | None = None) -> str:
    """Returns `$XDG_CONFIG_HOME/nest/credentials.json`, or under `~/.config`."""
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_CONFIG_HOME", "").strip()
    if not base or not os.path.isabs(base):
        base = os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "nest", "credentials.json")


def normalize_auth_url(raw: str) -> str:
    """
    Returns the origin of a Nest sign-in URL, such as `https://nest.example.com`.

    Raises:
        `ValueError`: If it is not `https://` (or `http://` for localhost), names no
            host, or carries credentials, a query or a fragment.
    """
    try:
        parts = urlsplit(raw.strip())
        port = parts.port
    except ValueError:
        raise ValueError("must be a URL, such as 'https://nest.example.com'") from None
    host = parts.hostname or ""
    if parts.scheme != "https" and not (parts.scheme == "http" and _loopback_host(host)):
        raise ValueError(
            "must be an https:// URL (http:// only for localhost), because Nest sessions "
            "are sent to it"
        )
    if not host or parts.username or parts.password:
        raise ValueError("must name a host and contain no credentials")
    if parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError("must be an origin, such as 'https://nest.example.com', with no path")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"{parts.scheme}://{netloc.lower()}"


def load_cli_auth_config(
    environ: Mapping[str, str] | None = None, *, url: str | None = None
) -> CLIAuthConfig:
    """
    Reads and validates the CLI sign-in settings.

    The origin is `url` when given, else `NEST_AUTH_URL`, else
    [`config.HOSTED_AUTH_URL`] (see [`config.resolve_auth_url`]).

    Args:
        environ (`Mapping[str, str]`, *optional*): Environment. Defaults to `os.environ`.
        url (`str`, *optional*): Replaces `NEST_AUTH_URL`, such as from `--url`.

    Raises:
        [`config.ConfigError`]: Listing every invalid setting.
    """
    reader = _Reader(apply_client_profile(environ))
    origin, source = resolve_auth_url(reader, url=url, hosted=True)
    path = reader.get("NEST_CLI_CREDENTIALS_FILE") or default_credentials_file(reader.environ)
    if not os.path.isabs(path):
        reader.fail(f"NEST_CLI_CREDENTIALS_FILE must be an absolute path, got {path!r}")
    if reader.problems or origin is None or source is None:
        raise ConfigError(reader.problems)
    return CLIAuthConfig(url=origin, credentials_file=path, url_source=source)


def materialize_ssh_credentials(policy: SSHPolicy) -> tuple[str | None, str | None]:
    """
    Writes inline Mode B credentials to a new private runtime directory.

    The directory is `0700` and both files are `0600` (see
    [`runtime_files.write_private_file`]); configured files are used as they are.

    Args:
        policy ([`config.SSHPolicy`]): Validated SSH policy.

    Returns:
        `tuple[str | None, str | None]`: Paths of the identity and `known_hosts` files,
            using the configured files when no inline value is given.
    """
    identity, known_hosts = policy.identity_file, policy.known_hosts_file
    if policy.private_key is None and policy.known_hosts_data is None:
        return identity, known_hosts
    directory = private_directory("nest-ssh-")
    if policy.private_key is not None:
        identity = write_private_file(directory, "id", policy.private_key.reveal())
    if policy.known_hosts_data is not None:
        known_hosts = write_private_file(
            directory, "known_hosts", normalize_content(policy.known_hosts_data)
        )
    return identity, known_hosts


CHILD_EXCLUDED_SETTINGS = (
    *SECRET_SETTINGS,
    "NEST_SSH_CONFIG",
    "NEST_SSH_KNOWN_HOSTS_DATA",
    "NEST_TLS_CERT",
    "NEST_DATABASE_SSLROOTCERT_DATA",
    "NEST_DATABASE_SSLCERT_DATA",
    "NEST_SMTP_CA",
    PLATFORMS_ENV,
    # The configuration file's inline content (`nest.config_file`): the deployment's
    # whole shape, of which children need nothing that its own variables do not carry.
    "NEST_CONFIG_TOML",
)
"""Settings removed from the environment of every child process the Controller starts."""


def child_environ(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """
    Returns a copy of the environment for a child process, without Controller credentials.

    SSH, `scp`, and local worker processes need `PATH`, `HOME` and similar settings,
    but never the Controller's secrets or inline credential material, which would
    otherwise be inherited by user code or forwarded by an SSH `SendEnv` setting.

    Args:
        environ (`Mapping[str, str]`, *optional*): Environment. Defaults to `os.environ`.

    Returns:
        `dict[str, str]`: The environment without [`config.CHILD_EXCLUDED_SETTINGS`].
    """
    env = dict(os.environ if environ is None else environ)
    for name in CHILD_EXCLUDED_SETTINGS:
        env.pop(name, None)
    return env
