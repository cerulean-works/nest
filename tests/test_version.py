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


class VersionTests(unittest.TestCase):
    def test_dunder_version_reads_package_metadata(self):
        self.assertEqual(nest.__version__, version("nest"))
        with open(ROOT / "pyproject.toml", "rb") as handle:
            self.assertEqual(nest.__version__, tomllib.load(handle)["project"]["version"])

    def test_unknown_attribute_still_raises(self):
        with self.assertRaises(AttributeError):
            _ = nest.no_such_attribute

    def test_version_flag_and_subcommand_need_no_settings(self):
        expected = f"nest {version('nest')}\n"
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
        with open(ROOT / "pyproject.toml", "rb") as handle:
            project = tomllib.load(handle)
        runtime = " ".join(project["project"]["dependencies"])
        self.assertNotIn("pytest", runtime)
        groups = project["dependency-groups"]
        self.assertTrue(any(d.startswith("pytest") for d in groups["test"]))
        self.assertIn({"include-group": "test"}, groups["dev"])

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
