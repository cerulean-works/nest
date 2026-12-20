"""
The Python minor version a call is pickled and unpickled with.

Nest ships a call's function and arguments with cloudpickle, which only loads in
the Python minor version that pickled it: another version fails while
unpickling, or later with a bytecode error. The client therefore refuses a
project whose `requires-python` excludes its own Python
([`python_version.check_project`]), records its major.minor in the request
(`ExecuteRequest.python_version`), and the worker compares it with the
interpreter that would run the call before unpickling
([`python_version.check_interpreter`]).
"""

import re
import sys
import tomllib

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from .errors import PythonVersionMismatchError

VERSION_FILE = "python_version"
"""
File beside `input.pkl` holding the client's major.minor, such as `3.14`, which
the Controller stages with the payload and the worker checks before unpickling.
"""

_VERSION = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}")

PROBE = "import sys; print('%d.%d' % sys.version_info[:2])"
"""Prints an interpreter's major.minor; valid in every Python version."""


def client_version() -> str:
    """This interpreter's major.minor, such as `3.14`."""
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def is_version(value: str) -> bool:
    """Whether `value` is a major.minor version such as `3.14`."""
    return _VERSION.fullmatch(value) is not None


def _requires_python(content: bytes) -> str | None:
    """The top-level `requires-python` of a uv.lock, or of a pyproject.toml's `[project]`."""
    try:
        data = tomllib.loads(content.decode("utf-8-sig"))
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        return (
            None  # uv reports an unreadable file itself (it reads a UTF-8 BOM, as `utf-8-sig` does)
        )
    value = data.get("requires-python")
    if value is None:
        project = data.get("project")
        value = project.get("requires-python") if isinstance(project, dict) else None
    return value if isinstance(value, str) else None


def check_project(pyproject_toml: bytes, uv_lock: bytes) -> None:
    """
    Refuses a uv project whose `requires-python`, in `pyproject.toml` or `uv.lock`,
    admits no release of this client's Python minor version: the remote environment
    could not run a function this interpreter pickles. Pickles are compatible
    within a minor version, so a patch-level bound such as `>=3.14.2` is accepted
    from any 3.14 client. A missing or unparsable specifier is left to uv.

    Raises:
        [`errors.PythonVersionMismatchError`]: If either specifier excludes every
            release of this interpreter's minor version. Nothing was sent.
    """
    minor = client_version()
    for name, content in (("pyproject.toml", pyproject_toml), ("uv.lock", uv_lock)):
        spec = _requires_python(content)
        if spec is None:
            continue
        try:
            specifier = SpecifierSet(spec)
        except InvalidSpecifier:
            continue  # uv reports an invalid specifier itself
        if not any(
            specifier.contains(f"{minor}.{patch}", prereleases=True)
            for patch in range(_PATCH_RELEASES)
        ):
            raise PythonVersionMismatchError(
                f"The project's {name} requires-python {spec!r} excludes Python {minor}, "
                f"this client's version. Nest runs the function with the same Python "
                f"minor version that pickled it, so the remote environment must use "
                f"Python {minor}: allow it in requires-python (for example "
                f"'>={minor}') and run `uv lock`. Nothing was sent"
            )


_PATCH_RELEASES = 100
"""Patch releases of a minor version tried against `requires-python`."""


def check_interpreter(expected: str | None, actual: str, *, user_environment: bool = True) -> None:
    """
    Refuses to unpickle a call with an interpreter of another major.minor version
    than the client that pickled it.

    Args:
        expected (`str | None`): The client's major.minor recorded at submission;
            `None` (an older client or Controller) checks nothing.
        actual (`str`): The major.minor of the interpreter that would run the call.
        user_environment (`bool`, *optional*, defaults to `True`): Whether that
            interpreter is the call's project environment (its source root's
            `uv.lock`), whose
            `requires-python` the caller can change, rather than the Platform's
            Nest worker.

    Raises:
        [`errors.PythonVersionMismatchError`]: If the versions differ. The call
            did not run.
    """
    if expected is None or expected == actual:
        return
    if user_environment:
        remedy = (
            f"Set the project's requires-python to select Python {expected} (for example "
            f"'>={expected}') and run `uv lock`: the changed lock gives the environment a "
            f"new ID, so it is rebuilt with the runtime image's Python"
        )
    else:
        remedy = (
            f"Without a project environment, the call runs in the Platform's Nest worker, which runs "
            f"Python {actual}: call from a Python {actual} client, or ask the Platform "
            f"operator to update its worker"
        )
    raise PythonVersionMismatchError(
        f"The call was pickled by Python {expected}, but its remote environment runs "
        f"Python {actual}; Nest unpickles a call only with the same Python minor "
        f"version, so it did not run. {remedy}"
    )
