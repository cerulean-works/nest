import ast
import io
import re
import tomllib
import unittest
from contextlib import redirect_stdout
from importlib.metadata import version
from pathlib import Path
from unittest import mock

import nest
from nest import cli as nest_cli

ROOT = Path(__file__).resolve().parents[1]
TEST_ONLY = {"pytest", "pytest_cov", "pytest-cov", "pytest_xdist", "pytest-xdist", "xdist"}


class VersionTests(unittest.TestCase):
    def test_module_version_is_the_package_metadata(self):
        self.assertEqual(nest.__version__, version("nest"))
        self.assertIn("__version__", nest.__all__)

    def test_cli_prints_the_version_offline(self):
        expected = f"nest {version('nest')}"
        # No configuration, session or network is needed.
        with mock.patch.dict("os.environ", {}, clear=True), mock.patch("socket.socket") as sock:
            out = io.StringIO()
            with redirect_stdout(out), self.assertRaises(SystemExit) as exit_:
                nest_cli.main(["--version"])
            self.assertEqual((exit_.exception.code, out.getvalue().strip()), (0, expected))
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(nest_cli.main(["version"]), 0)
            self.assertEqual(out.getvalue().strip(), expected)
        sock.assert_not_called()


class RuntimeDependencyTests(unittest.TestCase):
    def test_test_tools_are_not_runtime_dependencies(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())
        runtime = {
            re.split(r"[^A-Za-z0-9_.-]", dep, maxsplit=1)[0].lower()
            for dep in project["project"]["dependencies"]
        }
        self.assertFalse(runtime & TEST_ONLY, runtime)
        dev = " ".join(project["dependency-groups"]["dev"])
        for tool in ("pytest>", "pytest-cov>", "pytest-xdist>"):
            self.assertIn(tool, dev)

    def test_the_package_never_imports_test_tools(self):
        for path in (ROOT / "src" / "nest").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                else:
                    continue
                for name in names:
                    self.assertNotIn(name.split(".")[0], TEST_ONLY, f"{path}: {name}")


if __name__ == "__main__":
    unittest.main()
