"""
The server side of the Console's *CI access* tab (G02e) that is not authorization:
the optional GitHub repository ID lookup and the ready-to-copy workflow.

[`auth.GitHubRepositoryLookup`] asks GitHub's public REST API for a repository's
numeric ID and owner ID, so a Project Owner need not find them. It sends no
credential, waits at most a few seconds, reads a bounded answer, caches it, and
makes a bounded number of calls a minute for the whole listener. It is a
convenience only: when GitHub can't say (a private repository, a rate limit, no
network), the Console shows the `gh api` command and accepts pasted IDs, and an
answer that disagrees with pasted IDs refuses the request rather than replacing
them.

[`auth.ci_workflow`] builds the GitHub Actions workflow the tab shows once a
request is approved, from this deployment's own settings. Every value is quoted
as a YAML double-quoted scalar. It never holds a token: the job's only
credential is the OIDC token GitHub issues for each run.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from uuid import UUID

from .._logging import get_logger
from ..config import (
    HOSTED_AUTH_URL,
    HOSTED_SESSION_ORIGINS,
    ConsoleConnectConfig,
    hosted_session_refusal,
)
from ..db.ci_access import RepositoryIds
from ..db.service_principals import validate_repository

logger = get_logger("nest.auth.ci_access")

__all__ = ["GitHubRepositoryLookup", "ci_workflow"]

GITHUB_API = "https://api.github.com/repos/"

MAX_ANSWER_BYTES = 256 * 1024


class GitHubRepositoryLookup:
    """
    Bounded, cached lookups of public repositories' numeric IDs.

    Args:
        timeout (`float`): Seconds to wait for GitHub.
        ttl (`float`): Seconds an answer, or a failure, is kept.
        max_entries (`int`): Answers kept at most.
        per_minute (`int`): Calls to GitHub at most in any minute, for the listener.
    """

    def __init__(
        self,
        *,
        timeout: float = 3.0,
        ttl: float = 600.0,
        max_entries: int = 256,
        per_minute: int = 30,
    ):
        self.timeout = timeout
        self.ttl = ttl
        self.max_entries = max_entries
        self.per_minute = per_minute
        self._cache: OrderedDict[str, tuple[float, RepositoryIds | None]] = OrderedDict()
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def lookup(self, repository: str) -> RepositoryIds | None:
        """
        The repository's IDs, or `None` when GitHub can't say now (private or
        missing, rate limited, unreachable, or this listener's own limit).
        """
        validate_repository(repository, "0", "0")
        key = repository.lower()
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and now - cached[0] < self.ttl:
                self._cache.move_to_end(key)
                return cached[1]
            while self._calls and now - self._calls[0] >= 60:
                self._calls.popleft()
            if len(self._calls) >= self.per_minute:
                return None
            self._calls.append(now)
        found = self._fetch(repository)
        with self._lock:
            self._cache[key] = (time.monotonic(), found)
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_entries:
                self._cache.popitem(last=False)
        return found

    def _fetch(self, repository: str) -> RepositoryIds | None:
        """One unauthenticated call to GitHub's public API. Nothing is logged but the outcome."""
        owner, name = repository.split("/", 1)
        url = (
            GITHUB_API
            + urllib.parse.quote(owner, safe="")
            + "/"
            + urllib.parse.quote(name, safe="")
        )
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "nest-ci-access",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        # Follows redirects, unlike requests that carry credentials: this one carries none,
        # and a renamed repository is found through one. GitHub's API asks clients to:
        # https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#follow-redirects
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read(MAX_ANSWER_BYTES + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            logger.info("GitHub repository lookup unavailable status=%s", exc.code)
            return None
        except OSError, ValueError:
            logger.info("GitHub repository lookup unavailable: no answer")
            return None
        if len(body) > MAX_ANSWER_BYTES:
            return None
        try:
            data = json.loads(body)
            ids = RepositoryIds(
                str(data["full_name"]), str(int(data["id"])), str(int(data["owner"]["id"]))
            )
            validate_repository(ids.full_name, ids.repository_id, ids.repository_owner_id)
        except ValueError, TypeError, KeyError:
            logger.info("GitHub repository lookup unavailable: unexpected answer")
            return None
        return ids


def _quote(value: str) -> str:
    """A YAML double-quoted scalar (JSON's string syntax is a subset of YAML's)."""
    return json.dumps(value)


def _triggers(ref: str, events: tuple[str, ...]) -> list[str]:
    lines: list[str] = []
    kind, _, name = ref.removeprefix("refs/").partition("/")
    for event in events:
        if event == "push":
            lines += [
                "  push:",
                f"    {'branches' if kind == 'heads' else 'tags'}: [{_quote(name)}]",
            ]
        elif event == "workflow_dispatch":
            lines.append("  workflow_dispatch:")
        elif event == "schedule":
            lines += [
                "  schedule:",
                "    # Scheduled runs use the default branch: trust it as the ref above.",
                '    - cron: "0 3 * * 1"',
            ]
        elif event == "release":
            lines += ["  release:", "    types: [published]"]
    return lines


def _gateway(connect: ConsoleConnectConfig, origin: str) -> tuple[str, list[tuple[str, str]]]:
    """How a job reaches this deployment: its status and its `NEST_*` settings."""
    address = connect.controller_address
    if address is not None:
        settings = [
            ("NEST_AUTH_URL", origin),
            ("NEST_CONTROLLER_ADDRESS", address),
            ("NEST_CONTROLLER_TLS", "true" if connect.controller_tls else "false"),
        ]
        if (
            origin in HOSTED_SESSION_ORIGINS
            and hosted_session_refusal(origin, address, bool(connect.controller_tls)) is not None
        ):
            settings.append(("NEST_HOSTED_SESSION_ADDRESS", address))
        return ("published" if connect.controller_tls else "private"), settings
    if origin == HOSTED_AUTH_URL:
        return "hosted", [("NEST_PROFILE", "hosted")]
    return "unpublished", [("NEST_AUTH_URL", origin)]


def ci_workflow(
    *,
    connect: ConsoleConnectConfig,
    origin: str,
    audience: str,
    principal_id: UUID,
    project_id: UUID,
    request_id: UUID,
    ref: str,
    workflow: str,
    events: tuple[str, ...],
) -> dict[str, object]:
    """
    The workflow for an approved request, and how its job reaches this Nest.

    `gateway` is `published` (verified TLS), `hosted` (the hosted profile),
    `private` (a plaintext private-network address a GitHub-hosted runner can't
    reach) or `unpublished` (the operator set no gateway: ask them for one).
    """
    gateway, settings = _gateway(connect, origin)
    settings += [
        ("NEST_SERVICE_PRINCIPAL_ID", str(principal_id)),
        ("NEST_WORKLOAD_AUDIENCE", audience),
        ("NEST_PROJECT_ID", str(project_id)),
    ]
    lines = [
        f"# Save as {workflow} in the repository. Generated by the Nest Console",
        f"# for CI access request {request_id}. It holds no secret: the job's only",
        "# credential is the OIDC token GitHub issues for each run (id-token: write).",
        "name: nest",
        "on:",
        *_triggers(ref, events),
        "permissions:",
        "  contents: read",
        "  id-token: write",
        "jobs:",
        "  nest:",
        "    runs-on: ubuntu-latest",
        "    env:",
    ]
    if gateway == "unpublished":
        lines.append("      # NEST_CONTROLLER_ADDRESS: ask your Nest operator for the gRPC gateway")
    lines += [f"      {name}: {_quote(value)}" for name, value in settings]
    lines += [
        "    steps:",
        "      - uses: actions/checkout@v4",
        "      - uses: astral-sh/setup-uv@v6",
        "      - run: uv run python train.py  # calls a @nest.remote function",
    ]
    return {
        "gateway": gateway,
        "path": workflow,
        "settings": [list(pair) for pair in settings],
        "yaml": "\n".join(lines) + "\n",
    }
