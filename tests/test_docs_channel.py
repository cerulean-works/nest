"""
The Main docs channel must never leak into the Release docs, and must replace every
deployment-specific block when it is rendered.

The committed `docs/source` is the Release text (the `release` branch and `v*`
tags). Only the `main` docs build runs `scripts/render_docs_channel.py main` through
doc-builder's `pre_command` (see `.github/workflows/docs.yml`).
"""

import importlib.util
import re
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs" / "source"
WORKFLOW = ROOT / ".github" / "workflows" / "docs.yml"

spec = importlib.util.spec_from_file_location(
    "render_docs_channel", ROOT / "scripts" / "render_docs_channel.py"
)
assert spec is not None and spec.loader is not None
channel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(channel)

# The Controller image smoke test mounts only `tests/`, `scripts/` and a few others,
# not `docs/` or `.github/`; the Tests workflow, which has the checkout, runs these.
requires_checkout = unittest.skipUnless(
    DOCS.is_dir() and (ROOT / "docs" / "channels" / "main").is_dir() and WORKFLOW.is_file(),
    "requires the repository's docs/source, docs/channels and .github/workflows",
)

MAIN_ONLY = re.compile(r"main\.nest\.cerulean\.works|grpc\.main\.nest")
# The historical Early Access commit, replaced by the release install (M3, 2026-12-09).
EARLY_ACCESS_PIN = "5aeb74acf464f80ad6da9433dfad79c9b64af486"


def release_install() -> str:
    """The release install this checkout's docs give: `@v<package version>` for a tag that
    predates PyPI (`nest.auth.console.GIT_ONLY_TAGS`), else `cerulean-nest==<version>`."""
    from nest.auth.console import GIT_ONLY_TAGS

    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    if f"v{version}" in GIT_ONLY_TAGS:
        return f"cerulean-works/nest@v{version}"
    return f"cerulean-nest=={version}"


# The hosted profile is the SDK's default (H09), so Release's login needs no setting.
HOSTED_LOGIN = "```bash\nuv run nest login\n```"


@requires_checkout
class ReleaseTextTest(unittest.TestCase):
    def test_committed_docs_are_the_release_text(self):
        channel.check_release(DOCS)

    def test_release_quickstart_has_no_main_address(self):
        self.assertIsNone(MAIN_ONLY.search((DOCS / "quickstart.md").read_text()))

    def test_release_quickstart_keeps_the_hosted_path(self):
        text = (DOCS / "quickstart.md").read_text()
        self.assertIn(HOSTED_LOGIN, text)
        self.assertIn(release_install(), text)
        self.assertNotIn(EARLY_ACCESS_PIN, text)
        self.assertIn("https://nest.cerulean.works/console", text)

    def test_quickstart_comments_are_ones_the_builder_drops(self):
        # doc-builder drops single-line HTML comments without inline code, and is not MyST:
        # a `%` line would render as visible text.
        text = (DOCS / "quickstart.md").read_text()
        for comment in re.findall(r"<!--.*?-->", text, re.DOTALL):
            self.assertNotIn("\n", comment)
            self.assertNotIn("`", comment)
        self.assertEqual(text.count("<!--"), len(re.findall(r"<!--.*?-->", text, re.DOTALL)))
        self.assertNotRegex(text, r"(?m)^% ")

    def test_main_page_is_not_a_release_page(self):
        self.assertFalse((DOCS / "main-deployment.md").exists())
        self.assertNotIn("main-deployment", (DOCS / "_toctree.yml").read_text())


@requires_checkout
class MainRenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.docs = self.tmp / "source"
        shutil.copytree(DOCS, self.docs)
        channel.render_main(self.docs)
        self.quickstart = (self.docs / "quickstart.md").read_text()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_main_values_replace_the_release_ones(self):
        for value in (
            "export NEST_AUTH_URL=https://main.nest.cerulean.works",
            "export NEST_CONTROLLER_ADDRESS=grpc.main.nest.cerulean.works:443",
            "export NEST_CONTROLLER_TLS=true",
            "nest@main",
            "https://main.nest.cerulean.works/console",
        ):
            with self.subTest(value=value):
                self.assertIn(value, self.quickstart)
        self.assertNotIn(HOSTED_LOGIN, self.quickstart)
        # Main's gateway is a listed address; the unlisted-address override is not needed.
        self.assertNotIn("export NEST_HOSTED_SESSION_ADDRESS", self.quickstart)
        self.assertNotIn(EARLY_ACCESS_PIN, self.quickstart)
        self.assertNotIn(release_install(), self.quickstart)
        self.assertNotIn("https://nest.cerulean.works/console", self.quickstart)

    def test_rendered_quickstart_has_no_percent_lines(self):
        self.assertNotRegex(self.quickstart, r"(?m)^% ")

    def test_shared_steps_are_unchanged(self):
        release = (DOCS / "quickstart.md").read_text()
        for heading in ("## 3. Create main.py", "## 4. Run", "## Several Projects, or none"):
            start = release.index(heading)
            shared = release[start : release.index("\n## ", start + 1)]
            shared = channel.BLOCK.sub("", shared)
            for line in filter(None, shared.splitlines()):
                with self.subTest(heading=heading, line=line):
                    self.assertIn(line, self.quickstart)

    def test_main_page_is_listed_once(self):
        self.assertTrue((self.docs / "main-deployment.md").exists())
        toctree = (self.docs / "_toctree.yml").read_text()
        self.assertEqual(toctree.count("local: main-deployment\n"), 1)

    def test_rendering_twice_fails(self):
        with self.assertRaises(channel.ChannelError):
            channel.render_main(self.docs)


@requires_checkout
class WorkflowTest(unittest.TestCase):
    def test_only_main_builds_publish_the_main_render(self):
        text = WORKFLOW.read_text()
        job = text[text.index("\n  build:\n") : text.index("\n  publish:\n")]
        build, check = job.split("- name: Build the Main rendering\n")
        publish = text[text.index("\n  publish:\n") :]
        # The publishing build renders Main only on main, behind the variable.
        self.assertIn(
            "pre_command: ${{ github.ref == 'refs/heads/main' && "
            "vars.NEST_DOCS_MAIN_CHANNEL == 'true' && "
            "'python nest/scripts/render_docs_channel.py main nest/docs/source' || '' }}",
            build,
        )
        # The pull request check renders Main but is never published.
        self.assertIn("if: github.event_name == 'pull_request'", check)
        self.assertIn("needs: build\n", publish)
        # Only the first build is uploaded, and never by a pull request.
        self.assertIn("upload_artifact: ${{ github.event_name != 'pull_request' }}", build)
        self.assertNotIn("upload_artifact", check)
        self.assertEqual(text.count("pre_command:"), 2)


if __name__ == "__main__":
    unittest.main()
