"""
The name of a remote call's function, as the Console and `GetExecution` show it.

The SDK sends `<module>:<qualified name>` (`ExecuteRequest.function_name`), such
as `train:main.<locals>.step`, and the Controller records it with the attempt. It
is client-supplied metadata for people to read: it never authorizes anything, and
the Controller never unpickles the payload to find or check it.
"""

from __future__ import annotations

from collections.abc import Callable

MAX_LENGTH = 400
"""Most characters a function name may have, module included."""


def is_valid(value: str) -> bool:
    """
    Whether `value` is `<module>:<qualified name>`: both parts non-empty, at most
    [`function_name.MAX_LENGTH`] characters in all, with no `:` in either part,
    and no whitespace or other non-printable character (control and format
    characters, such as bidirectional overrides, included).
    """
    module, sep, qualname = value.partition(":")
    return (
        bool(sep and module and qualname)
        and len(value) <= MAX_LENGTH
        and ":" not in qualname
        and value.isprintable()
        and not any(c.isspace() for c in value)
    )


def of(func: Callable) -> str:
    """
    The function name the SDK sends for `func`, or `""` (none) when it has no
    usable module and qualified name, or they don't form a valid name.
    """
    qualname = getattr(func, "__qualname__", None)
    module = getattr(func, "__module__", None)
    if not isinstance(qualname, str) or not isinstance(module, str):
        return ""
    value = f"{module}:{qualname}"
    return value if is_valid(value) else ""
