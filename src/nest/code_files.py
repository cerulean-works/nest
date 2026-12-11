"""
The file names that code sent by value carries to the worker (#327).

cloudpickle sends a function from the caller's `__main__` script (or a closure, a
lambda, a class's methods, a module registered by value) as its code object, and a
remote traceback shows that code's `co_filename`. cloudpickle 3.1.3 sends every such
code as `<dynamic-code>`; earlier versions send the caller's absolute path. Source
that was not read from a file (`exec`, `python -`, a heredoc) has a pseudo-name
such as `<stdin>` already.

[`code_files.dumps`] pickles like `cloudpickle.dumps`, but each code object it sends
names its file:

- relative to the caller's source project when the file is in it. The worker finds
  it in the extracted `source/` directory and shows it with its lines;
- by its name alone when the file is outside the project, or no project is sent:
  no directory of the caller's machine is sent. The module `__file__` (and a
  package's `__path__`) that cloudpickle keeps in such a function's globals is
  named the same way;
- for a pseudo-name, as the project file that, compiled, holds the identical code
  at the same line, when exactly one does. Otherwise the pseudo-name is kept.
"""

from __future__ import annotations

import io
import os
import types
from collections.abc import Mapping
from pathlib import Path

import cloudpickle

_CODE_REDUCE = cloudpickle.Pickler.dispatch_table[types.CodeType]


def _filename_argument() -> int | None:
    """Where the file name is among the `types.CodeType` arguments cloudpickle sends."""
    probe = compile("pass", "<probe>", "exec")
    constructor, args = _CODE_REDUCE(probe)[:2]
    if constructor is not types.CodeType:
        return None
    for index, value in enumerate(args):
        if isinstance(value, str):
            changed = (*args[:index], "<renamed>", *args[index + 1 :])
            try:
                if types.CodeType(*changed).co_filename == "<renamed>":
                    return index
            except TypeError, ValueError:
                continue
    return None


_FILENAME = _filename_argument()

_Key = tuple[str, int, bytes, tuple[object, ...], tuple[str, ...]]
"""What identifies a code object in a file: qualified name, first line, bytecode,
constants (a nested code object by its qualified name) and names."""


def _key(code: types.CodeType) -> _Key:
    consts = tuple(
        ("<code>", c.co_qualname) if isinstance(c, types.CodeType) else (type(c), c)
        for c in code.co_consts
    )
    return (code.co_qualname, code.co_firstlineno, code.co_code, consts, code.co_names)


def dumps(obj: object, root: Path | None, sources: Mapping[str, bytes]) -> bytes:
    """
    `cloudpickle.dumps(obj)`, with the file names of the code it sends by value
    relative to `root` (see the module).

    Args:
        obj (`object`): What to pickle.
        root (`Path`, *optional*): The caller's source project root, if one is sent.
        sources (`Mapping[str, bytes]`): The project's Python files as sent, by
            POSIX path relative to `root`: where a pseudo-named code object is looked for.
    """
    names = _Names(root, sources)
    with io.BytesIO() as file:
        _Pickler(file, names).dump(obj)
        return file.getvalue()


class _Pickler(cloudpickle.Pickler):
    def __init__(self, file: io.BytesIO, names: _Names) -> None:
        super().__init__(file)
        self._names = names

    def reducer_override(self, obj):
        if type(obj) is types.CodeType and _FILENAME is not None:
            constructor, args, *rest = _CODE_REDUCE(obj)
            # cloudpickle may send another name than the code's own (see the module).
            args = (*args[:_FILENAME], self._names.filename(obj), *args[_FILENAME + 1 :])
            return (constructor, args, *rest)
        return super().reducer_override(obj)

    def _function_getnewargs(self, func):
        # A function's globals keep its module's `__file__` (and a package's
        # `__path__`): name them as its code's file is named.
        code, base_globals, *rest = super()._function_getnewargs(func)
        file = base_globals.get("__file__")
        if isinstance(file, str):
            base_globals["__file__"] = self._names.path(file)
        path = base_globals.get("__path__")
        if isinstance(path, list):
            base_globals["__path__"] = [
                self._names.path(p) if isinstance(p, str) else p for p in path
            ]
        return (code, base_globals, *rest)


def _pseudo(filename: str) -> bool:
    return filename.startswith("<") and filename.endswith(">")


def _name(filename: str) -> str:
    """The last part of a path, with either separator."""
    return filename.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or filename


class _Names:
    def __init__(self, root: Path | None, sources: Mapping[str, bytes]) -> None:
        self._roots = []
        if root is not None:
            # The path as given (as the caller's code may name it) and resolved.
            self._roots = list(dict.fromkeys((os.path.abspath(root), os.path.realpath(root))))
        self._sources = {n: d for n, d in sources.items() if n.endswith(".py")}
        self._compiled: dict[str, set[_Key]] = {}

    def filename(self, code: types.CodeType) -> str:
        filename = code.co_filename
        if _pseudo(filename):
            return self._match(code) or filename
        return self.path(filename)

    def path(self, filename: str) -> str:
        """A path relative to the project when in it, else its last part."""
        if _pseudo(filename):
            return filename
        return self._relative(filename) or _name(filename)

    def _relative(self, filename: str) -> str | None:
        if not self._roots or not os.path.isabs(filename):
            return None
        for path in dict.fromkeys((os.path.abspath(filename), os.path.realpath(filename))):
            for root in self._roots:
                try:
                    relative = Path(path).relative_to(root)
                except ValueError:
                    continue
                if relative.parts:
                    return relative.as_posix()
        return None

    def _match(self, code: types.CodeType) -> str | None:
        """The one project file whose compiled code holds `code`, at its line."""
        key = _key(code)
        name = code.co_name.encode()
        found = [
            relative
            for relative, data in self._sources.items()
            # Most files cannot hold the code; compile only those that name it.
            if (name.startswith(b"<") or name in data) and key in self._index(relative, data)
        ]
        return found[0] if len(found) == 1 else None

    def _index(self, relative: str, data: bytes) -> set[_Key]:
        index = self._compiled.get(relative)
        if index is None:
            index = set()
            try:
                pending = [compile(data, relative, "exec", dont_inherit=True)]
            except SyntaxError, ValueError:
                pending = []
            while pending:
                code = pending.pop()
                index.add(_key(code))
                pending.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
            self._compiled[relative] = index
        return index
