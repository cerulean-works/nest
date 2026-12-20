import os
import sys
from pathlib import Path


def main() -> int:
    """
    Runs a serialized call inside the user's Python environment.

    Reads input and output paths from `sys.argv`. Loads cloudpickle from the
    `.nest-bootstrap` directory beside the output file, where the worker also linked
    its own `nest` package, so user code that imports `nest` gets the worker's
    version rather than one in the environment (#375), and puts the directories
    in `NEST_SOURCE_PATH` (the caller's extracted source) on `sys.path` after it.
    Runs the function with its stdout and stderr in `user.out` beside the output
    (`nest_user_output`, a copy of `nest.user_output`). Writes the return value
    or a remote error record to the output file, then the outcome sidecar
    (`nest_outcome`, a copy of `nest.outcome`) saying which. Returns the exit
    status: non-zero (`RANK_RAISED_EXIT`) only for a distributed rank that raised.

    Raises:
        `ValueError`: If the command line does not contain exactly two arguments.
        `ImportError`: If the bootstrapped cloudpickle package cannot be imported.
        `OSError`: If the output file cannot be written.
    """
    if len(sys.argv) != 3:
        raise ValueError("Usage: user_runner.py <input_path> <output_path>")

    input_path = Path(sys.argv[1])
    output_path = Path(sys.argv[2])

    # Load the cloudpickle and `nest` provided by the worker, beside this process's
    # output, ahead of the environment's own.
    bootstrap_dir = output_path.parent / ".nest-bootstrap"
    sys.path.insert(0, str(bootstrap_dir))
    # The caller's extracted source (`NEST_SOURCE_PATH`, set by the worker), importable
    # before the call is unpickled; `-I` ignores PYTHONPATH.
    source_paths = [p for p in os.environ.get("NEST_SOURCE_PATH", "").split(os.pathsep) if p]
    sys.path[1:1] = source_paths

    import cloudpickle
    import nest_outcome  # ty: ignore[import-not-found]
    import nest_user_output  # ty: ignore[import-not-found]

    # Resolved from the bootstrap directory at runtime.
    from nest_logging import (  # ty: ignore[import-not-found]
        configure_logging,
        get_logger,
        operation,
        request_context,
    )

    configure_logging()
    logger = get_logger("nest.user_runner")
    with (
        request_context(os.getenv("NEST_REQUEST_ID")),
        operation(logger, "User environment execution"),
    ):
        return _execute(
            input_path, output_path, cloudpickle, nest_outcome, logger, nest_user_output
        )


def _execute(input_path, output_path, cloudpickle, outcome, logger, user_output) -> int:
    """
    Runs the call and records its outcome. Returns the exit status: `0`, or
    `outcome.RANK_RAISED_EXIT` for a distributed rank whose call raised, so that srun
    stops the other ranks.
    """
    # What the user sees of a traceback: their own frames and paths (#327).
    source_dir = input_path.parent / "source"
    internal = (str(Path(__file__).parent), str(output_path.parent / ".nest-bootstrap"))
    try:
        with input_path.open("rb") as f:
            func, args, kwargs = cloudpickle.load(f)

        # The function's stdout and stderr go to its own file (#287).
        with user_output.captured(output_path.parent, source_dir=source_dir, internal=internal):
            result = func(*args, **kwargs)
        if os.environ.get("NEST_DISCARD_RESULT") == "1":
            # A distributed call keeps only rank 0's value.
            result = None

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
        rank = (
            f"rank {os.environ.get('RANK')} of {os.environ.get('WORLD_SIZE')}: "
            if outcome.distributed()
            else ""
        )
        error = {
            "__nest_remote_error_v1__": True,
            "type": outcome.error_type_of(exc),
            "message": rank + str(exc),
            "traceback": user_output.format_exception(
                exc, source_dir=source_dir, internal=internal
            ),
        }

        with outcome.publish(output_path) as f:
            cloudpickle.dump(error, f)
        outcome.write(output_path.parent, outcome.RAISED, error["type"])
        return outcome.RANK_RAISED_EXIT if outcome.distributed() else 0

    outcome.write(output_path.parent, outcome.RETURNED)
    return 0


if __name__ == "__main__":
    sys.exit(main())
