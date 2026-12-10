"""
Structured Slurm options: typed `sbatch` allocation and `srun` step options a caller,
a Project or a Platform Profile may set on a Nest-managed job (E04, D08).

Simple calls set nothing and keep today's behavior. Experienced users may override a
small, validated set of options; every value comes from a closed vocabulary, so no
caller text ever reaches the command line as a raw flag. Slurm stays authoritative:
these options shape a request, they never schedule.

```python
@nest.remote(gpu=8, nodes=2, slurm={"srun": {"cpu_bind": "cores", "mem_bind": "local"}})
def train(): ...
```

Each option resolves, field by field, from the first layer that sets it:

1. `request`: the caller's explicit value, when the Platform Profile permits it.
2. `project`: the Project's default on this Platform, set by a Project admin.
3. `profile`: the versioned Platform Profile's tuned default.
4. `native`: nothing; the flag is omitted and Slurm's or the worker's default applies.

The resolved options record each field's origin and the profile's ID and version, so
a job's attempt can show why it ran with what it ran.

This module is pure: it parses, validates, resolves and lowers to argv, and never
touches the network, the registry or the protocol.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

SBATCH = "sbatch"
"""Section of allocation options, passed to `sbatch` and reserved by admission."""

SRUN = "srun"
"""Section of step options, passed to the worker's `srun` that starts the ranks."""

SECTIONS = (SBATCH, SRUN)

ORIGINS = ("request", "project", "profile")
"""Layers an option may come from, highest precedence first. An unset option is
`native`: omitted from the command line."""

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_DISTRIBUTION_LEVEL = frozenset({"block", "cyclic", "fcyclic", "*"})
_REORDERS_RANKS = re.compile(r"cyclic|fcyclic|arbitrary|plane(=[0-9]+)?")
"""Node-level distributions that break the managed rank contract's blocks per node."""


class SlurmOptionError(ValueError):
    """
    A Slurm option that Nest refuses to submit. Raised before anything is staged.

    Attributes:
        code (`str`): Stable reason: `invalid`, `unknown`, `duplicate`, `portable`,
            `managed`, `unsupported`, `not_permitted`, `not_entitled`, `conflict`,
            `incompatible`, or `no_step`.
        option (`str | None`): The qualified option, such as `srun.cpu_bind`.
    """

    def __init__(self, code: str, message: str, option: str | None = None):
        super().__init__(message)
        self.code = code
        self.option = option


@dataclass(frozen=True)
class _Spec:
    flag: str
    values: frozenset[str] | None = None
    """Exact values allowed. `None` validates with `check` instead."""
    check: str | None = None
    entitled: bool = False
    """Whether an explicit value needs a Platform-scoped entitlement."""

    def accepts(self, value: str) -> bool:
        if self.values is not None:
            return value in self.values
        if self.check == "identifier":
            return _IDENTIFIER.fullmatch(value) is not None
        if self.check == "distribution":
            return _valid_distribution(value)
        return False


def _valid_distribution(value: str) -> bool:
    levels = value.split(":")
    return (
        1 <= len(levels) <= 3
        and levels[0] in ("block", "*")
        and all(level in _DISTRIBUTION_LEVEL for level in levels)
    )


SPECS: dict[str, dict[str, _Spec]] = {
    SBATCH: {
        "qos": _Spec("--qos", check="identifier", entitled=True),
    },
    SRUN: {
        "cpu_bind": _Spec(
            "--cpu-bind", frozenset({"none", "cores", "threads", "sockets", "ldoms"})
        ),
        # Only `none`: the managed rank contract (#157) shows every rank all of its
        # node's GPUs and selects one by LOCAL_RANK. Any other binding narrows each
        # rank's CUDA_VISIBLE_DEVICES and breaks NCCL peer-to-peer transfers.
        "gpu_bind": _Spec("--gpu-bind", frozenset({"none"})),
        "mem_bind": _Spec("--mem-bind", frozenset({"none", "local"})),
        "distribution": _Spec("--distribution", check="distribution"),
        "hint": _Spec(
            "--hint", frozenset({"compute_bound", "memory_bound", "multithread", "nomultithread"})
        ),
    },
}
"""Supported options per section, with the flag each lowers to."""

_UNSUPPORTED: dict[str, dict[str, str]] = {
    SBATCH: {
        "exclusive": (
            "changes the allocation beyond what admission reserves and accounts for, so "
            "it is not supported yet"
        ),
        "account": (
            "is not selectable per call: the Controller chooses the account from the "
            "Project's Slurm account grants and default on the Platform (see 'Map Slurm "
            "accounts to Projects')"
        ),
        "constraint": "is not supported yet",
        "gres": "is not supported yet; GPUs are requested with the portable `gpu` field",
    },
    SRUN: {
        "gpus_per_task": (
            "would bind one GPU per task and hide the node's other GPUs from each rank, "
            "which the managed rank contract does not allow"
        ),
        "overlap": "is not supported",
        "exclusive": "is not supported for the managed step",
    },
}

_PORTABLE = {
    "gpus": "gpu",
    "gpus_per_node": "gpu",
    "gpu": "gpu",
    "cpus_per_task": "cpu",
    "cpu": "cpu",
    "nodes": "nodes",
    "mem": "memory",
    "mem_per_cpu": "memory",
    "mem_per_gpu": "memory",
    "memory": "memory",
    "time": "time",
    # One spelling for the one canonical field (#191): `@nest.remote(partition=...)`.
    "partition": "partition",
    # `@nest.remote(job_name=...)`, which keeps the `nest-` prefix.
    "job_name": "job_name",
}
"""Slurm options that duplicate a portable field; set the portable field instead."""

_MANAGED = frozenset(
    {
        "array",
        "chdir",
        "dependency",
        "error",
        "export",
        "input",
        "kill_on_bad_exit",
        "ntasks",
        "ntasks_per_node",
        "output",
        "requeue",
        "no_requeue",
        "wrap",
        "container",
        "propagate",
    }
)
"""Options Nest manages itself: the worker's lifecycle, paths, environment, layout,
dependencies and requeue."""

EXCLUSIVE_GROUPS: tuple[frozenset[tuple[str, str]], ...] = (
    # Slurm refuses `--hint` together with `--cpu-bind` (other than verbose).
    frozenset({(SRUN, "cpu_bind"), (SRUN, "hint")}),
)
"""Options that cannot be combined. The highest layer that sets any member of a group
decides the whole group; one layer that sets two members is refused."""


def _qualified(section: str, name: str) -> str:
    return f"{section}.{name}"


@dataclass(frozen=True)
class SlurmOptions:
    """
    Validated Slurm options of one layer: a request, a Project default, or a profile.

    Build with [`slurm_options.SlurmOptions.parse`]. The constructor validates too, with
    the same rules, so an instance rebuilt from a protocol message, a database row or
    operator configuration can never hold an option outside the vocabulary. Options are
    kept sorted, so two equal mappings give equal objects and equal digests.

    Attributes:
        sbatch (`tuple[tuple[str, str], ...]`): Allocation options.
        srun (`tuple[tuple[str, str], ...]`): Step options.
    """

    sbatch: tuple[tuple[str, str], ...] = ()
    srun: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        for section in SECTIONS:
            pairs = getattr(self, section)
            if not isinstance(pairs, tuple) or not all(
                isinstance(pair, tuple) and len(pair) == 2 and isinstance(pair[0], str)
                for pair in pairs
            ):
                raise SlurmOptionError(
                    "invalid",
                    f"SlurmOptions.{section} must be a tuple of (name, value) with string names",
                    section,
                )
            names = [name.replace("-", "_") for name, _ in pairs]
            for index, name in enumerate(names):
                if name in names[:index]:
                    option = _qualified(section, str(name))
                    raise SlurmOptionError("duplicate", f"{option} is given more than once", option)
            object.__setattr__(self, section, _parse_section(section, dict(pairs)))

    @classmethod
    def parse(cls, value: Mapping[str, Any] | SlurmOptions | None) -> SlurmOptions:
        """
        Validates a `slurm=` mapping such as `{"srun": {"cpu_bind": "cores"}}`.

        Option names may use `_` or `-`; the two spellings of one option count as a
        duplicate. Values must be strings from the option's vocabulary.

        Raises:
            [`slurm_options.SlurmOptionError`]: If a section or option is unknown,
                duplicated, portable, managed by Nest, unsupported, or has a value
                outside its vocabulary.
        """
        if value is None:
            return cls()
        if isinstance(value, SlurmOptions):
            return value
        if not isinstance(value, Mapping):
            raise SlurmOptionError(
                "invalid", "slurm must be a mapping of 'sbatch' and 'srun' options"
            )
        sections: dict[str, tuple[tuple[str, str], ...]] = {}
        for section, options in value.items():
            if section not in SECTIONS:
                raise SlurmOptionError(
                    "unknown",
                    f"Unknown Slurm section {section!r}; use 'sbatch' (allocation) or 'srun' "
                    "(step) options",
                    str(section),
                )
            sections[section] = _parse_section(section, options)
        return cls(**sections)

    def items(self) -> tuple[tuple[str, str, str], ...]:
        """`(section, name, value)` of every option, sections in `SECTIONS` order."""
        return tuple(
            (section, name, value) for section in SECTIONS for name, value in getattr(self, section)
        )

    def get(self, section: str, name: str) -> str | None:
        return dict(getattr(self, section)).get(name)

    def to_dict(self) -> dict[str, dict[str, str]]:
        """The options as a canonical mapping, omitting empty sections."""
        return {
            section: dict(getattr(self, section)) for section in SECTIONS if getattr(self, section)
        }

    def __bool__(self) -> bool:
        return bool(self.sbatch or self.srun)


def _parse_section(section: str, options: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(options, Mapping):
        raise SlurmOptionError("invalid", f"slurm[{section!r}] must be a mapping", section)
    parsed: dict[str, str] = {}
    for raw_name, value in options.items():
        if not isinstance(raw_name, str) or not raw_name:
            raise SlurmOptionError("invalid", f"Invalid Slurm option name {raw_name!r}", section)
        if raw_name.startswith("-") or "=" in raw_name or not raw_name.isascii():
            raise SlurmOptionError(
                "invalid",
                f"{raw_name!r} looks like a raw flag; name options without dashes, such as "
                "'cpu_bind'. Raw Slurm flags are not accepted",
                section,
            )
        name = raw_name.replace("-", "_")
        option = _qualified(section, name)
        if name in parsed:
            raise SlurmOptionError("duplicate", f"{option} is given more than once", option)
        if name in _PORTABLE:
            raise SlurmOptionError(
                "portable",
                f"{option} duplicates the portable `{_PORTABLE[name]}` field; set "
                f"`{_PORTABLE[name]}=` instead",
                option,
            )
        if name in _MANAGED:
            raise SlurmOptionError(
                "managed", f"{option} is managed by Nest and cannot be overridden", option
            )
        reason = _UNSUPPORTED[section].get(name)
        if reason is not None:
            raise SlurmOptionError("unsupported", f"{option} {reason}", option)
        spec = SPECS[section].get(name)
        if spec is None:
            other = SRUN if section == SBATCH else SBATCH
            hint = f"; it belongs in the {other!r} section" if name in SPECS[other] else ""
            raise SlurmOptionError("unknown", f"Unknown Slurm option {option}{hint}", option)
        if not isinstance(value, str):
            raise SlurmOptionError("invalid", f"{option} must be a string", option)
        if name == "distribution" and _REORDERS_RANKS.fullmatch(value.split(":")[0]):
            raise SlurmOptionError(
                "incompatible",
                f"{option}={value!r} would not place consecutive ranks in blocks per node, "
                "as the managed rank contract does; the node level must be 'block' or '*'",
                option,
            )
        if not spec.accepts(value):
            allowed = (
                f"one of {', '.join(sorted(spec.values))}" if spec.values is not None else None
            )
            detail = f"; use {allowed}" if allowed else ""
            raise SlurmOptionError("invalid", f"{option} does not accept {value!r}{detail}", option)
        parsed[name] = value
    return tuple(sorted(parsed.items()))


def _check_groups(options: SlurmOptions, layer: str) -> None:
    for group in EXCLUSIVE_GROUPS:
        members = sorted(
            _qualified(section, name) for section, name in group if options.get(section, name)
        )
        if len(members) > 1:
            raise SlurmOptionError(
                "conflict",
                f"{' and '.join(members)} cannot be combined (set in the {layer} options); "
                "Slurm refuses both together",
                members[0],
            )


@dataclass(frozen=True)
class SlurmProfile:
    """
    A Platform's versioned Slurm tuning: defaults and which options callers may set.

    Operators change a profile by publishing a new `version`; attempts record the
    version they ran with. `slurm_options.NATIVE_PROFILE` sets nothing, which keeps
    today's behavior until a reviewed tuned profile exists.

    Attributes:
        id (`str`): Profile ID, such as the Platform ID.
        version (`int`): Nonnegative version, bumped on every change.
        defaults ([`slurm_options.SlurmOptions`]): The profile's tuned defaults.
        overridable (`frozenset[str]`): Qualified options (`srun.cpu_bind`) a request
            or Project default may set. Defaults to every step option.
    """

    id: str
    version: int
    defaults: SlurmOptions = field(default_factory=SlurmOptions)
    overridable: frozenset[str] = field(
        default_factory=lambda: frozenset(_qualified(SRUN, name) for name in SPECS[SRUN])
    )

    def __post_init__(self) -> None:
        if not _IDENTIFIER.fullmatch(self.id):
            raise ValueError(f"Invalid Slurm profile ID {self.id!r}")
        if self.version < 0:
            raise ValueError("Slurm profile version cannot be negative")
        if not isinstance(self.defaults, SlurmOptions):
            raise SlurmOptionError(
                "invalid", "SlurmProfile.defaults must be SlurmOptions; build it with parse()"
            )
        known = {_qualified(section, name) for section in SECTIONS for name in SPECS[section]}
        unknown = set(self.overridable) - known
        if unknown:
            raise ValueError(f"Unknown overridable Slurm options: {', '.join(sorted(unknown))}")
        _check_groups(self.defaults, "profile")


NATIVE_PROFILE = SlurmProfile("native", 0)
"""The default profile: no tuned defaults, so every unset option stays native."""


@dataclass(frozen=True)
class SlurmEntitlement:
    """
    The Platform-scoped values a caller may select explicitly, from server-side
    grants. Never built from client input.

    Attributes:
        qos (`frozenset[str]`): QoS names the Project may use on the Platform.
    """

    qos: frozenset[str] = frozenset()

    def allows(self, section: str, name: str, value: str) -> bool:
        if (section, name) == (SBATCH, "qos"):
            return value in self.qos
        return False


@dataclass(frozen=True)
class ResolvedSlurmOption:
    """
    One option as it will be submitted.

    Attributes:
        section (`str`): `sbatch` or `srun`.
        name (`str`): Option name, such as `cpu_bind`.
        value (`str`): The value.
        origin (`str`): `request`, `project` or `profile`.
    """

    section: str
    name: str
    value: str
    origin: str

    @property
    def flag(self) -> str:
        return f"{SPECS[self.section][self.name].flag}={self.value}"


@dataclass(frozen=True)
class ResolvedSlurmOptions:
    """
    The options of one job after resolution, with their provenance.

    Attributes:
        requested ([`slurm_options.SlurmOptions`]): The caller's options, as sent.
        options (`tuple[ResolvedSlurmOption, ...]`): Every option that will be passed;
            any other is native (omitted).
        profile_id (`str`), profile_version (`int`): The profile resolved against.
    """

    requested: SlurmOptions
    options: tuple[ResolvedSlurmOption, ...]
    profile_id: str
    profile_version: int

    def sbatch_args(self) -> tuple[str, ...]:
        """Flags for `sbatch`, in a stable order."""
        return tuple(option.flag for option in self.options if option.section == SBATCH)

    def srun_args(self) -> tuple[str, ...]:
        """Flags for the worker's `srun`, in a stable order."""
        return tuple(option.flag for option in self.options if option.section == SRUN)

    def get(self, section: str, name: str) -> ResolvedSlurmOption | None:
        for option in self.options:
            if (option.section, option.name) == (section, name):
                return option
        return None

    def record(self) -> dict[str, Any]:
        """
        A JSON-ready record for the attempt: requested and resolved options, each
        resolved option's origin, and the profile version.
        """
        resolved: dict[str, dict[str, dict[str, str]]] = {}
        for option in self.options:
            resolved.setdefault(option.section, {})[option.name] = {
                "value": option.value,
                "origin": option.origin,
            }
        return {
            "requested": self.requested.to_dict(),
            "resolved": resolved,
            "profile": {"id": self.profile_id, "version": self.profile_version},
        }

    def record_json(self) -> str:
        """[`slurm_options.ResolvedSlurmOptions.record`] as canonical JSON."""
        return json.dumps(self.record(), sort_keys=True, separators=(",", ":"))


def is_step_flag(flag: str) -> bool:
    """
    Whether `flag` is one `srun` flag as [`slurm_options.ResolvedSlurmOptions.srun_args`]
    lowers it, such as `--cpu-bind=cores`: a supported step option with a value from
    its vocabulary. The backend checks every flag again before it reaches a command
    line, and the worker script repeats the check with the same vocabulary.
    """
    if not isinstance(flag, str):
        return False
    name, sep, value = flag.partition("=")
    if not sep:
        return False
    for option, spec in SPECS[SRUN].items():
        if spec.flag == name:
            if option == "distribution" and _REORDERS_RANKS.fullmatch(value.split(":")[0]):
                return False
            return spec.accepts(value)
    return False


def requested_digest_options(requested: SlurmOptions) -> dict[str, Any]:
    """
    What the idempotency digest includes: the requested options only, and nothing at
    all when none are requested, so the digest of a request without `slurm=` stays
    exactly as it was. Defaults are resolved later and are not part of the request.
    """
    return {"slurm": requested.to_dict()} if requested else {}


def resolve(
    requested: Mapping[str, Any] | SlurmOptions | None,
    *,
    distributed: bool,
    profile: SlurmProfile = NATIVE_PROFILE,
    project: Mapping[str, Any] | SlurmOptions | None = None,
    entitlement: SlurmEntitlement | None = None,
) -> ResolvedSlurmOptions:
    """
    Resolves a job's Slurm options, field by field: a permitted request, then the
    Project's default, then the profile's, else native (omitted).

    Step (`srun`) options apply only to a distributed call, whose worker starts its
    ranks with `srun`. A single-process call has no step: requesting one is refused
    rather than silently dropped, while Project and profile step defaults simply do
    not apply to it.

    Args:
        requested (`Mapping | SlurmOptions | None`): The caller's `slurm=` options.
        distributed (`bool`): Whether the call runs ranks through `srun`.
        profile ([`slurm_options.SlurmProfile`], *optional*): Defaults to
            `slurm_options.NATIVE_PROFILE`.
        project (`Mapping | SlurmOptions | None`, *optional*): The Project's defaults
            on this Platform, validated like `requested`.
        entitlement ([`slurm_options.SlurmEntitlement`], *optional*): Values the
            Project may select; none by default.

    Raises:
        [`slurm_options.SlurmOptionError`]: If an option is invalid, not permitted
            by the profile, not entitled, conflicts within one layer, or is a step
            option on a single-process call.
    """
    requested = SlurmOptions.parse(requested)
    project = SlurmOptions.parse(project)
    entitlement = entitlement or SlurmEntitlement()
    layers = {"request": requested, "project": project, "profile": profile.defaults}

    for origin in ("request", "project"):
        layer = layers[origin]
        _check_groups(layer, origin)
        for section, name, value in layer.items():
            option = _qualified(section, name)
            if option not in profile.overridable:
                raise SlurmOptionError(
                    "not_permitted",
                    f"{option} may not be set on this Platform (profile "
                    f"{profile.id} v{profile.version})",
                    option,
                )
            if SPECS[section][name].entitled and not entitlement.allows(section, name, value):
                raise SlurmOptionError(
                    "not_entitled",
                    f"{option}={value!r} is not granted to this Project on this Platform",
                    option,
                )
    if not distributed and requested.srun:
        first = requested.srun[0][0]
        raise SlurmOptionError(
            "no_step",
            f"{_qualified(SRUN, first)} needs an srun step, which only a distributed call "
            "(`nodes=`) has; a single-process call runs without one",
            _qualified(SRUN, first),
        )

    # The highest layer that sets any member of an exclusive group decides the whole
    # group: a member set only at a lower layer is superseded, not combined.
    group_origin: dict[tuple[str, str], str] = {}
    for group in EXCLUSIVE_GROUPS:
        for origin in ORIGINS:
            if any(layers[origin].get(section, name) for section, name in group):
                group_origin.update(dict.fromkeys(group, origin))
                break

    kept: list[ResolvedSlurmOption] = []
    for section in SECTIONS:
        if section == SRUN and not distributed:
            continue
        for name in sorted(SPECS[section]):
            key = (section, name)
            origins = (group_origin[key],) if key in group_origin else ORIGINS
            for origin in origins:
                value = layers[origin].get(section, name)
                if value is not None:
                    kept.append(ResolvedSlurmOption(section, name, value, origin))
                    break

    # The effective value of an entitled option must be granted whatever its origin: a
    # Platform default does not mean every Project on the Platform may use it.
    for option in kept:
        spec = SPECS[option.section][option.name]
        if spec.entitled and not entitlement.allows(option.section, option.name, option.value):
            qualified = _qualified(option.section, option.name)
            raise SlurmOptionError(
                "not_entitled",
                f"{qualified}={option.value!r} (from the {option.origin} options) is not "
                "granted to this Project on this Platform",
                qualified,
            )
    return ResolvedSlurmOptions(
        requested=requested,
        options=tuple(kept),
        profile_id=profile.id,
        profile_version=profile.version,
    )
