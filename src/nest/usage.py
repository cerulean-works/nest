"""
The Project's usage limits and live use in the SDK: [`nest.project_limits`].

```python
>>> import nest
>>> view = nest.project_limits()                # doctest: +SKIP
>>> view.remaining("gpu_per_project")           # doctest: +SKIP
8
```

The values are what the Controller's admission enforces now, so a client that
queues work can size what it sends instead of learning a limit from a refusal.
They are advisory: Runs start and finish, other members of the Project submit,
and an administrator can change a limit, so every call is still admitted again.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

import grpc

from .errors import ProjectSelectionError

__all__ = ["Limit", "ProjectLimits", "ResourceUsage", "project_limits"]

TIMEOUT = 30
"""Seconds to wait for `GetProjectLimits`."""


@dataclass(frozen=True)
class ResourceUsage:
    """What live attempts hold: active Runs, CPUs and GPUs."""

    active_runs: int
    cpus: int
    gpus: int


@dataclass(frozen=True)
class Limit:
    """
    One limit admission enforces.

    Attributes:
        name (`str`): `active_per_user`, `active_per_project`, `cpu_per_project`,
            `gpu_per_project`, `cpu_per_request`, `gpu_per_request`,
            `nodes_per_request` or `walltime_seconds`.
        limit (`int`): The bound.
        scope (`str`): `request` (one call), `project` (the Project's live
            attempts on every Platform), `platform` (its live attempts on this
            Platform) or `caller` (your own live attempts, in every Project).
        source (`str`): `project`, `platform_ceiling` or `deployment`.
        in_use (`int | None`): What counts against it now; `None` for a
            per-request limit.
    """

    name: str
    limit: int
    scope: str
    source: str
    in_use: int | None

    @property
    def remaining(self) -> int | None:
        """What is left under the limit; `None` for a per-request limit."""
        return None if self.in_use is None else max(self.limit - self.in_use, 0)


@dataclass(frozen=True)
class ProjectLimits:
    """
    The limits of one Project on the Controller's HPC Platform, and its live use.

    Attributes:
        platform (`str`): The Platform's slug.
        admission_policy (`str`): The Controller's `NEST_ADMISSION_POLICY`, or `""`
            when it enforces no admission limits.
        limits (`tuple[Limit, ...]`): The enforced limits of the names
            [`usage.Limit`] lists. One of those names with no entry is not capped
            by Nest; Slurm's own limits still apply. A name appears twice when a
            Project-wide and a Platform bound both apply. Nest's other limits
            (active Runs of the whole Platform, submissions per minute, memory
            per node, environment builds, per-GPU-type caps) are not reported.
            A `walltime_seconds` entry also means a call needs a bounded time.
        usage (`ResourceUsage`): The Project's live use on every Platform.
        platform_usage (`ResourceUsage`): Its live use on this Platform.
    """

    platform: str
    admission_policy: str
    limits: tuple[Limit, ...]
    usage: ResourceUsage
    platform_usage: ResourceUsage

    def remaining(self, name: str) -> int | None:
        """
        What is left under limit `name`, over every scope it applies in; for a
        per-request limit, the bound itself. `None` when there is no entry: Nest
        does not cap a name [`usage.Limit`] lists, and reports no other.
        """
        left = [
            entry.limit if entry.remaining is None else entry.remaining
            for entry in self.limits
            if entry.name == name
        ]
        return min(left) if left else None

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_proto(cls, reply: Any) -> ProjectLimits:
        def usage(totals: Any) -> ResourceUsage:
            return ResourceUsage(totals.active_runs, totals.cpus, totals.gpus)

        return cls(
            platform=reply.platform,
            admission_policy=reply.admission_policy,
            limits=tuple(
                Limit(
                    name=entry.name,
                    limit=entry.limit,
                    scope=entry.scope,
                    source=entry.source,
                    in_use=entry.in_use if entry.HasField("in_use") else None,
                )
                for entry in reply.limits
            ),
            usage=usage(reply.usage),
            platform_usage=usage(reply.platform_usage),
        )


def project_limits(*, project_id: str | None = None) -> ProjectLimits:
    """
    The usage limits of your Project and what its live Runs hold now, on the
    Controller's HPC Platform. Works with a User's session and with a CI service
    identity that has the `run.read` grant.

    Args:
        project_id (`str`, *optional*): The Project; defaults to
            `NEST_PROJECT_ID`, else the Project selection.

    Raises:
        [`errors.UnsupportedFeatureError`]: If the Controller cannot report them
            (it predates `GetProjectLimits`).
        [`errors.ProjectSelectionError`]: If no Project can be chosen.
        [`errors.RemoteAccessDeniedError`]: If you may not read that Project.
        [`errors.AuthenticationRequiredError`]: If the Controller requires a Nest
            session and none was accepted.
        `ConnectionError`: If the Controller is unavailable.
    """
    from ._logging import request_context
    from .client import _channel, call_metadata
    from .config import load_client_config
    from .errors import UnsupportedFeatureError
    from .execution import _connected
    from .project_selection import ProjectChoice, select_project
    from .proto import execution_pb2

    config = load_client_config()
    choice: ProjectChoice | None = None

    def get(stub: Any, session: Any) -> Any:
        nonlocal choice
        token = session.access_token if session is not None else None
        chosen = project_id
        if chosen is None:
            with _channel(config) as channel:
                choice = select_project(
                    config, channel, token, session.user_id if session else None, submits=False
                )
            chosen = choice.project_id if choice is not None else None
        if chosen is None:
            raise ProjectSelectionError(
                "No Project to read the limits of: sign in with `nest login`, or set "
                "NEST_PROJECT_ID",
                "none_eligible",
            )
        try:
            return stub.GetProjectLimits(
                execution_pb2.GetProjectLimitsRequest(),
                timeout=TIMEOUT,
                metadata=call_metadata(config, token, str(chosen)),
            )
        except grpc.RpcError as exc:
            if isinstance(exc, grpc.Call) and exc.code() == grpc.StatusCode.UNIMPLEMENTED:
                raise UnsupportedFeatureError(
                    f"The Controller at {config.address} cannot report usage limits (it "
                    "predates GetProjectLimits); see the Console's Usage limits page",
                    ("project_limits",),
                ) from exc
            raise

    with request_context():
        return ProjectLimits.from_proto(_connected(config, get, project=lambda: choice))
