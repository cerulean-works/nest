import logging

logging.getLogger(__name__).addHandler(logging.NullHandler())

from .execution import Execution
from .remote import remote

__all__ = ["Execution", "remote"]


def __getattr__(name: str) -> str:
    # Read on first use from the installed package's metadata, so importing Nest stays cheap.
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version(__name__)
        except PackageNotFoundError:
            return "0+unknown"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
