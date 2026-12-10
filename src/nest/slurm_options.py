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

PROFILE = "profile"
"""Key of a `slurm=` mapping that selects a Platform Slurm profile by ID."""

ORIGINS = ("request", "project", "profile")
"""Layers an option may come from, highest precedence first. An unset option is
`native`: omitted from the command line."""

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_ACCOUNT = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
"""A Slurm account name as the Slurm Account Registry stores it (lowercase)."""
_DISTRIBUTION_LEVEL = frozenset({"block", "cyclic", "fcyclic", "*"})
_REORDERS_RANKS = re.compile(r"cyclic|fcyclic|arbitrary|plane(=[0-9]+)?")
"""Node-level distributions that break the managed rank contract's blocks per node."""


class SlurmOptionError(ValueError):
    """
    A Slurm option that Nest refuses to submit. Raised before anything is staged.

    Attributes:
        code (`str`): Stable reason: `invalid`, `unknown`, `duplicate`, `portable`,
            `managed`, `unsupported`, `not_permitted`, `not_entitled`, `conflict`,
            `incompatible`, `no_step`, or `unknown_profile`.
        option (`str | None`): The qualified option, such as `srun.cpu_bind`, or
            `profile` for a profile selection.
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
    """Whether the effective value needs a Platform-scoped entitlement."""
    bare: bool = False
    """Lowered to the flag alone (`--exclusive`), without `=value`."""
    request_only: bool = False
    """Only a request may set it; no Project or profile default."""
    lowered: bool = True
    """Whether [`slurm_options.ResolvedSlurmOptions.sbatch_args`] carries it. The
    account is passed by the backend's own `--account` instead."""

    def accepts(self, value: str) -> bool:
        if self.values is not None:
            return value in self.values
        if self.check == "identifier":
            return _IDENTIFIER.fullmatch(value) is not None
        if self.check == "account":
            return _ACCOUNT.fullmatch(value) is not None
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
        # Authorized by the Slurm Account Registry (D08) as an explicit account: it
        # must be linked to the Project for the mode. Defaults come from the
        # registry's own Project default, never from a profile or Project layer.
        "account": _Spec(
            "--account", check="account", entitled=True, request_only=True, lowered=False
        ),
        # `--exclusive`: the job holds its nodes whole. Admission reserves every CPU
        # and GPU of each node (as Slurm allocates them), so it is admitted only
        # where the profile declares the partition's node size.
        "exclusive": _Spec("--exclusive", frozenset({"true"}), entitled=True, bare=True),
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
        profile (`str | None`): The Platform Slurm profile a request selects by ID
            (`slurm={"profile": "throughput"}`); `None` uses the Platform's default
            profile. Selecting one only chooses defaults; it never grants anything.
    """

    sbatch: tuple[tuple[str, str], ...] = ()
    srun: tuple[tuple[str, str], ...] = ()
    profile: str | None = None

    def __post_init__(self) -> None:
        if self.profile is not None and (
            not isinstance(self.profile, str) or not _IDENTIFIER.fullmatch(self.profile)
        ):
            raise SlurmOptionError("invalid", f"Invalid Slurm profile ID {self.profile!r}", PROFILE)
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
        Validates a `slurm=` mapping such as `{"srun": {"cpu_bind": "cores"}}`, with
        an optional `"profile"` key naming a Platform Slurm profile.

        Option names may use `_` or `-`; the two spellings of one option count as a
        duplicate. Values must be strings from the option's vocabulary, except that
        `sbatch.exclusive` also takes `True` (stored as `"true"`).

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
        sections: dict[str, Any] = {}
        for section, options in value.items():
            if section == PROFILE:
                if not isinstance(options, str):
                    raise SlurmOptionError("invalid", "slurm['profile'] must be a string", PROFILE)
                sections[PROFILE] = options
                continue
            if section not in SECTIONS:
                raise SlurmOptionError(
                    "unknown",
                    f"Unknown Slurm section {section!r}; use 'sbatch' (allocation) or 'srun' "
                    "(step) options, or 'profile'",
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

    def to_dict(self) -> dict[str, Any]:
        """The options as a canonical mapping, omitting empty sections and an unset
        profile."""
        result: dict[str, Any] = {
            section: dict(getattr(self, section)) for section in SECTIONS if getattr(self, section)
        }
        if self.profile is not None:
            result[PROFILE] = self.profile
        return result

    def without_profile(self) -> SlurmOptions:
        """The same options without a profile selection: a layer of defaults."""
        return SlurmOptions(self.sbatch, self.srun)

    def __bool__(self) -> bool:
        return bool(self.sbatch or self.srun or self.profile is not None)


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
        if value is True and spec.bare:
            value = "true"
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
class NodeSize:
    """
    What one whole node of a partition holds, as an operator declares it in a Slurm
    profile, so an exclusive job can be reserved and accounted for.

    Attributes:
        cpus (`int`): CPUs Slurm allocates with the node (its `CPUEfctv`).
        gpus (`int`): GPUs (GRES) of the node; `0` for a CPU partition.
    """

    cpus: int
    gpus: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.cpus, int)
            or not isinstance(self.gpus, int)
            or isinstance(self.cpus, bool)
            or isinstance(self.gpus, bool)
            or self.cpus < 1
            or self.gpus < 0
        ):
            raise ValueError("A node size needs at least one CPU and no negative GPUs")


def _default_overridable() -> frozenset[str]:
    return frozenset(_qualified(SRUN, name) for name in SPECS[SRUN])


@dataclass(frozen=True)
class SlurmProfile:
    """
    A Platform's versioned Slurm tuning: defaults and which options callers may set.

    Operators change a profile by publishing a new `version`; attempts record the
    version they ran with. `slurm_options.NATIVE_PROFILE` sets nothing, which keeps
    today's behavior until a reviewed tuned profile exists.

    Attributes:
        id (`str`): Profile ID, such as `throughput`.
        version (`int`): Nonnegative version, bumped on every change.
        defaults ([`slurm_options.SlurmOptions`]): The profile's tuned defaults.
        overridable (`frozenset[str]`): Qualified options (`srun.cpu_bind`) a request
            or Project default may set. Defaults to every step option; allocation
            options (`sbatch.qos`, `sbatch.account`, `sbatch.exclusive`) are never
            overridable unless listed.
        restricted (`bool`): Whether a Project needs a `profile` grant for its
            account to select it. The Platform's default profile is never
            restricted, since every call without a selection uses it.
        exclusive_nodes (`tuple[tuple[str, NodeSize], ...]`): Per partition, the
            node size an exclusive job is reserved with. `sbatch.exclusive` is
            refused on a partition without one.
    """

    id: str
    version: int
    defaults: SlurmOptions = field(default_factory=SlurmOptions)
    overridable: frozenset[str] = field(default_factory=_default_overridable)
    restricted: bool = False
    exclusive_nodes: tuple[tuple[str, NodeSize], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not _IDENTIFIER.fullmatch(self.id):
            raise ValueError(f"Invalid Slurm profile ID {self.id!r}")
        if not isinstance(self.version, int) or isinstance(self.version, bool):
            raise ValueError("Slurm profile version must be an integer")  # noqa: TRY004
        if self.version < 0:
            raise ValueError("Slurm profile version cannot be negative")
        if not isinstance(self.defaults, SlurmOptions):
            raise SlurmOptionError(
                "invalid", "SlurmProfile.defaults must be SlurmOptions; build it with parse()"
            )
        if self.defaults.profile is not None:
            raise ValueError("A profile's defaults cannot select another profile")
        known = {_qualified(section, name) for section in SECTIONS for name in SPECS[section]}
        unknown = set(self.overridable) - known
        if unknown:
            raise ValueError(f"Unknown overridable Slurm options: {', '.join(sorted(unknown))}")
        for section, name, _ in self.defaults.items():
            if SPECS[section][name].request_only:
                raise ValueError(
                    f"A profile cannot default {_qualified(section, name)}: it comes from the "
                    "Project's Slurm account mapping"
                )
        partitions = [partition for partition, _ in self.exclusive_nodes]
        for partition, size in self.exclusive_nodes:
            if not _IDENTIFIER.fullmatch(partition) or not isinstance(size, NodeSize):
                raise ValueError(f"Invalid exclusive node size for partition {partition!r}")
        if len(set(partitions)) != len(partitions):
            raise ValueError("A partition's exclusive node size is given more than once")
        uses_exclusive = (
            _qualified(SBATCH, "exclusive") in self.overridable
            or self.defaults.get(SBATCH, "exclusive") is not None
        )
        if uses_exclusive and not self.exclusive_nodes:
            raise ValueError(
                f"Profile {self.id!r} permits sbatch.exclusive but declares no partition's "
                "node size (exclusive_nodes), so no exclusive job could be accounted for"
            )
        _check_groups(self.defaults, "profile")

    def node_size(self, partition: str) -> NodeSize | None:
        """The declared node size of `partition`, or `None`."""
        return dict(self.exclusive_nodes).get(partition)


NATIVE_PROFILE = SlurmProfile("native", 0)
"""The default profile: no tuned defaults, so every unset option stays native."""


@dataclass(frozen=True)
class SlurmProfiles:
    """
    A Platform's Slurm profiles, as the operator configures them
    (`<prefix>SLURM_PROFILES`): the profile calls use without a selection, and the
    others a request may select by ID.

    Attributes:
        profiles (`tuple[SlurmProfile, ...]`): Every profile, by ID.
        default (`str`): The ID of the profile used without a selection.
    """

    profiles: tuple[SlurmProfile, ...] = (NATIVE_PROFILE,)
    default: str = NATIVE_PROFILE.id

    def __post_init__(self) -> None:
        ids = [profile.id for profile in self.profiles]
        if len(set(ids)) != len(ids):
            raise ValueError("A Slurm profile ID is given more than once")
        found = self.get(self.default)
        if found is None:
            raise ValueError(f"The default Slurm profile {self.default!r} is not defined")
        if found.restricted:
            raise ValueError(f"The default Slurm profile {self.default!r} cannot be restricted")

    def get(self, profile_id: str) -> SlurmProfile | None:
        return next((profile for profile in self.profiles if profile.id == profile_id), None)

    def select(self, requested: str | None, entitlement: SlurmEntitlement) -> SlurmProfile:
        """
        The profile a call resolves against: the requested one, or the default.

        Raises:
            [`slurm_options.SlurmOptionError`]: `unknown_profile` when the Platform
                has no such profile, `not_entitled` for a restricted profile the
                Project's account is not granted.
        """
        if requested is None:
            found = self.get(self.default)
            assert found is not None
            return found
        found = self.get(requested)
        if found is None:
            raise SlurmOptionError(
                "unknown_profile",
                f"This Platform has no Slurm profile {requested!r}; the profiles are "
                f"{', '.join(sorted(profile.id for profile in self.profiles))}",
                PROFILE,
            )
        if found.restricted and found.id not in entitlement.profiles:
            raise SlurmOptionError(
                "not_entitled",
                f"Slurm profile {found.id!r} is not granted to this Project on this Platform",
                PROFILE,
            )
        return found


DEFAULT_PROFILES = SlurmProfiles()
"""A Platform without `<prefix>SLURM_PROFILES`: only the native profile."""


def parse_profiles(data: Any) -> SlurmProfiles:
    """
    Parses a Platform's operator configuration of Slurm profiles:

    ```json
    {
      "default": "tuned",
      "profiles": [
        {"id": "tuned", "version": 3,
         "defaults": {"srun": {"cpu_bind": "cores", "mem_bind": "local"}},
         "overridable": ["srun.cpu_bind", "srun.mem_bind", "sbatch.qos"]},
        {"id": "whole-node", "version": 1, "restricted": true,
         "overridable": ["sbatch.exclusive"],
         "exclusive_nodes": {"gpu": {"cpus": 112, "gpus": 8}}}
      ]
    }
    ```

    `native` (version 0, no defaults) is always defined unless the configuration
    defines its own `native`. `default` defaults to `native`. Every option and value
    is validated as a request's would be.

    Raises:
        `ValueError`: For anything malformed, unknown, or inconsistent.
    """
    if not isinstance(data, Mapping):
        raise ValueError("Slurm profiles must be a JSON object with 'profiles'")  # noqa: TRY004
    unknown = set(data) - {"default", "profiles"}
    if unknown:
        raise ValueError(f"Unknown Slurm profiles key(s): {', '.join(sorted(map(str, unknown)))}")
    entries = data.get("profiles")
    if not isinstance(entries, list) or not entries:
        raise ValueError("'profiles' must be a non-empty list")
    profiles: list[SlurmProfile] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ValueError("Each Slurm profile must be an object")  # noqa: TRY004
        extra = set(entry) - {
            "id",
            "version",
            "defaults",
            "overridable",
            "restricted",
            "exclusive_nodes",
        }
        if extra:
            raise ValueError(f"Unknown Slurm profile key(s): {', '.join(sorted(map(str, extra)))}")
        overridable = entry.get("overridable")
        if overridable is not None and (
            not isinstance(overridable, list) or not all(isinstance(o, str) for o in overridable)
        ):
            raise ValueError("'overridable' must be a list of qualified options")
        nodes = entry.get("exclusive_nodes", {})
        if not isinstance(nodes, Mapping):
            raise ValueError("'exclusive_nodes' must map partitions to {cpus, gpus}")  # noqa: TRY004
        sizes: list[tuple[str, NodeSize]] = []
        for partition, size in nodes.items():
            if not isinstance(size, Mapping) or set(size) != {"cpus", "gpus"}:
                raise ValueError(f"exclusive_nodes[{partition!r}] must be {{cpus, gpus}}")
            sizes.append((str(partition), NodeSize(size["cpus"], size["gpus"])))
        restricted = entry.get("restricted", False)
        if not isinstance(restricted, bool):
            raise ValueError("'restricted' must be true or false")  # noqa: TRY004
        try:
            defaults = SlurmOptions.parse(entry.get("defaults"))
        except SlurmOptionError as exc:
            raise ValueError(f"Slurm profile {entry.get('id')!r}: {exc}") from None
        profiles.append(
            SlurmProfile(
                id=entry.get("id"),  # type: ignore[arg-type]
                version=entry.get("version"),  # type: ignore[arg-type]
                defaults=defaults,
                overridable=(
                    frozenset(overridable) if overridable is not None else _default_overridable()
                ),
                restricted=restricted,
                exclusive_nodes=tuple(sorted(sizes)),
            )
        )
    if not any(profile.id == NATIVE_PROFILE.id for profile in profiles):
        profiles.insert(0, NATIVE_PROFILE)
    default = data.get("default", NATIVE_PROFILE.id)
    if not isinstance(default, str):
        raise ValueError("'default' must be a profile ID")  # noqa: TRY004
    return SlurmProfiles(tuple(profiles), default)


@dataclass(frozen=True)
class SlurmEntitlement:
    """
    What a Project may select explicitly on a Platform, from server-side grants of
    its resolved Slurm account. Never built from client input.

    Attributes:
        qos (`frozenset[str]`): QoS names the account is granted.
        accounts (`frozenset[str]`): Account names the Slurm Account Registry
            authorized for the call (the explicit account it accepted).
        exclusive (`bool`): Whether the account is granted exclusive nodes.
        profiles (`frozenset[str]`): Restricted profiles the account is granted.
    """

    qos: frozenset[str] = frozenset()
    accounts: frozenset[str] = frozenset()
    exclusive: bool = False
    profiles: frozenset[str] = frozenset()

    def allows(self, section: str, name: str, value: str) -> bool:
        if (section, name) == (SBATCH, "qos"):
            return value in self.qos
        if (section, name) == (SBATCH, "account"):
            return value in self.accounts
        if (section, name) == (SBATCH, "exclusive"):
            return self.exclusive and value == "true"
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
        spec = SPECS[self.section][self.name]
        return spec.flag if spec.bare else f"{spec.flag}={self.value}"


@dataclass(frozen=True)
class ResolvedSlurmOptions:
    """
    The options of one job after resolution, with their provenance.

    Attributes:
        requested ([`slurm_options.SlurmOptions`]): The caller's options, as sent.
        options (`tuple[ResolvedSlurmOption, ...]`): Every option that will be passed;
            any other is native (omitted).
        profile_id (`str`), profile_version (`int`): The profile resolved against.
        profile_origin (`str`): `request` when the caller selected the profile, else
            `platform` (the Platform's default profile).
    """

    requested: SlurmOptions
    options: tuple[ResolvedSlurmOption, ...]
    profile_id: str
    profile_version: int
    profile_origin: str = "platform"

    def sbatch_args(self) -> tuple[str, ...]:
        """Flags for `sbatch`, in a stable order. The account is not among them: the
        backend passes the resolved account as its own `--account`."""
        return tuple(
            option.flag
            for option in self.options
            if option.section == SBATCH and SPECS[SBATCH][option.name].lowered
        )

    def srun_args(self) -> tuple[str, ...]:
        """Flags for the worker's `srun`, in a stable order."""
        return tuple(option.flag for option in self.options if option.section == SRUN)

    def get(self, section: str, name: str) -> ResolvedSlurmOption | None:
        for option in self.options:
            if (option.section, option.name) == (section, name):
                return option
        return None

    def value(self, section: str, name: str) -> str | None:
        option = self.get(section, name)
        return option.value if option is not None else None

    @property
    def exclusive(self) -> bool:
        return self.value(SBATCH, "exclusive") == "true"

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


def is_allocation_flag(flag: str) -> bool:
    """
    Whether `flag` is one `sbatch` flag as
    [`slurm_options.ResolvedSlurmOptions.sbatch_args`] lowers it: `--qos=<name>` or
    `--exclusive`. The backend checks every flag again before it reaches `sbatch`.
    """
    if not isinstance(flag, str):
        return False
    for spec in SPECS[SBATCH].values():
        if not spec.lowered:
            continue
        if spec.bare:
            if flag == spec.flag:
                return True
            continue
        name, sep, value = flag.partition("=")
        if sep and name == spec.flag and spec.accepts(value):
            return True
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
    profile_origin: str | None = None,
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
            Its profile selection, if any, is the caller's to resolve (see
            [`slurm_options.SlurmProfiles.select`]); pass the selected `profile`.
        distributed (`bool`): Whether the call runs ranks through `srun`.
        profile ([`slurm_options.SlurmProfile`], *optional*): Defaults to
            `slurm_options.NATIVE_PROFILE`.
        project (`Mapping | SlurmOptions | None`, *optional*): The Project's defaults
            on this Platform, validated like `requested`. It may not set an account
            or select a profile.
        entitlement ([`slurm_options.SlurmEntitlement`], *optional*): Values the
            Project may select; none by default.
        profile_origin (`str`, *optional*): How the profile was chosen; defaults to
            `request` when `requested` selects one, else `platform`.

    Raises:
        [`slurm_options.SlurmOptionError`]: If an option is invalid, not permitted
            by the profile, not entitled, conflicts within one layer, is a step
            option on a single-process call, or is an account default.
    """
    requested = SlurmOptions.parse(requested)
    project = SlurmOptions.parse(project)
    entitlement = entitlement or SlurmEntitlement()
    if project.profile is not None:
        raise SlurmOptionError(
            "not_permitted", "A Project default cannot select a Slurm profile", PROFILE
        )
    for section, name, _ in project.items():
        if SPECS[section][name].request_only:
            option = _qualified(section, name)
            raise SlurmOptionError(
                "not_permitted",
                f"A Project default cannot set {option}: the Project's default account comes "
                "from its Slurm account mapping",
                option,
            )
    layers = {
        "request": requested.without_profile(),
        "project": project,
        "profile": profile.defaults,
    }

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
        profile_origin=profile_origin
        or ("request" if requested.profile is not None else "platform"),
    )
