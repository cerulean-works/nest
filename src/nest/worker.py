import os
import shutil
import subprocess
import sys
from pathlib import Path

import cloudpickle

from . import outcome, python_version, source, user_output
from ._logging import configure_logging, get_logger, operation, request_context
from .errors import (
    PythonVersionMismatchError,
    PythonVersionUnverifiedError,
    SuppliedNestRequirementsError,
)
from .gpu import GpuUnavailableError, check_gpu_access

logger = get_logger("nest.worker")


def main() -> int:
    """
    Executes a serialized call from the worker's command-line paths.

    Reads `input_path` and `output_path` from `sys.argv`, followed by an optional
    `user_python` executable. With a user interpreter, copies cloudpickle beside
    the input, links this worker's `nest` package beside it ([`worker.link_nest`]),
    and runs `user_runner.py` in isolated mode. Otherwise, executes the
    call in this process. Writes the return value or a remote error record to the
    output file with cloudpickle, then the plain-JSON outcome sidecar
    (`outcome.json`, see [`outcome`]) saying whether the call returned or raised,
    so the Controller can tell without unpickling the result. The function's own
    stdout and stderr go to [`user_output.USER_OUTPUT_FILE`] beside the result, not
    to the job's log (see [`user_output`]).

    When the Controller staged the client's Python version beside the input
    ([`python_version.VERSION_FILE`]), first compares it with the interpreter that
    would unpickle the call (the user interpreter, or this one); on a mismatch,
    writes a `nest.errors.PythonVersionMismatchError` record instead (its subclass
    `PythonVersionUnverifiedError` when the version cannot be verified) and does not
    run the call, rather than failing while unpickling.

    When the worker script passes a GPU request (`NEST_GPU_REQUESTED`), first runs
    [`gpu.check_gpu_access`]; if the GPUs Slurm assigned are unusable, writes a
    `nest.gpu.GpuUnavailableError` record instead and does not run the call.

    Returns:
        `int`: The process exit status: `0`, or [`outcome.RANK_RAISED_EXIT`] when a
        rank of a distributed call recorded a `raised` outcome, so that `srun
        --kill-on-bad-exit=1` stops the other ranks. A single process exits `0`
        after recording either outcome.

    Raises:
        `ValueError`: If the command line does not contain two or three arguments.
        `subprocess.CalledProcessError`: If the user interpreter exits unsuccessfully
            (other than a distributed rank's [`outcome.RANK_RAISED_EXIT`]).
        `RuntimeError`: If the user process does not produce a nonempty result file
            and its outcome sidecar.
        `OSError`: If bootstrap files or the result file cannot be written.

    A rank of a distributed call other than rank 0 runs with `NEST_DISCARD_RESULT=1`:
    it writes `None` in place of its return value, so only rank 0's value is kept.
    `python -m nest.worker --merge-ranks <job_dir> <world_size>` then publishes the
    call's result from the ranks' own directories; see [`worker.merge_ranks`].
    """
    if len(sys.argv) == 4 and sys.argv[1] == "--merge-ranks":
        merge_ranks(Path(sys.argv[2]), int(sys.argv[3]))
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == "--extract-source":
        extract_source(Path(sys.argv[2]))
        return 0
    if len(sys.argv) not in (3, 4):
        raise ValueError("Usage: python -m nest.worker <input_path> <output_path> [user_python]")

    input_path = Path(sys.argv[1])
    output_path = Path(sys.argv[2])
    user_python = sys.argv[3] if len(sys.argv) == 4 else None
    source_dir = input_path.parent / source.SOURCE_DIR
    logger.info("Worker input job_dir=%s user_environment=%s", input_path.parent, bool(user_python))
    # A retry runs in the same directory: never report an earlier attempt's outcome.
    outcome.clear(output_path.parent)

    # cloudpickle loads only in the Python minor version that pickled the call.
    try:
        check_python_version(input_path.parent, user_python or None)
    except PythonVersionMismatchError as exc:
        logger.error("Python version check failed job_dir=%s: %s", input_path.parent, exc)
        _write_error(output_path, exc, source_dir)
        return _raised_status()

    # The caller's source, extracted once per job by the worker script, is importable
    # before the call is unpickled, and is the call's working directory.
    try:
        paths = source.python_paths(input_path.parent)
    except source.InvalidSourceError as exc:
        logger.error("Source unavailable job_dir=%s: %s", input_path.parent, exc)
        _write_error(output_path, exc, source_dir)
        return _raised_status()
    if paths is not None:
        logger.info("Source ready job_dir=%s python_paths=%s", input_path.parent, len(paths))
        os.chdir(input_path.parent / source.SOURCE_DIR)

    # A GPU request must see exactly its allocation before user code runs.
    try:
        gpus = check_gpu_access()
    except GpuUnavailableError as exc:
        logger.error("GPU check failed job_dir=%s: %s", input_path.parent, exc)
        _write_error(output_path, exc, source_dir)
        return _raised_status()

    if gpus is not None:
        logger.info(
            "GPUs ready count=%s visible_devices=%s cuda_driver=%s",
            gpus.device_count,
            gpus.visible_devices,
            gpus.driver_version,
        )

    if user_python:
        # Prepare cloudpickle bootstrap for the user process, beside this process's
        # own output: the ranks of a distributed call share the input's directory.
        bootstrap_dir = output_path.parent / ".nest-bootstrap"
        cloudpickle_source = Path(cloudpickle.__file__).parent

        shutil.copytree(
            cloudpickle_source,
            bootstrap_dir / "cloudpickle",
            dirs_exist_ok=True,
        )

        shutil.copyfile(
            Path(__file__).with_name("_logging.py"),
            bootstrap_dir / "nest_logging.py",
        )
        shutil.copyfile(
            Path(__file__).with_name("outcome.py"),
            bootstrap_dir / "nest_outcome.py",
        )
        shutil.copyfile(
            Path(__file__).with_name("user_output.py"),
            bootstrap_dir / "nest_user_output.py",
        )
        link_nest(bootstrap_dir)
        # The linked nest imports against the environment's packages.
        try:
            check_supplied_nest(user_python)
        except SuppliedNestRequirementsError as exc:
            logger.error("Environment check failed job_dir=%s: %s", input_path.parent, exc)
            _write_error(output_path, exc, source_dir)
            return _raised_status()
        runner_path = Path(__file__).with_name("user_runner.py")
        logger.info(
            "User interpreter starting python=%s job_dir=%s", user_python, input_path.parent
        )

        # Avoid leaking the Nest virtual environment into the user process
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        env["VIRTUAL_ENV"] = str(Path(user_python).parent.parent)
        # `-I` ignores PYTHONPATH: user_runner.py adds these itself.
        env.pop(SOURCE_PATH_VARIABLE, None)
        if paths is not None:
            env[SOURCE_PATH_VARIABLE] = os.pathsep.join(map(str, paths))

        completed = subprocess.run(
            [
                user_python,
                "-I",
                str(runner_path),
                str(input_path),
                str(output_path),
            ],
            env=env,
            check=False,  # A distributed rank's non-zero status is checked below.
        )
        # A rank whose call raised exits non-zero after recording it.
        rank_raised = outcome.distributed() and completed.returncode == outcome.RANK_RAISED_EXIT
        if completed.returncode != 0 and not rank_raised:
            raise subprocess.CalledProcessError(completed.returncode, completed.args)

        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise RuntimeError("User process did not produce a result")
        if not (output_path.parent / outcome.OUTCOME_FILE).is_file():
            raise RuntimeError("User process did not report whether the call returned or raised")

        logger.info("User interpreter completed job_dir=%s", input_path.parent)
        return completed.returncode

    # Execute in Nest Runtime when no user environment is specified
    if paths is not None:
        sys.path[0:0] = [str(p) for p in paths]
    try:
        # Deserializing function and arguments
        with input_path.open("rb") as f:
            func, args, kwargs = cloudpickle.load(f)

        # Execute function; its stdout and stderr go to its own file (#287).
        with user_output.captured(output_path.parent, source_dir=source_dir, internal=_INTERNAL):
            result = func(*args, **kwargs)
        if os.environ.get("NEST_DISCARD_RESULT") == "1":
            result = None

        # Serializing return value
        with outcome.publish(output_path) as f:
            cloudpickle.dump(result, f)

    except BaseException as exc:  # noqa: BLE001 - any failure becomes the error record
        # Every exception, `sys.exit("...")` and `KeyboardInterrupt` included, is
        # the call's: recorded as raised, never left for Python to print on the
        # job's stderr. Only its type goes to the worker log: a platform
        # administrator may read that without reading the output (#430). The
        # message and traceback go to the error record and the output.
        logger.error(
            "User function failed job_dir=%s error_type=%s",
            input_path.parent,
            outcome.error_type_of(exc),
        )
        _write_error(output_path, exc, source_dir)
        return _raised_status()

    outcome.write(output_path.parent, outcome.RETURNED)
    return 0


def _raised_status() -> int:
    """Exit status after recording a `raised` outcome; see [`worker.main`]."""
    return outcome.RANK_RAISED_EXIT if outcome.distributed() else 0


def check_python_version(job_dir: Path, user_python: str | None) -> None:
    """
    Compares the client's Python major.minor, staged in `job_dir` by the Controller
    ([`python_version.VERSION_FILE`]), with the interpreter that would unpickle the
    call: `user_python`, asked in a separate process, or this one. Checks nothing
    only when no version was staged (an older client or Controller). A staged
    version that is malformed, or a user interpreter that does not report its own
    version, fails closed: the call is not run, since it cannot be shown safe.

    Raises:
        [`errors.PythonVersionMismatchError`]: If the versions differ.
        [`errors.PythonVersionUnverifiedError`]: If a staged version, or the user
            interpreter's version, cannot be verified.
    """
    try:
        expected = (job_dir / python_version.VERSION_FILE).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return
    except (OSError, UnicodeDecodeError) as exc:
        raise PythonVersionUnverifiedError(
            f"The staged client Python version could not be read ({type(exc).__name__}), so "
            "the call's interpreter could not be verified; it did not run. Call again; if "
            "it persists, report it to the Platform operator"
        ) from exc
    if not python_version.is_version(expected):
        raise PythonVersionUnverifiedError(
            f"The staged client Python version {expected[:32]!r} is not a major.minor "
            "such as 3.14, so the call's interpreter could not be verified; it did not "
            "run. Call again; if it persists, report it to the Platform operator"
        )
    if user_python is None:
        actual = python_version.client_version()
    else:
        actual = _probe_version(user_python)
    logger.info("Python version expected=%s actual=%s", expected, actual)
    python_version.check_interpreter(expected, actual, user_environment=user_python is not None)


def _probe_version(user_python: str) -> str:
    """
    The major.minor `user_python` reports: the last line its probe prints, so a
    startup message before it is tolerated.

    Raises:
        [`errors.PythonVersionUnverifiedError`]: If the interpreter cannot be
            started, times out, fails, or prints no major.minor.
    """
    try:
        probe = subprocess.run(
            [user_python, "-I", "-c", python_version.PROBE],
            capture_output=True,
            # Bytes that are not UTF-8 cannot match a version, and must not raise.
            encoding="utf-8",
            errors="replace",
            timeout=PYTHON_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = (
            f"did not report it within {PYTHON_PROBE_TIMEOUT:g} seconds"
            if isinstance(exc, subprocess.TimeoutExpired)
            else f"could not be started ({exc.strerror or exc})"
        )
    else:
        lines = [line.strip() for line in probe.stdout.splitlines() if line.strip()]
        actual = lines[-1] if lines else ""
        if probe.returncode == 0 and python_version.is_version(actual):
            return actual
        reason = f"exited with status {probe.returncode} without reporting it"
    logger.error("User interpreter version unknown python=%s: %s", user_python, reason)
    raise PythonVersionUnverifiedError(
        f"The call's environment interpreter {user_python} was asked for its Python "
        f"version before unpickling and {reason}, so the call did not run. Call "
        "again; if it persists, the environment may be broken: report it to the "
        "Platform operator, who can remove it so that it is rebuilt"
    )


def link_nest(bootstrap_dir: Path) -> None:
    """
    Makes this worker's own `nest` package importable as `nest` in the user process:
    a symbolic link `bootstrap_dir/nest` to it (in a bundle job, the bundle's
    `site/nest`, which no job writes to), which `user_runner.py` puts first on
    `sys.path`. User code that imports `nest` gets the worker's version, as a call
    without an environment does, whatever `nest` the project's uv.lock pins: the
    environment build never installs that one (`environment-smoke.sbatch`; #375).

    Beside it, a link to the package's `.dist-info` directory installed next to it
    (the bundle's), under either distribution name ([`worker.NEST_DISTRIBUTIONS`]),
    so `nest.__version__` and `importlib.metadata.version` report the
    worker's version there instead of `0+unknown` (#395). A package with no
    `.dist-info` beside it (a source checkout) gets none. Links cost no copy per
    call. A retry in the same directory replaces them, and drops a `.dist-info`
    link an earlier worker left, so only one version is ever found.

    Raises:
        `OSError`: If a link cannot be created.
    """
    installed = Path(__file__).absolute().parent
    links = {"nest": installed.resolve()}
    metadata = _own_dist_info(installed)
    if metadata is not None:
        links[metadata.name] = metadata.resolve()
    for stale in bootstrap_dir.glob("*.dist-info"):
        if stale.name not in links and stale.is_symlink():
            stale.unlink()
    for name, target in links.items():
        staged = bootstrap_dir / f".nest-{os.getpid()}"
        staged.unlink(missing_ok=True)
        staged.symlink_to(target, target_is_directory=True)
        staged.replace(bootstrap_dir / name)


def _own_dist_info(package: Path) -> Path | None:
    """
    The `.dist-info` directory installed beside `package` (this `nest`) for one of
    [`worker.NEST_DISTRIBUTIONS`], in their order; None if there is none.
    """
    for name in NEST_DISTRIBUTIONS:
        found = sorted(package.parent.glob(f"{name.replace('-', '_')}-*.dist-info"))
        if found:
            return found[-1]
    return None


def check_supplied_nest(user_python: str) -> None:
    """
    Checks that the environment of `user_python` meets the requirements of the
    `nest` this worker supplies to it ([`worker.link_nest`]): every dependency in
    this `nest`'s metadata (`Requires-Dist`, with markers for this interpreter, and
    those of the extras it names) is installed there, at an allowed version.

    Checks only when the environment's `uv.lock` pins a Nest distribution
    ([`worker.NEST_DISTRIBUTIONS`]): the build skipped that one, and the environment holds its dependencies, which may be older or fewer
    than this `nest`'s. Code in an environment whose lock does not pin `nest` never
    imported it, so nothing is checked then. Nothing is checked either when this
    `nest` has no metadata under either name (a checkout run without installing it).

    The environment's packages are read from its `site-packages` and the
    directories its `.pth` files add, as the user interpreter's `site` would.

    Raises:
        [`errors.SuppliedNestRequirementsError`]: If a requirement is unmet; the
            message names each.
    """
    from importlib import metadata

    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    venv = Path(user_python).parent.parent
    # <environment>/runtimes/<runtime>/.venv: see environment-smoke.sbatch.
    locked = _locked_nest(venv.parent.parent.parent / "uv.lock")
    if locked is None:
        return
    own = None
    for name in NEST_DISTRIBUTIONS:
        try:
            own = metadata.distribution(name)
            break
        except metadata.PackageNotFoundError:
            continue
    if own is None:
        logger.warning("Supplied nest has no metadata; environment not checked")
        return
    installed = {
        canonicalize_name(dist.metadata["Name"]): dist
        for dist in metadata.distributions(path=[str(p) for p in _site_dirs(venv)])
        if dist.metadata["Name"]
    }

    unmet: list[str] = []
    seen: set[tuple[str, str]] = set()
    pending = [(Requirement(line), "") for line in own.requires or ()]
    while pending:
        requirement, extra = pending.pop(0)
        if requirement.marker is not None and not requirement.marker.evaluate({"extra": extra}):
            continue
        name = canonicalize_name(requirement.name)
        dist = installed.get(name)
        if dist is None:
            unmet.append(f"{requirement.name} (not installed)")
            continue
        found = dist.version
        if not requirement.specifier.contains(found, prereleases=True):
            unmet.append(f"{requirement.name}{requirement.specifier} (found {found})")
            continue
        for wanted in sorted(requirement.extras):
            if (name, wanted) not in seen:
                seen.add((name, wanted))
                pending += [(Requirement(line), wanted) for line in dist.requires or ()]
    if unmet:
        raise SuppliedNestRequirementsError(
            f"The project environment does not meet the requirements of Nest {own.version}, "
            "which the Platform supplies to the call in place of the nest that uv.lock "
            f"pins: {', '.join(unmet)}. Update the lock to the Nest the Platform runs "
            f"(for example, `uv lock --upgrade-package {locked}`, or pin the commit it runs) "
            "and call again; the call did not run"
        )


NEST_DISTRIBUTIONS = ("cerulean-nest", "nest")
"""
The distribution names of the `nest` package: `cerulean-nest` on PyPI, and `nest`
in a Git install before the rename. `environment-smoke.sbatch` skips both.
"""


def _locked_nest(lock: Path) -> str | None:
    """The Nest distribution the uv.lock at `lock` pins; None if none or unreadable."""
    import tomllib

    try:
        packages = tomllib.loads(lock.read_text(encoding="utf-8")).get("package", [])
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        logger.warning("Environment lock unreadable path=%s: %s", lock, type(exc).__name__)
        return None
    names = {p.get("name") for p in packages if isinstance(p, dict)}
    return next((name for name in NEST_DISTRIBUTIONS if name in names), None)


def _site_dirs(venv: Path) -> list[Path]:
    """`venv`'s site-packages and the existing directories its `.pth` files add."""
    dirs = sorted(venv.glob("lib/python*/site-packages"))
    for site_dir in list(dirs):
        for pth in sorted(site_dir.glob("*.pth")):
            try:
                lines = pth.read_text(encoding="utf-8").splitlines()
            except OSError, UnicodeDecodeError:
                continue
            for line in lines:
                line = line.strip()
                if line and not line.startswith(("#", "import ", "import\t")):
                    path = site_dir / line
                    if path.is_dir():
                        dirs.append(path)
    return dirs


PYTHON_PROBE_TIMEOUT = 60.0
"""Most seconds the user interpreter may take to report its version."""


SOURCE_PATH_VARIABLE = "NEST_SOURCE_PATH"
"""Passes the extracted source's `sys.path` entries to `user_runner.py`."""


def extract_source(job_dir: Path) -> None:
    """
    Verifies and extracts the source archive staged in `job_dir` (see
    [`source.extract`]). The worker script runs it once per job, before the call
    or any rank of a distributed call starts; a job without source is left as is.

    Raises:
        [`source.InvalidSourceError`]: If the staged archive fails verification;
            the job then fails before the call runs.
    """
    extracted = source.extract(job_dir)
    if extracted is None:
        logger.info("No source staged job_dir=%s", job_dir)
    else:
        logger.info("Source extracted job_dir=%s", job_dir)


class RankLostError(RuntimeError):
    """A rank of a distributed call ended without reporting whether it returned or raised."""


def merge_ranks(job_dir: Path, world_size: int) -> None:
    """
    Publishes a distributed call's result in `job_dir` from its ranks' directories
    (`ranks/<rank>/`), each holding that rank's `output.pkl` and outcome record.

    - If any rank raised, the lowest such rank's error record and outcome become the
      call's, so the caller sees the first failure, not a rank that was killed
      because of it.
    - Otherwise, if every rank returned, rank 0's value becomes the call's.
    - Otherwise a rank ended without an outcome (killed, crashed, or out of
      memory): nothing is published and [`worker.RankLostError`] is raised, so the
      job fails as a Slurm failure, as a single process killed this way does.

    Results are copied byte for byte and never unpickled here.

    Raises:
        `ValueError`: If `world_size` is less than one.
        [`worker.RankLostError`]: If no rank raised and some rank has no valid outcome.
    """
    if world_size < 1:
        raise ValueError("world_size must be at least 1")
    outcome.clear(job_dir)
    reported: dict[int, outcome.RemoteOutcome] = {}
    for rank in range(world_size):
        record = job_dir / "ranks" / str(rank) / outcome.OUTCOME_FILE
        try:
            reported[rank] = outcome.parse(record.read_bytes()[: outcome.MAX_OUTCOME_BYTES + 1])
        except OSError, outcome.InvalidOutcomeError:
            continue
    raised = [rank for rank, result in reported.items() if result.raised]
    if raised:
        chosen = raised[0]
    elif len(reported) == world_size:
        chosen = 0
    else:
        lost = sorted(set(range(world_size)) - set(reported))
        logger.error("Distributed call lost ranks=%s job_dir=%s", lost, job_dir)
        raise RankLostError(
            f"Rank(s) {', '.join(map(str, lost[:16]))} of {world_size} ended without reporting "
            "an outcome; see the job's output for the first failure"
        )
    source = job_dir / "ranks" / str(chosen) / "output.pkl"
    with source.open("rb") as src, outcome.publish(job_dir / "output.pkl") as f:
        shutil.copyfileobj(src, f)
    result = reported[chosen]
    outcome.write(job_dir, result.status, result.error_type)
    logger.info(
        "Distributed call merged world_size=%s status=%s from_rank=%s",
        world_size,
        result.status,
        chosen,
    )


_INTERNAL = (str(Path(__file__).parent), str(Path(cloudpickle.__file__).parent))
"""Nest's and cloudpickle's files: the frames that lead to the user's own (#327)."""


def _write_error(output_path: Path, exc: BaseException, source_dir: Path | None = None) -> None:
    """
    Writes the remote error record for `exc`, with its traceback as its user sees
    it ([`user_output.format_exception`]: without the worker's frames or host
    paths), as the result, then the `raised` outcome sidecar. A rank of a
    distributed call names itself in the message. The worker log names only
    the exception's type (#430).
    """
    error = {
        "__nest_remote_error_v1__": True,
        "type": outcome.error_type_of(exc),
        "message": _rank_prefix() + str(exc),
        "traceback": user_output.format_exception(exc, source_dir=source_dir, internal=_INTERNAL),
    }

    with outcome.publish(output_path) as f:
        cloudpickle.dump(error, f)
    outcome.write(output_path.parent, outcome.RAISED, error["type"])


def _rank_prefix() -> str:
    """`"rank 3 of 16: "` inside a distributed call, else empty."""
    if not outcome.distributed():
        return ""
    return f"rank {os.environ.get('RANK')} of {os.environ.get('WORLD_SIZE')}: "


if __name__ == "__main__":
    configure_logging()
    with request_context(os.getenv("NEST_REQUEST_ID")), operation(logger, "Worker execution"):
        status = main()
    sys.exit(status)
