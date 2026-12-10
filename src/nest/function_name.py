"""
The called function's Python name (`ExecuteRequest.function`), for display only.

The SDK sends the function's `__module__` and `__qualname__` when both are
well-formed ([`function_name.describe`]); the Controller refuses a malformed name
([`function_name.is_module`], [`function_name.is_qualname`]) and records a valid one
with the attempt. The name is a label: it never selects what runs (the pickled call
does) and is not part of the request digest.
"""

import re
from collections.abc import Callable

MAX_LENGTH = 256
"""Most characters of a module or a qualname."""

# The markers CPython puts in a qualname: `<locals>`, `<lambda>`, `<genexpr>`...
_MARKER = re.compile(r"<[a-z]{1,20}>")


def _dotted(value: str, *, markers: bool) -> bool:
    if not value or len(value) > MAX_LENGTH:
        return False
    return all(
        part.isidentifier() or (markers and _MARKER.fullmatch(part) is not None)
        for part in value.split(".")
    )


def is_module(value: str) -> bool:
    """Whether `value` is a module name such as `train` or `pkg.models`."""
    return _dotted(value, markers=False)


def is_qualname(value: str) -> bool:
    """Whether `value` is a qualname such as `Model.fit` or `main.<locals>.step`."""
    return _dotted(value, markers=True)


def describe(func: Callable) -> tuple[str, str] | None:
    """
    The `(module, qualname)` of `func`, or `None` when it has none or either is
    malformed (a callable object or a renamed function); nothing is sent then.
    """
    module = getattr(func, "__module__", None)
    qualname = getattr(func, "__qualname__", None)
    if not isinstance(module, str) or not isinstance(qualname, str):
        return None
    if not (is_module(module) and is_qualname(qualname)):
        return None
    return module, qualname
