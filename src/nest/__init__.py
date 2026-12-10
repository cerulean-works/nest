import logging
from importlib.metadata import PackageNotFoundError, version

logging.getLogger(__name__).addHandler(logging.NullHandler())

try:
    __version__ = version("nest")
except PackageNotFoundError:  # a source tree on sys.path without installed metadata
    __version__ = "unknown"

from .execution import Execution
from .remote import remote

__all__ = ["Execution", "__version__", "remote"]
