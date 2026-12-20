"""
The Quickstart must stay runnable and agree with the SDK.

`docs/source/quickstart.md` and `README.md` show the same four steps (install, log
in, create `main.py`, run) of the hosted Early Access path. These tests run that
`main.py` through a real local Controller and check its documented output, check
that the documented settings (none on the hosted path, the
troubleshooting cleanup and the private Tailnet path) are accepted by the SDK's own
loader and send the hosted session only where they should, and check that the docs
navigation lists every page exactly once.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path

from test_controller import controller_at_free_port

from nest.config import (
    HOSTED_AUTH_URL,
    HOSTED_GRPC_ADDRESS,
    RELEASE_TAILNET_ADDRESS,
    load_client_config,
)

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs" / "source"
QUICKSTART = DOCS / "quickstart.md"
EARLY_ACCESS = DOCS / "early-access.md"
HOSTED_CONNECTION = DOCS / "hosted-connection.md"
README = ROOT / "README.md"
# The historical Early Access commit (#133), replaced by the release install (M3).
EARLY_ACCESS_PIN = "5aeb74acf464f80ad6da9433dfad79c9b64af486"


def release_tag() -> str:
    """`v<package version>`: the tag the hosted path installs."""
    return "v" + tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def release_spec() -> str:
    """The release's requirement: from Git for a tag that predates PyPI
    (`nest.auth.console.GIT_ONLY_TAGS`), else `cerulean-nest==<version>` from PyPI."""
    from nest.auth.console import GIT_ONLY_TAGS

    if release_tag() in GIT_ONLY_TAGS:
        return f"nest @ git+https://github.com/cerulean-works/nest@{release_tag()}"
    return f"cerulean-nest=={release_tag().removeprefix('v')}"


def release_install() -> str:
    return f'uv add "{release_spec()}"'


FENCE = re.compile(r"```(\w*)\n(.*?)```", re.DOTALL)

# The Controller image smoke test mounts only `tests/`; the Tests workflow, which has
# the checkout, runs these.
requires_docs = unittest.skipUnless(DOCS.is_dir(), "requires the repository's docs/source")


def section(text: str, heading: str) -> str:
    """The text after `heading` up to the next heading of the same level."""
    start = text.index(heading) + len(heading)
    level = heading.split(" ", 1)[0]
    following = re.search(rf"^{re.escape(level)} ", text[start:], re.MULTILINE)
    return text[start : start + following.start()] if following else text[start:]


def blocks(text: str, language: str) -> list[str]:
    """Every fenced code block of `language` in `text`."""
    return [body for lang, body in FENCE.findall(text) if lang == language]


def quickstart_main() -> str:
    return blocks(section(QUICKSTART.read_text(), "## 3. Create main.py"), "python")[0]


def exports(script: str) -> dict[str, str]:
    """The `export NAME="value"` lines of a shell block, without comments."""
    found = {}
    for line in script.splitlines():
        match = re.match(r'export (\w+)="?([^"\s]*)"?', line.strip())
        if match:
            found[match.group(1)] = match.group(2)
    return found


@requires_docs
class QuickstartTests(unittest.TestCase):
    def test_steps_are_in_order(self):
        headings = re.findall(r"^## (.+)$", QUICKSTART.read_text(), re.MULTILINE)
        steps = [h for h in headings if re.match(r"\d\. ", h)]
        self.assertEqual(steps, ["1. Install", "2. Log in", "3. Create main.py", "4. Run"])
        self.assertLess(headings.index("Before you start"), headings.index("1. Install"))
        # Private, staging, self-hosted and local paths come after the first run.
        for later in ("Other ways to connect", "Use a self-hosted Nest"):
            self.assertGreater(headings.index(later), headings.index("4. Run"))

    def test_readme_shows_the_same_main_py(self):
        readme = blocks(section(README.read_text(), "## Quickstart"), "python")
        self.assertEqual(readme, [quickstart_main()])

    def test_happy_path_needs_no_project_id_no_gpu_and_no_private_settings(self):
        text = QUICKSTART.read_text()
        happy_path = text[text.index("## Before you start") : text.index("## 4. Run")]
        commands = "\n".join(blocks(happy_path, "bash"))
        # Clearing a leftover override is fine; setting one is not needed.
        self.assertNotRegex(happy_path, r"(export |\b)NEST_PROJECT_ID=")
        for private in (
            "NEST_CONTROLLER_ADDRESS",
            "NEST_CONTROLLER_TLS",
            "NEST_AUTH_URL",
            "tailscale",
            "ts.net",
        ):
            with self.subTest(setting=private):
                self.assertNotIn(private, commands)
        self.assertIn("@nest.remote(cpu=1)", quickstart_main())
        self.assertNotIn("gpu", quickstart_main())

    def test_install_starts_a_fresh_uv_project_at_the_release(self):
        install = blocks(section(QUICKSTART.read_text(), "## 1. Install"), "bash")[0]
        self.assertEqual(
            install.splitlines(),
            ["uv init --python 3.14 hello-nest", "cd hello-nest", release_install()],
        )
        self.assertNotIn(EARLY_ACCESS_PIN, QUICKSTART.read_text())

    def test_readme_installs_the_same_commit(self):
        readme = blocks(section(README.read_text(), "## Quickstart"), "bash")[0]
        quickstart = blocks(section(QUICKSTART.read_text(), "## 1. Install"), "bash")[0]
        self.assertEqual(readme, quickstart)

    def test_log_in_needs_no_setting_and_uses_the_hosted_profile(self):
        login = blocks(section(QUICKSTART.read_text(), "## 2. Log in"), "bash")[0]
        self.assertEqual(login.splitlines(), ["uv run nest login"])
        config = load_client_config(exports(login))
        self.assertEqual(config.profile, "hosted")
        self.assertEqual(config.address, HOSTED_GRPC_ADDRESS)
        self.assertTrue(config.tls)
        self.assertIsNone(config.tls_ca_file)
        self.assertEqual(config.auth_url, HOSTED_AUTH_URL)
        self.assertIsNone(config.project_id)

    def test_documented_endpoints_are_the_sdks(self):
        for page in (README, QUICKSTART, EARLY_ACCESS, HOSTED_CONNECTION):
            with self.subTest(page=page.name):
                text = page.read_text()
                self.assertIn(HOSTED_GRPC_ADDRESS, text)
                self.assertIn(HOSTED_AUTH_URL, text)

    def test_main_py_prints_42_twice_through_a_controller(self):
        with controller_at_free_port() as (_, _stub, address):
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("NEST_") or key == "NEST_LOG_LEVEL"
            }
            env["NEST_CONTROLLER_ADDRESS"] = address
            result = subprocess.run(
                [sys.executable, "-c", quickstart_main()],
                check=False,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = blocks(section(QUICKSTART.read_text(), "## 4. Run"), "text")[0]
        self.assertEqual(result.stdout, expected)
        self.assertEqual(expected, "42\n42\n")

    def test_readme_settings_match_the_quickstart(self):
        readme = exports("\n".join(blocks(section(README.read_text(), "## Quickstart"), "bash")))
        quickstart = exports("\n".join(blocks(QUICKSTART.read_text(), "bash")[:2]))
        self.assertEqual(readme, quickstart)
        self.assertEqual(readme, {})

    def test_the_checked_in_example_uses_the_same_resources_and_commit(self):
        example = (ROOT / "examples" / "hosted_remote.py").read_text()
        self.assertIn("@nest.remote(cpu=1)\ndef compute(x):", example)
        self.assertIn("return x * 2", example)
        self.assertIn(release_spec(), example)
        self.assertNotIn(EARLY_ACCESS_PIN, example)


def r5_environment(ca_file: str) -> dict[str, str]:
    """The settings the rollout runbook's staging run R5 leaves in a terminal."""
    runbook = (DOCS / "hosted-rollout.md").read_text()
    block = blocks(section(runbook, "### R5. Signed in, hosted SDK, one execution"), "bash")[0]
    settings = {
        name: value.replace("<domain>", "example.org") for name, value in exports(block).items()
    }
    settings["NEST_CONTROLLER_TLS_CA_FILE"] = ca_file
    return settings


def config_after(
    script: str, inherited: dict[str, str], *, config_toml: str | None = None
) -> subprocess.CompletedProcess:
    """
    Runs the setting lines of a documented shell block in a terminal that already
    has `inherited`, then loads the SDK's client settings as `.remote()` would.
    Network and `uv run` lines are left out, except for their leading `NAME=value`
    settings and `nest profile use`, which run against `config_toml` as the client
    configuration file in a fresh `XDG_CONFIG_HOME`.
    """
    lines = []
    for line in script.replace("\\\n", " ").splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith(("export ", "unset ")):
            lines.append(line)
        elif use := re.fullmatch(r"(?:uv run )?nest profile use (\S+)", line):
            command = (
                f"from nest.cli import main; raise SystemExit(main(['profile', 'use', '{use[1]}']))"
            )
            lines.append(f'"{sys.executable}" -c "{command}" >/dev/null')
        elif assignments := re.match(r"((?:NEST_\w+=\S+ )+)uv run ", line):
            lines.append(f"export {assignments[1]}")
    probe = (
        "import json; from nest.config import load_client_config as load; c = load(); "
        "print(json.dumps({'address': c.address, 'tls': c.tls, 'auth_url': c.auth_url, "
        "'project_id': c.project_id, 'profile': c.profile}))"
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("NEST_")}
    env.update(inherited)
    with tempfile.TemporaryDirectory() as home:
        env["XDG_CONFIG_HOME"] = home
        if config_toml is not None:
            Path(home, "nest").mkdir()
            Path(home, "nest", "config.toml").write_text(config_toml)
        return subprocess.run(
            ["bash", "-c", "\n".join([*lines, f'exec "{sys.executable}" -c "{probe}"'])],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )


@requires_docs
class ConnectionSwitchTests(unittest.TestCase):
    """
    Each documented connection block must work in a terminal that a previous
    connection (the staging run R5, the hosted profile, an old Project override)
    left settings in, without weakening TLS or the session binding.
    """

    def setUp(self):
        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as handle:
            handle.write("-----BEGIN CERTIFICATE-----\nsynthetic\n-----END CERTIFICATE-----\n")
        self.addCleanup(os.unlink, handle.name)
        self.leftovers = {
            **r5_environment(handle.name),
            "NEST_PROJECT_ID": "00000000-0000-4000-8000-000000000001",
        }

    def load(self, page: Path, heading: str, inherited: dict[str, str]) -> dict:
        script = "\n".join(blocks(section(page.read_text(), heading), "bash"))
        result = config_after(script, inherited)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def private_path(self) -> str:
        return blocks(section(HOSTED_CONNECTION.read_text(), "## Private Tailnet path"), "bash")[0]

    def test_r5_settings_are_what_the_runbook_says(self):
        result = config_after("", self.leftovers)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["address"], "grpc.staging.example.org:443")

    def test_quickstart_log_in_in_a_fresh_terminal(self):
        config = self.load(QUICKSTART, "## 2. Log in", {})
        self.assertEqual(config["profile"], "hosted")
        self.assertEqual(config["address"], HOSTED_GRPC_ADDRESS)
        self.assertTrue(config["tls"])
        self.assertEqual(config["auth_url"], HOSTED_AUTH_URL)
        self.assertIsNone(config["project_id"])

    def test_zero_env_terminal_reaches_the_hosted_gateway(self):
        # v0.1.0a5 (#221): a fresh terminal with no NEST_* setting is the hosted path.
        result = config_after("uv run nest login", {})
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(
            (config["profile"], config["address"], config["tls"], config["auth_url"]),
            ("hosted", HOSTED_GRPC_ADDRESS, True, HOSTED_AUTH_URL),
        )
        # Without NEST_PROFILE, leftover explicit settings win over the default, as
        # the troubleshooting section says; they are never merged with it.
        result = config_after("uv run nest login", self.leftovers)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["address"], "grpc.staging.example.org:443")
        # The Quickstart's own login does the same in a stale terminal (#221: explicit
        # settings keep winning), so troubleshooting says so, and its cleanup names
        # the hosted profile explicitly so that a missed leftover fails loudly.
        login = blocks(section(QUICKSTART.read_text(), "## 2. Log in"), "bash")[0]
        result = config_after(login, self.leftovers)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["address"], "grpc.staging.example.org:443")
        documented = section(
            EARLY_ACCESS.read_text(), "### Settings left over from another connection"
        )
        self.assertIn("explicit settings\nleft in a terminal still win", documented)
        # A lone leftover NEST_AUTH_URL for another Nest is refused, not followed.
        self.assertIn("leftover `NEST_AUTH_URL` for another\nNest is refused", documented)
        lone = config_after(
            "uv run nest login", {"NEST_AUTH_URL": "https://main.nest.cerulean.works"}
        )
        self.assertNotEqual(lone.returncode, 0)
        self.assertIn("NEST_AUTH_URL", lone.stderr)
        self.assertIn("NEST_PROFILE=hosted fixes the Controller", documented)
        cleanup = blocks(documented, "bash")[0]
        self.assertEqual(exports(cleanup), {"NEST_PROFILE": "hosted"})
        refused = config_after(cleanup.replace("unset", ": unset"), self.leftovers)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("NEST_PROFILE=hosted fixes the Controller", refused.stderr)

    def test_troubleshooting_cleanup_after_r5(self):
        config = self.load(
            EARLY_ACCESS, "### Settings left over from another connection", self.leftovers
        )
        self.assertEqual(config["profile"], "hosted")
        self.assertEqual(config["address"], HOSTED_GRPC_ADDRESS)
        self.assertEqual(config["auth_url"], HOSTED_AUTH_URL)
        self.assertIsNone(config["project_id"])

    def test_troubleshooting_cleanup_after_the_private_path(self):
        private = {"NEST_AUTH_URL": HOSTED_AUTH_URL, "NEST_CONTROLLER_TLS": "false"}
        private["NEST_CONTROLLER_ADDRESS"] = RELEASE_TAILNET_ADDRESS
        config = self.load(EARLY_ACCESS, "### Settings left over from another connection", private)
        self.assertEqual(config["profile"], "hosted")
        self.assertTrue(config["tls"])

    def test_noninteractive_settings_name_the_project(self):
        script = section(
            EARLY_ACCESS.read_text(), "### Scripts, CI, notebooks and other runs without a terminal"
        )
        settings = exports("\n".join(blocks(script, "bash")))
        # The hosted profile is the default (H09): scripts set only the Project.
        self.assertNotIn("NEST_PROFILE", settings)
        self.assertIn("NEST_PROJECT_ID", settings)

    def test_the_private_path_without_cleanup_is_refused(self):
        exports_only = "\n".join(
            line for line in self.private_path().splitlines() if line.startswith("export ")
        )
        result = config_after(exports_only, self.leftovers)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("NEST_CONTROLLER_TLS_CA_FILE", result.stderr)

    def test_private_path_after_r5(self):
        result = config_after(self.private_path(), self.leftovers)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config["address"], RELEASE_TAILNET_ADDRESS)
        self.assertFalse(config["tls"])
        self.assertEqual(config["auth_url"], HOSTED_AUTH_URL)
        self.assertIsNone(config["project_id"])

    def test_private_path_after_the_hosted_profile(self):
        result = config_after(self.private_path(), {"NEST_PROFILE": "hosted"})
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config["profile"], "custom")
        self.assertEqual(config["auth_url"], HOSTED_AUTH_URL)

    def self_hosted(self, inherited: dict[str, str]) -> subprocess.CompletedProcess:
        text = section(QUICKSTART.read_text(), "## Use a self-hosted Nest")
        (profile,) = blocks(text, "toml")
        return config_after("\n".join(blocks(text, "bash")), inherited, config_toml=profile)

    def test_self_hosted_profile_in_any_terminal(self):
        # #393: a saved profile, not per-shell exports (#374).
        for inherited in ({}, {"NEST_PROFILE": ""}, {"NEST_PROJECT_ID": ""}):
            result = self.self_hosted(inherited)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = json.loads(result.stdout)
            self.assertEqual(config["address"], "controller.example.com:50051")
            self.assertTrue(config["tls"])
            self.assertEqual(config["auth_url"], "https://nest.example.com")
            self.assertIsNone(config["project_id"])

    def test_self_hosted_profile_after_r5_is_refused_by_name(self):
        # Never mixed with another Nest's leftover Controller or origin.
        result = self.self_hosted(self.leftovers)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Profile work sets the Controller", result.stderr)
        for name in ("NEST_CONTROLLER_ADDRESS", "NEST_CONTROLLER_TLS_CA_FILE", "NEST_AUTH_URL"):
            self.assertIn(name, result.stderr)

    def test_local_flow_in_a_new_terminal(self):
        for inherited in ({}, {"NEST_PROFILE": "hosted"}):
            config = self.load(QUICKSTART, "## Local development flow (no session)", inherited)
            self.assertEqual(config["address"], "127.0.0.1:50051")
            self.assertIsNone(config["auth_url"])
            self.assertIsNone(config["project_id"])

    def test_local_controller_page_after_r5(self):
        page = (DOCS / "local-controller.md").read_text()
        script = "\n".join(b for b in blocks(page, "bash") if "unset NEST_" in b)
        result = config_after(script, {**self.leftovers, "NEST_PROFILE": "hosted"})
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config["address"], "127.0.0.1:50051")
        self.assertFalse(config["tls"])
        self.assertIsNone(config["auth_url"])

    def test_every_documented_cleanup_works_after_r5(self):
        """Any doc block that clears settings must leave a terminal the SDK accepts."""
        pages = [README, *sorted(DOCS.rglob("*.md"))]
        found = 0
        for page in pages:
            for script in blocks(page.read_text(), "bash"):
                if not re.search(r"^unset NEST_", script, re.MULTILINE):
                    continue
                found += 1
                with self.subTest(page=page.name, block=script.splitlines()[0]):
                    result = config_after(script, {**self.leftovers, "NEST_PROFILE": "hosted"})
                    self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(found, 3)  # the Quickstart uses profiles since #393

    def test_example_hosted_block_after_the_private_path(self):
        example = (ROOT / "examples" / "hosted_remote.py").read_text()
        (hosted,) = re.findall(
            r"^Hosted Early Access profile.*?\n\n(.*?)\n\n", example, re.MULTILINE | re.DOTALL
        )
        script = self.private_path() + "\n" + textwrap.dedent(hosted)
        result = config_after(script, self.leftovers)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config["profile"], "hosted")
        self.assertIsNone(config["project_id"])

    def test_readme_hosted_path_in_a_fresh_terminal(self):
        script = "\n".join(blocks(section(README.read_text(), "## Quickstart"), "bash"))
        result = config_after(script, {})
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config["profile"], "hosted")
        self.assertEqual(config["auth_url"], HOSTED_AUTH_URL)


@requires_docs
class NavigationTests(unittest.TestCase):
    def test_every_page_is_listed_exactly_once(self):
        listed = re.findall(
            r"^\s*- local: (\S+)$", (DOCS / "_toctree.yml").read_text(), re.MULTILINE
        )
        pages = sorted(str(p.relative_to(DOCS).with_suffix("")) for p in DOCS.rglob("*.md"))
        self.assertEqual(sorted(listed), pages)
        self.assertEqual(len(listed), len(set(listed)))

    def test_user_pages_come_before_operator_pages(self):
        toctree = (DOCS / "_toctree.yml").read_text()
        guide = toctree[: toctree.index("reference:")]
        for page in ("quickstart", "early-access", "get-access", "project-selection", "console"):
            self.assertLess(guide.index(f"local: {page}\n"), guide.index("Operator guide"))
        for page in ("dokploy", "project-onboarding", "hosted-rollout"):
            self.assertGreater(guide.index(f"local: {page}\n"), guide.index("Operator guide"))


if __name__ == "__main__":
    unittest.main()
