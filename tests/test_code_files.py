"""The file names a remote traceback shows for the caller's code (#327)."""

import gzip
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import cloudpickle
import pytest

from nest import code_files, source
from nest.proto import execution_pb2

BOOM = """\
import json


def helper():
    return 1 / 0


def explode():
    print("about to fail")
    try:
        helper()
    except ZeroDivisionError as exc:
        raise ValueError("wrapped") from exc


def parse():
    return json.loads("not json")
"""

# The caller's script, as in the Quickstart: `explode` is a `@nest.remote` function.
SCRIPT = BOOM.replace("import json\n", "import json\n\nimport nest\n").replace(
    "\ndef explode():", "\n@nest.remote(cpu=1)\ndef explode():"
)

# Sends `explode` as `.remote()` does; the request goes to argv[1], argv[2] is `project=`.
SEND = """
if __name__ == "__main__":
    import sys
    from pathlib import Path

    from nest.client import build_request

    project = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    request = build_request(explode.func, explode.resources, project, (), {})
    with open(sys.argv[1], "wb") as f:
        f.write(request.SerializeToString())
"""

CANARY = "nest-canary-7f3a1c"
"""A secret the caller holds: it must never reach the traceback."""


def _project(tmp_path: Path, *, pyproject: bool = True) -> Path:
    project = tmp_path / "client" / "proj"
    project.mkdir(parents=True)
    if pyproject:
        (project / "pyproject.toml").write_text(
            '[project]\nname = "proj"\nversion = "0"\nrequires-python = ">=3.14"\n'
        )
    return project


def _client(tmp_path: Path, how: str) -> execution_pb2.ExecuteRequest:
    """Builds the request on a caller's machine, running its script `how` it is run."""
    project = _project(tmp_path, pyproject=how != "loose")
    out = tmp_path / "request.bin"
    script = SCRIPT + SEND
    if how in ("script", "loose"):  # python -u boom.py: by value, from __main__.
        (project / "boom.py").write_text(script)
        argv = [sys.executable, "-u", "boom.py", str(out)]
        stdin = None
    elif how in ("project", "discovered"):
        # With a uv.lock, its dependency files too: from the source root, or named
        # by the deprecated project=".".
        (project / "boom.py").write_text(script)
        (project / "uv.lock").write_text("version = 1\n")
        argv = [sys.executable, "-u", "boom.py", str(out), *(["."] if how == "project" else [])]
        stdin = None
    elif how == "exec":  # A runner that execs the file's text under a pseudo-name.
        (project / "boom.py").write_text(script)
        (project / "run.py").write_text(
            "import sys\n"
            "with open('boom.py') as f:\n"
            "    text = f.read()\n"
            "exec(compile(text, '<dynamic-code>', 'exec'), {'__name__': '__main__'})\n"
        )
        argv = [sys.executable, "run.py", str(out)]
        stdin = None
    elif how == "stdin":  # python - < boom.py, a heredoc: no file named at all.
        (project / "boom.py").write_text(script)
        argv = [sys.executable, "-", str(out)]
        stdin = script
    elif how == "bundle":  # A project module, imported from the shipped bundle.
        (project / "pkg").mkdir()
        (project / "pkg" / "__init__.py").write_text("")
        (project / "pkg" / "boom.py").write_text(SCRIPT)
        (project / "main.py").write_text("from pkg.boom import explode\n" + SEND)
        argv = [sys.executable, "main.py", str(out)]
        stdin = None
    else:
        raise AssertionError(how)
    subprocess.run(
        argv,
        cwd=project,
        input=stdin,
        text=True,
        env={**os.environ, "NEST_API_TOKEN_CANARY": CANARY},
        check=True,
        capture_output=True,
    )
    request = execution_pb2.ExecuteRequest()
    request.ParseFromString(out.read_bytes())
    assert request.HasField("source") == (how != "loose")
    assert request.HasField("environment") == (how in ("project", "discovered"))
    # No directory of the caller's machine is sent: not in the pickled call, not
    # anywhere in the request, not in the source archive's names.
    sent = request.SerializeToString() + gzip.decompress(request.source.archive)
    for local in (tmp_path, project, Path.home()):
        assert os.fsencode(local) not in request.payload
        assert os.fsencode(local) not in sent
    return request


def _worker(tmp_path: Path, request, *, user_python: bool) -> tuple[str, str]:
    """
    Runs the call as the worker job does. Returns the Console Output (`user.out`)
    and what the CLI prints for the error record an uncaught `.remote()` raises.
    """
    job = tmp_path / "hpc" / "jobs" / "f00d"
    job.mkdir(parents=True)
    worker = [sys.executable, "-m", "nest.worker"]
    if request.HasField("source"):
        (job / source.ARCHIVE_FILE).write_bytes(request.source.archive)
        (job / source.MANIFEST_FILE).write_bytes(
            source.manifest(request.source.digest, request.source.python_paths)
        )
        subprocess.run([*worker, "--extract-source", str(job)], check=True, capture_output=True)
    (job / "input.pkl").write_bytes(request.payload)
    argv = [*worker, str(job / "input.pkl"), str(job / "output.pkl")]
    if user_python:
        argv.append(sys.executable)
    subprocess.run(argv, check=True, capture_output=True)
    script = (
        "import pathlib, sys\n"
        "from nest.client import _decode_remote_result\n"
        "_decode_remote_result(pathlib.Path(sys.argv[1]).read_bytes())\n"
    )
    cli = subprocess.run(
        [sys.executable, "-c", script, str(job / "output.pkl")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli.returncode == 1
    return (job / "user.out").read_text(), cli.stderr.split("Remote traceback:\n", 1)[1]


@pytest.mark.parametrize("user_python", [False, True])
@pytest.mark.parametrize(
    "how", ["script", "project", "discovered", "exec", "stdin", "bundle", "loose"]
)
def test_the_rendered_traceback_names_the_users_file(tmp_path, how, user_python):
    request = _client(tmp_path, how)
    console, cli = _worker(tmp_path, request, user_python=user_python)
    shown = "pkg/boom.py" if how == "bundle" else "boom.py"
    expected = (
        "Traceback (most recent call last):\n"
        f'  File "{shown}", line 14, in explode\n'
        "    helper()\n"
        "    ~~~~~~^^\n"
        f'  File "{shown}", line 7, in helper\n'
        "    return 1 / 0\n"
        "           ~~^~~\n"
        "ZeroDivisionError: division by zero\n"
        "\n"
        "The above exception was the direct cause of the following exception:\n"
        "\n"
        "Traceback (most recent call last):\n"
        f'  File "{shown}", line 16, in explode\n'
        '    raise ValueError("wrapped") from exc\n'
        "ValueError: wrapped\n"
    )
    if how == "loose":
        # No project sent: the file's name and line, without its source lines.
        expected = "".join(
            line for line in expected.splitlines(keepends=True) if not line.startswith("    ")
        )
    assert console == "about to fail\n" + expected
    assert cli.rstrip("\n") == expected.rstrip("\n")
    for text in (console, cli):
        assert "<dynamic-code>" not in text and "<stdin>" not in text
        for leaked in (str(tmp_path), "/hpc/jobs/", CANARY, "nest/worker.py", "cloudpickle"):
            assert leaked not in text


def test_project_and_discovery_send_the_same_root_and_names(tmp_path):
    """The deprecated `project="."` and discovery share one source root (#354)."""
    legacy = _client(tmp_path / "legacy", "project")
    discovered = _client(tmp_path / "discovered", "discovered")
    assert legacy.environment == discovered.environment
    assert legacy.source.digest == discovered.source.digest
    assert _code_filenames(cloudpickle.loads(legacy.payload)[0].__code__) == {"boom.py"}
    assert _code_filenames(cloudpickle.loads(discovered.payload)[0].__code__) == {"boom.py"}


# The request as sent: which file names the code carries.


def _code_filenames(obj) -> set[str]:
    names, pending = set(), [obj]
    while pending:
        code = pending.pop()
        names.add(code.co_filename)
        pending.extend(c for c in code.co_consts if isinstance(c, types.CodeType))
    return names


def _defined(text: str, filename: str, name: str = "explode"):
    namespace = {"__name__": "__main__"}
    exec(compile(text, filename, "exec"), namespace)  # noqa: S102 - The caller's script
    return namespace[name]


def _sent(func, root, sources):
    return cloudpickle.loads(code_files.dumps((func, (), {}), root, sources))[0]


def test_a_project_files_code_is_sent_with_its_relative_name(tmp_path):
    func = _defined(BOOM, str(tmp_path / "pkg" / "boom.py"))
    sent = _sent(func, tmp_path, {})
    assert _code_filenames(sent.__code__) == {"pkg/boom.py"}
    # Functions it calls, sent by value with it, too.
    assert sent.__globals__["helper"].__code__.co_filename == "pkg/boom.py"


def test_a_file_outside_the_project_is_sent_by_its_name_alone(tmp_path):
    # No directory of the caller's machine leaves it; the worker shows the name.
    for filename in ("/Users/someone/elsewhere/boom.py", "C:\\Users\\someone\\boom.py"):
        func = _defined(BOOM, filename)
        assert _sent(func, tmp_path / "proj", {}).__code__.co_filename == "boom.py"
        assert _sent(func, None, {}).__code__.co_filename == "boom.py"


def test_the_name_replaces_the_one_cloudpickle_sends():
    # cloudpickle 3.1.3 sends every code object as `<dynamic-code>`.
    assert code_files._FILENAME is not None
    func = _defined(BOOM, "/Users/someone/proj/boom.py")
    plain = cloudpickle.loads(cloudpickle.dumps(func)).__code__.co_filename
    assert plain in ("<dynamic-code>", "/Users/someone/proj/boom.py")
    assert _sent(func, Path("/Users/someone/proj"), {}).__code__.co_filename == "boom.py"


def test_a_pseudo_name_becomes_the_file_with_the_same_code(tmp_path):
    func = _defined(BOOM, "<dynamic-code>")
    sources = {"other.py": b"def explode():\n    pass\n", "pkg/boom.py": BOOM.encode()}
    sent = _sent(func, tmp_path, sources)
    assert sent.__code__.co_filename == "pkg/boom.py"
    assert sent.__globals__["helper"].__code__.co_filename == "pkg/boom.py"


@pytest.mark.parametrize(
    "sources",
    [
        {},  # No project sent.
        {"boom.py": BOOM.replace("about to fail", "failing").encode()},  # A constant differs.
        {"boom.py": BOOM.replace("helper()\n    except", "helper2()\n    except").encode()},
        {"boom.py": ("\n" + BOOM).encode()},  # Same code, another line.
        {"a.py": BOOM.encode(), "b.py": BOOM.encode()},  # Two files could be it.
        {"boom.py": b"def explode(:\n"},  # Not Python.
    ],
)
def test_a_pseudo_name_is_kept_unless_exactly_one_file_matches(tmp_path, sources):
    func = _defined(BOOM, "<dynamic-code>")
    assert _sent(func, tmp_path, sources).__code__.co_filename == "<dynamic-code>"


def test_nested_code_and_lambdas_are_renamed(tmp_path):
    text = textwrap.dedent("""\
        def explode():
            def inner():
                return (lambda: 1 / 0)()
            return inner()
    """)
    sent = _sent(_defined(text, str(tmp_path / "boom.py")), tmp_path, {})
    assert _code_filenames(sent.__code__) == {"boom.py"}
    sent = _sent(_defined(text, "<stdin>"), tmp_path, {"boom.py": text.encode()})
    assert _code_filenames(sent.__code__) == {"boom.py"}


def test_a_function_sent_by_reference_is_pickled_as_cloudpickle_does(tmp_path):
    value = (os.path.join, (1, "a"), {"k": [1.5]})
    assert code_files.dumps(value, tmp_path, {}) == cloudpickle.dumps(value)


def test_a_nested_function_with_another_body_is_not_a_match(tmp_path):
    sent_text = textwrap.dedent("""\
        def explode():
            def inner():
                return 1 / 0
            return inner()
    """)
    archived = sent_text.replace("1 / 0", "2 / 0")
    func = _defined(sent_text, "<dynamic-code>")
    sent = _sent(func, tmp_path, {"boom.py": archived.encode()})
    assert _code_filenames(sent.__code__) == {"<dynamic-code>"}


def test_a_closure_with_other_free_variables_is_not_a_match(tmp_path):
    sent_text = "def make(a):\n    def explode():\n        return a / 0\n    return explode\n"
    archived = "def make(b):\n    def explode():\n        return b / 0\n    return explode\n"
    func = _defined(sent_text, "<stdin>", "make")(1)
    assert _sent(func, tmp_path, {"boom.py": archived.encode()}).__code__.co_filename == "<stdin>"
    matched = _sent(func, tmp_path, {"boom.py": sent_text.encode()})
    assert matched.__code__.co_filename == "boom.py"


def test_a_relative_name_is_kept_as_it_is():
    # As the Controller's local executor pickles again what the SDK sent.
    func = _defined(BOOM, "pkg/boom.py")
    sent = _sent(func, None, {})
    assert _code_filenames(sent.__code__) == {"pkg/boom.py"}
    again = cloudpickle.loads(code_files.dumps((sent, (), {}), None, {}))[0]
    assert _code_filenames(again.__code__) == {"pkg/boom.py"}
    for unsafe in ("../boom.py", "./pkg/../boom.py"):
        assert _sent(_defined(BOOM, unsafe), None, {}).__code__.co_filename == "boom.py"


def test_functions_sharing_globals_all_keep_the_projects_paths(tmp_path):
    namespace = {"__name__": "__main__", "__file__": str(tmp_path / "pkg" / "boom.py")}
    exec(compile(BOOM, str(tmp_path / "pkg" / "boom.py"), "exec"), namespace)  # noqa: S102
    first, second = cloudpickle.loads(
        code_files.dumps((namespace["explode"], namespace["parse"]), tmp_path, {})
    )
    for func in (first, second):
        assert func.__code__.co_filename == "pkg/boom.py"
        assert func.__globals__["__file__"] == "pkg/boom.py"
    payload = code_files.dumps((namespace["explode"], namespace["parse"]), tmp_path, {})
    assert os.fsencode(tmp_path) not in payload


def test_a_file_changed_since_import_never_takes_the_archived_lines(tmp_path):
    func = _defined(BOOM, str(tmp_path / "pkg" / "boom.py"))
    changed = {"pkg/boom.py": ("# edited\n" + BOOM).encode()}
    sent = _sent(func, tmp_path, changed)
    assert sent.__code__.co_filename == "pkg/boom.py (changed since it was imported)"
    same = _sent(func, tmp_path, {"pkg/boom.py": BOOM.encode()})
    assert same.__code__.co_filename == "pkg/boom.py"
    # A file of that name outside the project is not the archived one either.
    outside = _sent(_defined(BOOM, "/elsewhere/boom.py"), tmp_path, {"boom.py": b"x = 1\n"})
    assert outside.__code__.co_filename == "boom.py (outside the project)"


def test_the_local_executor_keeps_the_name_the_sdk_sent():
    from nest.executor import execute

    func = cloudpickle.loads(
        code_files.dumps(
            _defined(BOOM, "/Users/someone/proj/pkg/boom.py"), Path("/Users/someone/proj"), {}
        )
    )
    record = execute(func)
    assert '  File "pkg/boom.py", line 11, in explode\n' in record["traceback"]
    assert "/Users/someone" not in record["traceback"]
