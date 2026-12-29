#!/usr/bin/env python3
"""
Read-only deployment checks and a bounded migrate recovery for `compose.dokploy.yaml`.

Run it on the Docker host as a user who may use the Docker CLI. It needs only Python
3.9+ and `docker` (and `ip` for the route check); it does not need Nest, but in a checkout (or with Nest installed) the database_tls
check reuses `nest.config.load_database_config`, so it reads the URL as the Controller does.

    python3 scripts/nest-deploy-doctor.py preflight      --project APP --env-file .env
    python3 scripts/nest-deploy-doctor.py migrate-status --project APP [--logs 40]
    python3 scripts/nest-deploy-doctor.py wait-migrate   --project APP --timeout 300 [--since T]
    python3 scripts/nest-deploy-doctor.py recover-migrate --project APP [--apply]
    python3 scripts/nest-deploy-doctor.py log-leak-check --project APP < token-file
    python3 scripts/nest-deploy-doctor.py gateway-runtime --project APP
    python3 scripts/nest-deploy-doctor.py database-tls-runtime --project APP
    python3 scripts/nest-deploy-doctor.py secrets-runtime --project APP --env-file .env

`--project` is the Compose project name: Dokploy's application name (its `appName`,
shown by `docker compose ls`), or `nest` for a plain `docker compose` run of the
file. `--env-file` is the `.env` Dokploy writes next to the Compose file; values are
read literally and only the network settings below are ever printed.

preflight
    Before a deploy that creates or changes `grpc-origin`. Checks that
    `NEST_GRPC_ORIGIN_SUBNET` is a valid IPv4 network that no other Docker network and
    no host route overlaps, that `NEST_GRPC_GATEWAY_ADDRESS` is a usable host address
    in it, that `NEST_GRPC_ORIGIN_IP_RANGE`, when set, lies inside the subnet, and,
    with the `public-grpc` profile, that no other container holds the gateway's
    address, that Docker cannot give it to the Controller (`gateway_reserved` fails
    without a `NEST_GRPC_ORIGIN_IP_RANGE` that leaves it out, and names a range that
    works, #494), that `NEST_GRPC_TRUSTED_PROXIES` is
    exactly the gateway's /32, `NEST_GRPC_ALLOWED_PEERS` admits the gateway and the
    Tailnet bridge, `NEST_GRPC_EDGE_PROXY` is the running edge proxy's /32 or, when it
    is unset, that `NEST_GRPC_EDGE_PROXY_NAME` (default dokploy-traefik) names that
    edge proxy and no other container on the edge network, and which Traefik
    passthrough file matches the installed Traefik. It never creates, changes or
    deletes anything.

    Without `local-db`, `internal_ca_stale` warns when a `postgres-tls-trust` volume
    of an earlier local-db remains (#432): its CA would verify no external database.

    CI Executions (D10): `service_execution` fails on any workload setting the
    Controller would refuse to start with: `NEST_SERVICE_EXECUTION` neither `enabled`
    nor `disabled`, `enabled` without `NEST_WORKLOAD_OIDC_AUDIENCE`, or an audience
    that is malformed, has a TTL outside 60 to 3600 seconds, or lacks
    `NEST_DATABASE_URL`, `NEST_GOOGLE_CLIENT_ID` or session authentication.

    Several deployments on one host (#118): it also compares this deployment with
    every other Nest deployment there, running or stopped. One Compose project name
    must not come from two checkouts. With `public-grpc`, `NEST_GRPC_EDGE_ALIAS`
    must be a valid alias that no other container on the edge network answers to,
    and `NEST_GRPC_PUBLIC_HOST` one that no other gateway serves. A short database
    host name must not name another project's container on the edge network.
    `NEST_TAILSCALE_HOSTNAME` and `NEST_CONTROLLER_IMAGE` (an image tag is
    daemon-wide) must differ from other deployments, and so must each HPC workdir,
    which must not be nested in another either, whatever login hosts each names
    (one cluster has several); a shared Slurm account is a warning, because each
    deployment's admission limits apply only to itself. A running conflict
    fails, a stopped one warns. It then reads Traefik's dynamic directory
    (`--traefik-dynamic-dir`, default /etc/dokploy/traefik/dynamic), read-only:
    a TCP router, service or transport name defined in two files, or one SNI name
    in two routers, fails, and this deployment's route must dial exactly
    `NEST_GRPC_EDGE_ALIAS`:8443. `route_change` fails when the settings would change
    the running gateway's alias or name while an installed route file still depends
    on the current one, unless `--retire-route FILE` records that it is being
    retired. HPC values and the database URL are never printed; a platforms file
    (`NEST_PLATFORMS_ENV_FILE`, default ./platforms.env next to `--env-file`) and the
    Platform variables an `env_file` gives other Controllers are compared too.

migrate-status
    Lists this project's `migrate` containers and classifies each: `completed`,
    `failed` (non-zero exit), `running`, `waiting-dependency` (not started because
    this project's PostgreSQL is not healthy yet: normal while it starts),
    `pending` (created less than `--min-age` seconds ago), or `stuck-created`
    (never started, PID 0, no start time, no logs, although PostgreSQL is healthy or
    absent and the container is older than `--min-age`). `--logs N` adds the last N
    log lines (at most 200) of failed or running containers.

wait-migrate
    Waits, bounded by `--timeout`, for a migration that finishes after `--since`
    (default: when the command starts, so start it as you press Deploy; a previous
    deploy's finished container never counts). Exits 0 when it completed, 4 when it
    failed, 3 when a container stays `stuck-created` for `--stuck-after` seconds,
    5 on timeout. It starts and stops nothing.

recover-migrate
    For `stuck-created` containers only, never one waiting for PostgreSQL or younger
    than `--min-age`. It checks the state again after `--settle` seconds, prints the
    exact `docker rm` it would run, and with `--apply` runs it. `docker rm` without `-f` or `-v` removes only a
    container that is not running and never touches a volume. The migration is not
    skipped: the next deploy creates a fresh `migrate` container, runs
    `nest-db upgrade` again, and the Controller still starts only after it succeeds.
    A deploy that is still waiting on the removed container fails at once instead of
    waiting forever; deploy again afterwards.

log-leak-check
    Counts how often secret values occur in the logs of this project's containers (all
    of them, or each `--service`), in memory. A value is typed without echo, or read one
    per line from standard input, never from the command line, and is never printed.
    `--canary` searches for a synthetic non-secret marker instead. Exits 1 if it
    occurs anywhere, and 2 if any log cannot be read or a service has no container,
    so a read failure never passes.

gateway-runtime
    After a deploy with the `public-grpc` profile, and again after any redeploy,
    restart or Dokploy network change. Preflight reasons about settings and subnets;
    this checks what the running containers actually do (#109). It requires
    exactly one running gateway and one running Controller, and checks:
    `NEST_GRPC_UPSTREAM` names the grpc-origin-only alias, not the generic
    `controller` name. The gateway answers to its `NEST_GRPC_EDGE_ALIAS` on the
    edge network, and no other container there does (#118). The RBAC peer Envoy
    enforces (read from its admin config dump on loopback) is exactly the /32 of the
    one container that answers to the edge name on the edge network
    (`NEST_GRPC_EDGE_PROXY_NAME`, default dokploy-traefik), and edge-rbac.yaml says the
    same; when the gateway follows that name, it also resolves inside the gateway to
    that address alone and the gateway's watcher reports `ok`. A pinned
    `NEST_GRPC_EDGE_PROXY` that no longer matches the edge proxy fails (the
    2026-12-06 outage). The upstream name is a DNS name of the Controller on grpc-origin and on
    no other network. Inside the gateway it resolves (getent) to exactly the
    Controller's grpc-origin address. The Controller's `NEST_GRPC_TRUSTED_PROXIES` is
    the gateway's grpc-origin /32, and neither it nor `NEST_GRPC_ALLOWED_PEERS` admits
    any of the gateway's other addresses. Finally it opens one TCP connection from
    the gateway to the upstream, without sending a byte, and reads the socket tables:
    the gateway's end must be its grpc-origin address. Every connection the Controller
    holds from any gateway address must come from that address, which is the peer
    `context.peer()` reports, mapped IPv4 included. A check that cannot run fails.
    Only addresses and network names are printed, never other settings. It changes
    nothing; the probe connection is closed without data.

database-tls-runtime
    After a deploy with the `local-db` profile (#432). Reads `nest-postgres-tls status`
    from the running postgres-tls container: the CA volume and key are 0700/0600
    root, the server certificate volume 0750 root:postgres with the key 0600
    postgres, and the clients' CA bundle 0644 (`internal_ca_modes`); the server
    certificate is from the active CA and not expired, and a warning when less than
    a quarter of its lifetime is left, since it is reissued with a third left
    (`internal_ca_leaf`); the CA has more than a year (or two certificate lifetimes)
    left, else a warning to run rotate-ca (`internal_ca_expiry`); no rotate-ca was
    interrupted, else a warning to rerun it (`internal_ca_rotation`); it gives exactly
    `postgres` and NEST_POSTGRES_TLS_HOSTNAME
    (`internal_ca_san`); and the running postgres presents it, so the last rotation
    was reloaded (`internal_ca_served`, skipped with an operator certificate). Prints
    only modes, names, times and fingerprints, never a key. It changes nothing.

secrets-runtime
    After a secret changed and the service was recreated (#494). Compose does not
    recreate a container when only the value of a Compose secret or config changed.
    For every secret of `compose.dokploy.yaml` that comes from the environment, it
    compares what the running container has (the mounted file, or the Controller's
    environment variable) with the value Compose reads from `--env-file`, in memory,
    and prints only yes or no. A container that is not running, or a value that
    cannot be read, fails as `not checked`. `yes` means the container has the
    configured value, not that PostgreSQL or a provider accepts it. No value, hash or
    length is printed, and none is passed in an argument. It changes nothing.

A failed Docker command is reported without Docker's own text, which can quote
secrets: the message names the step, the exit code (when there is one) and the
command to run by hand to see why, with its output dropped so the data it would
print is not shown. A probe that runs a script inside a container reports only the
step and the exit code, without a command.

Exit codes: 0 ok, 1 a check failed, 2 usage or Docker error, 3 stuck, 4 migration
failed, 5 still in progress or timed out, 6 no migrate container found.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hmac
import importlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

DEFAULT_ORIGIN_SUBNET = "172.31.250.0/28"
DEFAULT_GATEWAY_ADDRESS = "172.31.250.2"
DEFAULT_EDGE_NETWORK = "dokploy-network"
DEFAULT_TRAEFIK_CONTAINER = "dokploy-traefik"
# The name the gateway follows when NEST_GRPC_EDGE_PROXY is unset (gateway-entrypoint.sh).
DEFAULT_EDGE_PROXY_NAME = "dokploy-traefik"
DEFAULT_GATEWAY_RUN_DIR = "/tmp/nest-grpc"
DEFAULT_GATEWAY_ADMIN_PORT = "9901"
EDGE_PROXY_NAME_PATTERN = re.compile(
    r"[A-Za-z0-9]([A-Za-z0-9_-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9_-]{0,61}[A-Za-z0-9])?)*"
)
NEVER_STARTED = "0001-01-01T00:00:00Z"
MAX_LOG_LINES = 200
# Longer than compose.dokploy.yaml's PostgreSQL health window (start_period 30 s,
# then up to 30 retries 5 s apart): a never-started migrate container younger than
# this may still be about to start.
DEFAULT_MIN_AGE = 300.0
DEFAULT_SETTLE = 10.0

DEFAULT_EDGE_ALIAS = "nest-grpc-gateway"
# compose.dokploy.yaml's default for an unset or empty NEST_*_IMAGE: a registry under
# `.invalid`, which never resolves, so such a deploy fails at its pull (#467).
UNSET_IMAGE_REGISTRY = "nest-image-not-set.invalid"
DEFAULT_CONTROLLER_IMAGE = f"{UNSET_IMAGE_REGISTRY}/nest-controller@sha256:{'0' * 64}"
REVISION_LABEL = "org.opencontainers.image.revision"
# The channels CI built an image for (#467 review): `main` or `release` for the
# Controller, which bakes its channel in; `main release` for the other images.
CHANNEL_LABEL = "works.cerulean.nest.channel"
CHANNELS = ("main", "release")
# The images compose.dokploy.yaml runs that CI builds and publishes (#467), with the
# profile that runs each (None: always). A deployment pins each by digest.
DEPLOY_IMAGES = (
    ("NEST_CONTROLLER_IMAGE", None),
    ("NEST_POSTGRES_TLS_IMAGE", "local-db"),
    ("NEST_GRPC_GATEWAY_IMAGE", "public-grpc"),
    ("NEST_GRPC_CERTIFICATES_IMAGE", "public-grpc-acme"),
)
# Upstream images compose.dokploy.yaml runs unchanged, with defaults pinned by digest
# in the file: unset is fine, but a value set for them must be a digest reference.
UPSTREAM_IMAGES = (
    ("NEST_TAILSCALE_IMAGE", None),
    ("NEST_POSTGRES_IMAGE", "local-db"),
)
DIGEST_REFERENCE = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
DEFAULT_PUBLIC_HOST = "grpc.nest.cerulean.works"
DEFAULT_TAILSCALE_HOSTNAME = "nest-controller"
DEFAULT_TRAEFIK_DYNAMIC_DIR = "/etc/dokploy/traefik/dynamic"
# Compose service names of compose.dokploy.yaml: Docker gives each one as a DNS name
# on every network the service joins, so on a shared edge network they resolve to
# every deployment's container and can never identify one of them (#109, #118).
SERVICE_NAMES = (
    "controller",
    "migrate",
    "postgres",
    "tailscale",
    "grpc-gateway",
    "grpc-certificates",
    "grpc-certificate-publisher",
    "controller-grpc-origin",
)
EDGE_ALIAS_PATTERN = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
HPC_SETTINGS = (
    "NEST_SLURM_HOST",
    "NEST_SLURM_LOGIN_NODES",
    "NEST_SLURM_ACCOUNT",
    "NEST_SLURM_WORKDIR",
    "NEST_PLATFORMS_ENV",
    "NEST_PLATFORMS_ENV_FILE",
    "NEST_LIMIT_ACTIVE_PER_PLATFORM",
    "NEST_ADMISSION_POLICY",
    # Only its host name is used; the URL itself may hold a password.
    "NEST_DATABASE_URL",
)

SECRET_SETTINGS = ("NEST_DATABASE_PASSWORD",)
CONFIG_SOURCE_SETTINGS = ("NEST_CONFIG_FILE", "NEST_CONFIG_TOML")

DATABASE_TLS_SETTINGS = (
    "NEST_DATABASE_TLS_REQUIRED",
    "NEST_DATABASE_SSLMODE",
    "NEST_DATABASE_SSLROOTCERT",
    "NEST_DATABASE_SSLROOTCERT_DATA",
    "NEST_DATABASE_SSLCERT",
    "NEST_DATABASE_SSLCERT_DATA",
    "NEST_DATABASE_SSLKEY",
    "NEST_DATABASE_SSLKEY_DATA",
    "NEST_DATABASE_PASSWORD",
    "NEST_DATABASE_PASSWORD_FILE",
    "NEST_POSTGRES_TLS_CERT",
    "NEST_POSTGRES_TLS_KEY",
    "NEST_POSTGRES_TLS_HOSTNAME",
)

# Settings read from the environment file. Only the network ones are printed.
SETTINGS = (
    "COMPOSE_PROFILES",
    "NEST_GRPC_ORIGIN_SUBNET",
    "NEST_GRPC_ORIGIN_IP_RANGE",
    "NEST_GRPC_GATEWAY_ADDRESS",
    "NEST_GRPC_TRUSTED_PROXIES",
    "NEST_GRPC_ALLOWED_PEERS",
    "NEST_GRPC_EDGE_PROXY",
    "NEST_GRPC_EDGE_PROXY_NAME",
    "NEST_GRPC_EDGE_NETWORK",
    "NEST_GRPC_EDGE_ALIAS",
    "NEST_GRPC_PUBLIC_HOST",
    "NEST_TAILSCALE_HOSTNAME",
    "NEST_CONTROLLER_IMAGE",
    # The other prebuilt images (#467), checked for a digest reference.
    "NEST_POSTGRES_TLS_IMAGE",
    "NEST_GRPC_GATEWAY_IMAGE",
    "NEST_GRPC_CERTIFICATES_IMAGE",
    "NEST_TAILSCALE_IMAGE",
    "NEST_POSTGRES_IMAGE",
    # The channel this deployment runs (#467 review): main or release.
    "NEST_PUBLIC_PILOT",
    # HPC targets, compared with other deployments on this host and never printed.
    *HPC_SETTINGS,
    # Database TLS (#127): only whether each is set is used, never a value.
    *DATABASE_TLS_SETTINGS,
    # CI Executions (D10) and the workload exchange (B09): validated, never printed.
    "NEST_SERVICE_EXECUTION",
    "NEST_WORKLOAD_OIDC_AUDIENCE",
    "NEST_WORKLOAD_TOKEN_TTL",
    "NEST_SERVICE_SESSION_LIMIT_MAX",
    "NEST_GOOGLE_CLIENT_ID",
    "NEST_CONTROLLER_AUTH",
    # The Controller's configuration file (nest.config_file): its values join these.
    "NEST_CONFIG_FILE",
    "NEST_CONFIG_TOML",
)

Runner = Callable[[Sequence[str]], "Result"]
Capture = Callable[[Sequence[str]], "Captured"]
T = TypeVar("T")


class DockerError(RuntimeError):
    """A Docker command failed or could not run."""

    def __init__(
        self, message: str = "", *, reason: str | None = None, object_missing: bool = False
    ):
        super().__init__(message)
        # A safe phrase for a failure without an exit code: `<program> is not
        # installed` or `no answer in N s`. Never Docker's own text.
        self.reason = reason
        # True when Docker's one-line error named one of the inspected objects as
        # missing. The message is still the safe failure report; only the network
        # attachment recheck may try again on this exact race.
        self.object_missing = object_missing


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str = ""


def command_line(argv: Sequence[str]) -> str:
    """The command as typed by hand, with every argument quoted."""
    return shlex.join(str(arg) for arg in argv)


def safe_command(argv: Sequence[str]) -> str | None:
    """A command to run by hand that keeps the error and drops the data it would print
    to stdout (which can hold secrets). Scripts a probe runs inside a container get no
    command: their step and exit code are the whole report. A raw container removal is
    never suggested."""
    words = [str(arg) for arg in argv]
    start = 0
    if words[:1] == ["env"]:
        start = 1
        while start < len(words) and words[start].startswith("-"):
            start += 2 if words[start] == "-u" else 1
    docker = words[start:]
    if docker[:1] != ["docker"]:
        return f"{command_line(words)} >/dev/null"
    if docker[:2] == ["docker", "logs"]:
        tail = docker[-1] if len(docker) > 2 else ""
        return (
            f"{command_line(['docker', 'logs', '--tail', '0', tail])} >/dev/null" if tail else None
        )
    if docker[:2] == ["docker", "rm"]:
        return None
    if docker[:2] == ["docker", "exec"]:
        rest = docker[2:]
        if rest[:1] == ["--detach"]:
            rest = rest[1:]
        if len(rest) >= 3 and rest[1] in ("sh", "bash") and rest[2] == "-c":
            return None
    return f"{command_line(words)} >/dev/null"


def docker_step(argv: Sequence[str]) -> str:
    """The step a Docker command performs, without its arguments: `docker network
    inspect`, `docker compose config`, `docker logs`."""
    words = list(argv)
    if words[:1] == ["env"]:
        index = 1
        while index < len(words) and words[index].startswith("-"):
            index += 2 if words[index] == "-u" else 1
        words = words[index:]
    if words[:2] == ["docker", "compose"]:
        for word in words[2:]:
            if word in ("config", "version"):
                return f"docker compose {word}"
        return "docker compose"
    if (
        len(words) >= 3
        and words[0] == "docker"
        and words[1] in {"network", "container", "image", "volume", "buildx", "system"}
    ):
        return " ".join(words[:3])
    return " ".join(words[:2])


def command_failure(
    argv: Sequence[str],
    returncode: int | None = None,
    *,
    step: str | None = None,
    command: str | None = None,
    detail: str | None = None,
    reason: str | None = None,
) -> str:
    """A failed command's report, without its output, which can quote secrets. It names
    the step, the exit code (when there is one), and a command to run by hand that keeps
    the error and drops the data. A command shown holds no secret. For a script run
    inside a container, only the step and exit code are reported."""
    message = f"{step or docker_step(argv)} failed"
    if returncode is not None:
        message += f": exit code {returncode}"
        if reason:
            message += f"; {reason}"
    elif reason:
        message += f": {reason}"
    if detail:
        message += f"; {detail}"
    shown = safe_command(argv) if command is None else command
    if shown:
        message += f"; run it by hand to see why: {shown}"
    return message


# Docker's exact error line for a missing inspect target. Image inspect and
# imagetools have no absent text.
NO_SUCH_OBJECT_LINE = {
    "container": "Error response from daemon: No such container: {name}",
    "network": "Error response from daemon: network {name} not found",
    "volume": "Error response from daemon: volume {name} not found",
}
UNUSABLE_ANSWER = "unusable answer"


def is_no_such_object(
    stderr: str,
    kind: str | None,
    names: Sequence[str],
    *,
    allow_multiple: bool = False,
) -> bool:
    """Whether stderr is exactly Docker's no-such-object line for the requested
    objects, all of this `kind`. A single-object inspect accepts only one line; a
    batch accepts one exact line per missing object when `allow_multiple` is true
    (the same object's line twice also counts). Stdout is ignored. Any other line,
    blank line or another object's name is never absence."""
    template = NO_SUCH_OBJECT_LINE.get(kind) if kind is not None else None
    if template is None:
        return False
    lines = stderr.splitlines()
    if not lines or (len(lines) != 1 and not allow_multiple):
        return False
    expected = {template.format(name=name) for name in names}
    return all(line in expected for line in lines)


def inspect_failure(
    argv: Sequence[str],
    result: Result,
    *,
    kind: str | None = None,
    names: Sequence[str] = (),
) -> str | None:
    """What a failed inspect means. Docker's stderr is read only to recognise its
    exact one-line no-such-container/network/volume text for the object asked for;
    that text is never returned or printed. None means the object is simply absent;
    otherwise the safe failure report names the step, exit code and safe command."""
    if result.returncode != 0 and is_no_such_object(result.stderr, kind, names):
        return None
    return command_failure(argv, result.returncode)


def inspect_answer(
    argv: Sequence[str],
    result: Result,
    parse: Callable[[str], T],
    *,
    kind: str | None = None,
    names: Sequence[str] = (),
) -> tuple[T | None, str | None]:
    """(answer, None) for a usable exit-0 answer, (None, None) when Docker says the
    object does not exist, and (None, failure) otherwise. An exit-0 answer that
    cannot be parsed is reported as unusable without inventing an exit code."""
    if result.returncode != 0:
        return None, inspect_failure(argv, result, kind=kind, names=names)
    try:
        return parse(result.stdout), None
    except (TypeError, ValueError, KeyError, AttributeError):
        return None, command_failure(argv, reason=UNUSABLE_ANSWER)


def parse_inspect_list(text: str) -> list[dict]:
    found = json.loads(text)
    if not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
        raise ValueError
    return found


def parse_network_inspect(reference: str) -> Callable[[str], dict]:
    def parse(text: str) -> dict:
        found = json.loads(text)
        if isinstance(found, dict):
            entries = [found]
        elif isinstance(found, list):
            entries = found
        else:
            raise TypeError
        if not all(isinstance(network, dict) for network in entries):
            raise ValueError
        for network in entries:
            if reference in (network.get("Id"), network.get("Name")):
                return network
        raise ValueError

    return parse


def parse_container_inspect(text: str) -> dict:
    found = json.loads(text)
    if not isinstance(found, list) or not found or not isinstance(found[0], dict):
        raise ValueError
    return found[0]


def parse_volume_inspect(text: str) -> list[dict]:
    found = json.loads(text)
    if not isinstance(found, list) or not found or not all(isinstance(v, dict) for v in found):
        raise ValueError
    return found


def inspect_batch(
    docker: Docker,
    argv: Sequence[str],
    *,
    kind: str | None = None,
    names: Sequence[str] = (),
) -> list[dict]:
    """One inspect for a batch of objects. As on dev, any failed call stops with the
    safe failure: a batch with one missing object never becomes an empty or partial
    list. `object_missing` is true only when every stderr line is Docker's exact
    no-such line for a requested object (one line per missing ID); only the network
    attachment recheck uses it. An exit-0 answer that cannot be parsed is an unusable
    answer."""
    result = docker.run(argv)
    if result.returncode != 0:
        missing = is_no_such_object(result.stderr, kind, names, allow_multiple=True)
        raise DockerError(command_failure(argv, result.returncode), object_missing=missing)
    try:
        return parse_inspect_list(result.stdout)
    except (TypeError, ValueError, KeyError, AttributeError):
        raise DockerError(command_failure(argv, reason=UNUSABLE_ANSWER)) from None


def run_command(argv: Sequence[str], timeout: float = 30.0) -> Result:
    try:
        done = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as error:
        reason = f"{argv[0]} is not installed"
        shown = safe_command(argv)
        hint = f"; the command is: {shown}" if shown else ""
        raise DockerError(f"{docker_step(argv)} failed: {reason}{hint}", reason=reason) from error
    except PermissionError as error:
        program = str(argv[0])
        reason = (
            "docker cannot be run"
            if os.path.basename(program) == "docker"
            else f"{program} cannot be run"
        )
        raise DockerError(command_failure(argv, reason=reason), reason=reason) from error
    except subprocess.TimeoutExpired as error:
        reason = f"no answer in {timeout:g} s"
        raise DockerError(command_failure(argv, reason=reason), reason=reason) from error
    return Result(done.returncode, done.stdout, done.stderr)


@dataclass
class Check:
    name: str
    status: str  # PASS, FAIL, WARN or SKIP
    detail: str

    def line(self) -> str:
        return f"{self.status:<4} {self.name}: {self.detail}"


@dataclass
class Docker:
    run: Runner = run_command

    def _ok(self, argv: Sequence[str]) -> str:
        result = self.run(argv)
        if result.returncode != 0:
            raise DockerError(command_failure(argv, result.returncode))
        return result.stdout

    def networks(self) -> list[dict]:
        ids = self._ok(["docker", "network", "ls", "--quiet", "--no-trunc"]).split()
        if not ids:
            return []
        return inspect_batch(
            self, ["docker", "network", "inspect", *ids], kind="network", names=ids
        )

    def network(self, reference: str) -> tuple[dict | None, str | None]:
        """One network by ID or name, and the safe failure when Docker cannot answer.
        `None` with no failure means Docker says there is no such network."""
        argv = ["docker", "network", "inspect", reference]
        answer, failure = inspect_answer(
            argv,
            self.run(argv),
            parse_network_inspect(reference),
            kind="network",
            names=(reference,),
        )
        return answer, failure

    def containers(self, project: str, service: str) -> list[dict]:
        ids = self._ok(
            [
                "docker",
                "ps",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            ]
        ).split()
        if not ids:
            return []
        return inspect_batch(
            self, ["docker", "container", "inspect", *ids], kind="container", names=ids
        )

    def container(self, name: str) -> tuple[dict | None, str | None]:
        """One container by ID or name, and the safe failure when Docker cannot answer.
        `None` with no failure means Docker says there is no such container."""
        argv = ["docker", "container", "inspect", name]
        answer, failure = inspect_answer(
            argv,
            self.run(argv),
            parse_container_inspect,
            kind="container",
            names=(name,),
        )
        return answer, failure

    def logs(self, container_id: str, lines: int) -> str:
        argv = ["docker", "logs", "--tail", str(lines), container_id]
        result = self.run(argv)
        if result.returncode != 0:
            raise DockerError(
                f"could not read the logs: {command_failure(argv, result.returncode)}"
            )
        return (result.stdout + result.stderr).rstrip()

    def service_containers(self, service: str) -> list[dict]:
        """Every container, of any Compose project and in any state, of `service`."""
        ids = self._ok(
            [
                "docker",
                "ps",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                f"label=com.docker.compose.service={service}",
            ]
        ).split()
        if not ids:
            return []
        return inspect_batch(
            self, ["docker", "container", "inspect", *ids], kind="container", names=ids
        )

    def inspect(self, ids: Sequence[str]) -> list[dict]:
        if not ids:
            return []
        return inspect_batch(
            self, ["docker", "container", "inspect", *ids], kind="container", names=ids
        )

    def project_containers(self, project: str) -> list[dict]:
        ids = self._ok(
            [
                "docker",
                "ps",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                f"label=com.docker.compose.project={project}",
            ]
        ).split()
        if not ids:
            return []
        return inspect_batch(
            self, ["docker", "container", "inspect", *ids], kind="container", names=ids
        )

    def full_logs(self, container_id: str, since: str | None) -> str:
        """Every log line of a container, both streams; raises when Docker cannot
        read them (so a read failure never looks like a clean result)."""
        argv = ["docker", "logs"]
        if since:
            argv += ["--since", since]
        argv.append(container_id)
        result = self.run(argv)
        if result.returncode != 0:
            raise DockerError(
                f"could not read the logs: {command_failure(argv, result.returncode)}"
            )
        return result.stdout + result.stderr

    def remove(self, container_id: str) -> None:
        argv = ["docker", "rm", container_id]
        try:
            result = self.run(argv)
        except DockerError as error:
            reason = error.reason
            if reason:
                raise DockerError(
                    "removing the stuck migrate container failed: "
                    f"{reason}; run migrate-status, then recover-migrate again"
                ) from error
            raise DockerError(
                "removing the stuck migrate container failed: unexpected error; "
                "run migrate-status, then recover-migrate again"
            ) from error
        if result.returncode != 0:
            raise DockerError(
                "removing the stuck migrate container failed: "
                f"exit code {result.returncode}; run migrate-status, then recover-migrate again"
            )

    def exec(self, container_id: str, argv: Sequence[str], *, detach: bool = False) -> Result:
        """Runs `argv` in a running container; the result is returned, not checked."""
        return self.run(["docker", "exec", *(["--detach"] if detach else []), container_id, *argv])


def read_env_file(path: str | None, all_nest: bool = False) -> dict[str, tuple[str, bool]]:
    """Reads the KEY=VALUE lines of the settings this tool checks, without expanding
    anything: one pair of quotes removed. The one extra Dokploy form is decoded to the
    text Compose reads, and is interpolated only for a `$` Dokploy left unescaped (a
    `${NAME}` reference, not `\\$`). Each value comes with whether Compose would
    interpolate it (a `$` outside single quotes), which this tool does not evaluate.
    With `all_nest`, every `NEST_*` variable is kept, for the Controller's own validation."""
    values: dict[str, tuple[str, bool]] = {}
    if not path:
        return values
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export ") :].strip()
            decoded = dokploy_decode(value)
            if decoded is not None:
                interpolated = _dokploy_interpolates(value[1:-1])
                value = decoded
            else:
                value = value.strip()
                literal = False
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    literal = value[0] == "'"
                    value = value[1:-1]
                elif " #" in value:
                    value = value.split(" #", 1)[0].rstrip()
                interpolated = "$" in value and not literal
            if key in SETTINGS or (all_nest and key.startswith("NEST_")):
                # Only whether a secret is set is kept, never what it is.
                masked = "set" if key in SECRET_SETTINGS and value.strip() else value
                values[key] = (masked, interpolated)
    return values


def settings(env_file: str | None, environ: dict[str, str]) -> tuple[dict[str, str], list[Check]]:
    """The values Compose would use for the checked settings, with Compose's
    precedence: a variable set in the invoking shell's environment wins over the
    `.env` file, even when it is empty. An empty or unset value then takes the
    file's default, as `${NAME:-default}` does. A `.env` value that Compose would
    interpolate is refused, not guessed."""
    from_file = read_env_file(env_file, all_nest=True)
    values: dict[str, str] = {}
    checks: list[Check] = []
    overridden = []
    for key in SETTINGS:
        if key in environ:
            value = environ[key]
            if key in from_file and from_file[key][0] != (
                "set" if key in SECRET_SETTINGS and value.strip() else value
            ):
                overridden.append(key)
        elif key in from_file:
            value, interpolated = from_file[key]
            if interpolated:
                checks.append(
                    Check(
                        "settings",
                        "FAIL",
                        f"{key} in {env_file} contains `$`, which Compose interpolates and "
                        "this tool does not; write the literal value in single quotes",
                    )
                )
                continue
        else:
            continue
        if value.strip():
            values[key] = "set" if key in SECRET_SETTINGS else value.strip()
    # Every NEST_* variable the Controller would see, for its value validation.
    others = {
        k: v
        for k, (v, interpolated) in from_file.items()
        if k.startswith("NEST_") and not interpolated
    }
    for k, v in environ.items():
        if k.startswith("NEST_"):
            others[k] = v
    checks += apply_config_file(values, environ, others)
    if overridden:
        checks.append(
            Check(
                "settings",
                "WARN",
                f"the shell environment overrides {env_file or '.env'} for "
                f"{', '.join(overridden)}, as it does for `docker compose`; checked the "
                "shell's values. Dokploy deploys from .env alone: unset them to check that.",
            )
        )
    return values, checks


def apply_config_file(
    values: dict[str, str], shell: dict[str, str], others: dict[str, str] | None = None
) -> list[Check]:
    """Adds the Controller's configuration file to `values`, resolved by the
    Controller's own loader (`nest.config_file`): built-in default < file < non-empty
    variable. Only when `NEST_CONFIG_FILE` or `NEST_CONFIG_TOML` is set, since the
    Controller's default file lives in its container. File keys fill only the
    checked settings that are unset; a file Platform's login nodes, account and work
    directory join `NEST_PLATFORMS_ENV`. An invalid file fails with the messages of
    `nest-controller config check`."""
    problems: list[Check] = []
    if values.get("NEST_CONFIG_FILE") and "NEST_CONFIG_FILE" not in shell:
        # No Compose file passes it to the Controller, so a path in `.env` is never read there.
        del values["NEST_CONFIG_FILE"]
        problems.append(
            Check(
                "settings",
                "FAIL",
                "NEST_CONFIG_FILE is set in the .env file, which no Compose file passes to the "
                "Controller; use NEST_CONFIG_TOML there, or give the candidate path in the shell",
            )
        )
    if not any(values.get(k, "").strip() for k in CONFIG_SOURCE_SETTINGS):
        return problems
    module = _nest_module("config_file")
    if module is None:
        return problems + [
            Check(
                "settings",
                "FAIL",
                "NEST_CONFIG_FILE or NEST_CONFIG_TOML is set but Nest cannot be imported here "
                "to read it; run this from a checkout or with Nest installed",
            )
        ]
    try:
        resolution = module.resolve(dict(values))
    except module.ConfigError as error:
        hint = ""
        if values.get("NEST_CONFIG_TOML") and "NEST_CONFIG_TOML" not in shell:
            hint = (
                "\nA multi-line NEST_CONFIG_TOML in .env is not read here: write it as one "
                "single-quoted line with \\n between lines"
            )
        return problems + [Check("settings", "FAIL", str(error) + hint)]
    problems += config_check_problems(module, values, others or {})
    merge_file_values(values, resolution, SETTINGS)
    return problems


def config_check_problems(module, values: dict[str, str], others: dict[str, str]) -> list[Check]:
    """What `nest-controller config check` adds to the loader's own errors: the
    Controller's value validation of the effective settings. The environment is every
    non-empty `NEST_*` variable of the shell and `.env`, as Compose forces
    `NEST_EXECUTOR=slurm`, with secrets replaced by a placeholder and every `*_FILE`
    path (inside the Controller container, never read here) by a placeholder file. Only
    the problems that name a setting the file holds are reported, whether the file's
    value or a variable overriding it is the invalid one; those about a `*_FILE` path
    are not checked. Values the Controller echoes are cut off; nothing is printed that
    the validation read."""
    config = _nest_config()
    if config is None:
        return []
    merged = {**others, **{k: v for k, v in values.items() if v.strip()}}
    environ = {k: ("x" if _secret_name(module, k) else v) for k, v in merged.items() if v.strip()}
    environ.setdefault("NEST_EXECUTOR", "slurm")
    try:
        resolution = module.resolve(environ)
    except module.ConfigError as error:
        return [Check("settings", "FAIL", str(error))]
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".placeholder") as placeholder:
        placeholder.write("x\n")
        placeholder.flush()
        paths = _path_settings(module)
        checked: dict[str, str] = {}
        # The packed Platform lines become variables first, by the Controller's own
        # merge, so their paths are sanitized like any other and a duplicate is reported.
        reader = config._Reader(dict(resolution.environ))
        config._merge_platforms_env(reader)
        conflicts = list(reader.problems)
        for k, v in reader.environ.items():
            if k == "NEST_PLATFORMS_ENV":
                continue
            # The Controller opens a JSON-content path as written, relative or not, so
            # every one is replaced; other paths only when absolute (it checks that).
            is_path = bool(v.strip()) and (
                bool(JSON_CONTENT_NAME.search(k))
                or ((k in paths or PATH_SETTING.search(k)) and v.strip().startswith("/"))
            )
            checked[k] = placeholder.name if is_path else v
        try:
            config.load_controller_config(checked)
        except config.ConfigError as error:
            problems = error.problems
        else:
            problems = []
        problems = [*problems, *conflicts]
        if not problems:
            return []
    held = {**resolution.from_file, **resolution.overridden}
    found = []
    for problem in problems:
        names = [n for n in module._NAME.findall(problem) if n in held]
        if not names or any(m in problem for m in UNREADABLE) or json_content_error(problem):
            continue
        text = re.sub(r", got .*$", " (value not shown)", problem)
        for name in names:
            where = "overrides" if name in resolution.overridden else "from"
            text = re.sub(
                rf"(?<![A-Z0-9_]){name}(?![A-Z0-9_])",
                f"{name} ({where} {resolution.label} {held[name]})",
                text,
            )
        found.append(text)
    return [Check("settings", "FAIL", p) for p in found]


JSON_CONTENT_NAME = re.compile(r"(?<![A-Z0-9])(GPU_TYPES|SLURM_PROFILES)_FILE$")


def json_content_error(problem: str) -> bool:
    """Whether `problem` is about the JSON a `GPU_TYPES_FILE` or `SLURM_PROFILES_FILE`
    holds (`<NAME>: ...`, `<NAME> is not valid JSON ...`). The placeholder stands in for the
    file, so those are the Controller's to check in its container; source and namespace
    errors (`Set only one of`, `NEST_PLATFORMS replaces ...`) are kept."""
    return bool(
        re.search(r"NEST_[A-Z0-9_]*(GPU_TYPES|SLURM_PROFILES)_FILE(:| is not valid JSON)", problem)
    )


PATH_SETTING = re.compile(r"(?<!NEST_CONFIG)(?<!NEST_PLATFORMS_ENV)_FILE$")
"""Settings that hold a path in the Controller container: any `*_FILE` gets a placeholder file."""

UNREADABLE = ("is not a readable file", "cannot be read as", "is readable by other users")
"""Problems the placeholder file stands in for: this host cannot read the container's file."""


def _path_settings(module) -> set[str]:
    """The settings that hold a file path inside the Controller container: every `*_file`
    key, and the path form of each secret that has an inline `*_data` form (`known_hosts`,
    the database `sslrootcert`, `sslcert` and `sslkey`)."""
    names = {s.env for s in module.SETTINGS if s.key.endswith("_file")}
    names |= {module.BY_KEY[s.file_key].env for s in module.SETTINGS if s.file_key}
    return names - {"NEST_CONFIG_FILE", "NEST_PLATFORMS_ENV_FILE"}


def _secret_name(module, name: str) -> bool:
    """Whether `name` holds a secret, which the validation sees only as a placeholder."""
    entry = module.BY_ENV.get(name)
    return (
        (entry is not None and entry.secret)
        or (name in module.SECRET_SETTINGS and name != "NEST_DATABASE_URL")
        or name.endswith(("_PASSWORD", "_SECRET", "_AUTHKEY"))
    )


def merge_file_values(values: dict[str, str], resolution, names: Sequence[str]) -> None:
    """Adds the file's values for `names` that `values` leaves unset. A file Platform's
    login nodes, account and work directory join `NEST_PLATFORMS_ENV`, except one
    that variable already sets (the Controller refuses both; `config_check_problems`
    reports it)."""
    existing = values.get("NEST_PLATFORMS_ENV", "").replace("\\n", "\n").splitlines()
    lines = []
    for name in resolution.from_file:
        value = resolution.environ[name].strip()
        if name in names and value and not values.get(name, "").strip():
            values[name] = value
        elif PLATFORM_KEY.fullmatch(name) and value:
            taken = re.compile(rf"\s*(export\s+)?{name}\s*=")
            if not any(taken.match(line) for line in existing):
                lines.append(f"{name}={value}")
    if lines:
        values["NEST_PLATFORMS_ENV"] = "\n".join(
            filter(None, [values.get("NEST_PLATFORMS_ENV", ""), *lines])
        )


def default_config_mounted(container: dict) -> bool:
    """Whether a mount covers the Controller's default configuration file path, whose
    content this tool does not read."""
    module = _nest_module("config_file")
    path = module.DEFAULT_CONFIG_FILE if module else "/etc/nest/nest.toml"
    for mount in container.get("Mounts") or []:
        target = str(mount.get("Destination") or "").rstrip("/")
        if path == target or path.startswith(target + "/"):
            return True
    return False


def peer_hpc_settings(container: dict) -> dict[str, str] | None:
    """A running deployment's HPC settings with its inline `NEST_CONFIG_TOML` resolved by
    the same loader. `None` when they cannot be known: it names a configuration file
    (a path in its own container), Nest cannot be imported here, or its TOML is invalid."""
    env = container_env(container, (*HPC_SETTINGS, *CONFIG_SOURCE_SETTINGS))
    if env.get("NEST_CONFIG_FILE", "").strip() or default_config_mounted(container):
        return None
    if env.get("NEST_CONFIG_TOML", "").strip():
        module = _nest_module("config_file")
        if module is None:
            return None
        try:
            resolution = module.resolve(dict(env))
        except module.ConfigError:
            return None
        merge_file_values(env, resolution, HPC_SETTINGS)
    return {k: v for k, v in env.items() if k in HPC_SETTINGS}


def setting_name(name: str) -> str:
    """`name` with the configuration file key that holds it, for a message that says
    what is missing: `NEST_DATABASE_URL (nest.toml key database.url)`."""
    module = _nest_module("config_file")
    if name == "NEST_PLATFORMS_ENV":
        return f"{name} (nest.toml [[platforms]])"
    entry = module.BY_ENV.get(name) if module else None
    return f"{name} (nest.toml key {entry.key})" if entry else name


IPV4_MAPPED_NETWORK = ipaddress.IPv6Network("::ffff:0:0/96")


def _cidrs(value: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """The networks of a comma-separated setting. Like the Controller, refuses an
    IPv4 range written in IPv4-mapped IPv6 form, so every IPv4 range is checked as
    IPv4 (#109)."""
    networks = []
    for part in value.split(","):
        if not part.strip():
            continue
        network = ipaddress.ip_network(part.strip(), strict=False)
        if isinstance(network, ipaddress.IPv6Network) and network.subnet_of(IPV4_MAPPED_NETWORK):
            raise ValueError(
                f"{part.strip()} is an IPv4-mapped IPv6 network, which the Controller refuses; "
                "write the IPv4 network"
            )
        networks.append(network)
    return networks


def _ipv4(networks: list) -> list[ipaddress.IPv4Network]:
    return [n for n in networks if isinstance(n, ipaddress.IPv4Network)]


def _subnets(network: dict) -> list[ipaddress.IPv4Network]:
    """The IPv4 subnets of a Docker network (grpc-origin and the checks are IPv4)."""
    found = []
    for config in (network.get("IPAM") or {}).get("Config") or []:
        subnet = config.get("Subnet")
        if subnet:
            try:
                found.append(ipaddress.ip_network(subnet, strict=False))
            except ValueError:
                continue
    return _ipv4(found)


def _bridge_name(network: dict) -> str:
    options = network.get("Options") or {}
    return options.get("com.docker.network.bridge.name") or "br-" + network.get("Id", "")[:12]


def _ip_range(values: dict[str, str]) -> ipaddress.IPv4Network | None:
    """`NEST_GRPC_ORIGIN_IP_RANGE`, or None when unset; ValueError when it is not
    a network."""
    text = values.get("NEST_GRPC_ORIGIN_IP_RANGE", "")
    return ipaddress.IPv4Network(text, strict=True) if text else None


def suggested_ip_range(subnet, gateway) -> ipaddress.IPv4Network | None:
    """The half of the origin subnet without the gateway's address (#494): the largest
    range that reserves it. At least a /30, so the bridge and the Controller fit even
    beside the subnet's network or broadcast address. None when the subnet or the
    gateway's address has to be fixed first."""
    if not 16 <= subnet.prefixlen <= 29 or gateway not in subnet:
        return None
    if gateway in (subnet.network_address, subnet.broadcast_address):
        return None
    return next(half for half in subnet.subnets(prefixlen_diff=1) if gateway not in half)


def range_advice(subnet, gateway) -> str:
    suggested = suggested_ip_range(subnet, gateway)
    if suggested is None:
        return "fix NEST_GRPC_ORIGIN_SUBNET and NEST_GRPC_GATEWAY_ADDRESS first"
    return f"for {subnet} and {gateway}, NEST_GRPC_ORIGIN_IP_RANGE={suggested} works"


def _same_ipam(network: dict, subnet, ip_range) -> bool:
    """Whether an existing network was created with this subnet and allocation range."""
    for config in (network.get("IPAM") or {}).get("Config") or []:
        if config.get("Subnet") == str(subnet):
            return (config.get("IPRange") or "") == (str(ip_range) if ip_range else "")
    return False


def _holders(network: dict, address, skip: set[str]) -> list[str]:
    """Names of the running containers, other than `skip` (IDs), that have `address`
    on `network`."""
    return sorted(
        found.get("Name") or container_id[:12]
        for container_id, found in (network.get("Containers") or {}).items()
        if container_id not in skip
        and (found.get("IPv4Address") or "").partition("/")[0] == str(address)
    )


def gateway_held(address, network_name: str, holders: list[str]) -> Check:
    return Check(
        "origin_gateway_free",
        "FAIL",
        f"{address}, the gateway's address on {network_name}, is held by {', '.join(holders)}, "
        "so the gateway cannot start; set NEST_GRPC_ORIGIN_IP_RANGE to a range without it "
        "(docs/source/deployment-recovery.md)",
    )


def check_origin(
    values: dict[str, str], project: str, networks: list[dict], routes: list[dict] | None
) -> list[Check]:
    checks: list[Check] = []
    subnet_text = values.get("NEST_GRPC_ORIGIN_SUBNET", DEFAULT_ORIGIN_SUBNET)
    gateway_text = values.get("NEST_GRPC_GATEWAY_ADDRESS", DEFAULT_GATEWAY_ADDRESS)
    try:
        subnet = ipaddress.IPv4Network(subnet_text, strict=True)
    except ValueError as error:
        return [Check("origin_subnet", "FAIL", f"NEST_GRPC_ORIGIN_SUBNET={subnet_text}: {error}")]
    if not 16 <= subnet.prefixlen <= 29:
        checks.append(
            Check("origin_subnet", "FAIL", f"{subnet} must be a /16 to /29 (it needs a few hosts)")
        )
    else:
        checks.append(Check("origin_subnet", "PASS", f"{subnet}"))
    try:
        gateway = ipaddress.IPv4Address(gateway_text)
    except ValueError as error:
        checks.append(Check("gateway_address", "FAIL", f"NEST_GRPC_GATEWAY_ADDRESS: {error}"))
        gateway = None
    if gateway is not None:
        hosts = list(subnet.hosts()) if subnet.prefixlen <= 30 else []
        if gateway not in subnet:
            checks.append(Check("gateway_address", "FAIL", f"{gateway} is not in {subnet}"))
        elif gateway in (subnet.network_address, subnet.broadcast_address):
            checks.append(
                Check(
                    "gateway_address",
                    "FAIL",
                    f"{gateway} is {subnet}'s network or broadcast address",
                )
            )
        elif hosts and gateway == hosts[0]:
            checks.append(
                Check(
                    "gateway_address",
                    "FAIL",
                    f"{gateway} is the bridge's own gateway address in {subnet}; use the second host",
                )
            )
        else:
            checks.append(Check("gateway_address", "PASS", f"{gateway} in {subnet}"))

    try:
        ip_range = _ip_range(values)
    except ValueError as error:
        ip_range = None
        checks.append(Check("origin_ip_range", "FAIL", f"NEST_GRPC_ORIGIN_IP_RANGE: {error}"))
    else:
        if ip_range is not None:
            if ip_range.subnet_of(subnet) and ip_range.prefixlen <= 30:
                checks.append(Check("origin_ip_range", "PASS", f"{ip_range} in {subnet}"))
            else:
                checks.append(
                    Check(
                        "origin_ip_range",
                        "FAIL",
                        f"NEST_GRPC_ORIGIN_IP_RANGE={ip_range} must be a /30 or larger "
                        f"range inside {subnet}",
                    )
                )

    own_name = f"{project}_grpc-origin"
    own_bridges = set()
    collisions = []
    for network in networks:
        name = network.get("Name", "?")
        for existing in _subnets(network):
            if not existing.overlaps(subnet):
                continue
            if name == own_name:
                own_bridges.add(_bridge_name(network))
                if existing == subnet and _same_ipam(network, subnet, ip_range):
                    checks.append(
                        Check("origin_network", "PASS", f"{name} already exists with {subnet}")
                    )
                elif existing == subnet:
                    checks.append(
                        Check(
                            "origin_network",
                            "WARN",
                            f"{name} exists with another allocation range than "
                            f"{ip_range or 'none'}; {ORIGIN_RECREATED}",
                        )
                    )
                else:
                    checks.append(
                        Check(
                            "origin_network",
                            "WARN",
                            f"{name} exists with {existing}; {subnet} is configured; {ORIGIN_RECREATED}",
                        )
                    )
            elif name.endswith("_grpc-origin"):
                collisions.append(
                    f"{name} ({existing}), the origin network of deployment "
                    f"{name[: -len('_grpc-origin')]}; every deployment needs its own subnet"
                )
            else:
                collisions.append(f"{name} ({existing})")
    if collisions:
        checks.append(
            Check(
                "origin_subnet_free",
                "FAIL",
                f"{subnet} overlaps Docker network {', '.join(collisions)}; choose another NEST_GRPC_ORIGIN_SUBNET (and NEST_GRPC_GATEWAY_ADDRESS) that no network or route uses",
            )
        )
    else:
        checks.append(
            Check("origin_subnet_free", "PASS", f"no other Docker network overlaps {subnet}")
        )

    if routes is None:
        checks.append(
            Check(
                "origin_routes",
                "SKIP",
                "`ip -json route` unavailable; check `ip route show table all` by hand",
            )
        )
    else:
        overlapping = []
        for route in routes:
            dst = route.get("dst", "")
            if dst in ("", "default") or route.get("dev") in own_bridges:
                continue
            try:
                destination = ipaddress.ip_network(dst, strict=False)
            except ValueError:
                continue
            if (
                destination.version == 4
                and destination.prefixlen > 0
                and destination.overlaps(subnet)
            ):
                overlapping.append(f"{destination} dev {route.get('dev', '?')}")
        if overlapping:
            checks.append(
                Check(
                    "origin_routes",
                    "FAIL",
                    f"{subnet} overlaps host route {', '.join(overlapping)}",
                )
            )
        else:
            checks.append(Check("origin_routes", "PASS", f"no host route overlaps {subnet}"))
    return checks


def check_gateway(
    values: dict[str, str],
    project: str,
    networks: list[dict],
    docker: Docker,
    traefik_container: str,
) -> list[Check]:
    checks: list[Check] = []
    gateway_text = values.get("NEST_GRPC_GATEWAY_ADDRESS", DEFAULT_GATEWAY_ADDRESS)
    subnet_text = values.get("NEST_GRPC_ORIGIN_SUBNET", DEFAULT_ORIGIN_SUBNET)
    try:
        gateway = ipaddress.IPv4Network(f"{gateway_text}/32")
        subnet = ipaddress.IPv4Network(subnet_text)
    except ValueError:
        return [
            Check("gateway_settings", "FAIL", "fix the origin subnet and gateway address first")
        ]

    try:
        ip_range = _ip_range(values)
    except ValueError:
        ip_range = None
        checks.append(
            Check(
                "gateway_reserved",
                "FAIL",
                "NEST_GRPC_ORIGIN_IP_RANGE is not an IPv4 network; "
                f"{range_advice(subnet, gateway.network_address)}",
            )
        )
    else:
        address = gateway.network_address
        if ip_range is not None and address not in ip_range:
            checks.append(
                Check("gateway_reserved", "PASS", f"{address} is outside {ip_range}, so reserved")
            )
        else:
            checks.append(
                Check(
                    "gateway_reserved",
                    "FAIL",
                    f"NEST_GRPC_ORIGIN_IP_RANGE is {ip_range or 'unset'}, so Docker can give "
                    f"{address} to the Controller, which starts before the gateway; "
                    f"{range_advice(subnet, address)} (docs/source/deployment-recovery.md)",
                )
            )
    # Only while the deploy keeps the network: a recreated one hands out afresh.
    origin_name = f"{project}_grpc-origin"
    listed = next((n for n in networks if n.get("Name") == origin_name), None)
    if listed is not None and _same_ipam(listed, subnet, ip_range):
        own = {c["Id"] for c in docker.containers(project, "grpc-gateway")}
        holders = _holders(listed, gateway.network_address, own)
        if holders:
            checks.append(gateway_held(gateway.network_address, origin_name, holders))

    if values.get("NEST_PUBLIC_PILOT", "").lower() in ("1", "true", "yes", "on"):
        checks.append(Check("public_pilot", "PASS", "NEST_PUBLIC_PILOT is on"))
    else:
        checks.append(
            Check("public_pilot", "FAIL", "the public-grpc profile needs NEST_PUBLIC_PILOT=true")
        )

    try:
        trusted = _cidrs(values.get("NEST_GRPC_TRUSTED_PROXIES", ""))
    except ValueError as error:
        trusted = []
        checks.append(Check("trusted_proxies", "FAIL", f"NEST_GRPC_TRUSTED_PROXIES: {error}"))
    else:
        if trusted == [gateway]:
            checks.append(Check("trusted_proxies", "PASS", f"exactly {gateway}"))
        else:
            shown = ",".join(str(n) for n in trusted) or "unset"
            checks.append(
                Check(
                    "trusted_proxies",
                    "FAIL",
                    f"NEST_GRPC_TRUSTED_PROXIES is {shown}; it must be exactly {gateway}",
                )
            )

    tailnet = next((n for n in networks if n.get("Name") == f"{project}_tailnet"), None)
    tailnet_subnets = _subnets(tailnet) if tailnet else []
    try:
        peers = _cidrs(values.get("NEST_GRPC_ALLOWED_PEERS", ""))
    except ValueError as error:
        checks.append(Check("allowed_peers", "FAIL", f"NEST_GRPC_ALLOWED_PEERS: {error}"))
    else:
        problems = []
        peers4 = _ipv4(peers)
        if not any(gateway.subnet_of(p) for p in peers4):
            problems.append(f"does not admit the gateway {gateway}")
        for peer in peers4:
            if peer.overlaps(subnet) and not peer.subnet_of(subnet):
                problems.append(f"{peer} is wider than the origin subnet {subnet}")
        if tailnet is None:
            note = f"{project}_tailnet does not exist yet; rerun after the first deploy"
            checks.append(Check("allowed_peers_tailnet", "WARN", note))
        else:
            for tailnet_subnet in tailnet_subnets:
                if not any(tailnet_subnet.subnet_of(p) for p in peers4):
                    problems.append(
                        f"does not admit the Tailnet bridge {tailnet_subnet}, so Tailnet users would be refused"
                    )
        extra = [
            str(p)
            for p in peers4
            if not p.subnet_of(subnet) and not any(p.subnet_of(t) for t in tailnet_subnets)
        ] + [str(p) for p in peers if not isinstance(p, ipaddress.IPv4Network)]
        if problems:
            checks.append(
                Check("allowed_peers", "FAIL", "NEST_GRPC_ALLOWED_PEERS " + "; ".join(problems))
            )
        elif extra:
            checks.append(
                Check(
                    "allowed_peers",
                    "WARN",
                    f"also admits {', '.join(extra)}, outside the origin and Tailnet networks",
                )
            )
        else:
            checks.append(Check("allowed_peers", "PASS", ",".join(str(p) for p in peers)))

    edge_network = values.get("NEST_GRPC_EDGE_NETWORK", DEFAULT_EDGE_NETWORK)
    traefik, traefik_failure = docker.container(traefik_container)
    edge_text = values.get("NEST_GRPC_EDGE_PROXY", "")
    if traefik is None:
        if traefik_failure:
            detail = f"could not inspect {traefik_container}; {traefik_failure}; pass --traefik-container"
        else:
            detail = f"no container {traefik_container}; pass --traefik-container"
        checks.append(Check("edge_proxy", "FAIL", detail))
    else:
        attached = ((traefik.get("NetworkSettings") or {}).get("Networks") or {}).get(
            edge_network
        ) or {}
        actual = attached.get("IPAddress", "")
        if not actual:
            checks.append(
                Check("edge_proxy", "FAIL", f"{traefik_container} is not on {edge_network}")
            )
        elif not edge_text:
            checks.append(
                follow_edge_check(
                    values, traefik, traefik_container, actual, edge_network, networks, docker
                )
            )
        else:
            expected = ipaddress.ip_network(f"{actual}/32")
            try:
                configured = ipaddress.ip_network(edge_text, strict=True) if edge_text else None
            except ValueError as error:
                configured = None
                edge_text = f"invalid ({error})"
            if configured == expected:
                checks.append(
                    Check(
                        "edge_proxy", "PASS", f"{expected} is {traefik_container} on {edge_network}"
                    )
                )
            else:
                checks.append(
                    Check(
                        "edge_proxy",
                        "FAIL",
                        f"NEST_GRPC_EDGE_PROXY is {edge_text or 'unset'}; {traefik_container} is {expected} on {edge_network}",
                    )
                )
        image = (traefik.get("Config") or {}).get("Image", "")
        checks.append(traefik_file_check(image))
    return checks


def edge_name_holders(
    containers: list[dict], edge_network: str, name: str, skip: str = ""
) -> list[dict]:
    """The containers on `edge_network` that Docker DNS answers `name` with there:
    by container name or by a DNS name or alias on that network."""
    holders = []
    for found in containers:
        if skip and found.get("Id") == skip:
            continue
        attachment = _attachments(found).get(edge_network)
        if attachment is None:
            continue
        if (found.get("Name") or "").lstrip("/") == name or name in _dns_names(attachment):
            holders.append(found)
    return holders


def follow_edge_check(
    values: dict[str, str],
    traefik: dict,
    traefik_container: str,
    actual: str,
    edge_network: str,
    networks: list[dict],
    docker: Docker,
) -> Check:
    """NEST_GRPC_EDGE_PROXY unset: the gateway resolves NEST_GRPC_EDGE_PROXY_NAME, so
    that name must answer with Traefik on the edge network and nothing else."""
    name = values.get("NEST_GRPC_EDGE_PROXY_NAME") or DEFAULT_EDGE_PROXY_NAME
    if not EDGE_PROXY_NAME_PATTERN.fullmatch(name) or len(name) > 253:
        return Check("edge_proxy", "FAIL", f"NEST_GRPC_EDGE_PROXY_NAME {name!r} is not a DNS name")
    attachment = _attachments(traefik).get(edge_network) or {}
    own_names = {traefik_container, (traefik.get("Name") or "").lstrip("/")}
    names_traefik = name in own_names or name in _dns_names(attachment)
    network = next((n for n in networks if n.get("Name") == edge_network), None)
    attached, problems = network_attachments(docker, network)
    others = [
        (c.get("Name") or "?").lstrip("/")
        for c in edge_name_holders(attached, edge_network, name, traefik.get("Id") or "")
        if (c.get("Name") or "").lstrip("/") != traefik_container
    ]
    if not names_traefik:
        return Check(
            "edge_proxy",
            "FAIL",
            f"NEST_GRPC_EDGE_PROXY is unset and NEST_GRPC_EDGE_PROXY_NAME {name} does not "
            f"name {traefik_container} on {edge_network}; the gateway would not start",
        )
    if others:
        return Check(
            "edge_proxy",
            "FAIL",
            f"NEST_GRPC_EDGE_PROXY_NAME {name} also names {', '.join(sorted(others))} on "
            f"{edge_network}; the gateway refuses an ambiguous edge proxy",
        )
    if problems:
        return Check("edge_proxy", "FAIL", unchecked_detail(edge_network, problems))
    ipv6 = attachment.get("GlobalIPv6Address") or ""
    if ipv6:
        # The gateway resolves every address of the name and refuses more than one.
        return Check(
            "edge_proxy",
            "FAIL",
            f"NEST_GRPC_EDGE_PROXY is unset but {traefik_container} has two addresses on "
            f"{edge_network} ({actual} and {ipv6}), so {name} is ambiguous and the gateway "
            f"would not start; pin NEST_GRPC_EDGE_PROXY={actual}/32",
        )
    return Check(
        "edge_proxy",
        "PASS",
        f"NEST_GRPC_EDGE_PROXY unset: the gateway follows {name}, now {actual}/32 "
        f"({traefik_container} on {edge_network})",
    )


def traefik_file_check(image: str) -> Check:
    """Which passthrough file suits the Traefik image tag (see deploy/public-grpc/traefik)."""
    tag = image.rsplit(":", 1)[-1] if ":" in image.rsplit("/", 1)[-1] else ""
    parts = tag.lstrip("v").split(".")
    try:
        major, minor = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return Check(
            "traefik_version",
            "WARN",
            f"cannot tell the Traefik version from {image!r}; run `docker exec <traefik> traefik version` and pick the file as in docs/source/public-grpc-gateway.md (Route it)",
        )
    if (major, minor) >= (3, 5):
        chosen = "nest-grpc.servers-transport.yml"
    elif (major, minor) >= (2, 0):
        chosen = "nest-grpc.yml"
    else:
        return Check(
            "traefik_version", "FAIL", f"Traefik {tag} predates TCP PROXY protocol support"
        )
    return Check(
        "traefik_version", "PASS", f"Traefik {tag}: use deploy/public-grpc/traefik/{chosen}"
    )


# --- Several deployments on one host (#118) -----------------------------------------


def _project(container: dict) -> str:
    return ((container.get("Config") or {}).get("Labels") or {}).get(
        "com.docker.compose.project", ""
    )


def _running(container: dict) -> bool:
    return (container.get("State") or {}).get("Status") == "running"


def _edge_alias_of(container: dict, edge_network: str | None) -> str:
    """The edge alias a gateway container uses: its `NEST_GRPC_EDGE_ALIAS`, or for a
    gateway from before that setting, the alias it has on the edge network, or the
    one compose.dokploy.yaml always gave it."""
    alias = container_env(container, ("NEST_GRPC_EDGE_ALIAS",)).get("NEST_GRPC_EDGE_ALIAS", "")
    if alias:
        return alias
    for name, attachment in _attachments(container).items():
        if edge_network is None or name == edge_network:
            for candidate in attachment.get("Aliases") or []:
                # Docker also lists the service name and the short container ID.
                if candidate not in SERVICE_NAMES and not container.get("Id", "").startswith(
                    candidate
                ):
                    return candidate
    return DEFAULT_EDGE_ALIAS


def edge_alias_problem(alias: str) -> str | None:
    """Why `alias` cannot name one gateway on a shared edge network, or None."""
    if not EDGE_ALIAS_PATTERN.fullmatch(alias):
        return f"NEST_GRPC_EDGE_ALIAS {alias!r} must be a lower-case DNS label"
    if alias in SERVICE_NAMES:
        return (
            f"NEST_GRPC_EDGE_ALIAS {alias!r} is a Compose service name, which resolves to "
            "every deployment's container on the edge network"
        )
    return None


def _platform_targets(text: str) -> list[tuple[str, frozenset, str, str]]:
    """(platform, login hosts, account, workdir) of each HPC Platform in the lines of a
    platforms.env value (real or `\\n`-escaped newlines)."""
    fields: dict[str, dict[str, str]] = {}
    for line in text.replace("\\n", "\n").splitlines():
        key, _, value = line.strip().partition("=")
        match = re.fullmatch(r"NEST_PLATFORM_([A-Z0-9_]+?)_(LOGIN_NODES|ACCOUNT|WORKDIR)", key)
        if match:
            fields.setdefault(match.group(1), {})[match.group(2)] = value.strip().strip("'\"")
    targets = []
    for platform, item in sorted(fields.items()):
        hosts = frozenset(
            h.strip().lower() for h in item.get("LOGIN_NODES", "").split(",") if h.strip()
        )
        targets.append((platform, hosts, item.get("ACCOUNT", ""), item.get("WORKDIR", "")))
    return targets


PLATFORM_KEY = re.compile(r"NEST_PLATFORM_[A-Z0-9_]+?_(LOGIN_NODES|ACCOUNT|WORKDIR)")


def platform_lines(container: dict) -> str:
    """The `NEST_PLATFORM_<ID>_LOGIN_NODES/ACCOUNT/WORKDIR` variables in a container's
    environment, as platforms.env lines. Compose's `env_file` (`./platforms.env`, or
    `NEST_PLATFORMS_ENV_FILE`) puts a file's Platforms there as plain variables."""
    lines = []
    for item in (container.get("Config") or {}).get("Env") or []:
        key, _, value = item.partition("=")
        if PLATFORM_KEY.fullmatch(key):
            lines.append(f"{key}={value}")
    return "\n".join(lines)


def platforms_file_lines(env_file: str | None, values: dict[str, str]) -> str | None:
    """This deployment's platforms file, which Compose loads with `env_file`: the
    matching lines only, never printed. `None` when there is none to read (the file
    is optional), and `""` when it names none."""
    import os

    if not env_file:
        return None
    name = values.get("NEST_PLATFORMS_ENV_FILE") or "./platforms.env"
    path = name if os.path.isabs(name) else os.path.join(os.path.dirname(env_file) or ".", name)
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return None
    lines = []
    for raw in text.splitlines():
        key, _, value = raw.strip().removeprefix("export ").partition("=")
        if PLATFORM_KEY.fullmatch(key.strip()):
            lines.append(f"{key.strip()}={value.strip()}")
    return "\n".join(lines)


def hpc_targets(values: dict[str, str]) -> list[tuple[str, frozenset, str, str]]:
    """Every HPC target a Controller's settings name: the legacy single cluster and
    each Platform in `NEST_PLATFORMS_ENV` (inline, or the lines of a platforms file
    joined into it by the caller)."""
    targets = []
    host_text = values.get("NEST_SLURM_LOGIN_NODES") or values.get("NEST_SLURM_HOST", "")
    if values.get("NEST_SLURM_WORKDIR") or values.get("NEST_SLURM_ACCOUNT"):
        hosts = frozenset(h.strip().lower() for h in host_text.split(",") if h.strip())
        targets.append(
            (
                "NEST_SLURM",
                hosts,
                values.get("NEST_SLURM_ACCOUNT", ""),
                values.get("NEST_SLURM_WORKDIR", ""),
            )
        )
    targets += _platform_targets(values.get("NEST_PLATFORMS_ENV", ""))
    return targets


def _overlapping_paths(a: str, b: str) -> bool:
    """Whether two workdirs are the same directory or one lies inside the other, by
    normalized path text: `/w/nest` overlaps `/w/nest/`, `/w//nest`, `/w/./nest` and
    `/w/nest/release`. A symbolic link cannot be seen from the text."""
    import posixpath

    a, b = posixpath.normpath(a), posixpath.normpath(b)
    if a == b:
        return True
    return a.startswith(b.rstrip("/") + "/") or b.startswith(a.rstrip("/") + "/")


CONTAINER_ID_PATTERN = re.compile(r"[0-9a-f]{64}")


def swarm_lb_endpoint(network: dict, key: object, entry: object) -> bool:
    """Whether a `.Containers` record of `network` is the virtual load-balancer endpoint
    Docker gives every Swarm-scoped overlay network: its sandbox is `lb-<network name>`
    and its endpoint `<network name>-endpoint` (moby libnetwork). It is no container, so
    `docker container inspect` rejects it. Only that exact pair on an overlay, swarm
    network matches; any other `lb-*` record does not (#120)."""
    name = network.get("Name")
    return (
        network.get("Driver") == "overlay"
        and network.get("Scope") == "swarm"
        and isinstance(name, str)
        and bool(name)
        and key == f"lb-{name}"
        and isinstance(entry, dict)
        and entry.get("Name") == f"{name}-endpoint"
    )


def _endpoint_ids(network: dict) -> tuple[list[str], list[str]]:
    """Splits a network's `.Containers` into container IDs to inspect and problems.
    `ep-*` records (an endpoint without a local container) and the Swarm load-balancer
    endpoint have no container; any other record that is not a full container ID is
    reported, never skipped."""
    records = network.get("Containers")
    if records is None:
        return [], []
    if not isinstance(records, dict):
        return [], [f"the Containers list of {network.get('Name', '?')} is malformed"]
    ids, problems = [], []
    for key, entry in records.items():
        if isinstance(key, str) and key.startswith("ep-"):
            continue
        if swarm_lb_endpoint(network, key, entry):
            continue
        if isinstance(key, str) and CONTAINER_ID_PATTERN.fullmatch(key):
            ids.append(key)
            continue
        label = entry.get("Name") if isinstance(entry, dict) else None
        problems.append(
            f"unrecognized endpoint {str(key)[:80]!r}"
            + (f" ({str(label)[:80]})" if label else "")
            + " is neither a container nor the network's Swarm load-balancer endpoint"
        )
    return ids, problems


def network_attachments(docker: Docker, network: dict | None) -> tuple[list[dict], list[str]]:
    """The inspected containers attached to `network`, and what could not be checked.
    Read-only. If inspecting the containers fails (one left or was replaced while this
    ran), the network is read once more and each container inspected alone: one that
    has left the network is dropped, and anything still unresolved is returned as a
    problem, so the caller fails instead of passing on a partial list (#120)."""
    if network is None:
        return [], []
    ids, problems = _endpoint_ids(network)
    try:
        found = docker.inspect(ids)
    except DockerError as error:
        if not error.object_missing:
            return [], [*problems, f"could not inspect containers: {error}"]
    else:
        return found, problems
    reference = network.get("Id") or network.get("Name") or ""
    fresh, fresh_failure = docker.network(reference) if reference else (None, None)
    if fresh is None:
        detail = f"could not read network {network.get('Name', '?')} again"
        if fresh_failure:
            detail += f"; {fresh_failure}"
        return [], [*problems, detail]
    ids, problems = _endpoint_ids(fresh)
    containers = []
    for container_id in ids:
        found, found_failure = docker.container(container_id)
        if found is None:
            if found_failure:
                detail = (
                    f"could not inspect container {container_id[:12]} attached to the network; "
                    f"{found_failure}"
                )
            else:
                detail = f"container {container_id[:12]} is attached but cannot be inspected"
            problems.append(detail)
        else:
            containers.append(found)
    return containers, problems


def unchecked_detail(network_name: str, problems: list[str]) -> str:
    return (
        f"could not check every attachment of {network_name}: {'; '.join(problems)}. Rerun; "
        f"if it persists, compare `docker network inspect {network_name} --format "
        "'{{json .Containers}}'` with `docker ps -a --no-trunc` (docs/source/multi-environment.md)"
    )


def database_host_check(
    values: dict[str, str], project: str, docker: Docker, networks: list[dict], edge_network: str
) -> Check:
    """The Controller joins the shared edge network too (Dokploy attaches it for the
    Web Domain), so a short database host name such as `postgres` must not name any
    other project's container there: the Controller could reach another deployment's
    database. Only the host name is printed, never the URL."""
    import urllib.parse

    url = values.get("NEST_DATABASE_URL", "")
    if not url:
        return Check("database_host", "SKIP", f"{setting_name('NEST_DATABASE_URL')} is unset")
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return Check("database_host", "FAIL", "NEST_DATABASE_URL does not parse (not printed)")
    if not host or "." in host or ":" in host:
        return Check(
            "database_host", "PASS", "NEST_DATABASE_URL names a host outside this host's Docker DNS"
        )
    edge = next((n for n in networks if n.get("Name") == edge_network), None)
    attached, problems = network_attachments(docker, edge)
    holders = [
        f"{c.get('Name', '?').lstrip('/')} ({_project(c) or 'no project'})"
        for c in attached
        if _project(c) != project and host in _dns_names(_attachments(c).get(edge_network) or {})
    ]
    if holders:
        return Check(
            "database_host",
            "FAIL",
            f"the database host {host} also names {', '.join(sorted(holders))} on "
            f"{edge_network}, which the Controller joins; that container could answer for this "
            "deployment's database. Take it off the edge network or rename it"
            + (f". Also {unchecked_detail(edge_network, problems)}" if problems else ""),
        )
    if problems:
        return Check("database_host", "FAIL", unchecked_detail(edge_network, problems))
    return Check(
        "database_host", "PASS", f"{host} names no other project's container on {edge_network}"
    )


TRUE_WORDS = ("1", "true", "yes", "on")
FALSE_WORDS = ("0", "false", "no", "off")
DATABASE_SSLMODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")


def database_tls_client_problems(values: dict[str, str], parts, query: dict) -> list[str]:
    """What `NEST_DATABASE_TLS_REQUIRED=true` would refuse, computed as the Controller's
    own loader does (src/nest/config.py): the effective sslmode, where the CA comes
    from, settings given twice, the host, and gssencmode. Query values are never
    printed, except an sslmode that is one of libpq's known names."""
    import urllib.parse

    problems = []
    env_mode = values.get("NEST_DATABASE_SSLMODE", "")
    url_mode = (query.get("sslmode") or [""])[-1]
    ca_env = [
        n
        for n in ("NEST_DATABASE_SSLROOTCERT", "NEST_DATABASE_SSLROOTCERT_DATA")
        if values.get(n, "").strip()
    ]
    ca_url = bool(query.get("sslrootcert"))
    if env_mode and url_mode:
        problems.append("sslmode is set in both NEST_DATABASE_URL and NEST_DATABASE_SSLMODE")
    given = {
        key: [
            n
            for n in (f"NEST_DATABASE_{key}_DATA", f"NEST_DATABASE_{key}")
            if values.get(n, "").strip()
        ]
        for key in ("SSLCERT", "SSLKEY")
    }
    for key, names in given.items():
        if len(names) == 2:
            problems.append(f"both {names[0]} and {names[1]} are set")
        if names and query.get(key.lower()):
            problems.append(f"{key.lower()} is set in both NEST_DATABASE_URL and {names[0]}")
    if bool(given["SSLCERT"]) != bool(given["SSLKEY"]):
        problems.append("set both NEST_DATABASE_SSLCERT and NEST_DATABASE_SSLKEY, or neither")
    passwords = [
        n
        for n in ("NEST_DATABASE_PASSWORD", "NEST_DATABASE_PASSWORD_FILE")
        if values.get(n, "").strip()
    ]
    if len(passwords) == 2:
        problems.append("both NEST_DATABASE_PASSWORD and NEST_DATABASE_PASSWORD_FILE are set")
    if passwords and (parts.password or query.get("password")):
        problems.append("the password is set in both NEST_DATABASE_URL and " + passwords[0])
    if len(ca_env) == 2:
        problems.append("both NEST_DATABASE_SSLROOTCERT and NEST_DATABASE_SSLROOTCERT_DATA are set")
    if ca_env and ca_url:
        problems.append("the CA is set in both NEST_DATABASE_URL and " + ca_env[0])
    # Only a CA from Nest's own settings selects verify-full; a URL CA does not.
    effective = env_mode or url_mode or ("verify-full" if ca_env else "")
    if effective != "verify-full":
        shown = (
            effective
            if effective in DATABASE_SSLMODES
            else "the libpq default (prefer)"
            if not effective
            else "an invalid value (not shown)"
        )
        problems.append(f"the effective sslmode is {shown}, not verify-full")
    if not (ca_env or ca_url):
        problems.append("no CA: set NEST_DATABASE_SSLROOTCERT_DATA")
    hosts = [urllib.parse.unquote(parts.hostname)] if parts.hostname else []
    hosts += [h for value in query.get("host", []) for h in value.split(",")]
    if not hosts or any(not h or h.startswith(("/", "@")) for h in hosts):
        problems.append("NEST_DATABASE_URL must name a TCP host, not a Unix socket")
    if any(value != "disable" for value in query.get("gssencmode", [])):
        problems.append("gssencmode in NEST_DATABASE_URL must be disable (or unset)")
    return problems


DATABASE_LOADER_SETTINGS = (
    "NEST_DATABASE_URL",
    "NEST_DATABASE_TLS_REQUIRED",
    "NEST_DATABASE_SSLMODE",
    "NEST_DATABASE_PASSWORD",
    "NEST_DATABASE_PASSWORD_FILE",
    "NEST_DATABASE_SSLROOTCERT",
    "NEST_DATABASE_SSLROOTCERT_DATA",
    "NEST_DATABASE_SSLCERT",
    "NEST_DATABASE_SSLCERT_DATA",
    "NEST_DATABASE_SSLKEY",
    "NEST_DATABASE_SSLKEY_DATA",
)
# (inline setting, file setting, placeholder content of the same kind)
DATABASE_FILE_SOURCES = (
    ("NEST_DATABASE_PASSWORD", "NEST_DATABASE_PASSWORD_FILE", "placeholder"),
    ("NEST_DATABASE_SSLROOTCERT_DATA", "NEST_DATABASE_SSLROOTCERT", "-----BEGIN CERTIFICATE-----"),
    ("NEST_DATABASE_SSLCERT_DATA", "NEST_DATABASE_SSLCERT", "-----BEGIN CERTIFICATE-----"),
    ("NEST_DATABASE_SSLKEY_DATA", "NEST_DATABASE_SSLKEY", "-----BEGIN " + "PRIVATE KEY-----"),
)
DATABASE_FILES_NOT_CHECKED = (
    "the CA, client certificate, key and password files are paths inside the Controller "
    "container: only that they are set was checked, not that they exist or are valid"
)


def _nest_config():
    """`nest.config` of this checkout, else an installed Nest, else `None`."""
    return _nest_module("config")


def _nest_module(name: str):
    """`nest.<name>` of this checkout, else an installed Nest, else `None`."""
    import os

    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "src")
    paths = [src] if os.path.isdir(os.path.join(src, "nest")) else []
    for extra in (paths, []):
        added = [p for p in extra if p not in sys.path]
        sys.path[:0] = added
        try:
            return importlib.import_module(f"nest.{name}")
        except (ImportError, SyntaxError):
            sys.modules.pop("nest", None)
        finally:
            for p in added:
                sys.path.remove(p)
    return None


def nest_database_problems(values: dict[str, str]) -> list[str] | None:
    """What the Controller's own loader, `nest.config.load_database_config`, refuses in
    these `NEST_DATABASE_*` settings; `None` when Nest cannot be imported here (this
    tool otherwise needs no Nest install), so the caller uses its own reading.

    Only the settings in DATABASE_LOADER_SETTINGS go in, blank ones as absent. A CA
    given as a file (CA, client certificate, key, password) is a path inside the
    Controller container, which this host cannot read, so a placeholder of the same
    kind stands in for it: the loader still sees that it is given, rejects a second
    source, an unpaired certificate or key and a password set twice, and applies its
    TLS rules, but no file is opened.
    The loader's own echo of an invalid setting value is cut off. A partial check of
    the Controller's configuration, not an exact validation of it."""
    config = _nest_config()
    if config is None:
        return None
    env = {k: values[k].strip() for k in DATABASE_LOADER_SETTINGS if values.get(k, "").strip()}
    for inline, file, placeholder in DATABASE_FILE_SOURCES:
        if file in env and inline not in env:
            env[inline] = placeholder
            del env[file]
    try:
        config.load_database_config(env)
    except config.ConfigError as error:
        return [re.sub(r", got .*$", " (value not shown)", p) for p in error.problems]
    return []


def database_url_empty_host(query_string: str) -> bool:
    """Whether the URL's query has an empty `host=`, which libpq reads as its default
    local socket (`nest.config` refuses it too). A Unix socket directory is fine."""
    import urllib.parse

    blank = urllib.parse.parse_qs(query_string, keep_blank_values=True).get("host", [])
    return any(not h.strip() for value in blank for h in value.split(","))


def database_tls_check(values: dict[str, str], profiles: set[str]) -> Check:
    """Whether this deployment's database connection is configured for verified TLS
    (#127, #432, docs/source/database-tls.md). Reads only whether each setting is set
    and the URL's host name; never prints a value, a certificate or a key. A hosted
    deployment without it is reported, not failed: the policy is the operator's.

    With the `local-db` profile the server's certificate comes from the deployment's
    internal CA, which the Controller and migrate trust without a setting, unless
    NEST_POSTGRES_TLS_CERT and NEST_POSTGRES_TLS_KEY override it; the clients then
    need the operator's CA. Half of either is a failure."""
    import urllib.parse

    values = {k: v for k, v in values.items() if v.strip()}  # blank is unset, as in Nest
    raw_required = values.get("NEST_DATABASE_TLS_REQUIRED", "").lower()
    if raw_required and raw_required not in TRUE_WORDS + FALSE_WORDS:
        return Check(
            "database_tls",
            "FAIL",
            "NEST_DATABASE_TLS_REQUIRED must be true or false (value not shown); the "
            "Controller refuses to start with it",
        )
    required = raw_required in TRUE_WORDS
    local_db = "local-db" in profiles
    # `none` is the Compose placeholder the server treats as unset.
    server = [
        n
        for n in ("NEST_POSTGRES_TLS_CERT", "NEST_POSTGRES_TLS_KEY")
        if values.get(n, "").strip() not in ("", "none")
    ]
    internal = local_db and not server
    client_ca = [
        n for n in ("NEST_DATABASE_SSLROOTCERT", "NEST_DATABASE_SSLROOTCERT_DATA") if n in values
    ]
    url = values.get("NEST_DATABASE_URL", "")
    if not url:
        return Check("database_tls", "SKIP", f"{setting_name('NEST_DATABASE_URL')} is unset")
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        query = urllib.parse.parse_qs(parts.query)
    except ValueError:
        return Check("database_tls", "FAIL", "NEST_DATABASE_URL does not parse (not printed)")
    if database_url_empty_host(parts.query):
        return Check(
            "database_tls",
            "FAIL",
            "NEST_DATABASE_URL has an empty host= in its query string (value not printed): "
            "libpq would use its default local socket instead of the database host",
        )
    alias = values.get("NEST_POSTGRES_TLS_HOSTNAME", "")
    if alias and not EDGE_ALIAS_PATTERN.fullmatch(alias):
        return Check(
            "database_tls",
            "FAIL",
            "NEST_POSTGRES_TLS_HOSTNAME must be one lowercase DNS label (letters, digits, "
            "hyphens), such as nest-postgres-main",
        )
    if local_db and len(server) == 1:
        missing = ({"NEST_POSTGRES_TLS_CERT", "NEST_POSTGRES_TLS_KEY"} - set(server)).pop()
        return Check(
            "database_tls",
            "FAIL",
            f"{missing} unset: the local-db server would not start; set both "
            "NEST_POSTGRES_TLS_CERT and NEST_POSTGRES_TLS_KEY (an operator override), or "
            "neither (the internal CA)",
        )
    if internal and (client_ca or query.get("sslrootcert")):
        given = client_ca[0] if client_ca else "the sslrootcert of NEST_DATABASE_URL"
        return Check(
            "database_tls",
            "FAIL",
            f"{given} is set but NEST_POSTGRES_TLS_CERT and NEST_POSTGRES_TLS_KEY are not: "
            "the local-db server presents its internal CA's certificate, which the clients "
            f"would verify against that CA instead and refuse; remove {given} (or set all "
            "three for an operator override). See docs/source/database-tls.md",
        )
    if not required:
        if server:
            return Check(
                "database_tls",
                "WARN",
                "the local-db server has TLS settings but NEST_DATABASE_TLS_REQUIRED is not "
                "true, so the Controller and migrate do not verify the server",
            )
        if "public-grpc" in profiles:
            return Check(
                "database_tls",
                "WARN",
                "hosted (public-grpc) deployment without NEST_DATABASE_TLS_REQUIRED=true: "
                + (
                    "the local-db internal CA gives verify-full by default, but nothing "
                    "requires it. "
                    if internal
                    else "the database connection may be unencrypted and unverified (libpq "
                    "sslmode=prefer). "
                )
                + "See docs/source/database-tls.md",
            )
        return Check(
            "database_tls", "SKIP", f"{setting_name('NEST_DATABASE_TLS_REQUIRED')} is not set"
        )
    # The internal CA is a file in the Controller container: it stands in as a CA.
    placeholder = "-----BEGIN CERTIFICATE-----"
    client = {**values, "NEST_DATABASE_SSLROOTCERT_DATA": placeholder} if internal else values
    loader_problems = nest_database_problems(client)
    if loader_problems is None:
        problems = database_tls_client_problems(client, parts, query)
    else:
        problems = loader_problems
    name = values.get("NEST_POSTGRES_TLS_HOSTNAME", "").lower()
    if internal:
        names = {"postgres", name} - {""}
        if host not in names:
            problems.append(
                f"NEST_DATABASE_URL names {host or 'no host'}, which the internal CA's "
                f"certificate does not give ({', '.join(sorted(names))})"
            )
    elif local_db:
        if not name:
            problems.append("NEST_POSTGRES_TLS_HOSTNAME is unset")
        elif name != host:
            problems.append(
                f"NEST_DATABASE_URL names {host or 'no host'}, not NEST_POSTGRES_TLS_HOSTNAME {name}"
            )
    if problems:
        return Check(
            "database_tls",
            "FAIL",
            "NEST_DATABASE_TLS_REQUIRED=true but "
            + ("the Controller's loader refuses it: " if loader_problems else "")
            + "; ".join(problems),
        )
    if local_db and not internal and host == "postgres":
        return Check(
            "database_tls",
            "WARN",
            "verified TLS to the generic name postgres; give each deployment its own "
            "NEST_POSTGRES_TLS_HOSTNAME (such as nest-postgres-main) and its own CA",
        )
    if internal:
        where = f"the local-db server {host}, with its internal CA"
    elif local_db:
        where = f"the local-db server {host}, with the operator's certificate and CA"
    else:
        where = f"the external database {host}"
    scope = (
        f"; {DATABASE_FILES_NOT_CHECKED}"
        if loader_problems is not None
        else "; Nest is not importable here, so the doctor's own reading was used, not the loader"
    )
    return Check("database_tls", "PASS", f"verify-full to {where}{scope}")


def stale_internal_ca_check(
    values: dict[str, str], profiles: set[str], project: str, docker: Docker
) -> Check | None:
    """#432: without `local-db`, a `postgres-tls-trust` volume left from an earlier
    local-db would still give the Controller and migrate its CA, which verifies no
    external database. Warned, not failed: the connection then fails closed."""
    if "local-db" in profiles or not values.get("NEST_DATABASE_URL", "").strip():
        return None
    volume = f"{project}_postgres-tls-trust"
    argv = ["docker", "volume", "inspect", volume]
    try:
        result = docker.run(argv)
    except DockerError as error:
        return Check("internal_ca_stale", "FAIL", f"could not inspect volume {volume}; {error}")
    answer, failure = inspect_answer(
        argv, result, parse_volume_inspect, kind="volume", names=(volume,)
    )
    if failure:
        return Check("internal_ca_stale", "FAIL", f"could not inspect volume {volume}; {failure}")
    if answer is None:
        return None
    return Check(
        "internal_ca_stale",
        "WARN",
        f"profile local-db is off but volume {volume} remains: with no CA set, the Controller "
        "and migrate would verify the database with the old internal CA and refuse it. Set "
        "the database's CA, or delete the postgres-tls* volumes "
        "(docs/source/database-tls.md, Leave local-db)",
    )


def service_execution_check(values: dict[str, str]) -> Check:
    """CI Executions by granted service principals (D10, docs/source/github-actions.md).
    Mirrors the start-up checks of the workload settings (`_workload` in
    `nest.config`): `NEST_SERVICE_EXECUTION=enabled` needs `NEST_WORKLOAD_OIDC_AUDIENCE`,
    and a set audience needs a well-formed value, a TTL of 60 to 3600 seconds,
    `NEST_DATABASE_URL`, `NEST_GOOGLE_CLIENT_ID` and session authentication. Any
    failure would stop the Controller, so it fails here. Never prints a value.

    It does not check what the Controller verifies only at run time: the database
    schema, the Execution Registry, Mode A access or any grant."""
    mode = values.get("NEST_SERVICE_EXECUTION", "").strip()
    audience = values.get("NEST_WORKLOAD_OIDC_AUDIENCE", "").strip()
    session_limit = values.get("NEST_SERVICE_SESSION_LIMIT_MAX", "").strip()
    problems = []
    if mode not in ("", "disabled", "enabled"):
        problems.append(f"NEST_SERVICE_EXECUTION must be enabled or disabled, got {mode!r}")
    if not audience:
        if mode == "enabled":
            problems.append(
                "NEST_SERVICE_EXECUTION=enabled needs NEST_WORKLOAD_OIDC_AUDIENCE (or set "
                "NEST_SERVICE_EXECUTION=disabled)"
            )
        if values.get("NEST_WORKLOAD_TOKEN_TTL", "").strip():
            problems.append("NEST_WORKLOAD_TOKEN_TTL needs NEST_WORKLOAD_OIDC_AUDIENCE")
        if session_limit:
            problems.append("NEST_SERVICE_SESSION_LIMIT_MAX needs NEST_WORKLOAD_OIDC_AUDIENCE")
    else:
        if session_limit and not (session_limit.isdecimal() and 1 <= int(session_limit) <= 100):
            problems.append("NEST_SERVICE_SESSION_LIMIT_MAX must be a whole number from 1 to 100")
        if not re.fullmatch(r"[\x21-\x7e]{1,255}", audience):
            problems.append(
                "NEST_WORKLOAD_OIDC_AUDIENCE must be 1 to 255 printable ASCII characters"
            )
        ttl_text = values.get("NEST_WORKLOAD_TOKEN_TTL", "").strip()
        if ttl_text:
            try:
                ttl = float(ttl_text)
            except ValueError:
                ttl = float("nan")
            if not 60 <= ttl <= 3600:
                problems.append("NEST_WORKLOAD_TOKEN_TTL must be between 60 and 3600 seconds")
        database = bool(values.get("NEST_DATABASE_URL", "").strip())
        if not database:
            problems.append("the workload exchange needs NEST_DATABASE_URL")
        if not values.get("NEST_GOOGLE_CLIENT_ID", "").strip():
            problems.append("the workload exchange needs NEST_GOOGLE_CLIENT_ID (the auth listener)")
        # The Controller's own default: session with a database, none without.
        auth = values.get("NEST_CONTROLLER_AUTH", "").strip() or ("session" if database else "none")
        if auth != "session":
            problems.append("the workload exchange needs NEST_CONTROLLER_AUTH=session")
    if problems:
        return Check(
            "service_execution",
            "FAIL",
            "; ".join(problems) + "; the Controller would refuse to start",
        )
    if mode != "enabled":
        exchange = "workload exchange settings valid" if audience else "exchange off"
        return Check(
            "service_execution",
            "SKIP",
            f"{setting_name('NEST_SERVICE_EXECUTION')} is not enabled; {exchange} "
            f"(exchange: {setting_name('NEST_WORKLOAD_OIDC_AUDIENCE')})",
        )
    return Check(
        "service_execution",
        "PASS",
        "enabled; the workload settings the Controller checks at start-up are valid. Not "
        "checked here: the schema, the Execution Registry, Mode A access and grants",
    )


def normalize_image(reference: str) -> str:
    """The canonical form of an image reference, so `nest-controller`,
    `nest-controller:latest` and `docker.io/library/nest-controller:latest` compare
    equal: an implicit `:latest` (only without a tag and a digest), and an implicit
    `docker.io/` (plus `library/` for a single-component name). A registry host is
    the first component when a `/` follows and it has a `.` or `:` or is `localhost`,
    so `registry:5000/app` keeps its port and `app:5000` is a tag."""
    name, at, digest = reference.strip().partition("@")
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = "docker.io", name
    if registry in ("index.docker.io", "registry-1.docker.io"):
        registry = "docker.io"
    last = path.rsplit("/", 1)[-1]
    tag = ""
    if ":" in last:
        path, _, tag = path.rpartition(":")
    if registry == "docker.io" and "/" not in path:
        path = "library/" + path
    if not tag and not at:
        tag = "latest"
    return f"{registry}/{path}" + (f":{tag}" if tag else "") + (f"@{digest}" if at else "")


def image_pinning_check(values: dict[str, str], allow_unpinned: bool = False) -> Check:
    """Every prebuilt image the deployment runs is pinned by digest (#467). A tag,
    even a commit tag, can be moved in the registry, and a tag the host already has
    (such as a former local build) is run without a pull, so either would change what
    runs without any change to the deployment; a digest cannot. An unset variable
    fails at the pull (the deploy file's default names an `.invalid` registry), and
    is reported here first. FAIL, unless `--allow-unpinned-images` (a development
    host that builds tags with compose.build.yaml) makes it a WARN.

    Every image the deploy file references is checked, whatever profiles are
    enabled (#469 review): Compose's own profile selection (`*`, unknown or future
    selectors) is not reimplemented here, so a profile cannot hide an image."""
    loose = []
    for name, _profile in DEPLOY_IMAGES:
        value = values.get(name, "").strip()
        if not value or value.split("/", 1)[0] == UNSET_IMAGE_REGISTRY:
            loose.append(f"{name} (unset: the deploy fails at its pull)")
        elif not DIGEST_REFERENCE.fullmatch(value):
            loose.append(f"{name}={value}")
    for name, _profile in UPSTREAM_IMAGES:
        value = values.get(name, "").strip()
        if value and not DIGEST_REFERENCE.fullmatch(value):
            loose.append(f"{name}={value}")
    if loose:
        return Check(
            "image_pinning",
            "WARN" if allow_unpinned else "FAIL",
            "not pinned by digest: "
            + ", ".join(loose)
            + ". Deploy the image@sha256 references CI recorded for this channel "
            "(docs/source/deploy-images.md); never build on the deployment host",
        )
    return Check("image_pinning", "PASS", "every prebuilt image is pinned by digest")


def git_output(checkout: str, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", checkout, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def parse_host_image_labels(text: str) -> dict[str, str]:
    labels = json.loads(text)
    if labels is None:
        return {}
    if not isinstance(labels, dict):
        raise TypeError
    return labels


def parse_registry_image_labels(text: str) -> dict[str, str]:
    image = json.loads(text)
    if image is None:
        image = {}
    if not isinstance(image, dict):
        raise TypeError
    if "config" not in image:
        image = image.get("linux/amd64") or {}
    if not isinstance(image, dict):
        raise TypeError
    config = image.get("config") or {}
    if not isinstance(config, dict):
        raise TypeError
    labels = config.get("Labels") or {}
    if not isinstance(labels, dict):
        raise TypeError
    return labels


def image_labels(docker: Docker, reference: str) -> tuple[dict[str, str] | None, str | None]:
    """The labels of an image: from the host's copy, else read from the registry
    with `docker buildx imagetools` (linux/amd64). None and the safe failures when
    neither can read it."""
    host_argv = ["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", reference]
    host_labels, host_failure = inspect_answer(
        host_argv, docker.run(host_argv), parse_host_image_labels
    )
    failures = []
    if host_failure:
        failures.append(host_failure)
    elif host_labels is not None:
        return host_labels, None
    registry_argv = [
        "docker",
        "buildx",
        "imagetools",
        "inspect",
        reference,
        "--format",
        "{{json .Image}}",
    ]
    labels, registry_failure = inspect_answer(
        registry_argv, docker.run(registry_argv), parse_registry_image_labels
    )
    if registry_failure:
        failures.append(registry_failure)
        return None, "; ".join(failures)
    if labels is None:
        return None, "; ".join(failures) or None
    return labels, None


def deploy_images(values: dict[str, str]) -> list[tuple[str, str]]:
    """(variable, value) of every prebuilt Nest image the deploy file references,
    whatever profiles are enabled (#469 review): a service a profile leaves off
    must still name the reviewed image, so that no profile selector (`*`, an
    unknown or future one) can deploy an unchecked image."""
    return [(name, values.get(name, "").strip()) for name, _profile in DEPLOY_IMAGES]


# No whitespace on either side of `=` (Compose trims it before it looks for a
# quote, so `KEY= 'a` opens a multi-line value), and a quote opened must close on
# the same line: inside quotes, no backslash before a quote or a backslash, since
# Compose reads `\'` and `\"` as escapes that leave the quote open. One extra form
# is accepted: the double-quoted `NAME="<escaped>"` line Dokploy writes, when
# `dokploy_decode` recognizes its exact `\\`, `\"` and `\$` escapes and
# `dokploy_encode` reproduces it, so Compose and this tool read it alike.
ENV_FILE_LINE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*="
    r"(?:'(?:[^'\\]|\\[^'\\])*'|\"(?:[^\"\\]|\\[^\"\\])*\"|[^'\"\s].*|)"
)
DOKPLOY_LINE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=(.*)")
_DOKPLOY_DOLLAR = re.compile(r"\$(?!\{[A-Za-z_][A-Za-z0-9_]*(?::?[-+?][^{}]*)?\})")
_DOUBLE_QUOTED_START = re.compile(r"(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*[:=]\s*\"")


def dokploy_encode(value: str) -> str:
    """The text Dokploy v0.31.13 writes between the quotes of `NAME="..."`:
    every backslash doubled, every `"` escaped, and every `$` escaped unless it
    starts a `${NAME}` reference (`${NAME:-x}`, `${NAME:+x}`, `${NAME:?x}`,
    `${NAME-x}`, `${NAME?x}`) that Dokploy leaves for Compose to interpolate."""
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return _DOKPLOY_DOLLAR.sub(lambda _match: "\\$", value)


def dokploy_decode(line_value: str) -> str | None:
    r"""The value of a Dokploy-written `NAME="<escaped>"` line, given the raw text
    after `KEY=` with its quotes, or None for any other line. It is returned only
    when the text is double-quoted, has at least one `\\`, `\"` or `\$` escape,
    uses no other backslash sequence, and `dokploy_encode` reproduces the inside
    exactly, so a value whose closing quote is itself escaped is never accepted."""
    if len(line_value) < 2 or line_value[0] != '"' or line_value[-1] != '"':
        return None
    inside = line_value[1:-1]
    if not any(escape in inside for escape in ("\\\\", '\\"', "\\$")):
        return None
    decoded: list[str] = []
    index = 0
    while index < len(inside):
        if inside[index] != "\\":
            decoded.append(inside[index])
            index += 1
            continue
        if index + 1 >= len(inside) or inside[index + 1] not in '\\"$':
            return None
        decoded.append(inside[index + 1])
        index += 2
    value = "".join(decoded)
    if dokploy_encode(value) != inside:
        return None
    return value


def _dokploy_interpolates(inside: str) -> bool:
    r"""Whether a Dokploy encoded value's raw inside has an unescaped `$`, a kept
    `${NAME}` reference that Compose interpolates (`\$` is a literal dollar)."""
    index = 0
    while index < len(inside):
        if inside[index] == "\\":
            index += 2
        elif inside[index] == "$":
            return True
        else:
            index += 1
    return False


def dokploy_values(env_file: str) -> dict[str, str]:
    """The variables whose last line in `env_file` only the Dokploy form explains, with
    the text the doctor reads, for `compose_config` to compare with Compose's (#494).
    One with a `${NAME}` reference is left out: its value is not in the line."""
    values: dict[str, str] = {}
    with open(env_file, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    for raw in lines:
        match = DOKPLOY_LINE.fullmatch(raw.strip())
        if match is None:
            continue
        name = raw.strip().partition("=")[0]
        decoded = dokploy_decode(match.group(1))
        if decoded is None or _dokploy_interpolates(match.group(1)[1:-1]):
            values.pop(name, None)
        else:
            values[name] = decoded
    return values


def _opens_double_quote(line: str) -> bool:
    """Whether a refused line opens a double-quoted value that does not close on
    that line; Compose reads it as a multi-line value."""
    match = _DOUBLE_QUOTED_START.match(line)
    if match is None:
        return False
    rest = line[match.end() :]
    index = 0
    while index < len(rest):
        if rest[index] == "\\":
            index += 2
        elif rest[index] == '"':
            return False
        else:
            index += 1
    return True


def env_file_syntax_check(env_file: str | None) -> Check | None:
    """Every assignment in `--env-file` is the one form this tool reads the way
    Compose does (#469 review, Commander ruling): `KEY=VALUE`, the value unquoted
    or in one pair of quotes on that line. The one extra form accepted is the
    double-quoted `NAME="<escaped>"` line Dokploy writes, when `dokploy_decode`
    proves its escapes are exactly Dokploy's (#494). Compose also accepts
    `KEY: VALUE`, `export`, and multi-line quoted values; rather than
    reimplementing its parser, any line in another form fails, by its number
    (with a hint when it opens a double quote left open), so what the image
    checks read is what Compose deploys."""
    if not env_file:
        return None
    try:
        with open(env_file, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except (OSError, UnicodeDecodeError) as error:
        return Check("env_file_syntax", "FAIL", f"cannot read {env_file}: {error}")
    bad: list[str] = []
    multiline = False
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ENV_FILE_LINE.fullmatch(line):
            continue
        match = DOKPLOY_LINE.fullmatch(line)
        if match is not None and dokploy_decode(match.group(1)) is not None:
            continue
        bad.append(str(number))
        multiline = multiline or _opens_double_quote(line)
    if bad:
        detail = (
            f"{env_file} line {', '.join(bad)} is not KEY=VALUE (no `KEY: VALUE`, `export`, "
            "space around `=` or multi-line value): write each setting as KEY=VALUE on one line"
        )
        if multiline:
            detail += (
                "; a multi-line value: in Dokploy, enter it on one line with \\n between the "
                "lines, unquoted or in single quotes"
            )
        return Check("env_file_syntax", "FAIL", detail)
    return Check("env_file_syntax", "PASS", f"every line of {env_file} is KEY=VALUE")


def deployed_image_settings(
    values: dict[str, str], env_file: str | None, environ: Mapping[str, str], allow: bool = False
) -> tuple[dict[str, str], Check]:
    """The image settings as Dokploy deploys them: from `--env-file` alone (#469
    review). `settings` lets the shell override the file, as `docker compose` does,
    but Dokploy deploys the file, so the image checks must see the file's digests.
    Returns `values` with every `NEST_*_IMAGE` taken from the file, and an
    `image_source` check that fails when the shell sets one (empty included) that
    the file lacks or sets differently. Without `--env-file` there is no deployed
    file: the merged values are returned, and `image_revision` fails closed."""
    names = [name for name, _ in (*DEPLOY_IMAGES, *UPSTREAM_IMAGES)]
    if not env_file:
        return values, Check(
            "image_source", "SKIP", "no --env-file; the image settings are the shell's"
        )
    try:
        from_file = read_env_file(env_file, all_nest=True)
    except (OSError, UnicodeDecodeError) as error:
        return values, Check("image_source", "FAIL", f"cannot read {env_file}: {error}")
    deployed = {k: v for k, v in values.items() if k not in names}
    differing = []
    interpolated = []
    for name in names:
        value, _ = from_file.get(name, ("", False))
        if "$" in value:
            # Literal digests only: an interpolated image is not evidence, even
            # for an optional upstream override, nor when the shell matches it.
            interpolated.append(name)
        elif name in from_file and value.strip():
            deployed[name] = value.strip()
        if name in environ and (name not in from_file or environ[name].strip() != value.strip()):
            differing.append(name)
    if interpolated:
        return deployed, Check(
            "image_source",
            "FAIL",
            f"{', '.join(interpolated)} in {env_file} contains `$`: an image setting must be a "
            "literal image@sha256:<digest>, never interpolated",
        )
    if differing:
        return deployed, Check(
            "image_source",
            "WARN" if allow else "FAIL",
            f"the shell sets {', '.join(differing)} differently from {env_file}, or where it "
            "has no line; Dokploy deploys the file, so the image checks read it: unset them",
        )
    return deployed, Check("image_source", "PASS", f"image settings read from {env_file}")


# What a deploy does when that network has another subnet or range than configured.
ORIGIN_RECREATED = (
    "the deploy recreates it, the Controller and the gateway, a short outage; with Docker "
    "Compose older than v2.31, or a revision from before #494, remove them first "
    "(docs/source/deployment-recovery.md)"
)
# compose.dokploy.yaml puts the subnet and range of grpc-origin in this label on the
# Controller and the gateway, so that a change recreates both.
ORIGIN_LABEL = "works.cerulean.nest.grpc-origin"
# The config name compose.dokploy.yaml's grpc-origin-range asks for without a range, so
# that Compose refuses to load the file (#494).
RANGE_REQUIRED_CONFIG = (
    "NEST_GRPC_ORIGIN_IP_RANGE-is-required-with-public-grpc"
    ".for-the-default-subnet-use-172.31.250.8-slash-29"
    ".for-another-run-nest-deploy-doctor-preflight"
)
# The oldest Compose that reads compose.dokploy.yaml as written: older ones check that
# config before they drop the services of disabled profiles, or cannot load the file.
MINIMUM_COMPOSE = (2, 26)


def compose_version_check(docker: Docker, deploy: bool) -> Check:
    """Compose is new enough for the deploy file (#494). An older one always fails; one
    whose version cannot be read fails unless `--allow-unpinned-images`."""
    minimum = "v" + ".".join(map(str, MINIMUM_COMPOSE))
    command = ["docker", "compose", "version", "--short"]
    unreadable = f"cannot read the Docker Compose version; compose.dokploy.yaml needs {minimum}"
    try:
        result = docker.run(command)
    except DockerError as error:
        return Check(
            "compose_version",
            "FAIL" if deploy else "WARN",
            f"{unreadable}; {command_failure(command, reason=error.reason)}",
        )
    found = re.match(r"v?(\d+)\.(\d+)(?:[.+-][0-9A-Za-z.+~-]*)?$", result.stdout.strip())
    if result.returncode != 0:
        return Check(
            "compose_version",
            "FAIL" if deploy else "WARN",
            f"{unreadable}; {command_failure(command, result.returncode)}",
        )
    if not found:
        return Check("compose_version", "FAIL" if deploy else "WARN", unreadable)
    if (int(found.group(1)), int(found.group(2))) < MINIMUM_COMPOSE:
        return Check(
            "compose_version",
            "FAIL",
            f"Docker Compose {found.group(0)} cannot deploy compose.dokploy.yaml, which needs "
            f"{minimum} or newer: it refuses the file, some versions with an error about "
            "public-grpc even when that profile is off",
        )
    return Check("compose_version", "PASS", f"Docker Compose {found.group(0)}")


def compose_argv(
    env_file: str, project: str, override: Path, shell: Sequence[str], every_profile: bool
) -> list[str]:
    """`docker compose config` of the deploy file next to `env_file` plus `override`,
    read as Dokploy deploys it: without the shell's variables named in `shell`."""
    compose = Path(env_file).resolve().parent / "compose.dokploy.yaml"
    return [
        "env", *(arg for key in shell for arg in ("-u", key)),
        "docker", "compose", "-p", project, "-f", str(compose), "-f", str(override),
        "--env-file", env_file, *(("--profile", "*") if every_profile else ()),
        "config", "--format", "json",
    ]  # fmt: skip


def shell_settings(environ: Mapping[str, str] | None) -> list[str]:
    """The names of the shell's variables that would win over the env file."""
    return sorted(
        {key for key in (*os.environ, *(environ or {})) if key.startswith(("NEST_", "COMPOSE_"))}
    )


COMPOSE_OUTPUT_WARNING = "the output can quote the env file and must not be shared"


def compose_hand_run(argv: Sequence[str], *, range_config: bool = False) -> str:
    """The command to run by hand from the Compose call that failed: same project,
    `env -u`, files, env file and profiles, with `--quiet` so it prints no rendered
    values. The doctor's temporary override file is not reused: `secrets-runtime` has
    none to keep, and `compose_config` recreates the config a missing
    NEST_GRPC_ORIGIN_IP_RANGE asks for through stdin (`-f -`)."""
    words = [str(arg) for arg in argv]
    ending = ["config", "--format", "json"]
    if words[-len(ending) :] == ending:
        words = words[: -len(ending)]
    result: list[str] = []
    files = 0
    index = 0
    while index < len(words):
        if words[index] == "-f":
            files += 1
            value = words[index + 1] if index + 1 < len(words) else ""
            if files == 1:
                result += ["-f", value]
            elif range_config:
                result += ["-f", "-"]
            index += 2
            continue
        result.append(words[index])
        index += 1
    result += ["config", "--quiet"]
    command = command_line(result)
    if range_config:
        override = command_line(
            [
                "printf",
                "%s\\n",
                "configs:",
                f"  {RANGE_REQUIRED_CONFIG}:",
                "    content: unset",
            ]
        )
        command = f"{override} | {command}"
    return command


def compose_failure(
    returncode: int | None,
    message: str,
    *,
    env_file: str,
    hint: str,
    reason: str | None = None,
) -> str:
    """What a failed `docker compose config` says, without its text: Compose quotes the
    env file's content in a syntax error, and with it a secret (#494). A line number is
    reported with the env file of the call and no command only when the message starts
    with Compose's `failed to read <absolute env_file>: line N:` text; any other failure
    names the command built from the call that failed and warns that its output can quote
    the env file."""
    line = re.match(
        rf"failed to read {re.escape(os.path.abspath(env_file))}: line ([0-9]+):", message
    )
    if line:
        return command_failure(
            ["docker", "compose", "config"],
            returncode,
            command="",
            reason=reason,
            detail=f"cannot read {env_file} at line {line.group(1)}",
        )
    detail = (
        f"its message is not shown; {COMPOSE_OUTPUT_WARNING}"
        if returncode is not None
        else COMPOSE_OUTPUT_WARNING
    )
    return command_failure(
        ["docker", "compose", "config"],
        returncode,
        command=hint,
        detail=detail,
        reason=reason,
    )


SERVICE_LINE = re.compile(r"  ([A-Za-z0-9._-]+):\s*")
SERVICE_IMAGE_LINE = re.compile(r"    image:\s*(?:\$\{(NEST_\w+_IMAGE):-([^}\s]+)\}|([^$\s]+))\s*")


def compose_services(text: str) -> dict[str, tuple[str, str]]:
    """Each service of compose.dokploy.yaml, every profile included, and its image:
    the `NEST_*_IMAGE` variable and its pinned default, or `""` and the literal
    image. Read by line, as the file is laid out (a test checks it against a YAML
    parse), since the doctor runs on the host without third-party modules."""
    block = re.search(r"(?ms)^services:[ \t]*\n(.*?)(?=^\S|\Z)", text)
    services: dict[str, tuple[str, str]] = {}
    current = None
    for line in block.group(1).splitlines() if block else ():
        if match := SERVICE_LINE.fullmatch(line):
            current = match.group(1)
            services[current] = ("", "")
        elif current and (match := SERVICE_IMAGE_LINE.fullmatch(line)):
            variable, default, literal = match.groups()
            services[current] = (variable or "", default or literal)
    return services


def compose_config_check(
    images: dict[str, str],
    channel: str,
    env_file: str | None,
    project: str,
    docker: Docker,
    deploy: bool,
    environ: Mapping[str, str] | None = None,
    ip_range: str | None = None,
) -> Check:
    """Compose itself agrees with what the doctor read (#469, Commander ruling
    issuecomment-7925778401). `docker compose --env-file <file> config` renders the
    deploy file next to `--env-file`, every profile enabled, plus an override that
    renders each image setting and `NEST_DEPLOY_CHANNEL` as Compose interpolates
    them. Compose runs without the shell's `NEST_*` and `COMPOSE_*` variables, which
    would win over the file, since Dokploy deploys the file alone. Any setting that
    differs from the doctor's reading, any service missing, added or with another
    image than the doctor expects, or output of another shape fails: a syntax
    Compose reads differently from the doctor cannot pass. Compose missing, or
    `config` failing, fails too, unless `--allow-unpinned-images`. The override also
    defines the config a missing `NEST_GRPC_ORIGIN_IP_RANGE` asks for (#494), so the
    images are still compared then: `gateway_reserved` reports the range. With
    `ip_range`, the doctor's reading of it for a `public-grpc` deployment, Compose must
    read the same one, so a range only the shell sets does not pass. Every variable in
    the form Dokploy writes must have the text the doctor decoded, too; only the name of
    one that differs is reported."""
    bad = "FAIL" if deploy else "WARN"
    if not env_file:
        return Check("compose_config", "SKIP", "no --env-file to render")
    compose = Path(env_file).resolve().parent / "compose.dokploy.yaml"
    try:
        expected = compose_services(compose.read_text(encoding="utf-8"))
        decoded = dokploy_values(env_file)
    except (OSError, UnicodeDecodeError) as error:
        return Check("compose_config", bad, f"cannot read {compose} or {env_file}: {error}")
    names = [name for name, _ in (*DEPLOY_IMAGES, *UPSTREAM_IMAGES)]
    rendered_names = (
        *names,
        "NEST_DEPLOY_CHANNEL",
        *(("NEST_GRPC_ORIGIN_IP_RANGE",) if ip_range is not None else ()),
    )
    with tempfile.TemporaryDirectory() as tmp:
        override = Path(tmp) / "nest-settings.yaml"
        override.write_text(
            "x-nest-settings:\n"
            + "".join(f"  {name}: ${{{name}-}}\n" for name in rendered_names)
            + "".join(["x-nest-decoded:\n"] if decoded else [])
            + "".join(f"  {name}: ${{{name}-}}\n" for name in decoded)
            + f"configs:\n  {RANGE_REQUIRED_CONFIG}:\n    content: unset\n",
            encoding="utf-8",
        )
        argv = compose_argv(env_file, project, override, shell_settings(environ), True)
        hint = compose_hand_run(argv, range_config=True)
        try:
            result = docker.run(argv)
        except DockerError as error:
            return Check(
                "compose_config",
                bad,
                compose_failure(
                    None,
                    "",
                    env_file=env_file,
                    hint=hint,
                    reason=error.reason,
                ),
            )
    if result.returncode != 0:
        if argv[:1] == ["env"] and result.returncode in (126, 127):
            reason = (
                "docker is not installed" if result.returncode == 127 else "docker cannot be run"
            )
            return Check(
                "compose_config",
                bad,
                compose_failure(
                    result.returncode,
                    "",
                    env_file=env_file,
                    hint=hint,
                    reason=reason,
                ),
            )
        return Check(
            "compose_config",
            bad,
            compose_failure(
                result.returncode,
                result.stderr or result.stdout,
                env_file=env_file,
                hint=hint,
            ),
        )
    try:
        rendered = json.loads(result.stdout)
    except ValueError:
        rendered = None
    settings = rendered.get("x-nest-settings") if isinstance(rendered, dict) else None
    services = rendered.get("services") if isinstance(rendered, dict) else None
    if (
        not isinstance(settings, dict)
        or not isinstance(services, dict)
        or not all(isinstance(spec, dict) for spec in services.values())
    ):
        return Check("compose_config", bad, "docker compose config gave no readable rendering")
    # The override renders every key, an unset one as "": a key missing or not a
    # string is not evidence (review of #469, lkw50197 6448635632).
    malformed = [name for name in rendered_names if not isinstance(settings.get(name), str)]
    if malformed:
        return Check(
            "compose_config",
            bad,
            f"docker compose config rendered no string for {', '.join(malformed)}",
        )
    problems = [
        f"{name} is {settings.get(name) or '(unset)'} for Compose, "
        f"{images.get(name) or '(unset)'} for the doctor"
        for name in names
        if (settings.get(name) or "") != (images.get(name) or "")
    ]
    if channel and settings.get("NEST_DEPLOY_CHANNEL") != channel:
        problems.append(
            f"NEST_DEPLOY_CHANNEL is {settings.get('NEST_DEPLOY_CHANNEL') or '(unset)'} for "
            f"Compose, {channel} for the doctor"
        )
    if decoded:
        read = rendered.get("x-nest-decoded") if isinstance(rendered, dict) else None
        # `config` writes every `$` as `$$`.
        differing = [
            name
            for name, value in decoded.items()
            if not isinstance(read, dict) or read.get(name) != value.replace("$", "$$")
        ]
        if differing:
            problems.append(f"the text of {', '.join(differing)} (not shown)")
    if ip_range is not None and settings["NEST_GRPC_ORIGIN_IP_RANGE"].strip() != ip_range:
        problems.append(
            f"NEST_GRPC_ORIGIN_IP_RANGE is {settings['NEST_GRPC_ORIGIN_IP_RANGE'] or '(unset)'} "
            f"for Compose, {ip_range or '(unset)'} for the doctor"
        )
    if not expected:
        problems.append(f"{compose} lists no services")
    for service in sorted(set(expected) | set(services)):
        if service not in services:
            problems.append(f"Compose renders no service {service}")
            continue
        if service not in expected:
            problems.append(f"Compose renders service {service}, which {compose} does not list")
            continue
        variable, default = expected[service]
        want = (images.get(variable) or default) if variable else default
        got = services[service].get("image")
        if got != want:
            problems.append(f"service {service} renders image {got}, not {want or '(none)'}")
    if problems:
        return Check(
            "compose_config",
            "FAIL",
            "Compose reads the deployment differently from the doctor: " + "; ".join(problems),
        )
    return Check(
        "compose_config", "PASS", "docker compose config renders the image settings checked"
    )


def deployment_channel(env_file: str | None, environ: Mapping[str, str]) -> tuple[str, str]:
    """The channel the deployment declares, read from `--env-file` alone (#469
    review): Dokploy deploys from that file, and no container reads the value, so
    a shell variable must not stand in for it. Returns the channel and an empty
    string, or an empty channel and why it is not evidence: no file, an unreadable
    file, no line, a value Compose would interpolate, an unknown value, or a shell
    `NEST_DEPLOY_CHANNEL` that disagrees with the file."""
    if not env_file:
        return "", "no --env-file, so the deployment's NEST_DEPLOY_CHANNEL is not read"
    try:
        from_file = read_env_file(env_file, all_nest=True)
    except (OSError, UnicodeDecodeError) as error:
        return "", f"cannot read NEST_DEPLOY_CHANNEL from {env_file}: {error}"
    if "NEST_DEPLOY_CHANNEL" not in from_file:
        return "", (
            f"{env_file} does not declare NEST_DEPLOY_CHANNEL, so the images' channels are "
            "not verified"
        )
    declared, interpolated = from_file["NEST_DEPLOY_CHANNEL"]
    declared = declared.strip()
    if interpolated:
        return "", (
            f"NEST_DEPLOY_CHANNEL in {env_file} contains `$`; write main or release literally"
        )
    if declared not in CHANNELS:
        return "", (
            f"NEST_DEPLOY_CHANNEL in {env_file} is not main or release: the deployment does "
            "not declare its channel, so the images' channels are not verified"
        )
    shell = environ.get("NEST_DEPLOY_CHANNEL")
    if shell is not None and shell.strip() != declared:
        return "", (
            f"the shell's NEST_DEPLOY_CHANNEL={shell.strip() or '(empty)'} disagrees with "
            f"NEST_DEPLOY_CHANNEL={declared} in {env_file}; the file is what Dokploy deploys: "
            "unset the shell variable"
        )
    return declared, ""


def image_revision_check(
    values: dict[str, str],
    docker: Docker,
    env_file: str | None,
    allow_unverified: bool = False,
    channel: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Check:
    """Every prebuilt image is the checkout's revision (#467 review). Dokploy runs
    the checkout's compose.dokploy.yaml with the image digests saved in its
    Environment; a deploy of a new commit before its digests are saved (or the
    reverse) pairs a service definition with another commit's image. Compares the
    revision label of every image the deploy file references with the checkout next to `--env-file`: the same
    commit, or the same tree (Release deploys a `release` merge of the candidate).
    Each image's channel label must also name the channel the deployment declares
    (`NEST_DEPLOY_CHANNEL`, read from `--env-file` alone, see `deployment_channel`;
    `--channel`, when given, must agree with it): a
    main-channel Controller on Release, or the reverse, is refused. Fails closed:
    evidence that cannot be read (no checkout, no labels, no channel label, no
    declared channel, a commit the checkout lacks) is a FAIL, unless
    `--allow-unpinned-images` (development only) makes it a WARN."""
    bad = "WARN" if allow_unverified else "FAIL"
    declared, problem = deployment_channel(env_file, environ or {})
    if problem:
        return Check("image_revision", bad, problem)
    if channel is not None and channel != declared:
        return Check(
            "image_revision",
            bad,
            f"--channel {channel} disagrees with the deployment's NEST_DEPLOY_CHANNEL={declared}",
        )
    channel = declared
    if not env_file:
        return Check(
            "image_revision", bad, "no --env-file, so no checkout to compare the images with"
        )
    checkout = os.path.dirname(os.path.abspath(env_file))
    head = git_output(checkout, "rev-parse", "HEAD")
    if head is None:
        return Check(
            "image_revision",
            bad,
            "the directory of --env-file is not a Git checkout; the images are not verified",
        )
    tree = git_output(checkout, "rev-parse", "HEAD^{tree}")
    problems = []
    for name, image in deploy_images(values):
        if not DIGEST_REFERENCE.fullmatch(image) or image.startswith(UNSET_IMAGE_REGISTRY + "/"):
            problems.append(f"{name} is not pinned by digest")
            continue
        found, labels_failure = image_labels(docker, image)
        if found is None:
            detail = (
                f"{name}: could not read its labels (not on this host, and the registry was "
                "not readable)"
            )
            if labels_failure:
                detail += f"; {labels_failure}"
            problems.append(detail)
            continue
        built_for = str(found.get(CHANNEL_LABEL) or "").split()
        if not built_for:
            problems.append(f"{name} has no channel label ({CHANNEL_LABEL})")
        elif channel not in built_for:
            problems.append(
                f"{name} was built for {' '.join(built_for)}, not for this {channel} deployment"
            )
        built = found.get(REVISION_LABEL, "")
        if built == head:
            continue
        if not re.fullmatch(r"[0-9a-f]{40}", built):
            problems.append(f"{name} has no revision label ({REVISION_LABEL})")
            continue
        built_tree = git_output(checkout, "rev-parse", f"{built}^{{tree}}")
        if built_tree is None:
            problems.append(
                f"{name} was built from {built[:12]}, which this checkout ({head[:12]}) "
                "does not have"
            )
        elif built_tree != tree:
            problems.append(
                f"{name} was built from {built[:12]}, but the checkout is {head[:12]} with "
                "another tree"
            )
    if problems:
        return Check(
            "image_revision",
            bad,
            "; ".join(problems)
            + ". Deploy the digests CI recorded for the checkout's commit, verified with "
            "`scripts/deploy-images.py resolve --verify --expect` (docs/source/deploy-images.md)",
        )
    return Check(
        "image_revision",
        "PASS",
        f"every prebuilt image is the checkout's revision ({head[:12]}, same commit or tree), "
        f"built for {channel}",
    )


def image_bundle_check(
    values: dict[str, str],
    images_file: str | None,
    allow_unverified: bool = False,
) -> Check:
    """The deployment's images are exactly the approved, recorded set (#467 review):
    every `NEST_*_IMAGE` (whatever profiles are enabled) equals its line in `--images`, the
    `nest-images-<channel>.env` that CI recorded for the commit (the release's for a
    Release) and `scripts/deploy-images.py resolve --verify --expect` checked
    against the registry. A correct Controller with another commit's or channel's
    gateway is then refused. No record is a FAIL, unless `--allow-unpinned-images`."""
    bad = "WARN" if allow_unverified else "FAIL"
    if not images_file:
        return Check(
            "image_bundle",
            bad,
            "no --images record: pass the nest-images-<channel>.env CI recorded for this "
            "commit (docs/source/deploy-images.md)",
        )
    try:
        text = Path(images_file).read_text()
    except OSError as error:
        return Check("image_bundle", bad, f"cannot read --images {images_file}: {error.strerror}")
    record = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            record[key.strip()] = value.strip()
    problems = []
    for name, image in deploy_images(values):
        expected = record.get(name)
        if expected is None:
            problems.append(f"{name} is not in the record")
        elif image != expected:
            problems.append(f"{name} is not the recorded digest")
    if problems:
        return Check(
            "image_bundle",
            bad,
            "; ".join(problems) + f" ({images_file}). Deploy the recorded lines unchanged",
        )
    return Check(
        "image_bundle", "PASS", f"every prebuilt image is the recorded one ({images_file})"
    )


def controller_image_checks(values, project, docker, others, verdict, projects) -> list[Check]:
    """The Controller and migrate image of this deployment is its revision. A digest
    reference (#467, the deployed form) names immutable content, so another
    deployment running the same digest runs the same revision and nothing can
    replace it. A tag is daemon-wide, not per Compose project: another deployment
    that builds (compose.build.yaml) or pulls the same tag replaces it, and this
    deployment's next recreate or migration would run the other revision (review of
    #119). Also reports when this deployment's Controller and its last migration ran
    different images."""
    checks = []
    image = values.get("NEST_CONTROLLER_IMAGE", "").strip() or DEFAULT_CONTROLLER_IMAGE
    if image.split("/", 1)[0] == UNSET_IMAGE_REGISTRY:
        checks.append(
            Check(
                "controller_image",
                "FAIL",
                "NEST_CONTROLLER_IMAGE is unset: the deploy fails at its pull. Set it to the "
                "digest reference CI recorded (docs/source/deploy-images.md)",
            )
        )
    elif DIGEST_REFERENCE.fullmatch(image):
        checks.append(
            Check(
                "controller_image",
                "PASS",
                f"NEST_CONTROLLER_IMAGE is pinned by digest ({image.strip()}); another "
                "deployment on the same digest runs the same revision",
            )
        )
    else:
        same = [
            c
            for service in ("controller", "migrate")
            for c in others(service)
            if normalize_image((c.get("Config") or {}).get("Image") or "") == normalize_image(image)
        ]
        if same:
            checks.append(
                Check(
                    "controller_image",
                    verdict(same),
                    f"NEST_CONTROLLER_IMAGE {image} is also the image of "
                    f"{projects(same)}: a build of either deployment retags it, and the other's "
                    "next recreate or migration runs that revision. Give each deployment its "
                    "own tag, such as nest-controller:release (docs/source/multi-environment.md)",
                )
            )
        else:
            checks.append(
                Check("controller_image", "PASS", f"no other deployment uses the image {image}")
            )

    def newest(service: str) -> dict | None:
        found = docker.containers(project, service)
        if not found:
            return None
        return max(found, key=lambda c: str(c.get("Created", "")))

    controller, migrate = newest("controller"), newest("migrate")
    if controller is not None and migrate is not None:
        ours, theirs = controller.get("Image", ""), migrate.get("Image", "")
        short = lambda image_id: image_id.removeprefix("sha256:")[:12] or "?"
        if ours == theirs:
            checks.append(
                Check(
                    "controller_revision",
                    "PASS",
                    f"the Controller and its last migration ran image {short(ours)}",
                )
            )
        else:
            checks.append(
                Check(
                    "controller_revision",
                    "WARN",
                    f"the Controller runs image {short(ours)} but the last migration ran "
                    f"{short(theirs)}; redeploy so both run this deployment's build",
                )
            )
    return checks


def check_isolation(
    values: dict[str, str],
    project: str,
    docker: Docker,
    networks: list[dict],
    public_grpc: bool,
    env_file: str | None = None,
) -> list[Check]:
    """Compares this deployment's identity with every other Nest deployment on the
    host, running or stopped: the Compose project, the gateway's edge alias and public
    name, the Tailnet hostname and the HPC workdirs and accounts. Read-only."""
    checks: list[Check] = []
    own = docker.project_containers(project)
    directories = sorted(
        {
            ((c.get("Config") or {}).get("Labels") or {}).get(
                "com.docker.compose.project.working_dir", ""
            )
            for c in own
        }
        - {""}
    )
    if len(directories) > 1:
        checks.append(
            Check(
                "project_identity",
                "FAIL",
                f"Compose project {project} has containers from {len(directories)} checkouts: "
                "two deployments share one project name, and with it every network, volume "
                "and database. Give each its own Dokploy application (appName)",
            )
        )
    elif project == "nest":
        checks.append(
            Check(
                "project_identity",
                "WARN",
                "project `nest` is compose.dokploy.yaml's default name; a second deployment "
                "started without -p would share it. Dokploy uses each application's appName",
            )
        )
    else:
        checks.append(Check("project_identity", "PASS", f"project {project} has one checkout"))

    def others(service: str) -> list[dict]:
        return [c for c in docker.service_containers(service) if _project(c) not in ("", project)]

    def verdict(found: list[dict]) -> str:
        return "FAIL" if any(_running(c) for c in found) else "WARN"

    def projects(found: list[dict]) -> str:
        return ", ".join(
            sorted(f"{_project(c)}{'' if _running(c) else ' (stopped)'}" for c in found)
        )

    edge_network = values.get("NEST_GRPC_EDGE_NETWORK", DEFAULT_EDGE_NETWORK)
    gateways = others("grpc-gateway")
    if public_grpc:
        alias = values.get("NEST_GRPC_EDGE_ALIAS", DEFAULT_EDGE_ALIAS)
        problem = edge_alias_problem(alias)
        same = [c for c in gateways if _edge_alias_of(c, edge_network) == alias]
        # Any other container that answers to the name on the edge network.
        edge = next((n for n in networks if n.get("Name") == edge_network), None)
        strangers = []
        attached, unchecked = network_attachments(docker, edge)
        known = {c.get("Id") for c in same}
        for container in attached:
            if _project(container) == project or container.get("Id") in known:
                continue
            attachment = _attachments(container).get(edge_network) or {}
            if alias in _dns_names(attachment):
                strangers.append(container.get("Name", "?").lstrip("/"))
        if problem:
            checks.append(Check("edge_alias", "FAIL", problem))
        elif same or strangers:
            holders = ", ".join(filter(None, [projects(same), ", ".join(strangers)]))
            checks.append(
                Check(
                    "edge_alias",
                    "FAIL" if strangers or unchecked else verdict(same),
                    f"{alias} on {edge_network} is also the gateway alias of {holders}: Traefik "
                    "would reach either gateway. Set a unique NEST_GRPC_EDGE_ALIAS for this "
                    "deployment and render its route with --instance (docs/source/multi-environment.md)"
                    + (f". Also {unchecked_detail(edge_network, unchecked)}" if unchecked else ""),
                )
            )
        elif unchecked:
            checks.append(Check("edge_alias", "FAIL", unchecked_detail(edge_network, unchecked)))
        else:
            checks.append(
                Check(
                    "edge_alias", "PASS", f"{alias} is used by no other container on {edge_network}"
                )
            )

        host = values.get("NEST_GRPC_PUBLIC_HOST", DEFAULT_PUBLIC_HOST).lower()
        same = [
            c
            for c in gateways
            if container_env(c, ("NEST_GRPC_PUBLIC_HOST",))
            .get("NEST_GRPC_PUBLIC_HOST", DEFAULT_PUBLIC_HOST)
            .lower()
            == host
        ]
        if same:
            checks.append(
                Check(
                    "public_host",
                    verdict(same),
                    f"{host} is also served by the gateway of {projects(same)}; each deployment "
                    "needs its own NEST_GRPC_PUBLIC_HOST, route and certificate",
                )
            )
        else:
            checks.append(Check("public_host", "PASS", f"no other gateway serves {host}"))

    checks.append(database_host_check(values, project, docker, networks, edge_network))
    checks += controller_image_checks(values, project, docker, others, verdict, projects)

    hostname = values.get("NEST_TAILSCALE_HOSTNAME", DEFAULT_TAILSCALE_HOSTNAME).lower()
    same = [
        c
        for c in others("tailscale")
        if container_env(c, ("TS_HOSTNAME",)).get("TS_HOSTNAME", "").lower() == hostname
    ]
    if same:
        checks.append(
            Check(
                "tailnet_hostname",
                verdict(same),
                f"Tailscale hostname {hostname} is also used by {projects(same)}; the second "
                "node gets a suffixed MagicDNS name, so set a distinct NEST_TAILSCALE_HOSTNAME",
            )
        )
    else:
        checks.append(Check("tailnet_hostname", "PASS", f"no other deployment uses {hostname}"))

    from_file = platforms_file_lines(env_file, values)
    if from_file is None and values.get("NEST_PLATFORMS_ENV_FILE"):
        checks.append(
            Check(
                "hpc_workdir",
                "FAIL",
                "NEST_PLATFORMS_ENV_FILE names a file this tool cannot read; run preflight "
                "from the checkout, next to the .env, so its Platforms are compared",
            )
        )
        return checks
    own = dict(values)
    own["NEST_PLATFORMS_ENV"] = "\n".join(
        filter(None, [values.get("NEST_PLATFORMS_ENV", ""), from_file or ""])
    )
    ours = hpc_targets(own)
    if not ours:
        checks.append(
            Check(
                "hpc_workdir",
                "SKIP",
                f"no {setting_name('NEST_SLURM_WORKDIR')}, {setting_name('NEST_SLURM_ACCOUNT')}, "
                f"{setting_name('NEST_PLATFORMS_ENV')} or platforms file target to compare",
            )
        )
        return checks
    shared_dirs, shared_accounts, unknown = [], [], []
    for controller in others("controller"):
        settings_of = peer_hpc_settings(controller)
        label = f"{_project(controller)}{'' if _running(controller) else ' (stopped)'}"
        if settings_of is None:
            # Its configuration file cannot be read from here: never assumed isolated.
            unknown.append(label)
            continue
        settings_of["NEST_PLATFORMS_ENV"] = "\n".join(
            filter(None, [settings_of.get("NEST_PLATFORMS_ENV", ""), platform_lines(controller)])
        )
        theirs = hpc_targets(settings_of)
        if not theirs:
            # A Controller whose targets cannot be read is never assumed isolated.
            unknown.append(label)
            continue
        # Login hosts never prove separate clusters: one Slurm cluster often has
        # several login nodes on one shared filesystem and one accounting database,
        # so every pair is compared, whatever hosts it names (review of #119).
        for name, hosts, account, workdir in ours:
            for other_name, other_hosts, other_account, other_workdir in theirs:
                pair = f"{name} = {label} {other_name}"
                if hosts and other_hosts and not hosts & other_hosts:
                    pair += " (other login hosts, not proof of another cluster)"
                if workdir and other_workdir and _overlapping_paths(workdir, other_workdir):
                    shared_dirs.append((controller, pair))
                if account and account == other_account:
                    shared_accounts.append(pair)
    if shared_dirs:
        checks.append(
            Check(
                "hpc_workdir",
                verdict([c for c, _ in shared_dirs]),
                "the HPC workdir (not printed) is the same as, or nested in, another "
                "deployment's: "
                + "; ".join(sorted({d for _, d in shared_dirs}))
                + ". Jobs, results and worker state would mix; give each deployment its own "
                "workdir path, even on login hosts you believe are separate clusters",
            )
        )
    elif unknown:
        checks.append(
            Check(
                "hpc_workdir",
                "WARN",
                "cannot read the HPC targets of "
                + ", ".join(sorted(set(unknown)))
                + "; compare their workdirs and accounts with this deployment's by hand",
            )
        )
    else:
        checks.append(
            Check(
                "hpc_workdir", "PASS", "no other deployment on this host uses the same HPC workdir"
            )
        )
    if shared_accounts and values.get("NEST_ADMISSION_POLICY", "").strip() == "slurm":
        # No Nest quota to split: Slurm alone caps the shared account (#154).
        checks.append(
            Check(
                "hpc_account",
                "WARN",
                "the Slurm account (not printed) is shared with another deployment: "
                + "; ".join(sorted(set(shared_accounts)))
                + ". This deployment runs NEST_ADMISSION_POLICY=slurm, so it has no Nest "
                "quotas to split: the shared account's Slurm association and QoS limits "
                "must cap both deployments together, or record that the accounts belong to "
                "separate clusters (docs/source/multi-environment.md, HPC capacity)",
            )
        )
    elif shared_accounts:
        limit = values.get("NEST_LIMIT_ACTIVE_PER_PLATFORM", "")
        checks.append(
            Check(
                "hpc_account",
                "WARN",
                "the Slurm account (not printed) is shared with another deployment: "
                + "; ".join(sorted(set(shared_accounts)))
                + ". Each deployment admits work on its own ledger, so their limits add up; "
                + ("NEST_LIMIT_ACTIVE_PER_PLATFORM is unset here. " if not limit else "")
                + "Split the operator-approved allocation between them, or record that "
                "the accounts belong to separate clusters (docs/source/multi-environment.md, "
                "HPC capacity)",
            )
        )
    elif unknown:
        checks.append(
            Check("hpc_account", "WARN", "not compared with " + ", ".join(sorted(set(unknown))))
        )
    else:
        checks.append(Check("hpc_account", "PASS", "no other deployment shares the Slurm account"))
    return checks


# The few lines of a Traefik dynamic file that matter here, at the indentation
# render.sh writes (and Traefik's documentation uses): two spaces per level.
ROUTE_SECTION = re.compile(r"^  (routers|services|serversTransports):\s*$")
ROUTE_NAME = re.compile(r"^    ([A-Za-z0-9_.@-]+):\s*$")
ROUTE_RULE = re.compile(r"HostSNI\(([^)]*)\)")
ROUTE_ADDRESS = re.compile(r"^\s*-\s*address:\s*[\"']?([^\"'\s]+)[\"']?\s*$")


def parse_tcp_routes(text: str) -> dict[str, dict]:
    """Names, HostSNI names and server addresses of the `tcp:` section of a Traefik
    YAML dynamic file. Other sections (http, tls) are ignored."""
    found: dict[str, dict] = {"routers": {}, "services": {}, "serversTransports": {}}
    in_tcp, section, name = False, None, None
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].rstrip() if "`" not in line else line.rstrip()
        if not stripped.strip():
            continue
        if not line.startswith(" "):
            in_tcp, section, name = stripped == "tcp:", None, None
            continue
        if not in_tcp:
            continue
        match = ROUTE_SECTION.match(stripped)
        if match:
            section, name = match.group(1), None
            continue
        if section is None:
            continue
        match = ROUTE_NAME.match(stripped)
        if match:
            name = match.group(1)
            found[section][name] = {"hosts": [], "addresses": []}
            continue
        if name is None:
            continue
        rule = ROUTE_RULE.search(stripped)
        if rule and "rule:" in stripped:
            hosts = re.findall(r"`([^`]*)`", rule.group(1))
            found[section][name]["hosts"] += [h.lower() for h in hosts]
        address = ROUTE_ADDRESS.match(stripped)
        if address:
            found[section][name]["addresses"].append(address.group(1))
    return found


def check_routes(values: dict[str, str], directory: str, public_grpc: bool) -> list[Check]:
    """Reads Traefik's dynamic configuration directory (read-only) for the collisions
    that break a second deployment's gRPC route: a router, service or transport name
    defined in two files (Traefik keeps one, so a name goes unrouted), one SNI name in two
    routers, and this deployment's route dialling anything but its own edge alias."""
    import os

    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith((".yml", ".yaml")))
    except OSError as error:
        return [
            Check(
                "traefik_routes",
                "SKIP",
                f"cannot read {directory} ({error.strerror}); pass --traefik-dynamic-dir, or "
                "check the route files by hand (docs/source/multi-environment.md)",
            )
        ]
    files: dict[str, dict] = {}
    for name in names:
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                files[name] = parse_tcp_routes(handle.read())
        except (OSError, UnicodeDecodeError) as error:
            return [Check("traefik_routes", "FAIL", f"cannot read {name}: {error}")]
    checks: list[Check] = []
    duplicates = []
    for section in ("routers", "services", "serversTransports"):
        defined: dict[str, list[str]] = {}
        for file, routes in files.items():
            for name in routes[section]:
                defined.setdefault(name, []).append(file)
        duplicates += [
            f"{section[:-1]} {n} in {', '.join(f)}"
            for n, f in sorted(defined.items())
            if len(f) > 1
        ]
    if duplicates:
        checks.append(
            Check(
                "route_names",
                "FAIL",
                "defined in more than one file, so Traefik's file provider keeps only one "
                "definition and the other deployment's name is not routed: "
                + "; ".join(duplicates)
                + ". Render each deployment's file with its own --instance",
            )
        )
    else:
        checks.append(
            Check("route_names", "PASS", f"no TCP name repeats across {len(files)} files")
        )
    owners: dict[str, list[str]] = {}
    for file, routes in files.items():
        for router, item in routes["routers"].items():
            for host in item["hosts"]:
                owners.setdefault(host, []).append(f"{file}:{router}")
    repeated = [f"{h} in {', '.join(o)}" for h, o in sorted(owners.items()) if len(o) > 1]
    if repeated:
        checks.append(
            Check(
                "route_sni",
                "FAIL",
                "one SNI name in several routers: "
                + "; ".join(repeated)
                + ". Keep one route per name",
            )
        )
    else:
        checks.append(Check("route_sni", "PASS", "every HostSNI name has one router"))
    if not public_grpc:
        return checks

    host = values.get("NEST_GRPC_PUBLIC_HOST", DEFAULT_PUBLIC_HOST).lower()
    alias = values.get("NEST_GRPC_EDGE_ALIAS", DEFAULT_EDGE_ALIAS)
    mine = [
        (file, router, item)
        for file, routes in files.items()
        for router, item in routes["routers"].items()
        if host in item["hosts"]
    ]
    if not mine:
        checks.append(
            Check(
                "route_target",
                "WARN",
                f"no route for {host} in {directory} yet; install the one render.sh prints",
            )
        )
        return checks
    problems = []
    for file, _router, _item in mine:
        addresses = [a for item in files[file]["services"].values() for a in item["addresses"]]
        for address in addresses or ["(none)"]:
            target, _, port = address.rpartition(":")
            if target != alias or port != "8443":
                problems.append(f"{file} dials {address}, not {alias}:8443")
    if problems:
        checks.append(
            Check(
                "route_target",
                "FAIL",
                "; ".join(problems)
                + ". Render this deployment's route with --edge-alias set to its NEST_GRPC_EDGE_ALIAS",
            )
        )
    else:
        checks.append(
            Check("route_target", "PASS", f"{mine[0][0]} routes {host} to {alias}:8443 only")
        )
    return checks


def check_route_change(
    values: dict[str, str],
    project: str,
    docker: Docker,
    directory: str,
    retire: Sequence[str] = (),
) -> Check | None:
    """Whether deploying these settings would orphan an installed route: this project's
    gateway as it runs now answers to an alias and serves a name, and a route file
    that dials that alias or routes that name stops working when either changes
    (Main's own names, "Phase 2" in docs/source/multi-environment.md, "Current Main
    layout"). Files named in `retire` are the operator's recorded decision to retire
    them (#118, decision 5) and only warn."""
    import os

    running = [c for c in docker.containers(project, "grpc-gateway") if _running(c)]
    if not running:
        return None
    edge_network = values.get("NEST_GRPC_EDGE_NETWORK", DEFAULT_EDGE_NETWORK)
    current_alias = _edge_alias_of(running[0], edge_network)
    current_host = (
        container_env(running[0], ("NEST_GRPC_PUBLIC_HOST",))
        .get("NEST_GRPC_PUBLIC_HOST", DEFAULT_PUBLIC_HOST)
        .lower()
    )
    alias = values.get("NEST_GRPC_EDGE_ALIAS", DEFAULT_EDGE_ALIAS)
    host = values.get("NEST_GRPC_PUBLIC_HOST", DEFAULT_PUBLIC_HOST).lower()
    if alias == current_alias and host == current_host:
        return Check("route_change", "PASS", "the gateway keeps its alias and name")
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith((".yml", ".yaml")))
    except OSError:
        return Check(
            "route_change",
            "FAIL",
            f"these settings change the gateway's alias ({current_alias} -> {alias}) or name "
            f"({current_host} -> {host}), and {directory} cannot be read to see which "
            "route files that breaks",
        )
    broken = []
    for name in names:
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                routes = parse_tcp_routes(handle.read())
        except OSError:
            continue
        except UnicodeDecodeError:
            continue
        targets = {
            a.rpartition(":")[0] for item in routes["services"].values() for a in item["addresses"]
        }
        hosts = {h for item in routes["routers"].values() for h in item["hosts"]}
        if (alias != current_alias and current_alias in targets) or (
            host != current_host and current_host in hosts
        ):
            broken.append(name)
    if not broken:
        return Check(
            "route_change",
            "PASS",
            f"no installed route depends on the current alias {current_alias} or name {current_host}",
        )
    blocking = [n for n in broken if n not in retire]
    detail = (
        f"deploying changes the gateway's alias ({current_alias} -> {alias}) or name "
        f"({current_host} -> {host}), which stops {', '.join(broken)} from routing"
    )
    if blocking:
        return Check(
            "route_change",
            "FAIL",
            detail + ". Keep the deployment's current alias and name, or, once the decision "
            "to retire that route is recorded on the rollout's tracking issue, pass "
            '--retire-route for it (docs/source/multi-environment.md, "Current Main layout")',
        )
    return Check("route_change", "WARN", detail + "; retiring it as recorded")


def host_routes(run: Runner) -> list[dict] | None:
    if not shutil.which("ip") and run is run_command:
        return None
    try:
        result = run(["ip", "-json", "-4", "route", "show", "table", "all"])
    except DockerError:
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout or "[]")
    except ValueError:
        return None


def preflight(args, docker: Docker, environ: dict[str, str]) -> int:
    values, checks = settings(args.env_file, environ)
    profiles = {p.strip() for p in values.get("COMPOSE_PROFILES", "").split(",") if p.strip()}
    networks = docker.networks()
    checks += check_origin(values, args.project, networks, host_routes(docker.run))
    # `*` enables every profile, this one included.
    public_grpc = bool(profiles & {"public-grpc", "*"})
    if public_grpc:
        checks += check_gateway(values, args.project, networks, docker, args.traefik_container)
    else:
        checks.append(
            Check("public_grpc", "SKIP", "profile public-grpc is off; gateway settings not checked")
        )
    checks += check_isolation(values, args.project, docker, networks, public_grpc, args.env_file)
    checks.append(database_tls_check(values, profiles))
    syntax = env_file_syntax_check(args.env_file)
    if syntax is not None:
        checks.append(syntax)
    checks.append(compose_version_check(docker, not args.allow_unpinned_images))
    images, source = deployed_image_settings(
        values, args.env_file, environ, args.allow_unpinned_images
    )
    checks.append(source)
    checks.append(image_pinning_check(images, args.allow_unpinned_images))
    checks.append(
        image_revision_check(
            images, docker, args.env_file, args.allow_unpinned_images, args.channel, environ
        )
    )
    checks.append(image_bundle_check(images, args.images, args.allow_unpinned_images))
    checks.append(
        compose_config_check(
            images,
            deployment_channel(args.env_file, environ)[0],
            args.env_file,
            args.project,
            docker,
            not args.allow_unpinned_images,
            environ,
            values.get("NEST_GRPC_ORIGIN_IP_RANGE", "") if public_grpc else None,
        )
    )
    stale = stale_internal_ca_check(values, profiles, args.project, docker)
    if stale is not None:
        checks.append(stale)
    checks.append(service_execution_check(values))
    checks += check_routes(values, args.traefik_dynamic_dir, public_grpc)
    if public_grpc:
        change = check_route_change(
            values, args.project, docker, args.traefik_dynamic_dir, args.retire_route or ()
        )
        if change is not None:
            checks.append(change)
    emit(checks, args.json)
    return 1 if any(c.status == "FAIL" for c in checks) else 0


def parse_time(value: str) -> float | None:
    """Seconds since the epoch for a Docker timestamp (RFC 3339, nanoseconds), or
    `None` for an empty or never-set one."""
    if not value or value.startswith("0001-01-01"):
        return None
    text = value.strip().replace("Z", "+00:00")
    match = re.match(r"^(.*T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", text)
    if match:
        # Python before 3.11 accepts only 3 or 6 fractional digits.
        digits = (match.group(2) or ".")[1:]
        fraction = "." + (digits + "000000")[:6] if digits else ""
        text = match.group(1) + fraction + match.group(3)
    moment = datetime.datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment.timestamp()


@dataclass
class MigrateState:
    id: str
    name: str
    # completed, failed, running, waiting-dependency, pending, stuck-created, other
    state: str
    exit_code: int
    created: str
    started: str
    finished: str
    replacement: bool = False
    detail: str = ""
    logs: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        data = dict(self.__dict__)
        data["id"] = self.id[:12]
        if not self.logs:
            data.pop("logs")
        return data

    def finished_after(self, moment: float) -> bool:
        finished = parse_time(self.finished)
        return finished is not None and finished >= moment


def dependency_health(docker: Docker, project: str) -> str | None:
    """Health of this project's PostgreSQL (`migrate` waits for it to be healthy), or
    `None` when the project has none (an external database)."""
    found = sorted(docker.containers(project, "postgres"), key=lambda c: c.get("Created", ""))
    if not found:
        return None
    state = found[-1].get("State") or {}
    health = (state.get("Health") or {}).get("Status")
    return health or state.get("Status") or "unknown"


def classify(
    container: dict,
    *,
    now: float | None = None,
    dependency: str | None = None,
    min_age: float = DEFAULT_MIN_AGE,
) -> MigrateState:
    state = container.get("State") or {}
    status = state.get("Status", "")
    name = container.get("Name", "").lstrip("/")
    started = state.get("StartedAt", "")
    finished = state.get("FinishedAt", "")
    prefix = name.split("_", 1)[0]
    replacement = "_" in name and len(prefix) == 12 and all(c in "0123456789abcdef" for c in prefix)
    exit_code = int(state.get("ExitCode", 0) or 0)
    created_at = parse_time(container.get("Created", ""))
    age = None if created_at is None else (time.time() if now is None else now) - created_at
    if status == "created" and not state.get("Pid") and started in ("", NEVER_STARTED):
        if dependency is not None and dependency != "healthy":
            kind, detail = (
                "waiting-dependency",
                (
                    f"not started yet: PostgreSQL is {dependency}, and Compose starts migrate "
                    "once it is healthy; check the postgres container if this lasts"
                ),
            )
        elif age is None or age < min_age:
            kind, detail = (
                "pending",
                "created recently and not started yet; Compose normally starts it within seconds",
            )
        else:
            kind, detail = (
                "stuck-created",
                (
                    f"created {age:.0f} s ago but never started (PID 0) although "
                    f"{'PostgreSQL is healthy' if dependency else 'it waits on nothing'}; "
                    "Compose waits on it forever"
                ),
            )
    elif status == "exited" and exit_code == 0:
        kind, detail = "completed", "nest-db upgrade finished"
    elif status in ("exited", "dead"):
        kind, detail = "failed", f"exited {exit_code}; the Controller will not start"
    elif status in ("running", "restarting"):
        kind, detail = "running", "nest-db upgrade is running"
    else:
        kind, detail = "other", f"state {status}"
    if replacement:
        detail += "; its name carries Compose's replacement prefix (an interrupted recreate)"
    return MigrateState(
        id=container.get("Id", ""),
        name=name,
        state=kind,
        exit_code=exit_code,
        created=container.get("Created", ""),
        started=started,
        finished=finished,
        replacement=replacement,
        detail=detail,
    )


def migrate_states(
    docker: Docker, project: str, min_age: float = DEFAULT_MIN_AGE, now: float | None = None
) -> list[MigrateState]:
    containers = docker.containers(project, "migrate")
    dependency = dependency_health(docker, project) if containers else None
    states = [classify(c, now=now, dependency=dependency, min_age=min_age) for c in containers]
    return sorted(states, key=lambda s: s.created)


def verdict(states: list[MigrateState]) -> int:
    if not states:
        return 6
    kinds = {s.state for s in states}
    if "stuck-created" in kinds:
        return 3
    newest = states[-1]
    if newest.state == "failed":
        return 4
    if newest.state in ("running", "waiting-dependency", "pending"):
        return 5
    return 0 if newest.state == "completed" else 1


def migrate_status(args, docker: Docker) -> int:
    states = migrate_states(docker, args.project, args.min_age)
    lines = min(max(args.logs, 0), MAX_LOG_LINES)
    for state in states:
        if lines and state.state in ("failed", "running"):
            try:
                state.logs = docker.logs(state.id, lines).splitlines()[-lines:]
            except DockerError as error:
                state.logs = [str(error)]
    if args.json:
        for state in states:
            print(json.dumps(state.as_dict(), sort_keys=True))
    else:
        if not states:
            print(f"no migrate container in project {args.project} (is the migrate profile on?)")
        for state in states:
            print(f"{state.state:<18} {state.name} ({state.id[:12]}): {state.detail}")
            for line in state.logs:
                print(f"    | {line}")
    code = verdict(states)
    if code == 3 and not args.json:
        print(
            f"Recover with: python3 scripts/nest-deploy-doctor.py recover-migrate --project {args.project}"
        )
    return code


def wait_migrate(
    args, docker: Docker, clock=time.monotonic, sleep=time.sleep, wall=time.time
) -> int:
    start = clock()
    since = parse_time(args.since) if args.since else wall()
    if since is None:
        raise ValueError(f"--since must be an RFC 3339 time, got {args.since!r}")
    stuck_since: dict[str, float] = {}
    while True:
        states = migrate_states(docker, args.project, args.min_age, now=wall())
        now = clock()
        stuck = [s for s in states if s.state == "stuck-created"]
        for state in stuck:
            stuck_since.setdefault(state.id, now)
            if now - stuck_since[state.id] >= args.stuck_after:
                print(f"stuck: {state.name} ({state.id[:12]}) {state.detail}")
                return 3
        if states and not stuck:
            newest = states[-1]
            # A previous deploy's container does not count: only one that finished
            # after `since` is this deploy's migration.
            if newest.finished_after(since) and newest.state == "completed":
                print(f"completed: {newest.name}")
                return 0
            if newest.finished_after(since) and newest.state == "failed":
                print(
                    f"failed: {newest.name} exited {newest.exit_code}; see migrate-status --logs 40"
                )
                return 4
        if now - start >= args.timeout:
            print(
                f"timed out after {args.timeout:.0f} s without a migration that finished "
                "after --since; see migrate-status"
            )
            return 5
        sleep(args.interval)


def recover_migrate(args, docker: Docker, sleep=time.sleep) -> int:
    states = migrate_states(docker, args.project, args.min_age)
    stuck = [s for s in states if s.state == "stuck-created"]
    if not stuck:
        waiting = [s for s in states if s.state in ("waiting-dependency", "pending")]
        if waiting:
            print(
                f"nothing to recover: {waiting[0].name} is {waiting[0].state}: {waiting[0].detail}"
            )
        else:
            print("nothing to recover: no migrate container is stuck in Created")
        return verdict(states) if states else 6
    # Give Compose time to start it if PostgreSQL has only just become healthy.
    sleep(args.settle)
    dependency = dependency_health(docker, args.project)
    failed_reads = 0

    def failed_read(target: MigrateState, detail: str) -> None:
        print(
            f"nest-deploy-doctor: could not re-read {target.name} before removing it: "
            f"{detail}; run migrate-status, then recover-migrate again",
            file=sys.stderr,
        )

    for state in stuck:
        # Re-read just before acting: the container must still be the same,
        # never-started migrate container of this project, still stuck.
        try:
            fresh, fresh_failure = docker.container(state.id)
        except DockerError as error:
            fresh, fresh_failure = None, str(error)
        malformed = False
        if fresh is not None:
            fresh_state = fresh.get("State")
            fresh_config = fresh.get("Config")
            fresh_labels = fresh_config.get("Labels") if isinstance(fresh_config, dict) else None
            malformed = (
                fresh.get("Id") != state.id
                or not isinstance(fresh.get("Created"), str)
                or not isinstance(fresh_config, dict)
                or not isinstance(fresh_labels, dict)
                or not isinstance(fresh_state, dict)
                or not all(key in fresh_state for key in ("Status", "Pid", "StartedAt"))
                or not isinstance(fresh_state.get("Status"), str)
                or not isinstance(fresh_state.get("Pid"), int)
                or isinstance(fresh_state.get("Pid"), bool)
                or not isinstance(fresh_state.get("StartedAt"), str)
            )
        if malformed:
            fresh_failure = command_failure(
                ["docker", "container", "inspect", state.id],
                reason=UNUSABLE_ANSWER,
            )
        if fresh_failure:
            failed_read(state, fresh_failure)
            failed_reads += 1
            continue
        labels = ((fresh or {}).get("Config") or {}).get("Labels") or {}
        if (
            fresh is None
            or labels.get("com.docker.compose.project") != args.project
            or labels.get("com.docker.compose.service") != "migrate"
            or classify(fresh, dependency=dependency, min_age=args.min_age).state != "stuck-created"
        ):
            print(f"skipped {state.name}: it changed since it was listed")
            continue
        fresh_state = fresh["State"]
        if (
            fresh_state["Status"] != "created"
            or fresh_state["Pid"] != 0
            or fresh_state["StartedAt"] != NEVER_STARTED
        ):
            failed_read(
                state,
                command_failure(
                    ["docker", "container", "inspect", state.id],
                    reason=UNUSABLE_ANSWER,
                ),
            )
            failed_reads += 1
            continue
        command = f"docker rm {state.id[:12]}"
        if not args.apply:
            print(f"would run: {command}   # {state.name}, never started")
            continue
        docker.remove(state.id)
        print(f"removed {state.name} ({state.id[:12]}), which never started")
    if failed_reads:
        return 2
    if args.apply:
        print(
            "Deploy again (Dokploy: Deploy). Compose creates a new migrate container and the "
            "Controller starts only after nest-db upgrade succeeds."
        )
    else:
        print("Nothing changed. Rerun with --apply to remove it.")
    return 0


MIN_SECRET_LENGTH = 16


def read_secret(stdin=None, prompt=None) -> list[str]:
    """The values to look for: one typed without echo on a terminal, or one per line
    of standard input (for example piped over SSH from the client's credential store).
    Never a command-line argument."""
    import getpass

    stream = stdin or sys.stdin
    if stream.isatty():
        values = [(prompt or getpass.getpass)("Value to look for (not echoed): ")]
    else:
        values = stream.read().splitlines()
    return [v.strip() for v in values if v.strip()]


def log_leak_check(args, docker: Docker, stdin=None, prompt=None) -> int:
    if args.canary:
        needles = [args.canary]
    else:
        needles = read_secret(stdin, prompt)
        if not needles or any(len(n) < MIN_SECRET_LENGTH for n in needles):
            print(
                f"nest-deploy-doctor: give each full value (at least {MIN_SECRET_LENGTH} "
                "characters) on its own line of standard input; nothing was searched",
                file=sys.stderr,
            )
            return 2
    containers = docker.project_containers(args.project)
    wanted = set(args.service or [])
    selected = [
        c
        for c in containers
        if not wanted
        or ((c.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.service") in wanted
    ]
    found_services = {
        ((c.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.service")
        for c in selected
    }
    if not selected or (wanted - found_services):
        missing = ", ".join(sorted(wanted - found_services)) or "any service"
        print(
            f"nest-deploy-doctor: no container for {missing} in project {args.project}",
            file=sys.stderr,
        )
        return 2
    leaked = 0
    for container in sorted(selected, key=lambda c: c.get("Name", "")):
        name = container.get("Name", "").lstrip("/")
        # Read failures raise DockerError (exit 2): an unreadable log is never "clean".
        text = docker.full_logs(container["Id"], args.since)
        count = sum(text.count(needle) for needle in needles)
        leaked += count
        print(f"{'LEAK' if count else 'PASS'} {name}: {count} occurrence(s)")
    if leaked:
        print(
            "The value appears in these logs. Do not copy or share them. Revoke the session "
            "(docs/source/hosted-rollout.md, R5), then follow the leak steps there."
        )
        return 1
    return 0


# --- gateway-runtime (#109) -------------------------------------------------------

GENERIC_UPSTREAM_NAMES = ("controller",)
RUNTIME_ENV = ("NEST_GRPC_UPSTREAM", "NEST_GRPC_TRUSTED_PROXIES", "NEST_GRPC_ALLOWED_PEERS")
PROBE_SECONDS = 4


def container_env(container: dict, keys: Sequence[str]) -> dict[str, str]:
    """Only the named variables of a container's environment; nothing else is kept."""
    found = {}
    for item in (container.get("Config") or {}).get("Env") or []:
        key, _, value = item.partition("=")
        if key in keys:
            found[key] = value
    return found


def _attachments(container: dict) -> dict[str, dict]:
    return (container.get("NetworkSettings") or {}).get("Networks") or {}


def _addresses(container: dict) -> dict[str, str]:
    """Network name -> the container's IPv4 address on it."""
    return {
        name: a.get("IPAddress", "")
        for name, a in _attachments(container).items()
        if a.get("IPAddress")
    }


def _all_addresses(container: dict) -> dict[str, list]:
    """Network name -> every address of the container on it, both families
    (`IPAddress`, `GlobalIPv6Address`, `LinkLocalIPv6Address`), IPv4-mapped ones as IPv4."""
    found: dict[str, list] = {}
    for name, attachment in _attachments(container).items():
        for key in ("IPAddress", "GlobalIPv6Address", "LinkLocalIPv6Address"):
            text = attachment.get(key) or ""
            if not text:
                continue
            try:
                found.setdefault(name, []).append(_canonical(ipaddress.ip_address(text)))
            except ValueError:
                continue
    return found


def _dns_names(attachment: dict) -> set[str]:
    return set(attachment.get("DNSNames") or []) | set(attachment.get("Aliases") or [])


def _canonical(address: ipaddress.IPv4Address | ipaddress.IPv6Address):
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def parse_proc_net(text: str, byteorder: str = sys.byteorder) -> list[tuple]:
    """
    Established TCP sockets from /proc/net/tcp and /proc/net/tcp6 text, as
    `(local address, local port, remote address, remote port, inode)`. The kernel
    prints each 32-bit word of an address in host byte order; IPv4-mapped IPv6
    addresses are returned as IPv4, as the Controller's guard sees them.
    """
    sockets = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 10 or fields[3] != "01" or ":" not in fields[1]:
            continue
        try:
            ends = []
            for end in fields[1:3]:
                hex_address, hex_port = end.split(":")
                raw = bytes.fromhex(hex_address)
                if byteorder == "little":
                    raw = b"".join(raw[i : i + 4][::-1] for i in range(0, len(raw), 4))
                ends.append((_canonical(ipaddress.ip_address(raw)), int(hex_port, 16)))
            inode = int(fields[9])
        except ValueError:
            continue
        sockets.append((ends[0][0], ends[0][1], ends[1][0], ends[1][1], inode))
    return sockets


# Both tables are required where the kernel has them: /proc/net/tcp6 may be absent
# (no IPv6), but a table that exists and cannot be read fails the check.
SOCKET_TABLES = (
    "cat /proc/net/tcp || exit 3; if [ -e /proc/net/tcp6 ]; then cat /proc/net/tcp6 || exit 4; fi"
)
# Prints `probe socket:[INODE]` for the probe holding fd 3 whose command line carries
# the token, then the socket tables.
PROBE_SOCKET = (
    "for p in /proc/[0-9]*; do "
    'if tr "\\0" " " < "$p/cmdline" 2>/dev/null | grep -q -- "$1"; then '
    'link=$(readlink "$p/fd/3" 2>/dev/null) '
    '&& case "$link" in socket:*) echo "probe $link";; esac; fi; done; ' + SOCKET_TABLES
)


def _read_sockets(
    docker: Docker, container_id: str, token: str | None = None
) -> tuple[tuple[list[tuple], set[int]] | None, str | None]:
    """The container's established sockets and, with `token`, the inodes the probe
    holds; `None` when a table cannot be read, with a safe failure report when the
    command failed (step and exit code only: it runs a script in the container)."""
    if token is None:
        command = ["sh", "-c", SOCKET_TABLES]
    else:
        command = ["sh", "-c", PROBE_SOCKET, "sockets", token]
    argv = ["docker", "exec", container_id, *command]
    result = docker.exec(container_id, command)
    if result.returncode != 0:
        return None, command_failure(argv, result.returncode)
    if "local_address" not in result.stdout:
        return None, None
    inodes = set()
    for match in re.finditer(r"^probe socket:\[(\d+)\]$", result.stdout, re.MULTILINE):
        inodes.add(int(match.group(1)))
    return (parse_proc_net(result.stdout), inodes), None


def _one_running(docker: Docker, project: str, service: str) -> tuple[dict | None, Check | None]:
    found = docker.containers(project, service)
    running = [c for c in found if (c.get("State") or {}).get("Status") == "running"]
    if len(running) == 1:
        return running[0], None
    if not running:
        states = ", ".join((c.get("State") or {}).get("Status", "?") for c in found) or "none"
        detail = f"no running {service} container in project {project} (found: {states})"
    else:
        detail = (
            f"{len(running)} running {service} containers in project {project}; a stale "
            "container from an earlier deploy is still up. Remove it, then rerun"
        )
    return None, Check(f"{service}_container", "FAIL", detail)


def origin_attachment(docker: Docker, origin_name: str, gateway: dict, controller_origin: str):
    """What Docker really gave grpc-origin and the gateway (#494). A Compose that keeps an
    old network leaves a new range without effect; one that reattaches the gateway to a
    recreated network gives it any free address. Both containers stay healthy."""
    recreate = (
        "remove the Controller's and the gateway's containers and this network, then deploy "
        "(docs/source/deployment-recovery.md)"
    )
    checks = []
    attached = _attachments(gateway)[origin_name]
    actual = attached["IPAddress"]
    fixed = (attached.get("IPAMConfig") or {}).get("IPv4Address")
    if not fixed:
        problem = f"the gateway has no fixed address on {origin_name}, only {actual} for now"
    elif fixed != actual:
        problem = f"the gateway has {actual} on {origin_name}, not its fixed address {fixed}"
    else:
        problem = None
    checks.append(
        Check("origin_address", "FAIL", f"{problem}; {recreate}")
        if problem
        else Check("origin_address", "PASS", f"the gateway has its fixed address {fixed}")
    )

    network, network_failure = docker.network(origin_name)
    ranges = [
        ipaddress.ip_network(config["IPRange"])
        for config in ((network or {}).get("IPAM") or {}).get("Config") or []
        if config.get("IPRange")
    ]
    label = ((gateway.get("Config") or {}).get("Labels") or {}).get(ORIGIN_LABEL, "")
    configured = dict(part.partition("=")[::2] for part in label.split()).get("range")
    reserved = ipaddress.ip_address(fixed) if fixed else None
    if network is None:
        if network_failure:
            problem = f"could not inspect {origin_name}; {network_failure}"
        else:
            problem = f"cannot inspect {origin_name}"
    elif not ranges:
        problem = (
            f"{origin_name} has no address range, so Docker can give the gateway's "
            f"address to another container; set NEST_GRPC_ORIGIN_IP_RANGE, {recreate}"
        )
    elif configured not in (None, *map(str, ranges)):
        problem = (
            f"{origin_name} has the range {ranges[0]}, but the deployment sets {configured}; "
            f"{recreate}"
        )
    elif reserved and any(reserved in found for found in ranges):
        problem = (
            f"{origin_name}'s range {ranges[0]} holds the gateway's address {reserved}; set "
            f"NEST_GRPC_ORIGIN_IP_RANGE to a range without it, {recreate}"
        )
    elif not any(ipaddress.ip_address(controller_origin) in found for found in ranges):
        problem = (
            f"the Controller has {controller_origin}, outside {origin_name}'s range "
            f"{ranges[0]}; {recreate}"
        )
    else:
        problem = None
    checks.append(
        Check("origin_range", "FAIL", problem)
        if problem
        else Check(
            "origin_range",
            "PASS",
            f"{origin_name} hands out only {ranges[0]}, where the Controller is",
        )
    )
    return checks


def gateway_address_clash(docker: Docker, project: str) -> Check | None:
    """Why a gateway that is not running cannot start: another container has the
    address its configuration asks for."""
    origin_name = f"{project}_grpc-origin"
    gateways = docker.containers(project, "grpc-gateway")
    network, network_failure = docker.network(origin_name)
    if network is None:
        if network_failure:
            return Check(
                "origin_gateway_free",
                "FAIL",
                f"could not inspect {origin_name}; {network_failure}",
            )
        return None
    own = {c["Id"] for c in gateways}
    for gateway in gateways:
        configured = (_attachments(gateway).get(origin_name) or {}).get("IPAMConfig") or {}
        address = configured.get("IPv4Address")
        holders = _holders(network, address, own) if address else []
        if holders:
            return gateway_held(address, origin_name, holders)
    return None


def private_path(
    docker: Docker,
    gateway_id: str,
    controller_id: str,
    host: str,
    port: int,
    *,
    origin: tuple,
    gateway_ips: set,
    controller_ips: set,
    origin_name: str,
    sleep: Callable[[float], None],
) -> Check:
    """
    Positive, correlated evidence of the private path. A silent TCP probe from the
    gateway to the upstream is identified by the socket it holds (its command line
    carries a fresh token). Its 4-tuple must run from the gateway's grpc-origin
    address to the Controller's grpc-origin address and port, and the Controller
    must hold the mirror of that tuple. Every other established connection between
    any gateway address and any Controller address on that port, in either table,
    must use the same two origin addresses. Anything that cannot be read or found fails.
    """
    gateway_origin, controller_origin = origin
    token = f"nest-doctor-probe-{uuid.uuid4().hex[:12]}"
    probe = [
        "bash",
        "-c",
        # `; :` keeps this bash, whose command line carries the token, holding fd 3;
        # otherwise bash replaces itself with the final `sleep`.
        f'exec 3<>"/dev/tcp/$1/$2" && sleep {PROBE_SECONDS}; :',
        token,
        host,
        str(port),
    ]
    launched = docker.exec(gateway_id, probe, detach=True)
    if launched.returncode != 0:
        argv = ["docker", "exec", "--detach", gateway_id, *probe]
        return Check(
            "private_path",
            "FAIL",
            "could not start the probe in the gateway (needs bash); "
            f"{command_failure(argv, launched.returncode)}",
        )
    probe = mirror = None
    outgoing: list[tuple] = []
    incoming: list[tuple] = []
    for _ in range(PROBE_SECONDS * 2):
        sleep(0.5)
        (read_gateway, gateway_failure) = _read_sockets(docker, gateway_id, token)
        (read_controller, controller_failure) = _read_sockets(docker, controller_id)
        if read_gateway is None or read_controller is None:
            side = "gateway" if read_gateway is None else "Controller"
            failure = gateway_failure if read_gateway is None else controller_failure
            detail = (
                "could not read a socket table (/proc/net/tcp or an existing /proc/net/tcp6) "
                f"in the {side}"
            )
            if failure:
                detail += f"; {failure}"
            return Check("private_path", "FAIL", detail)
        (outgoing, inodes), (incoming, _) = read_gateway, read_controller
        probe = next((s for s in outgoing if s[4] in inodes), None)
        if probe is not None:
            mirror = next(
                (
                    s
                    for s in incoming
                    if (s[0], s[1], s[2], s[3]) == (probe[2], probe[3], probe[0], probe[1])
                ),
                None,
            )
            if mirror is not None:
                break
    if probe is None:
        return Check(
            "private_path",
            "FAIL",
            f"the probe never held a connection to {host}:{port}; the gateway cannot reach the "
            "Controller there",
        )
    expected = (gateway_origin, controller_origin, port)
    if (probe[0], probe[2], probe[3]) != expected:
        return Check(
            "private_path",
            "FAIL",
            f"the probe connected {probe[0]} -> {probe[2]}:{probe[3]}, not {gateway_origin} -> "
            f"{controller_origin}:{port} on {origin_name}",
        )
    if mirror is None:
        return Check(
            "private_path",
            "FAIL",
            f"the Controller holds no connection from {probe[0]}:{probe[1]}; it is not the "
            "endpoint the gateway reached",
        )
    wrong = set()
    expected_pair = (gateway_origin, controller_origin)
    for local, _, remote, rport, _ in outgoing:
        between = rport == port and local in gateway_ips and remote in controller_ips
        if between and (local, remote) != expected_pair:
            wrong.add(f"{local} -> {remote}")
    for local, lport, remote, _, _ in incoming:
        between = lport == port and remote in gateway_ips and local in controller_ips
        if between and (remote, local) != expected_pair:
            wrong.add(f"{remote} -> {local}")
    if wrong:
        return Check(
            "private_path",
            "FAIL",
            f"the gateway also reaches the Controller as {', '.join(sorted(wrong))}, not only "
            f"{gateway_origin} -> {controller_origin} on {origin_name}; the Controller would "
            "refuse it",
        )
    return Check(
        "private_path",
        "PASS",
        f"probe {probe[0]}:{probe[1]} -> {probe[2]}:{probe[3]} seen from both ends; every "
        f"gateway connection to the Controller is {gateway_origin} -> {controller_origin}",
    )


def edge_alias_runtime(docker: Docker, gateway: dict, origin_name: str) -> Check:
    """The running gateway answers to its NEST_GRPC_EDGE_ALIAS on the edge network,
    and no other container there does, so Traefik's route reaches this gateway only
    (#118)."""
    alias = container_env(gateway, ("NEST_GRPC_EDGE_ALIAS",)).get(
        "NEST_GRPC_EDGE_ALIAS", DEFAULT_EDGE_ALIAS
    )
    problem = edge_alias_problem(alias)
    if problem:
        return Check("edge_alias", "FAIL", problem)
    edges = [n for n in _attachments(gateway) if n != origin_name]
    if len(edges) != 1:
        return Check(
            "edge_alias",
            "FAIL",
            f"the gateway joins {', '.join(edges) or 'no network'} besides {origin_name}; "
            "expected exactly the edge network",
        )
    edge = edges[0]
    if alias not in _dns_names(_attachments(gateway)[edge]):
        return Check(
            "edge_alias",
            "FAIL",
            f"the gateway does not answer to NEST_GRPC_EDGE_ALIAS {alias} on {edge}; redeploy "
            "it from the current compose.dokploy.yaml",
        )
    network = next((n for n in docker.networks() if n.get("Name") == edge), None)
    attached, problems = network_attachments(docker, network)
    others = []
    for container in attached:
        if container.get("Id") == gateway.get("Id"):
            continue
        if alias in _dns_names(_attachments(container).get(edge) or {}):
            others.append(container.get("Name", "?").lstrip("/"))
    if others:
        return Check(
            "edge_alias",
            "FAIL",
            f"{alias} on {edge} also names {', '.join(sorted(others))}, so Traefik's route "
            "resolves to more than one gateway; give each deployment a unique "
            "NEST_GRPC_EDGE_ALIAS (docs/source/multi-environment.md)"
            + (f". Also {unchecked_detail(edge, problems)}" if problems else ""),
        )
    if problems:
        return Check("edge_alias", "FAIL", unchecked_detail(edge, problems))
    return Check("edge_alias", "PASS", f"{alias} names only this gateway on {edge}")


EDGE_ENV = (
    "NEST_GRPC_EDGE_PROXY",
    "NEST_GRPC_EDGE_PROXY_NAME",
    "NEST_GRPC_EDGE_PROXY_REFRESH",
    "NEST_GRPC_ADMIN_PORT",
    "NEST_GRPC_RUN_DIR",
)


def watcher_freshness(state: dict[str, str], refresh_text: str, now: float) -> str | None:
    """Why the gateway's edge watcher is not known to be running, or None: its last
    `ok` must be within three refresh intervals (at least 30 s), the same window as
    `gateway-entrypoint.sh --health`, so a watcher that stopped is not taken as live."""
    refresh = int(refresh_text) if refresh_text.isdigit() and 1 <= int(refresh_text) <= 300 else 10
    window = max(30, 3 * refresh)
    checked = state.get("checked", "")
    if not checked.isdigit():
        return f"the gateway's edge watcher state has no valid time ({checked or 'none'})"
    age = int(now) - int(checked)
    if age > window:
        return (
            f"the gateway's edge watcher last confirmed the peer {age} s ago (more than "
            f"{window} s): it has stopped, so the next move of the edge proxy is not followed"
        )
    return None


# One HTTP/1.1 GET to Envoy's admin port on the gateway's loopback, with bash's
# /dev/tcp: the Envoy image has no curl, and the admin server refuses HTTP/1.0.
ADMIN_GET = (
    'exec 3<>"/dev/tcp/127.0.0.1/$1" || exit 3; '
    'printf "GET %s HTTP/1.1\\r\\nHost: localhost\\r\\nConnection: close\\r\\n\\r\\n" "$2" >&3; '
    "cat <&3"
)
RBAC_PRINCIPAL = re.compile(
    r'direct_remote_ip:\s*\{\s*address_prefix:\s*"([^"]+)",\s*prefix_len:\s*(\d+)'
)


def http_body(response: str) -> str | None:
    """The body of a 200 HTTP/1.1 response, de-chunked; None for anything else. Line
    ends are normalised to LF first (the runner reads output as text, which already
    turns CRLF into LF), so chunk sizes count an ASCII body such as Envoy's JSON."""
    text = response.replace("\r\n", "\n")
    head, separator, body = text.partition("\n\n")
    lines = head.split("\n")
    if not separator or len(lines[0].split()) < 2 or lines[0].split()[1] != "200":
        return None
    if not any(line.lower().replace(" ", "") == "transfer-encoding:chunked" for line in lines[1:]):
        return body
    out, rest = [], body
    while True:
        size_text, separator, rest = rest.partition("\n")
        try:
            size = int(size_text.split(";")[0].strip(), 16)
        except ValueError:
            return None
        if not separator:
            return None
        if size == 0:
            return "".join(out)
        if len(rest) < size + 1 or rest[size] != "\n":
            return None
        out.append(rest[:size])
        rest = rest[size + 1 :]


def _host_network(text: str):
    """`address/prefix` as a network, only if it is one host (/32 or /128)."""
    network = ipaddress.ip_network(text, strict=True)
    if network.prefixlen != network.max_prefixlen:
        raise ValueError(f"{text} is not a single host")
    return network


def _edge_peers_result(
    docker: Docker, gateway_id: str, admin: str
) -> tuple[list[str] | None, str | None]:
    """The enforced edge peers and, when the probe command failed, its safe report
    (step and exit code, no command)."""
    command = ["bash", "-c", ADMIN_GET, "admin", admin, "/config_dump"]
    argv = ["docker", "exec", gateway_id, *command]
    result = docker.exec(gateway_id, command)
    if result.returncode != 0:
        return None, command_failure(argv, result.returncode)
    body = http_body(result.stdout)
    if body is None:
        return None, None
    try:
        dump = json.loads(body)
    except ValueError:
        return None, None
    filters = [
        entry
        for config in dump.get("configs") or []
        if isinstance(config, dict)
        for entry in config.get("ecds_filters") or []
    ]
    peers = []
    found = False
    for config in filters:
        ecds = config.get("ecds_filter") or {}
        if ecds.get("name") != "edge_rbac":
            continue
        found = True
        policies = (((ecds.get("typed_config") or {}).get("rules") or {}).get("policies")) or {}
        for policy in policies.values():
            for principal in policy.get("principals") or [{}]:
                ip = principal.get("direct_remote_ip")
                if ip is None:
                    peers.append(f"non-address principal {json.dumps(principal)[:80]}")
                    continue
                peers.append(f"{ip.get('address_prefix')}/{ip.get('prefix_len', 0)}")
    return (peers if found else None), None


def enforced_edge_peers(docker: Docker, gateway_id: str, admin: str) -> list[str] | None:
    """The `direct_remote_ip` principals of the edge RBAC filter Envoy has in effect,
    from its admin config dump; None when it cannot be read or Envoy has no such
    filter (a gateway from before the filter moved to edge-rbac.yaml). The whole dump
    is read: Envoy keeps one ECDS dump per filter type (the HTTP edge gate's comes
    first), and `?resource=ecds_filters` would return only one of them."""
    return _edge_peers_result(docker, gateway_id, admin)[0]


def edge_proxy_runtime(docker: Docker, gateway: dict, origin_name: str) -> Check:
    """
    The RBAC peer Envoy actually enforces is the edge proxy's current address (the
    2026-12-06 outage: Traefik was recreated, its address moved, and the gateway kept
    admitting the old one). Compares, on the gateway's edge network: the one container
    that answers to the edge name (NEST_GRPC_EDGE_PROXY_NAME, or dokploy-traefik),
    what that name resolves to inside the gateway, the peer rendered into
    edge-rbac.yaml, the peer in Envoy's admin config dump, and, when the gateway
    follows the name, its watcher's state.
    """
    env = container_env(gateway, EDGE_ENV)
    pinned = env.get("NEST_GRPC_EDGE_PROXY", "")
    name = env.get("NEST_GRPC_EDGE_PROXY_NAME") or DEFAULT_EDGE_PROXY_NAME
    run_dir = env.get("NEST_GRPC_RUN_DIR") or DEFAULT_GATEWAY_RUN_DIR
    admin = env.get("NEST_GRPC_ADMIN_PORT") or DEFAULT_GATEWAY_ADMIN_PORT
    mode = f"pinned by NEST_GRPC_EDGE_PROXY={pinned}" if pinned else f"following {name}"
    edges = [n for n in _attachments(gateway) if n != origin_name]
    if len(edges) != 1:
        return Check(
            "edge_proxy_runtime",
            "FAIL",
            f"the gateway joins {', '.join(edges) or 'no network'} besides {origin_name}; "
            "expected exactly the edge network",
        )
    edge = edges[0]
    network = next((n for n in docker.networks() if n.get("Name") == edge), None)
    attached, problems = network_attachments(docker, network)
    if problems:
        return Check("edge_proxy_runtime", "FAIL", unchecked_detail(edge, problems))
    holders = edge_name_holders(attached, edge, name, gateway.get("Id") or "")
    if len(holders) != 1:
        shown = ", ".join(sorted((c.get("Name") or "?").lstrip("/") for c in holders))
        return Check(
            "edge_proxy_runtime",
            "FAIL",
            f"{name} names {len(holders)} containers on {edge}"
            + (f" ({shown})" if shown else "")
            + "; expected exactly the edge proxy (pass the name as NEST_GRPC_EDGE_PROXY_NAME)",
        )
    attachment = _attachments(holders[0])[edge]
    actual = attachment.get("IPAddress") or attachment.get("GlobalIPv6Address") or ""
    try:
        expected = _host_network(f"{actual}/{32 if '.' in actual else 128}")
    except ValueError:
        return Check("edge_proxy_runtime", "FAIL", f"{name} has no usable address on {edge}")
    holder = (holders[0].get("Name") or name).lstrip("/")

    problems = []
    rbac_path = f"{run_dir}/edge/edge-rbac.yaml"
    rbac_argv = ["docker", "exec", gateway["Id"], "cat", rbac_path]
    rendered_text = docker.exec(gateway["Id"], ["cat", rbac_path])
    rendered = None
    rbac_failure = None
    if rendered_text.returncode == 0:
        rendered = [f"{a}/{p}" for a, p in RBAC_PRINCIPAL.findall(rendered_text.stdout)]
    else:
        rbac_failure = command_failure(rbac_argv, rendered_text.returncode)
    enforced, enforced_failure = _edge_peers_result(docker, gateway["Id"], admin)
    if enforced is None:
        detail = (
            f"could not read the RBAC peer in effect from Envoy's admin port {admin} in the gateway"
        )
        if enforced_failure:
            detail += f"; {enforced_failure}"
        detail += (
            "; redeploy it from the current deploy/public-grpc (the RBAC filter is loaded "
            "from edge-rbac.yaml)"
        )
        return Check("edge_proxy_runtime", "FAIL", detail)
    if enforced != [str(expected)]:
        problems.append(
            f"Envoy admits {', '.join(enforced) or 'no peer'} but {holder} is {expected} on "
            f"{edge}, so every connection from Traefik is refused"
        )
    if rendered is None:
        detail = f"could not read {rbac_path} in the gateway"
        if rbac_failure:
            detail += f"; {rbac_failure}"
        problems.append(detail)
    elif rendered != enforced:
        problems.append(
            f"edge-rbac.yaml has {', '.join(rendered) or 'no peer'} but Envoy enforces "
            f"{', '.join(enforced) or 'none'}: Envoy refused the file or has not reloaded it"
        )
    if not pinned:
        getent_argv = ["docker", "exec", gateway["Id"], "getent", "ahosts", name]
        resolved = docker.exec(gateway["Id"], ["getent", "ahosts", name])
        if resolved.returncode != 0:
            problems.append(
                f"{name} could not be resolved inside the gateway; "
                f"{command_failure(getent_argv, resolved.returncode)}"
            )
        else:
            addresses = sorted(
                {line.split()[0] for line in resolved.stdout.splitlines() if line.split()}
            )
            if addresses != [str(expected.network_address)]:
                problems.append(
                    f"{name} resolves inside the gateway to {', '.join(addresses) or 'nothing'}, "
                    f"not only {expected.network_address}"
                )
        state_path = f"{run_dir}/edge-proxy.state"
        state_argv = ["docker", "exec", gateway["Id"], "cat", state_path]
        state_text = docker.exec(gateway["Id"], ["cat", state_path])
        state = {}
        state_failure = None
        if state_text.returncode == 0:
            state = dict(
                line.split("=", 1) for line in state_text.stdout.splitlines() if "=" in line
            )
        else:
            state_failure = command_failure(state_argv, state_text.returncode)
        if state.get("status") != "ok":
            detail = f"the gateway's edge watcher reports {state.get('status') or 'no state'}"
            if state.get("reason"):
                detail += f": {state['reason']}"
            if state_failure:
                detail += f"; {state_failure}"
            problems.append(detail)
        else:
            stale = watcher_freshness(
                state, env.get("NEST_GRPC_EDGE_PROXY_REFRESH", ""), time.time()
            )
            if stale:
                problems.append(stale)
    elif enforced != [str(expected)]:
        problems.append(
            f"unset NEST_GRPC_EDGE_PROXY so the gateway follows {name}, or set it to {expected}, "
            "and recreate the gateway"
        )
    if problems:
        return Check("edge_proxy_runtime", "FAIL", f"{mode}: " + "; ".join(problems))
    return Check(
        "edge_proxy_runtime",
        "PASS",
        f"Envoy admits only {expected}, which is {holder} on {edge} ({mode})",
    )


def gateway_runtime(args, docker: Docker, sleep: Callable[[float], None] | None = None) -> int:
    sleep = sleep or time.sleep
    checks: list[Check] = []
    gateway, problem = _one_running(docker, args.project, "grpc-gateway")
    controller, problem2 = _one_running(docker, args.project, "controller")
    checks += [c for c in (problem, problem2) if c]
    if gateway is None or controller is None:
        clash = gateway_address_clash(docker, args.project) if gateway is None else None
        if clash is not None:
            checks.append(clash)
        emit(checks, args.json)
        return 1
    started = parse_time((gateway.get("State") or {}).get("StartedAt", ""))
    controller_started = parse_time((controller.get("State") or {}).get("StartedAt", ""))
    if started and controller_started and controller_started > started:
        checks.append(
            Check(
                "containers",
                "WARN",
                "the Controller was (re)started after the gateway; the gateway's start-up "
                "resolution check predates it, so the checks below are what count",
            )
        )
    else:
        checks.append(Check("containers", "PASS", "one running gateway and one running Controller"))

    origin_name = f"{args.project}_grpc-origin"
    gateway_networks = _addresses(gateway)
    controller_networks = _addresses(controller)
    gateway_origin = gateway_networks.get(origin_name)
    controller_origin = controller_networks.get(origin_name)
    if not gateway_origin or not controller_origin:
        missing = [
            n for n, a in (("gateway", gateway_origin), ("Controller", controller_origin)) if not a
        ]
        checks.append(
            Check(
                "origin_network", "FAIL", f"{' and '.join(missing)} not attached to {origin_name}"
            )
        )
        emit(checks, args.json)
        return 1
    checks.append(
        Check(
            "origin_network",
            "PASS",
            f"{origin_name}: gateway {gateway_origin}, Controller {controller_origin}",
        )
    )
    checks += origin_attachment(docker, origin_name, gateway, controller_origin)

    upstream = container_env(gateway, RUNTIME_ENV).get("NEST_GRPC_UPSTREAM", "")
    host, _, port_text = upstream.rpartition(":")
    if not host or not port_text.isdigit():
        checks.append(
            Check(
                "upstream_setting", "FAIL", f"gateway NEST_GRPC_UPSTREAM is {upstream or 'unset'}"
            )
        )
        emit(checks, args.json)
        return 1
    if host in GENERIC_UPSTREAM_NAMES or host == f"{args.project}-controller-1":
        checks.append(
            Check(
                "upstream_setting",
                "FAIL",
                f"NEST_GRPC_UPSTREAM is {upstream}: a name that resolves on every network the "
                "Controller joins, including Dokploy's edge network; use "
                "controller-grpc-origin:50051 from the current compose.dokploy.yaml",
            )
        )
    else:
        checks.append(Check("upstream_setting", "PASS", upstream))

    named_on = sorted(n for n, a in _attachments(controller).items() if host in _dns_names(a))
    if named_on == [origin_name]:
        checks.append(
            Check("upstream_alias", "PASS", f"{host} is a Controller name only on {origin_name}")
        )
    else:
        checks.append(
            Check(
                "upstream_alias",
                "FAIL",
                f"{host} is a Controller name on {', '.join(named_on) or 'no network'}; it must "
                f"be on {origin_name} only",
            )
        )

    getent_argv = ["docker", "exec", gateway["Id"], "getent", "ahosts", host]
    resolved = docker.exec(gateway["Id"], ["getent", "ahosts", host])
    if resolved.returncode != 0:
        checks.append(
            Check(
                "upstream_dns",
                "FAIL",
                f"{host} does not resolve inside the gateway; "
                f"{command_failure(getent_argv, resolved.returncode)}",
            )
        )
    else:
        addresses = sorted(
            {line.split()[0] for line in resolved.stdout.splitlines() if line.split()}
        )
        if not addresses:
            checks.append(
                Check("upstream_dns", "FAIL", f"{host} does not resolve inside the gateway")
            )
        elif addresses == [controller_origin]:
            checks.append(Check("upstream_dns", "PASS", f"{host} -> {controller_origin} only"))
        else:
            checks.append(
                Check(
                    "upstream_dns",
                    "FAIL",
                    f"{host} resolves inside the gateway to {', '.join(addresses)}; expected only "
                    f"{controller_origin} on {origin_name}",
                )
            )

    checks.append(edge_alias_runtime(docker, gateway, origin_name))
    checks.append(edge_proxy_runtime(docker, gateway, origin_name))

    controller_env = container_env(controller, RUNTIME_ENV)
    gateway_cidr = ipaddress.IPv4Network(f"{gateway_origin}/32")
    origin_ip = ipaddress.IPv4Address(gateway_origin)
    controller_ip = ipaddress.IPv4Address(controller_origin)
    gateway_all = _all_addresses(gateway)
    controller_all = _all_addresses(controller)
    gateway_ips = {a for addresses in gateway_all.values() for a in addresses}
    controller_ips = {a for addresses in controller_all.values() for a in addresses}
    # Every gateway address but its grpc-origin IPv4 one, in both families: an IPv6
    # allowlist entry admits a native IPv6 peer, so an IPv6 edge address counts too.
    other_gateway = sorted(gateway_ips - {origin_ip}, key=lambda a: (a.version, a))
    try:
        trusted = _cidrs(controller_env.get("NEST_GRPC_TRUSTED_PROXIES", ""))
        peers = _cidrs(controller_env.get("NEST_GRPC_ALLOWED_PEERS", ""))
    except ValueError as error:
        checks.append(
            Check("controller_trust", "FAIL", f"Controller setting does not parse: {error}")
        )
    else:
        problems = []
        if trusted != [gateway_cidr]:
            shown = ",".join(str(n) for n in trusted) or "unset"
            problems.append(f"NEST_GRPC_TRUSTED_PROXIES is {shown}, not {gateway_cidr}")
        if not any(gateway_cidr.subnet_of(p) for p in _ipv4(peers)):
            problems.append(f"NEST_GRPC_ALLOWED_PEERS does not admit {gateway_cidr}")
        for address in other_gateway:
            for name, networks in (
                ("NEST_GRPC_TRUSTED_PROXIES", trusted),
                ("NEST_GRPC_ALLOWED_PEERS", peers),
            ):
                if any(address.version == n.version and address in n for n in networks):
                    problems.append(
                        f"{name} admits the gateway's non-origin address {address}; never widen it "
                        "to the edge network"
                    )
        if problems:
            checks.append(Check("controller_trust", "FAIL", "; ".join(problems)))
        else:
            checks.append(Check("controller_trust", "PASS", f"trusts exactly {gateway_cidr}"))
    checks.append(
        private_path(
            docker,
            gateway["Id"],
            controller["Id"],
            host,
            int(port_text),
            origin=(origin_ip, controller_ip),
            gateway_ips=gateway_ips,
            controller_ips=controller_ips,
            origin_name=origin_name,
            sleep=sleep,
        )
    )
    emit(checks, args.json)
    return 1 if any(c.status == "FAIL" for c in checks) else 0


INTERNAL_CA_MODES = {
    # status key: (expected mode:owner[:group], what it is)
    "tls_dir": ("750:root:postgres", "server certificate volume"),
    "ca_dir": ("700:root", "CA key volume"),
    "ca_key": ("600:root", "CA key"),
    "leaf_key": ("600:postgres", "server key"),
    "trust": ("644:root", "clients' CA bundle"),
}
SERVED_FINGERPRINT = (
    "openssl s_client -starttls postgres -connect 127.0.0.1:5432 </dev/null 2>/dev/null"
    " | openssl x509 -noout -fingerprint -sha256"
)


def internal_ca_checks(
    status: dict[str, str], served: str | None, served_failure: str | None = None
) -> list[Check]:
    """The internal CA's state as `nest-postgres-tls status` reports it (#432): the
    volume and key modes, the server certificate's remaining lifetime and names, and
    whether the server presents it. Only modes, names, times and fingerprints."""
    checks = []
    override = status.get("mode") == "override"
    wrong = []
    for key, (expected, what) in INTERNAL_CA_MODES.items():
        if key == "trust" and override:
            continue
        found = status.get(key)
        if found != expected:
            wrong.append(f"{what} is {found or 'missing'}, not {expected}")
    checks.append(
        Check("internal_ca_modes", "FAIL", "; ".join(wrong))
        if wrong
        else Check("internal_ca_modes", "PASS", "CA keys 0700/0600 root; server key 0600 postgres")
    )
    try:
        left = int(status["leaf_seconds_left"])
        lifetime = int(status["leaf_lifetime"])
    except (KeyError, ValueError):
        return [*checks, Check("internal_ca_leaf", "FAIL", "no server certificate reported")]
    days = f"{left / 86400:.1f} days" if abs(left) >= 86400 else f"{left} s"
    if status.get("leaf_verifies") != "yes":
        checks.append(
            Check("internal_ca_leaf", "FAIL", "the server certificate is not from the active CA")
        )
    elif left <= 0:
        checks.append(Check("internal_ca_leaf", "FAIL", f"the server certificate expired ({days})"))
    elif left < lifetime // 4:
        # Reissued with a third left, looked at every twelfth of the lifetime at most.
        checks.append(
            Check(
                "internal_ca_leaf",
                "WARN",
                f"{days} left of {lifetime} s: it should have been reissued with a third left; "
                "check the postgres-tls logs",
            )
        )
    else:
        checks.append(Check("internal_ca_leaf", "PASS", f"{days} left, reissued with a third left"))
    try:
        ca_left = int(status["ca_seconds_left"])
    except (KeyError, ValueError):
        checks.append(Check("internal_ca_expiry", "FAIL", "no CA expiry reported"))
    else:
        # Leaves are capped at the CA's end, so warn a year (or two leaf lifetimes) ahead.
        margin = max(365 * 86400, 2 * lifetime)
        if ca_left <= 0:
            checks.append(
                Check("internal_ca_expiry", "FAIL", "the internal CA has expired; run rotate-ca")
            )
        elif ca_left < margin:
            checks.append(
                Check(
                    "internal_ca_expiry",
                    "WARN",
                    f"the internal CA expires in {ca_left / 86400:.0f} days; run "
                    "`nest-postgres-tls rotate-ca` (docs/source/database-tls.md, Rotate the CA)",
                )
            )
        else:
            checks.append(Check("internal_ca_expiry", "PASS", f"{ca_left / 86400:.0f} days left"))
    if status.get("rotation") == "interrupted":
        checks.append(
            Check(
                "internal_ca_rotation",
                "WARN",
                "an interrupted rotate-ca; run `nest-postgres-tls rotate-ca` again to finish "
                "it (docs/source/database-tls.md, Rotate the CA)",
            )
        )
    san = sorted(filter(None, status.get("leaf_san", "").split(",")))
    names = sorted(filter(None, status.get("names", "").split(",")))
    if "postgres" not in san or san != names:
        checks.append(
            Check(
                "internal_ca_san",
                "FAIL",
                f"the certificate gives {','.join(san) or 'no name'}, not {','.join(names)}",
            )
        )
    else:
        checks.append(Check("internal_ca_san", "PASS", "DNS:" + ", DNS:".join(san)))
    if override:
        checks.append(
            Check(
                "internal_ca_served",
                "SKIP",
                "NEST_POSTGRES_TLS_CERT overrides the internal CA; the server presents the "
                "operator's certificate",
            )
        )
    elif served is None:
        detail = "could not read the served certificate"
        if served_failure:
            detail += f"; {served_failure}"
        checks.append(Check("internal_ca_served", "FAIL", detail))
    elif served != status.get("leaf_fingerprint"):
        checks.append(
            Check(
                "internal_ca_served",
                "FAIL",
                "the server presents another certificate than the current one; it reloads "
                "within seconds of a rotation (postgres healthcheck), so check its health",
            )
        )
    else:
        checks.append(
            Check("internal_ca_served", "PASS", "the server presents the current certificate")
        )
    return checks


def database_tls_runtime(args, docker: Docker) -> int:
    """`database-tls-runtime`: the running internal CA and server (#432)."""
    issuer, problem = _one_running(docker, args.project, "postgres-tls")
    if issuer is None:
        emit([problem] if problem else [], args.json)
        return 1
    status_argv = ["docker", "exec", issuer["Id"], "nest-postgres-tls", "status"]
    result = docker.exec(issuer["Id"], ["nest-postgres-tls", "status"])
    if result.returncode != 0:
        emit(
            [
                Check(
                    "internal_ca_status",
                    "FAIL",
                    command_failure(
                        status_argv,
                        result.returncode,
                        step="nest-postgres-tls status",
                    ),
                )
            ],
            args.json,
        )
        return 1
    status = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    served = None
    served_failure = None
    if status.get("mode") != "override":
        server, problem = _one_running(docker, args.project, "postgres")
        if server is None:
            emit([problem] if problem else [], args.json)
            return 1
        fingerprint_argv = ["docker", "exec", server["Id"], "sh", "-c", SERVED_FINGERPRINT]
        found = docker.exec(server["Id"], ["sh", "-c", SERVED_FINGERPRINT])
        if found.returncode == 0 and "=" in found.stdout:
            served = found.stdout.strip().split("=", 1)[1]
        elif found.returncode != 0:
            served_failure = command_failure(fingerprint_argv, found.returncode)
    checks = internal_ca_checks(status, served, served_failure)
    emit(checks, args.json)
    return 1 if any(c.status == "FAIL" for c in checks) else 0


# --- secrets-runtime (#494) -------------------------------------------------------

# Every value of compose.dokploy.yaml that comes from the environment and is mounted as
# a file: service, variable, path, and what the file holds when the variable is unset.
# Compose leaves these values out of its change detection. A test compares the list
# with the Compose file.
MOUNTED_SECRETS = (
    ("tailscale", "NEST_TAILSCALE_AUTHKEY", "/run/secrets/tailscale_authkey", ""),
    ("postgres", "NEST_DATABASE_PASSWORD", "/run/secrets/nest_database_password", ""),
    (
        "postgres",
        "NEST_POSTGRES_TLS_CERT",
        "/run/nest-postgres-tls-source/server.crt",
        "none",
    ),
    (
        "postgres",
        "NEST_POSTGRES_TLS_KEY",
        "/run/nest-postgres-tls-source/server.key",
        "none",
    ),
    (
        "grpc-certificates",
        "NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN",
        "/run/secrets/cloudflare_dns_api_token",
        "",
    ),
)
# The secrets the Controller gets as environment variables. A test compares them with
# the Compose file.
ENVIRONMENT_SECRETS = (
    "NEST_CONFIG_TOML",
    "NEST_DATABASE_PASSWORD",
    "NEST_DATABASE_SSLKEY_DATA",
    "NEST_DATABASE_URL",
    "NEST_GOOGLE_CLIENT_SECRET",
    "NEST_PLATFORMS_ENV",
    "NEST_SMTP_PASSWORD",
    "NEST_SSH_PRIVATE_KEY",
    "NEST_TLS_KEY",
)


# Seconds one Docker command of secrets-runtime may take.
SECRET_STEP_TIMEOUT = 60.0


@dataclass
class Captured:
    """What a command that may print a secret wrote to stdout, or None and why it failed.
    `failure` is one of our own texts, never the command's or an exception's."""

    output: bytes | None
    failure: str = ""


class SecretStepError(Exception):
    """A step of secrets-runtime failed. Its text is ours and safe to print."""


def capture_bytes(argv: Sequence[str]) -> Captured:
    """The exact output of a command that may print a secret. Of a failed command only
    its exit code is kept: its output, its error text, or an exception that carries
    either, could hold the value."""
    try:
        done = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=SECRET_STEP_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Captured(None, f"no answer in {SECRET_STEP_TIMEOUT:g} s")
    except (OSError, subprocess.SubprocessError):
        return Captured(None, "it could not be started")
    if argv[0] == "env" and done.returncode in (126, 127):  # `env` found no program to run
        return Captured(None, "it could not be started")
    if done.returncode != 0:
        return Captured(None, f"exit code {done.returncode}")
    return Captured(done.stdout)


@contextlib.contextmanager
def secret_step(name: str, command: str | None = None, *, warning: str | None = None):
    """Turns any error but our own into one that names only the step, and the command
    to run by hand when it is known and holds no secret."""
    try:
        yield
    except SecretStepError:
        raise
    except Exception:  # noqa: BLE001 - its text could hold a value
        parts = [f"{name} failed: {UNUSABLE_ANSWER}"]
        if warning:
            parts.append(warning)
        if command:
            parts.append(f"run it by hand to see why: {command}")
        raise SecretStepError("; ".join(parts)) from None


def step_output(
    capture: Capture,
    name: str,
    argv: Sequence[str],
    *,
    hand_run: str | None = None,
    warning: str | None = None,
) -> bytes:
    captured = capture(argv)
    if captured.output is None:
        command = hand_run if hand_run is not None else safe_command(argv)
        parts = [f"{name} failed: {captured.failure}"]
        if warning:
            parts.append(warning)
        if command:
            parts.append(f"run it by hand to see why: {command}")
        raise SecretStepError("; ".join(parts))
    return captured.output


COMPOSE_STEP = "docker compose config"


def configured_secrets(
    env_file: str, project: str, environ: Mapping[str, str], capture: Capture
) -> tuple[set[str], dict[str, str]]:
    """The services the deployment enables and the value of each secret, as Compose
    reads them from `env_file` alone. Only names are written to the override file; the
    values come back through a pipe."""
    names = sorted({name for _, name, _, _ in MOUNTED_SECRETS} | set(ENVIRONMENT_SECRETS))
    with tempfile.TemporaryDirectory() as tmp:
        override = Path(tmp) / "nest-secrets.yaml"
        override.write_text(
            "x-nest-secrets:\n" + "".join(f"  {name}: ${{{name}-}}\n" for name in names),
            encoding="utf-8",
        )
        argv = compose_argv(env_file, project, override, shell_settings(environ), False)
        hint = compose_hand_run(argv, range_config=False)
        with secret_step(COMPOSE_STEP, hint, warning=COMPOSE_OUTPUT_WARNING):
            rendered = json.loads(
                step_output(
                    capture,
                    COMPOSE_STEP,
                    argv,
                    hand_run=hint,
                    warning=COMPOSE_OUTPUT_WARNING,
                )
            )
            values, services = rendered["x-nest-secrets"], rendered["services"]
            if not isinstance(services, dict) or not all(
                isinstance(values[name], str) for name in names
            ):
                raise ValueError
    # `config` writes every `$` as `$$`.
    return set(services), {name: values[name].replace("$$", "$") for name in names}


def secret_check(service: str, variable: str, configured: str, found: bytes) -> Check:
    subject = f"{service} has the configured {variable}"
    if not configured and not found:
        return Check("secret_current", "SKIP", f"{subject}: not set, there or here")
    if hmac.compare_digest(found, configured.encode("utf-8", "surrogatepass")):
        return Check("secret_current", "PASS", f"{subject}: yes")
    return Check(
        "secret_current",
        "FAIL",
        f"{subject}: no; recreate {service} (docs/source/dokploy.md, Change a secret)",
    )


def secret_containers(project: str, service: str, capture: Capture) -> list[dict]:
    """The running containers of one service, without `docker compose run` ones."""
    filters = (f"project={project}", f"service={service}")
    argv = ["docker", "ps", "--all", "--quiet", "--no-trunc"]
    argv += [arg for f in filters for arg in ("--filter", f"label=com.docker.compose.{f}")]
    hint = safe_command(argv)
    with secret_step("docker ps", hint):
        ids = step_output(capture, "docker ps", argv).decode().split()
    if not ids:
        return []
    step = "docker container inspect"
    inspect_argv = ["docker", "container", "inspect", *ids]
    inspect_hint = safe_command(inspect_argv)
    with secret_step(step, inspect_hint):
        found = json.loads(step_output(capture, step, inspect_argv))
        return [
            {"Id": container["Id"], "Env": [str(e) for e in container["Config"]["Env"] or ()]}
            for container in found
            if _running(container)
            and (container["Config"].get("Labels") or {}).get("com.docker.compose.oneoff") != "True"
        ]


def mounted_secret(container: str, target: str, unset: str, capture: Capture) -> bytes:
    """The file's content; empty when it is absent or holds the placeholder `unset`."""
    argv = ["docker", "exec", container, "cat", target]
    hint = safe_command(argv)
    with secret_step("docker exec", hint):
        read = capture(argv)
        if read.failure.startswith("exit code"):
            # Compose v5 mounts no file for an empty secret. An image without `test`,
            # like one without `cat`, stays "not checked".
            absent_argv = ["docker", "exec", container, "test", "!", "-e", target]
            absent_hint = safe_command(absent_argv)
            with secret_step("docker exec", absent_hint):
                absent = capture(absent_argv)
            if absent.output is not None:
                return b""
        if read.output is None:
            detail = f"docker exec failed: {read.failure}"
            if hint:
                detail += f"; run it by hand to see why: {hint}"
            raise SecretStepError(detail)
        return b"" if read.output == unset.encode() else read.output


def secret_checks(args, environ: Mapping[str, str], capture: Capture) -> list[Check]:
    enabled, values = configured_secrets(args.env_file, args.project, environ, capture)
    wanted: list[tuple[str, str, str | None, str]] = [*MOUNTED_SECRETS]
    wanted += [("controller", name, None, "") for name in ENVIRONMENT_SECRETS]
    checks: list[Check] = []
    running: dict[str, list[dict]] = {}
    for service in dict.fromkeys(service for service, *_ in wanted):
        if service not in enabled:
            checks.append(
                Check("secret_current", "SKIP", f"{service} is not in this deployment's profiles")
            )
            continue
        running[service] = secret_containers(args.project, service, capture)
        if not running[service]:
            checks.append(
                Check("secret_current", "FAIL", f"{service}: not checked, it is not running")
            )
    for service, name, target, unset in wanted:
        for container in running.get(service, ()):
            subject = f"{service} has the configured {name}: not checked"
            if target is not None:
                try:
                    found = mounted_secret(container["Id"], target, unset, capture)
                except SecretStepError as error:
                    checks.append(Check("secret_current", "FAIL", f"{subject}, {error}"))
                    continue
            else:
                prefix = f"{name}="
                entries = [e for e in container["Env"] if e.startswith(prefix)]
                if len(entries) != 1:
                    text = f"{subject}, the container has {len(entries)} entries for it, not one"
                    checks.append(Check("secret_current", "FAIL", text))
                    continue
                found = entries[0].removeprefix(prefix).encode("utf-8", "surrogatepass")
            checks.append(secret_check(service, name, values[name], found))
    return checks


def secrets_runtime(args, environ: Mapping[str, str], capture: Capture = capture_bytes) -> int:
    """Prints only names, fixed texts, exit codes, safe commands and counts: no text of
    Docker or of an exception, which could hold a value (#494)."""
    try:
        with secret_step("the comparison"):
            checks = secret_checks(args, environ, capture)
    except SecretStepError as error:
        hint = ""
        if str(error).startswith(COMPOSE_STEP):
            hint = "; run preflight with the same --env-file, from its checkout"
        checks = [Check("secret_current", "FAIL", f"not checked, {error}{hint}")]
    emit(checks, args.json)
    return 1 if any(check.status == "FAIL" for check in checks) else 0


def emit(checks: list[Check], as_json: bool) -> None:
    for check in checks:
        print(json.dumps(check.__dict__) if as_json else check.line())


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default="nest", help="Compose project name (Dokploy appName)")
    common.add_argument("--json", action="store_true", help="one JSON object per line")
    age = argparse.ArgumentParser(add_help=False)
    age.add_argument(
        "--min-age",
        type=float,
        default=DEFAULT_MIN_AGE,
        help=f"seconds before a never-started container may be called stuck ({DEFAULT_MIN_AGE:.0f})",
    )
    commands = top.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "preflight", parents=[common], help="check networks and gateway settings"
    )
    check.add_argument("--env-file", help="the deployment's .env (read literally)")
    check.add_argument("--traefik-container", default=DEFAULT_TRAEFIK_CONTAINER)
    check.add_argument(
        "--traefik-dynamic-dir",
        default=DEFAULT_TRAEFIK_DYNAMIC_DIR,
        help="Traefik's file-provider directory, read for route collisions",
    )
    check.add_argument(
        "--allow-unpinned-images",
        action="store_true",
        help="report unpinned or unverified images (image_source, image_pinning, image_revision, "
        "image_bundle, compose_config) as WARN, not FAIL (development builds only)",
    )
    check.add_argument(
        "--channel",
        choices=CHANNELS,
        help="the channel you expect to deploy; it must agree with the deployment's "
        "NEST_DEPLOY_CHANNEL, which every prebuilt image's channel label must name",
    )
    check.add_argument(
        "--images",
        metavar="FILE",
        help="the nest-images-<channel>.env CI recorded for the deployed commit; every "
        "enabled NEST_*_IMAGE must equal it",
    )
    check.add_argument(
        "--retire-route",
        action="append",
        metavar="FILE",
        help="a route file in that directory whose retirement is a recorded decision",
    )
    status = commands.add_parser(
        "migrate-status", parents=[common, age], help="classify migrate containers"
    )
    status.add_argument(
        "--logs", type=int, default=0, metavar="N", help=f"last N log lines (max {MAX_LOG_LINES})"
    )
    wait = commands.add_parser(
        "wait-migrate", parents=[common, age], help="bounded wait for the migration"
    )
    wait.add_argument("--timeout", type=float, default=300.0)
    wait.add_argument(
        "--since",
        help="RFC 3339 time the deploy started (default: now); older results are ignored",
    )
    wait.add_argument("--stuck-after", type=float, default=60.0)
    wait.add_argument("--interval", type=float, default=2.0)
    recover = commands.add_parser(
        "recover-migrate", parents=[common, age], help="remove a never-started migrate container"
    )
    recover.add_argument(
        "--settle", type=float, default=DEFAULT_SETTLE, help="seconds to re-check before acting"
    )
    recover.add_argument("--apply", action="store_true", help="run the removal (default: print it)")
    leak = commands.add_parser(
        "log-leak-check",
        parents=[common],
        help="count a token (read from stdin, never argv) in this project's container logs",
    )
    leak.add_argument(
        "--service",
        action="append",
        help="only this Compose service (repeatable); default: every container of the project",
    )
    leak.add_argument("--since", help="only logs since this time (docker logs --since)")
    leak.add_argument(
        "--canary", help="a synthetic, non-secret marker to look for instead of a real token"
    )
    commands.add_parser(
        "database-tls-runtime",
        parents=[common],
        help="check the local-db internal CA: volume modes, certificate lifetime, names, reload",
    )
    secrets = commands.add_parser(
        "secrets-runtime",
        parents=[common],
        help="check that running containers have the configured secrets; prints only yes or no",
    )
    secrets.add_argument(
        "--env-file", required=True, help="the deployment's .env, next to compose.dokploy.yaml"
    )
    commands.add_parser(
        "gateway-runtime",
        parents=[common],
        help="check the running gateway's edge proxy peer, upstream DNS, trust and private path",
    )
    return top


def main(
    argv: Sequence[str] | None = None,
    docker: Docker | None = None,
    environ=None,
    capture: Capture = capture_bytes,
) -> int:
    import os

    args = parser().parse_args(argv)
    docker = docker or Docker()
    try:
        if args.command == "preflight":
            return preflight(args, docker, dict(os.environ if environ is None else environ))
        if args.command == "migrate-status":
            return migrate_status(args, docker)
        if args.command == "wait-migrate":
            return wait_migrate(args, docker)
        if args.command == "log-leak-check":
            return log_leak_check(args, docker)
        if args.command == "gateway-runtime":
            return gateway_runtime(args, docker)
        if args.command == "secrets-runtime":
            return secrets_runtime(args, dict(os.environ if environ is None else environ), capture)
        if args.command == "database-tls-runtime":
            return database_tls_runtime(args, docker)
        return recover_migrate(args, docker)
    except (DockerError, OSError, ValueError) as error:
        print(f"nest-deploy-doctor: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
