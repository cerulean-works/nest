import logging

logging.getLogger(__name__).addHandler(logging.NullHandler())

from .execution import Execution
from .file_set_calls import (
    download_files,
    file_set,
    file_sets,
    project_file_days,
    send_files,
)
from .remote import remote
from .usage import project_limits

__all__ = [
    "Execution",
    "download_files",
    "file_set",
    "file_sets",
    "project_file_days",
    "project_limits",
    "remote",
    "send_files",
]


def __getattr__(name: str) -> str:
    # Read on first use from the installed package's metadata, so importing Nest stays cheap.
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version

        # `nest` in a Git install, `cerulean-nest` on PyPI (`worker.NEST_DISTRIBUTIONS`).
        for distribution in (__name__, "cerulean-nest"):
            try:
                return version(distribution)
            except PackageNotFoundError:
                continue
        return "0+unknown"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
