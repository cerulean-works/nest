import math
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from functools import update_wrapper
from pathlib import Path
from typing import Any

from . import slurm_options
from .client import SourceSetting, discover_source, execute_remote, source_setting
from .config import check_call_job_name, check_call_memory, check_call_partition, check_call_time
from .execution import Execution, submit_call
from .gpu_types import parse_gpu_type


@dataclass(frozen=True)
class Resources:
    """
    Stores the resource counts sent with a remote execution request.

    Attributes:
        gpu (`int`, *optional*, defaults to `0`): Number of requested GPUs per node.
        cpu (`int`, *optional*, defaults to `0`): Number of requested CPUs per task,
            requested with `sbatch --cpus-per-task`. `0` uses the Platform's default:
            one CPU for a single process, the operator's distributed default (for
            example 12) for each rank of a distributed call.
        nodes (`int | None`, *optional*): Number of nodes for a distributed call.
            `None` runs the call as one process on one node. A number (`1` or more)
            runs it as one rank per GPU on every node, with `RANK`, `WORLD_SIZE`,
            `LOCAL_RANK`, `MASTER_ADDR` and `MASTER_PORT` set for
            `torch.distributed`; the call returns rank 0's value.
        time (`str | None`, *optional*): Slurm time limit (`sbatch --time`) of the
            call's worker job, as a Slurm time string. A `datetime.timedelta` given
            to [`remote.remote`] is converted to one. `None` uses the Platform's
            default (`NEST_SLURM_TIME`).
        memory (`str | None`, *optional*): Memory per node of the call's worker job
            (`sbatch --mem`), as a Slurm size such as `"32G"` or `"4096M"`. `None`
            uses the Platform's memory per GPU times the GPUs per node, or the worker
            script's default.
        partition (`str | None`, *optional*): The one Slurm partition
            (`sbatch --partition`) the call's worker job runs on, overriding
            `NEST_PARTITION` and the saved choice (`nest partitions use`). `None`
            uses those, else the Platform's default partition (see
            [`partition_selection`]). The Controller decides whether the call may
            use it.
        job_name (`str | None`, *optional*): Slurm job name (`sbatch --job-name`)
            of the call's worker job. Nest names it `nest-` plus this value, or this
            value as written when it already starts with `nest-`. `None` keeps
            `nest-worker`.
        gpu_type (`str | None`, *optional*): The GPU type every GPU of the call's
            worker job must be, such as `"h200"`: a hard requirement, overriding
            `NEST_GPU_TYPE` and the saved choice (`nest gpu-types use`). `None`
            uses those, else no type (an untyped GPU request, as before; see
            [`gpu_type_selection`]). Sent only to a Controller that enforces GPU
            types (`gpu_types.PROTOCOL_CAPABILITY`); otherwise the call is refused
            before anything is sent.
        slurm ([`slurm_options.SlurmOptions`], *optional*): Structured Slurm
            options, validated from the `slurm=` mapping given to [`remote.remote`].
            Empty (the default) sends none. Step (`srun`) options need `nodes`.
    """

    gpu: int = 0
    cpu: int = 0
    nodes: int | None = None
    time: str | None = None
    memory: str | None = None
    partition: str | None = None
    job_name: str | None = None
    gpu_type: str | None = None
    slurm: slurm_options.SlurmOptions = field(default_factory=slurm_options.SlurmOptions)

    def __post_init__(self):
        """
        Validates the resource counts, the time limit, the memory size, the
        partition name, the job name and the GPU type.

        Raises:
            `TypeError`: If a count is not an integer, or `time`, `memory`,
                `partition`, `job_name` or `gpu_type` is not a string.
            `ValueError`: If a count is negative, `nodes` is less than one, `time`
                is not a bounded, positive Slurm time, `memory` is not a bounded,
                positive Slurm memory size, `partition` is not one Slurm
                partition name, `job_name` is not a valid job name (see
                [`config.slurm_job_name`]), or `gpu_type` is not a GPU type name
                ([`gpu_types.GpuTypeError`], code `invalid`).
            [`slurm_options.SlurmOptionError`]: If `slurm` holds an option Nest
                refuses, or step (`srun`) options without `nodes` (code `no_step`).
        """
        for name in ("gpu", "cpu", "nodes"):
            value = getattr(self, name)
            if name == "nodes" and value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if value < 0:
                raise ValueError(f"{name} cannot be negative")
        if self.nodes is not None and self.nodes < 1:
            raise ValueError("nodes must be at least 1")
        if self.time is not None:
            if not isinstance(self.time, str):
                raise TypeError("time must be a Slurm time string or a datetime.timedelta")
            check_call_time(self.time)
        if self.memory is not None:
            if isinstance(self.memory, bool) or not isinstance(self.memory, str):
                raise TypeError("memory must be a Slurm memory size string such as '32G'")
            check_call_memory(self.memory)
        if self.partition is not None:
            if not isinstance(self.partition, str):
                raise TypeError("partition must be a Slurm partition name (a string)")
            check_call_partition(self.partition)
        if self.job_name is not None:
            if not isinstance(self.job_name, str):
                raise TypeError("job_name must be a Slurm job name (a string)")
            check_call_job_name(self.job_name)
        if self.gpu_type is not None:
            if not isinstance(self.gpu_type, str):
                raise TypeError("gpu_type must be a GPU type name (a string)")
            parse_gpu_type(self.gpu_type)
        object.__setattr__(self, "slurm", slurm_options.SlurmOptions.parse(self.slurm))
        if self.slurm.srun and self.nodes is None:
            first = slurm_options.SRUN + "." + self.slurm.srun[0][0]
            raise slurm_options.SlurmOptionError(
                "no_step",
                f"{first} needs an srun step, which only a distributed call (`nodes=`) has; "
                "a single-process call runs without one",
                first,
            )


def slurm_time(value: str | timedelta) -> str:
    """
    A per-call time limit as the Slurm time string sent to the Controller.

    Args:
        value (`str | timedelta`): A Slurm time string, returned unchanged, or a
            `datetime.timedelta`, rounded up to whole seconds and written as
            `H:MM:SS` (or `D-HH:MM:SS` from one day).

    Raises:
        `TypeError`: If it is neither.
        `ValueError`: If it is not a bounded, positive time.
    """
    if isinstance(value, timedelta):
        seconds = math.ceil(value.total_seconds())
        if seconds <= 0:
            raise ValueError("time must be positive")
        days, rest = divmod(seconds, 86_400)
        hours, rest = divmod(rest, 3_600)
        minutes, seconds = divmod(rest, 60)
        if days:
            return check_call_time(f"{days}-{hours:02d}:{minutes:02d}:{seconds:02d}")
        return check_call_time(f"{hours}:{minutes:02d}:{seconds:02d}")
    if not isinstance(value, str):
        raise TypeError("time must be a Slurm time string or a datetime.timedelta")
    return check_call_time(value)


def _warn_project_deprecated(func: Callable, project: Path, source: SourceSetting) -> None:
    """Emits the `DeprecationWarning` of `project=`, naming the discovered source root."""
    try:
        found = discover_source(func, source)
    except ValueError:
        found = None
    if found is None:
        hint = (
            "no source root is discovered for this function; choose one with "
            "source=<directory> instead"
        )
    elif found.root == project:
        hint = f"remove it: the discovered source root {str(found.root)!r} is used"
    else:
        hint = (
            f"it differs from the discovered source root {str(found.root)!r}, so remote "
            "calls are refused; remove it, or choose the root with source=<directory>"
        )
    warnings.warn(
        f"project= is deprecated and will be removed in a future release. Nest reads "
        f"pyproject.toml and uv.lock from the source root; {hint}.",
        DeprecationWarning,
        skip_file_prefixes=(str(Path(__file__).parent),),
    )


class RemoteFunction:
    """
    Wraps a function with local and remote execution methods.

    Attributes:
        func (`Callable`): Original function.
        resources ([`remote.Resources`]): Resource counts for remote requests.
        project (`Path`, *optional*): The deprecated `project=` directory, resolved.
        source (`bool | str | Path | None`): Which local source project remote
            calls send; see [`remote.remote`].
    """

    def __init__(
        self,
        func: Callable,
        resources: Resources,
        project: str | Path | None = None,
        source: SourceSetting = None,
    ):
        """
        Stores a function, its resources, and its resolved project directory.

        Args:
            func (`Callable`): Function to wrap.
            resources ([`remote.Resources`]): Resource counts for remote requests.
            project (`str | Path`, *optional*): Deprecated; see [`remote.remote`].
                Expands `~` and resolves the path without checking for
                environment files, and emits a `DeprecationWarning`.
            source (`bool | str | Path`, *optional*): See [`remote.remote`].

        Raises:
            `TypeError`: If `source` is not `None`, a boolean or a path.
        """
        if not (source is None or isinstance(source, (bool, str, Path))):
            raise TypeError("source must be None, True, False or a directory path")
        self.func = func
        self.resources = resources
        self.source = source

        self.project = Path(project).expanduser().resolve() if project is not None else None
        if self.project is not None:
            _warn_project_deprecated(func, self.project, source)

        update_wrapper(self, func)

    def local(self, *args: Any, **kwargs: Any) -> Any:
        """
        Runs the wrapped function in the current process.

        Args:
            *args (`Any`): Positional arguments passed to the wrapped function.
            **kwargs (`Any`): Keyword arguments passed to the wrapped function.

        Returns:
            `Any`: The wrapped function's return value.

        Raises:
            `Exception`: Any exception raised by the wrapped function.
        """
        return self.func(*args, **kwargs)

    def remote(self, *args: Any, **kwargs: Any) -> Any:
        """
        Sends the wrapped function to the controller and waits for its result.

        The wait is bounded: the Controller waits at most its result timeout
        (`NEST_RESULT_TIMEOUT`, 600 seconds by default) and the client its RPC
        deadline, whatever `time=` allows the job. When either expires, the call
        raises while the Slurm job keeps running to its own time limit; nothing
        cancels it. Use [`remote.RemoteFunction.submit`] for work that can outlast
        that wait.

        Once the Controller admits the call, the SDK logs its execution ID at INFO
        (`Execution accepted execution_id=...`). Exceptions raised after that carry
        it as `execution_id`, timeouts included, and
        [`client.last_execution_id`] returns it after the call. Pass it to
        `nest execution status` and `nest execution logs`. The return value is
        only the function's.

        Args:
            *args (`Any`): Positional arguments passed to the wrapped function.
            **kwargs (`Any`): Keyword arguments passed to the wrapped function.

        Returns:
            `Any`: The deserialized return value.

        Raises:
            `OSError`: If project environment files cannot be read.
            [`client.ProjectConflictError`]: If the deprecated `project=` is not
                the discovered source root. Nothing was sent.
            [`errors.PythonVersionMismatchError`]: If the project's `requires-python`
                excludes this client's Python minor version. Nothing was sent.
            [`source.SourcePackagingError`]: If the source project cannot be
                packaged safely, or its `uv.lock` installs local packages that an
                environment build cannot install (workspace members that are
                packages, path dependencies); nothing was sent.
            `ConnectionError`: If the controller is unavailable.
            [`errors.RpcTimeoutError`]: If the 900-second request deadline expires.
            [`errors.InfrastructureError`]: If the Controller reports a classified
                SSH or Slurm failure, including queue and execution timeouts.
            `grpc.RpcError`: If another RPC error occurs.
            [`errors.RemoteExecutionError`]: If the worker returns a remote error record.
        """
        with source_setting(self.source):
            return execute_remote(self.func, self.resources, self.project, *args, **kwargs)

    def submit(self, *args: Any, **kwargs: Any) -> Execution:
        """
        Submits the wrapped function as a detached execution and returns its handle
        without waiting for it to run (C03).

        The Controller has durably accepted the call (authorized, admitted and its
        resources reserved) when this returns; environment preparation, staging and
        Slurm submission continue on the Controller even if this process exits.
        Each call is a separate, independent execution: nothing orders them, and
        whether they run at the same time is up to Slurm. `.remote()` is unchanged
        and still blocks. This is the path for long work: with `time=` on the
        decorator, the job may run up to that limit (within the Controller's
        `NEST_LIMIT_WALLTIME`) and no connection is held while it runs.

        Args:
            *args (`Any`): Positional arguments passed to the wrapped function.
            **kwargs (`Any`): Keyword arguments passed to the wrapped function.

        Returns:
            [`execution.Execution`]: Its handle, with `.id`, `.status()`,
                `.result()`, `.wait()` and `.cancel()`.

        Raises:
            `OSError`: If project environment files cannot be read.
            [`client.ProjectConflictError`]: If the deprecated `project=` is not
                the discovered source root. Nothing was sent.
            [`errors.PythonVersionMismatchError`]: If the project's `requires-python`
                excludes this client's Python minor version. Nothing was sent.
            [`source.SourcePackagingError`]: As for `.remote()`; nothing was sent.
            `ConnectionError`: If the Controller stays unreachable.
            `grpc.RpcError`: If the Controller refused the submission, such as an
                admission limit or a Controller without the Execution Registry.
            [`errors.SubmissionNotAcknowledgedError`]: If no reply arrived after
                every automatic resend; the Controller may have accepted it. Recover
                it with the error's `recover()`, never by submitting again.
        """
        with source_setting(self.source):
            return submit_call(self.func, self.resources, self.project, args, kwargs)

    def submit_with_key(self, idempotency_key: str, /, *args: Any, **kwargs: Any) -> Execution:
        """
        [`remote.RemoteFunction.submit`] under an idempotency key you choose and
        keep, such as one derived from your own job name. Submitting the same call
        again under the same key (also from another process, after a crash)
        answers the execution the Controller already accepted instead of running it
        again; [`execution.Execution.find`] finds it by the key.

        Args:
            idempotency_key (`str`): 1 to 200 printable ASCII characters, unique
                per call you mean to run once in the Project. Positional only, so a
                keyword argument of the wrapped function with that name reaches it.
            *args, **kwargs: Passed to the wrapped function.

        Raises:
            `ValueError`: If the key is not 1 to 200 printable ASCII characters.
            [`errors.SubmissionNotAcknowledgedError`]: If no reply arrived; recover
                it with its `recover()`.
        """
        with source_setting(self.source):
            return submit_call(
                self.func,
                self.resources,
                self.project,
                args,
                kwargs,
                idempotency_key=idempotency_key,
            )

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """
        Runs the wrapped function locally through [`remote.RemoteFunction.local`].

        Args:
            *args (`Any`): Positional arguments passed to the wrapped function.
            **kwargs (`Any`): Keyword arguments passed to the wrapped function.

        Returns:
            `Any`: The wrapped function's return value.

        Raises:
            `Exception`: Any exception raised by the wrapped function.
        """
        return self.local(*args, **kwargs)


def remote(
    *,
    gpu: int = 0,
    cpu: int = 0,
    nodes: int | None = None,
    time: str | timedelta | None = None,
    memory: str | None = None,
    partition: str | None = None,
    job_name: str | None = None,
    gpu_type: str | None = None,
    slurm: Mapping[str, Any] | None = None,
    project: str | Path | None = None,
    source: SourceSetting = None,
):
    """
    Creates a decorator that adds local and remote execution to a function.

    Args:
        gpu (`int`, *optional*, defaults to `0`): Number of requested GPUs per node.
        cpu (`int`, *optional*, defaults to `0`): Number of requested CPUs per task,
            requested with `sbatch --cpus-per-task`. `0` uses the Platform's default.
        nodes (`int`, *optional*): Number of nodes for a distributed call: one rank
            per GPU on every node, returning rank 0's value. Omit it to run one
            process on one node. See [`remote.Resources`].
        time (`str | timedelta`, *optional*): Slurm time limit of each call's
            worker job (`sbatch --time`): a Slurm time string such as `"2:00:00"`,
            `"120"` (minutes) or `"1-00:00:00"`, or a `datetime.timedelta`. It must
            be positive and bounded (`0` and `UNLIMITED` are refused), and the
            Controller refuses one above its `NEST_LIMIT_WALLTIME`. Omit it to use
            the Platform's default (`NEST_SLURM_TIME`). For long work, use
            `.submit()`: a blocking `.remote()` still stops waiting after the
            Controller's result timeout while the job keeps running.
        memory (`str`, *optional*): Memory per node of each call's worker job
            (`sbatch --mem`): a Slurm size in whole MiB with an optional `M`, `G` or
            `T` suffix, such as `"32G"`, `"4096M"` or `"1T"` (no suffix means MiB).
            It is per node, also for a distributed call, where all of a node's
            ranks share it. It must be positive and bounded (`0`, `K` sizes and
            fractions are refused), and the Controller refuses one above its
            `NEST_LIMIT_MEMORY_PER_NODE`. It replaces the Platform's memory (its
            `MEMORY_PER_GPU` times the GPUs per node), and lets a distributed call run
            on a Platform without `MEMORY_PER_GPU`. Omit it to keep the Platform's
            memory, or the worker script's default where it sets none.
        partition (`str`, *optional*): The Slurm partition each call's worker job
            runs on, such as `"16gpus"`: an override for a function that needs
            specific hardware. Partition names differ by Platform, so usually leave
            it out and choose one per Platform from the command line instead
            (`nest partitions use`, or `NEST_PARTITION`); with neither, calls use
            the Platform's default partition, as before. `"auto"` asks the
            Controller to place the call, and is refused before anything is sent
            until the Controller can. The Controller runs the call there only if the
            operator lists the partition for the Platform and your Project's Slurm
            account is entitled to it, and only if the call's `gpu`, `cpu`, `nodes`
            and `time` fit it. Otherwise the call is refused and nothing runs. Nest
            never picks another partition instead. Works with `.remote()` and
            `.submit()`, and needs a Controller that supports it.
        job_name (`str`, *optional*): Slurm job name (`sbatch --job-name`) of each
            call's worker job, as `squeue` shows it, such as `"train-resnet"`. Nest
            always keeps the `nest-` prefix so operators can tell Nest jobs apart:
            `"train-resnet"` names the job `nest-train-resnet`, and a value that
            already starts with `nest-` is used as written. The part after the prefix
            must be 1-64 ASCII letters, digits, `.`, `_` or `-`. Omit it to keep
            `nest-worker`. Nest tracks jobs by ID, so names need not be unique.
        gpu_type (`str`, *optional*): The GPU type each call needs, such as
            `"h200"`: a hard requirement for a function that only runs on that
            hardware, never a preference, and `gpu` stays the GPU count per node.
            GPU types differ by Platform, so usually leave it out and choose one per
            Platform from the command line instead (`nest gpu-types use`, or
            `NEST_GPU_TYPE`); with neither, calls ask for untyped GPUs, as before.
            It is sent only to a Controller that enforces GPU types against its
            operator's capability inventory; with any other Controller the call is
            refused before anything is sent, never run on another type. See
            [`gpu_types`].
        slurm (`dict`, *optional*): Structured Slurm options for experienced users,
            such as `{"srun": {"cpu_bind": "cores", "mem_bind": "local"}}`.
            `srun` step options of a distributed call (`nodes=`): `cpu_bind`,
            `mem_bind`, `distribution` (node level `block` or `*`), `hint` and
            `gpu_bind` (`none` only). `sbatch` allocation options: `qos`,
            `account` and `exclusive`, each subject to the Project's grants.
            `profile` selects a Platform Slurm profile. Values come from a closed
            vocabulary; raw flags, unknown options and options Nest manages are
            refused here, before anything is sent. Omit it to keep the Platform's
            behavior, as before. Sent only to a Controller that supports it, which
            enforces it or refuses the call; it is never silently dropped. See
            [`slurm_options`].
        project (`str | Path`, *optional*): Deprecated and to be removed in a
            future release; remove it. Remote calls now take `pyproject.toml` and
            `uv.lock` from the source root (see `source`). Until removal it still
            sends that directory's dependency files with a `DeprecationWarning`,
            and a call is refused ([`client.ProjectConflictError`]) when it is
            not the discovered source root.
        source (`bool | str | Path`, *optional*): The local source project remote
            calls send. By default (`None`) Nest discovers it from where the
            function is defined (else the `__main__` script, else the working
            directory): the nearest directory with a `pyproject.toml`, or the uv
            workspace that lists it. Its files are packaged without `.git`,
            virtual environments, caches, credentials or data files, and are
            importable on the worker. When the root also has a `uv.lock`, its
            `pyproject.toml` and `uv.lock` build the remote environment; without
            a `uv.lock`, or with one that installs local packages (uv workspace
            members, path dependencies), the call runs without one, and a one-line hint is
            printed. Both files are taken from the packaged source, under its
            exclusion, symlink and size rules. Without a `pyproject.toml` no
            source is sent. `False` sends neither source nor dependency files
            (the deprecated `project=` still sends its own); a directory path
            uses that root instead. See [`source`].

    Returns:
        `Callable`: A decorator that wraps a function in [`remote.RemoteFunction`].

    Raises:
        `TypeError`: If a count is not an integer, or `time`, `memory`,
            `partition`, `job_name` or `gpu_type` has another type.
        `ValueError`: If a count is out of range, `time` is not a bounded,
            positive Slurm time, `memory` is not a bounded, positive Slurm memory
            size, `partition` is not one Slurm partition name, `job_name` is not
            a valid job name, or `gpu_type` is not a GPU type name.
        [`slurm_options.SlurmOptionError`]: If `slurm` holds an option Nest refuses.

    Example:

    ```python
    >>> import nest
    >>> @nest.remote(gpu=1, time="2:00:00", memory="32G")
    ... def compute(x):
    ...     return x * 2
    >>> compute.local(21)
    42
    ```
    """
    resources = Resources(
        gpu=gpu,
        cpu=cpu,
        nodes=nodes,
        time=slurm_time(time) if time is not None else None,
        memory=memory,
        partition=partition,
        job_name=job_name,
        gpu_type=gpu_type,
        slurm=slurm_options.SlurmOptions.parse(slurm),
    )

    def decorator(func: Callable) -> RemoteFunction:
        """
        Wraps a function with the decorator's resources and project directory.

        Args:
            func (`Callable`): Function to wrap.

        Returns:
            [`remote.RemoteFunction`]: The wrapped function.
        """
        return RemoteFunction(func, resources, project=project, source=source)

    return decorator
