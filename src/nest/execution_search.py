"""
Finding a run (#491): what a search box, `ListExecutions` and `nest execution
list` may filter a Project's listing by, validated once for every surface.

A search reads Nest's own records only: never Slurm, and never a run's output,
logs, error messages, build logs or script. Each term is bounded here, and the
registry binds every value as a query parameter (see
[`db.ExecutionRegistry.list_latest`]).

One free-text query (the Console's box, `ListExecutionsRequest.query`, `nest
execution list --search`) is read three ways at once, and a run matches when any
of them does:

- all digits, from 1 to 2^63 - 1: the Slurm job ID of any of the run's attempts
  on the listed Platform, exactly;
- 8 to 32 hexadecimal characters, in either case: the first characters of its
  Execution ID (so `12345678` is a job ID and an ID prefix);
- always: part of its function's name (`module.qualname`) or its Slurm job name,
  ignoring case (so `deadbeef` still finds a function of that name).

Runs that match by job ID or Execution ID come first, then those that match by
name only, each newest first; a run that matches in more than one way is listed
once, in the first group.

Two filters added by #609 read what was recorded about the run, and nothing
about the hardware it ran on:

- `gpu_type`: the latest attempt's recorded resolved logical GPU type (its
  `gpu_type` option), else the execution's recorded requested GPU type for a run
  from before types were resolved, matching the run's displayed resources. It is
  never read from measured hardware, nodes or a partition.
- `environment_digest`: the latest attempt's recorded environment digest
  (`sha256:` and 64 lowercase hexadecimal characters), exactly.

Either is missing (`None`, or NULL in the registry) and matches no value. Both
are gated by [`execution_search.GPU_ENVIRONMENT_CAPABILITY`] in
`GetCapabilities`, as a Controller from before #609 would silently ignore them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

MAX_QUERY_LENGTH = 200
"""Most characters a free-text query or a name filter may have."""

MIN_ID_PREFIX = 8
"""Fewest characters of an Execution ID a query must give to be searched as one."""

MAX_SLURM_JOB_ID = 2**63 - 1
"""The largest job ID the registry can hold (PostgreSQL `bigint`)."""

GPU_ENVIRONMENT_CAPABILITY = "execution_search_gpu_environment"
"""The feature `GetCapabilities` lists when `ListExecutions` honors the recorded
`gpu_type` and `environment_digest` filters (#609). A Controller with only
`execution_search` (#491) ignores those fields, so a client sends either only
after this feature is listed."""

_PARTITION = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_GPU_TYPE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_HEX = re.compile(r"[0-9a-fA-F]+")
_DIGITS = re.compile(r"[0-9]+")


def like_pattern(text: str) -> str:
    """`text` as a `LIKE ... ESCAPE '\\'` pattern matching it anywhere: `%`, `_` and `\\` are literal."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@dataclass(frozen=True)
class QueryTerms:
    """
    What one free-text query searches.

    Attributes:
        slurm_job_id (`int | None`): A job ID to match exactly, when the query is one.
        id_prefix (`str | None`): Lowercase Execution ID characters to match at
            the start, when the query looks like them.
        name (`str | None`): A `LIKE` pattern for the function or job name;
            `None` for an ID lookup (the palette), which searches no name.
    """

    slurm_job_id: int | None
    id_prefix: str | None
    name: str | None

    @property
    def exact(self) -> bool:
        """Whether the query can match a run by job ID or Execution ID."""
        return self.slurm_job_id is not None or self.id_prefix is not None


def parse_query(text: str, *, names: bool = True) -> QueryTerms | None:
    """
    The terms a free-text query searches, or `None` for one with nothing to search
    (empty, or with `names=False`, not shaped like an ID).

    Args:
        text (`str`): The query as typed; surrounding blanks are ignored.
        names (`bool`): Whether it also searches names. The palette looks up IDs only.

    Raises:
        ValueError: It is longer than [`execution_search.MAX_QUERY_LENGTH`].
    """
    term = text.strip()
    if "\x00" in term:
        raise ValueError("query must not contain a NUL character")
    if len(term) > MAX_QUERY_LENGTH:
        raise ValueError(f"query must be at most {MAX_QUERY_LENGTH} characters")
    if not term:
        return None
    job = int(term) if _DIGITS.fullmatch(term) else None
    if job is not None and not 1 <= job <= MAX_SLURM_JOB_ID:
        job = None
    prefix = term.lower() if _HEX.fullmatch(term) and MIN_ID_PREFIX <= len(term) <= 32 else None
    name = like_pattern(term) if names else None
    if job is None and prefix is None and name is None:
        return None
    return QueryTerms(job, prefix, name)


def gpu_type_filter(value: str) -> str | None:
    """
    A `gpu_type` filter, validated as a recorded logical type name, or `None`
    when empty.

    Raises:
        ValueError: With a fixed message that never repeats the value.
    """
    if not value:
        return None
    if not _GPU_TYPE.fullmatch(value):
        raise ValueError("gpu_type must be a lowercase GPU type name of at most 32 characters")
    return value


def environment_digest_filter(value: str) -> str | None:
    """
    An `environment_digest` filter, validated as an exact canonical digest, or
    `None` when empty.

    Raises:
        ValueError: With a fixed message that never repeats the value.
    """
    if not value:
        return None
    if not _DIGEST.fullmatch(value):
        raise ValueError(
            "environment_digest must be sha256: followed by 64 lowercase hexadecimal characters"
        )
    return value


@dataclass(frozen=True)
class Search:
    """
    Every listing filter added by #491 and #609, validated. Each is combined with
    the others, and with the states and time bounds, by AND.

    Attributes:
        query (`QueryTerms | None`): A free-text query (see the module docs).
        slurm_job_id (`int | None`): Only runs with an attempt that had this job
            ID on the listed Platform.
        name (`str | None`): A `LIKE` pattern: only runs whose function or job
            name contains the text.
        partition (`str | None`): Only runs whose latest attempt is recorded on
            this Slurm partition.
        owner_user_id (`UUID | None`): Only runs this User submitted.
        gpu_type (`str | None`): Only runs whose latest attempt recorded this
            resolved logical GPU type (else whose requested GPU type is this);
            a run with none recorded matches nothing.
        environment_digest (`str | None`): Only runs whose latest attempt recorded
            exactly this environment digest; a run with none recorded matches
            nothing.
    """

    query: QueryTerms | None = None
    slurm_job_id: int | None = None
    name: str | None = None
    partition: str | None = None
    owner_user_id: UUID | None = None
    gpu_type: str | None = None
    environment_digest: str | None = None

    @property
    def ranked(self) -> bool:
        """Whether the order has two groups: exact matches, then name matches."""
        return self.query is not None and self.query.exact and self.query.name is not None

    @property
    def job_ids(self) -> tuple[int, ...]:
        """The job IDs whose matching attempt a row reports (`matched_attempt`)."""
        ids = {self.slurm_job_id, self.query.slurm_job_id if self.query else None}
        return tuple(sorted(i for i in ids if i is not None))

    @classmethod
    def build(
        cls,
        *,
        query: str = "",
        slurm_job_id: int | None = None,
        name: str = "",
        partition: str = "",
        owner_user_id: UUID | str | None = None,
        gpu_type: str = "",
        environment_digest: str = "",
    ) -> Search:
        """
        Validates each filter; an empty one is no filter.

        Raises:
            ValueError: With a fixed message that never repeats the value.
        """
        if slurm_job_id is not None and not 1 <= slurm_job_id <= MAX_SLURM_JOB_ID:
            raise ValueError(f"job ID must be between 1 and {MAX_SLURM_JOB_ID}")
        name = name.strip()
        if "\x00" in name:
            raise ValueError("name must not contain a NUL character")
        if len(name) > MAX_QUERY_LENGTH:
            raise ValueError(f"name must be at most {MAX_QUERY_LENGTH} characters")
        if partition and not _PARTITION.fullmatch(partition):
            raise ValueError("partition must be a Slurm partition name")
        owner = None
        if owner_user_id:
            try:
                owner = owner_user_id if isinstance(owner_user_id, UUID) else UUID(owner_user_id)
            except ValueError:
                raise ValueError("submitter must be a user ID") from None
        return cls(
            query=parse_query(query),
            slurm_job_id=slurm_job_id,
            name=like_pattern(name) if name else None,
            partition=partition or None,
            owner_user_id=owner,
            gpu_type=gpu_type_filter(gpu_type),
            environment_digest=environment_digest_filter(environment_digest),
        )

    def __bool__(self) -> bool:
        return any(
            v is not None
            for v in (
                self.query,
                self.slurm_job_id,
                self.name,
                self.partition,
                self.owner_user_id,
                self.gpu_type,
                self.environment_digest,
            )
        )


@dataclass(frozen=True)
class Position:
    """
    Where a page ends, in the listing's order: its group (0 for job ID and
    Execution ID matches, 1 for name-only matches; 0 without a query), then
    creation time and Execution ID, newest first.
    """

    rank: int
    created_at: datetime
    execution_id: str


def filters_digest(
    *,
    states: Collection[str] = (),
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    search: Search | None = None,
    owner: UUID | str | None = None,
) -> str:
    """
    A short digest of a listing's filters, carried in its page tokens so a token
    is honored only with the filters that produced it.
    """
    search = search or Search()
    canonical = {
        "states": sorted(set(states)),
        "after": created_after.isoformat() if created_after else None,
        "before": created_before.isoformat() if created_before else None,
        "query": (
            [search.query.slurm_job_id, search.query.id_prefix, search.query.name]
            if search.query
            else None
        ),
        "job": search.slurm_job_id,
        "name": search.name,
        "partition": search.partition,
        "submitter": str(search.owner_user_id) if search.owner_user_id else None,
        "owner": str(owner) if owner else None,
    }
    # Added only when set, so the digest of a listing without the #609 filters
    # (and every page token from before it) stays exactly as it was.
    if search.gpu_type is not None:
        canonical["gpu_type"] = search.gpu_type
    if search.environment_digest is not None:
        canonical["environment_digest"] = search.environment_digest
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def page_token(position: Position, digest: str) -> str:
    """The opaque `next_page_token` that resumes a listing after `position`."""
    text = f"2 {position.rank} {position.created_at.isoformat()} {position.execution_id} {digest}"
    return base64.urlsafe_b64encode(text.encode()).decode()


class PageTokenFiltersError(ValueError):
    """A page token was made for different filters than the request's."""


def page_position(token: str, digest: str, *, legacy: bool) -> Position:
    """
    The position `token` holds, for a listing whose filters have `digest`.

    A token from before #491 (no group, no digest) is still read when `legacy` is
    true, which a caller sets only for a listing without the new filters, as such
    a token could only have come from one.

    Raises:
        PageTokenFiltersError: The token was made for other filters.
        ValueError: It is not a token a listing returned.
    """
    try:
        text = base64.urlsafe_b64decode(token.encode()).decode()
    except ValueError, UnicodeError:
        raise ValueError("not a ListExecutions page token") from None
    parts = text.split(" ")
    if len(parts) == 2 and legacy:
        rank, created, execution_id, carried = "0", parts[0], parts[1], digest
    elif len(parts) == 5 and parts[0] == "2":
        _, rank, created, execution_id, carried = parts
    else:
        raise ValueError("not a ListExecutions page token")
    try:
        position = Position(int(rank), datetime.fromisoformat(created), execution_id)
    except ValueError:
        raise ValueError("not a ListExecutions page token") from None
    if (
        position.rank not in (0, 1)
        or position.created_at.tzinfo is None
        or not re.fullmatch(r"[0-9a-f]{32}", execution_id)
    ):
        raise ValueError("not a ListExecutions page token")
    if carried != digest:
        raise PageTokenFiltersError("page_token was returned for other filters")
    return position
