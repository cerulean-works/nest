"""The SDK version (`nest --version`, `nest version`, `nest.__version__`) and runtime dependencies."""

import io
import os
import subprocess
import sys
import tomllib
import unittest
from contextlib import redirect_stdout
from importlib.metadata import version
from pathlib import Path
from unittest import mock

import nest
from nest import cli as nest_cli

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"


def _pyproject(case: unittest.TestCase) -> dict:
    # The Controller image's own test run mounts only tests/, without the repository.
    if not PYPROJECT.exists():
        case.skipTest("needs the repository's pyproject.toml")
    with open(PYPROJECT, "rb") as handle:
        return tomllib.load(handle)


class VersionTests(unittest.TestCase):
    def test_dunder_version_reads_package_metadata(self):
        self.assertEqual(nest.__version__, version("cerulean-nest"))

    def test_dunder_version_matches_the_source_tree(self):
        self.assertEqual(nest.__version__, _pyproject(self)["project"]["version"])

    def test_dunder_version_reads_either_distribution_name(self):
        # `cerulean-nest` after the PyPI rename (#370), e.g. a supplied bundle's (#395).
        from importlib import metadata

        def renamed(name):
            if name == "cerulean-nest":
                return "9.8.7"
            raise metadata.PackageNotFoundError(name)

        with mock.patch.object(metadata, "version", side_effect=renamed):
            self.assertEqual(nest.__version__, "9.8.7")
        with mock.patch.object(metadata, "version", side_effect=metadata.PackageNotFoundError):
            self.assertEqual(nest.__version__, "0+unknown")

    def test_unknown_attribute_still_raises(self):
        with self.assertRaises(AttributeError):
            _ = nest.no_such_attribute

    def test_version_flag_and_subcommand_need_no_settings(self):
        expected = f"nest {version('cerulean-nest')}\n"
        # A broken setting proves the version is printed before any configuration is read.
        with mock.patch.dict(os.environ, {"NEST_PROFILE": "not-a-profile"}):
            out = io.StringIO()
            with redirect_stdout(out), self.assertRaises(SystemExit) as caught:
                nest_cli.main(["--version"])
            self.assertEqual(caught.exception.code, 0)
            self.assertEqual(out.getvalue(), expected)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(nest_cli.main(["version"]), 0)
            self.assertEqual(out.getvalue(), expected)


class RuntimeDependencyTests(unittest.TestCase):
    def test_test_tools_are_development_dependencies_only(self):
        project = _pyproject(self)
        runtime = " ".join(project["project"]["dependencies"])
        self.assertNotIn("pytest", runtime)
        groups = project["dependency-groups"]
        self.assertTrue(any(d.startswith("pytest") for d in groups["test"]))
        self.assertIn({"include-group": "test"}, groups["dev"])

    def test_the_lock_installs_no_test_tools_with_nest(self):
        lock = ROOT / "uv.lock"
        if not lock.exists():
            self.skipTest("needs the repository's uv.lock")
        with open(lock, "rb") as handle:
            packages = tomllib.load(handle)["package"]
        (package,) = [p for p in packages if p["name"] == "cerulean-nest"]
        runtime = {d["name"] for d in package["dependencies"]}
        self.assertFalse({n for n in runtime if n.startswith("pytest")})
        self.assertIn("pytest", {d["name"] for d in package["dev-dependencies"]["test"]})

    def test_no_module_imports_pytest(self):
        script = (
            "import importlib, pkgutil, sys, nest\n"
            "for m in pkgutil.walk_packages(nest.__path__, 'nest.'):\n"
            "    importlib.import_module(m.name)\n"
            "print(sorted(n for n in sys.modules if 'pytest' in n))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=True
        )
        self.assertEqual(result.stdout.strip(), "[]")
