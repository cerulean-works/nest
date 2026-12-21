"""
Release-prep docs must agree with the package and never send users to a missing tag.

A `v*` tag publishes the tagged commit's own docs, and doc-builder renders `main` and
a tag from the same text (see `docs/source/releasing.md`, *How `main` and tagged docs
differ*). These checks keep the package version, `uv.lock`, the pinned install
commands and the draft release notes consistent, and require every release-pinned
command to carry the "published on the Releases page" condition, so the same text is
true before and after the tag. Until the tag exists, the hosted Early Access path
installs one full commit, the same everywhere (#133).
"""

import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs" / "source"
INSTALLATION = DOCS / "installation.md"
QUICKSTART = DOCS / "quickstart.md"
README = ROOT / "README.md"
RELEASING = DOCS / "releasing.md"
WORKER_SCRIPT = ROOT / "scripts" / "worker.sbatch"
RELEASES_PAGE = "https://github.com/cerulean-works/nest/releases"
TAG_INSTALL = re.compile(r"cerulean-works/nest(?:\.git)?@(v\d[\w.]*)")
# A release from PyPI: `cerulean-nest==<version>`.
PYPI_INSTALL = re.compile(r"cerulean-nest==(\d[\w.]*\w)")
COMMIT_INSTALL = re.compile(r"cerulean-works/nest(?:\.git)?@([0-9a-f]{40})\b")
# The Early Access commit: operator-confirmed on the Release deployment on 2026-11-29
# (#133). Replaced by the release install (maintainer decision M3, 2026-12-09): it may
# be named as history, never installed.
EARLY_ACCESS_PIN = "5aeb74acf464f80ad6da9433dfad79c9b64af486"
M3_DECISION = "https://github.com/cerulean-works/nest/issues/116#issuecomment-7549776267"

requires_docs = unittest.skipUnless(DOCS.is_dir(), "requires the repository's docs/source")


def package_version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def on_pypi() -> bool:
    """Whether this version installs from PyPI (`cerulean-nest==<version>`). The tags up
    to v0.1.0a5 predate it and install from Git (`nest.auth.console.GIT_ONLY_TAGS`)."""
    from nest.auth.console import GIT_ONLY_TAGS

    return f"v{package_version()}" not in GIT_ONLY_TAGS


def release_pin() -> str:
    """What the docs name to install this release."""
    if on_pypi():
        return f"cerulean-nest=={package_version()}"
    return f"cerulean-works/nest@v{package_version()}"


def release_requirement() -> str:
    if on_pypi():
        return release_pin()
    return f"nest @ git+https://github.com/cerulean-works/nest@v{package_version()}"


def section(text: str, heading: str) -> str:
    start = text.index(heading) + len(heading)
    level = heading.split(" ", 1)[0]
    following = re.search(rf"^{re.escape(level)} ", text[start:], re.MULTILINE)
    return text[start : start + following.start()] if following else text[start:]


FENCE = re.compile(r"```(\w*)\n(.*?)```", re.DOTALL)


def blocks(text: str, language: str) -> list[str]:
    """Every fenced code block of `language` in `text`."""
    return [body for lang, body in FENCE.findall(text) if lang == language]


def markdown_sections(text: str) -> list[str]:
    """`text` split at Markdown headings, ignoring `#` lines inside code fences."""
    parts, current, fenced = [], [], False
    for line in text.splitlines(keepends=True):
        if line.startswith("```"):
            fenced = not fenced
        if not fenced and re.match(r"#{1,6} ", line):
            parts.append("".join(current))
            current = []
        current.append(line)
    parts.append("".join(current))
    return parts


def user_facing_pages() -> list[Path]:
    return [README, *sorted(DOCS.rglob("*.md")), *sorted((ROOT / "examples").glob("*.py"))]


@requires_docs
class ReleaseVersionTests(unittest.TestCase):
    def test_uv_lock_matches_the_package_version(self):
        lock = tomllib.loads((ROOT / "uv.lock").read_text())
        (entry,) = [p for p in lock["package"] if p["name"] == "cerulean-nest"]
        self.assertEqual(entry["version"], package_version())
        self.assertEqual(entry["source"], {"editable": "."})

    def test_the_version_is_a_pep440_release_matching_a_v_tag(self):
        # The Release workflow tags `v<version>` and bumps major, minor or patch.
        self.assertRegex(package_version(), r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$")

    def test_installation_pins_the_tag_of_this_version(self):
        text = INSTALLATION.read_text()
        install = section(text, "## Install with uv")
        tag = f"v{package_version()}"
        self.assertIn(f'uv add "{release_requirement()}"', install)
        if on_pypi():
            self.assertIn(f'dependencies = ["{release_pin()}"]', install)
        else:
            self.assertIn(f'rev = "{tag}"', install)
        self.assertIn(f'version = "{package_version()}"', install)
        # The condition comes before the command, so nobody runs it without reading it.
        self.assertLess(install.index(RELEASES_PAGE), install.index(release_pin()))
        # a5 is published: the install section points to the listed release and no
        # longer tells users to wait for it. The general rule stays in releasing.md.
        self.assertIn(RELEASES_PAGE, install)
        self.assertNotIn("only *planned*", install)
        self.assertNotIn("is not published yet", install)
        self.assertIn("is only planned", RELEASING.read_text())
        pip = section(text, "### Install with pip")
        self.assertLess(
            pip.index(RELEASES_PAGE),
            pip.index(
                f'pip install "{release_pin()}"'
                if on_pypi()
                else f'pip install "git+https://github.com/cerulean-works/nest.git@{tag}"'
            ),
        )

    def test_example_lock_entries_show_the_package_version(self):
        text = INSTALLATION.read_text()
        self.assertEqual(
            set(re.findall(r'^version = "([^"]+)"$', text, re.MULTILINE)), {package_version()}
        )
        self.assertIn(f"Updated cerulean-nest v{package_version()} (", text)

    def test_readme_names_the_version_and_the_condition(self):
        early_access = section(README.read_text(), "## Early Access")
        self.assertIn(f"`{package_version()}`", early_access)
        self.assertIn(f"`v{package_version()}`", early_access)
        self.assertIn(RELEASES_PAGE, early_access)

    def test_draft_release_notes_exist_for_this_version(self):
        notes = ROOT / "docs" / "release-notes" / f"v{package_version()}.md"
        self.assertTrue(notes.is_file(), notes)
        self.assertIn(f"v{package_version()}", notes.read_text())


@requires_docs
class TagInstallTests(unittest.TestCase):
    def test_only_the_current_release_is_offered_as_a_release_install(self):
        # From PyPI once the version is published there; before that, a Git tag that
        # predates it. Never both, and never another release.
        expected = package_version() if on_pypi() else f"v{package_version()}"
        pattern, other = (PYPI_INSTALL, TAG_INSTALL) if on_pypi() else (TAG_INSTALL, PYPI_INSTALL)
        for page in user_facing_pages():
            text = page.read_text()
            with self.subTest(page=page.name):
                for found in pattern.findall(text):
                    self.assertEqual(found, expected)
                if on_pypi():
                    from nest.auth.console import GIT_ONLY_TAGS

                    # Only the tags that predate PyPI are still named as Git installs.
                    self.assertLessEqual(set(other.findall(text)), set(GIT_ONLY_TAGS))
                else:
                    self.assertEqual(other.findall(text), [])

    def test_every_tag_install_names_the_published_condition_first(self):
        # Within the section that offers the tag, the condition (the Releases page, or
        # the Install section that names it) comes before the first `@<tag>`.
        tag = f"cerulean-nest=={package_version()}" if on_pypi() else f"@v{package_version()}"
        conditions = (RELEASES_PAGE, "installation#releases-and-main")
        for page in user_facing_pages():
            text = page.read_text()
            if page.suffix == ".py":
                # A script's `#` comments are not Markdown headings: the condition
                # only has to be in the same file.
                if tag in text:
                    with self.subTest(page=page.name):
                        self.assertIn(RELEASES_PAGE, text)
                continue
            for part in markdown_sections(text):
                if tag not in part:
                    continue
                with self.subTest(page=page.name, section=part.split("\n", 1)[0]):
                    first = part.index(tag)
                    self.assertTrue(
                        any(c in part[:first] for c in conditions),
                        f"{page.name}: {tag} is offered before saying how to check it exists",
                    )
                    if on_pypi() and "installation#" not in part[:first]:
                        # Conditional, not a claim that it is already there.
                        self.assertRegex(
                            " ".join(part[:first].split()),
                            r"(once|until|after)[^.]*(PyPI|Releases page)|PyPI[^.]*once",
                            f"{page.name}: {tag} is not conditioned on its publication",
                        )

    def test_no_page_offers_an_unlabeled_main_install(self):
        # Every `@main` install in the docs must sit right after a "development build"
        # label, whatever the page, so a new page cannot quietly hand Release users a
        # moving `main` (#118). examples/hosted_remote.py and the Console's install
        # copy are code, tracked by release gate G6 (see ReleaseGateTests).
        # Commands, and prose such as "install it from `main`".
        main_install = re.compile(
            r"cerulean-works/nest(?:\.git)?@main\b"
            r"|install\w*[^.\n]{0,40}\bfrom (?:the )?`main`",
            re.IGNORECASE,
        )
        for page in [README, *sorted(DOCS.rglob("*.md"))]:
            for part in markdown_sections(page.read_text()):
                for found in main_install.finditer(part):
                    with self.subTest(page=page.name, section=part.split("\n", 1)[0]):
                        before = part[max(0, found.start() - 600) : found.start()]
                        self.assertIn("development build", before.lower())

    def test_the_install_page_offers_main_only_as_the_development_build(self):
        text = INSTALLATION.read_text()
        main = 'uv add "cerulean-nest @ git+https://github.com/cerulean-works/nest@main"'
        self.assertNotIn(main, section(text, "## Install with uv").split("### ", 1)[0])
        releases = section(text, "### Releases and `@main`")
        self.assertIn(main, releases)
        self.assertIn("Development build", releases[: releases.index(main)])
        self.assertIn("Main deployment", releases)


@requires_docs
class ReleaseInstallTests(unittest.TestCase):
    """
    The hosted Early Access path installs the release tag, never a commit pin or a
    moving `main` (M3, 2026-12-09). The tag's docs cannot change after the tag, so
    the release install is written before it, condition first.
    """

    FIRST_RUN = (README, QUICKSTART, DOCS / "index.md", DOCS / "early-access.md")
    INSTALL_PAGES = (
        README,
        QUICKSTART,
        DOCS / "index.md",
        INSTALLATION,
        DOCS / "hosted-connection.md",
        ROOT / "examples" / "hosted_remote.py",
    )

    def release_install(self) -> str:
        return f'uv add "{release_requirement()}"'

    def test_no_page_installs_a_commit_pin(self):
        for page in user_facing_pages():
            with self.subTest(page=page.name):
                self.assertEqual(COMMIT_INSTALL.findall(page.read_text()), [])

    def test_the_release_is_installed_wherever_the_hosted_path_is_installed(self):
        tag = release_pin()
        for page in self.INSTALL_PAGES:
            with self.subTest(page=page.name):
                self.assertIn(tag, page.read_text())

    def test_first_run_installs_the_release_after_its_condition(self):
        quickstart = section(QUICKSTART.read_text(), "## 1. Install")
        readme = section(README.read_text(), "## Quickstart")
        readme = readme[readme.index("**1. Install**") : readme.index("**2. Log in**")]
        for name, install in (("quickstart", quickstart), ("readme", readme)):
            with self.subTest(page=name):
                command = blocks(install, "bash")[0]
                self.assertIn(self.release_install(), command)
                self.assertNotRegex(command, COMMIT_INSTALL)
                self.assertNotIn("cerulean-works/nest@main", install)
                self.assertLess(install.index(RELEASES_PAGE), install.index(command))

    def test_installation_has_no_pilot_pin_section(self):
        text = INSTALLATION.read_text()
        self.assertNotIn("## Install for the hosted Early Access pilot", text)
        self.assertNotIn("install-for-the-hosted-early-access-pilot", text)
        for page in user_facing_pages():
            with self.subTest(page=page.name):
                self.assertNotIn(
                    "installation#install-for-the-hosted-early-access-pilot", page.read_text()
                )

    def test_the_evidence_is_dated_and_marked_historical(self):
        status = section((DOCS / "early-access.md").read_text(), "## What is available today")
        # The replaced pin is named only as the earlier pilot SDK, with its date.
        self.assertIn("2026-11-29", status)
        self.assertIn(EARLY_ACCESS_PIN[:7], status)
        # The replaced pin predates the hosted default (#221): name its opt-in.
        self.assertIn("predates the hosted default", status)
        self.assertIn("export NEST_PROFILE=hosted", status)
        self.assertIn("H09", status)

    def test_gate_records_agree_that_the_gateway_serves_the_cohort(self):
        # Once first-run docs onboard partners through the hosted gateway, no page
        # may still call it a staging-only pilot. With the release install, the
        # hosted profile is the default, so the first run sets no profile.
        self.assertNotIn("NEST_PROFILE", section(QUICKSTART.read_text(), "## 2. Log in"))
        limitations = section(README.read_text(), "## Known Limitations")
        self.assertNotIn("staging pilot", limitations)
        self.assertIn("Early Access", limitations)
        self.assertIn("H09", limitations)
        runbook = (DOCS / "hosted-rollout.md").read_text()
        self.assertNotIn("production DNS, routes and firewall stay unchanged", runbook)
        (c1,) = [line for line in runbook.splitlines() if line.startswith("| C1.")]
        self.assertIn("historical operator report", c1)
        self.assertIn("**PENDING**", c1)
        (d3,) = [line for line in runbook.splitlines() if line.startswith("| D3.")]
        self.assertIn("HOSTED_PROFILE_DEFAULT=True", d3)
        self.assertIn("**BLOCKED**", d3)
        (d2,) = [line for line in runbook.splitlines() if line.startswith("| D2.")]
        self.assertIn("**PENDING**", d2)
        self.assertNotIn("Create\n   the production DNS record", runbook)
        warning = (DOCS / "public-grpc-gateway.md").read_text().split("\n\n", 3)[2]
        self.assertTrue(warning.startswith("> [!WARNING]"), warning[:40])
        self.assertNotIn("before any production DNS", warning)
        self.assertIn("NEST_PROFILE=hosted", warning)
        self.assertIn("H09", warning)

    def test_the_zero_env_hosted_path_is_canonical_from_v0_1_0a5(self):
        # #221 (G5, G6a): the first-run pages name the zero-env path for v0.1.0a5,
        # which they install (M3); earlier SDKs still need the opt-in.
        pages = {
            "quickstart": section(QUICKSTART.read_text(), "## 2. Log in"),
            "readme": section(README.read_text(), "## Quickstart"),
            "index": section((DOCS / "index.md").read_text(), "## Quickstart"),
            "hosted-connection": (DOCS / "hosted-connection.md").read_text(),
            "installation": INSTALLATION.read_text(),
        }
        for name, text in pages.items():
            with self.subTest(page=name):
                flat = " ".join(text.split()).lower()
                self.assertIn("the hosted profile is the sdk's default", flat)
                self.assertIn("v0.1.0a5", flat)
        # The way back for private users, and the mixed-version rule.
        hosted = " ".join((DOCS / "hosted-connection.md").read_text().split())
        self.assertIn("`NEST_PROFILE=local`", hosted)
        self.assertIn("Earlier SDKs keep the local default", hosted)
        notes = (ROOT / "docs" / "release-notes" / "v0.1.0a5.md").read_text()
        gate, evidence = [line for line in notes.splitlines() if line.startswith("| G5 |")]
        self.assertIn("**approved**", gate)
        for g5 in (gate, evidence):
            self.assertIn("issuecomment-7548063534", g5)
        self.assertIn("Hosted default and existing private users", notes)
        self.assertNotIn("HOSTED_PROFILE_DEFAULT = False", notes)

    def test_the_cohort_is_not_described_as_a_server_side_check(self):
        # The pilot mark controls Console visibility only (#96, G02c); the cohort is
        # operator policy enforced through memberships and grants (#133 review).
        join = section((DOCS / "early-access.md").read_text(), "## Who can join")
        self.assertNotIn("Each is decided by a person, on\nthe server", join)
        self.assertNotIn("checks all of them again", join)
        self.assertIn("operator policy", join)
        self.assertIn("not checked at run time", join)
        self.assertIn("nest-db pilot revoke", join)
        self.assertIn("pending", join)
        for page in (README, DOCS / "public-grpc-gateway.md"):
            with self.subTest(page=page.name):
                text = page.read_text()
                self.assertNotIn("serves only the approved", text)
                self.assertIn("per-user allowlist", text)

    def test_first_run_pages_keep_private_endpoints_out(self):
        for page in self.FIRST_RUN:
            with self.subTest(page=page.name):
                first_run = page.read_text()
                if page == QUICKSTART:
                    first_run = first_run[: first_run.index("## Other ways to connect")]
                self.assertNotIn("ts.net", first_run)
                self.assertNotIn("NEST_CONTROLLER_TLS_CA_FILE=", first_run)


@requires_docs
class ReleaseGateTests(unittest.TestCase):
    """The maintainer's a5 decision (#116, #96): the tag waits for these gates.

    These gates are a5's, so they check the a5 notes (`v0.1.0a5.md`), which stay as
    the record of that release. Later releases' notes are checked by
    `ReleaseNotesTests`.
    """

    VERSION = "0.1.0a5"

    GATES = (
        "https://nest.cerulean.works",
        "grpc.nest.cerulean.works:443",
        "no `NEST_*` settings and no Tailnet",
        "#96",
        "H09",
        "staging or canary",
        "#118",
        "main.nest.cerulean.works",
        "hosted-connection",
        "INSTALL_COMMAND",
        "examples/hosted_remote.py",
        "/api/connect",
        "tail8e5ba1",
    )

    def notes(self) -> str:
        return (ROOT / "docs" / "release-notes" / f"v{self.VERSION}.md").read_text()

    def test_draft_notes_are_blocked_on_every_gate(self):
        notes = self.notes()
        self.assertIn("## Release status: BLOCKED", notes)
        gates = section(notes, "## Release status: BLOCKED")
        for gate in self.GATES:
            with self.subTest(gate=gate):
                self.assertIn(gate, gates)

    def test_draft_notes_document_the_retired_origin(self):
        retired = section(self.notes(), "## Retired sign-in origin")
        self.assertIn("auth.nest.cerulean.works", retired)
        self.assertIn("retired", retired)
        self.assertIn("nest login", retired)
        self.assertIn("invitation", retired)
        self.assertIn("NEST_AUTH_LEGACY_ORIGINS", retired)  # self-hosted support kept
        self.assertNotIn("If Main moves", retired)

    def test_the_tag_gate_is_not_circular(self):
        # #152 (G4): the candidate is checked before the tag from its commit, and the
        # immutable tag install only after it; no tag is pushed merely to test.
        gates = section(self.notes(), "## Release status: BLOCKED")
        (g4,) = [line for line in gates.splitlines() if line.startswith("| G4 |")]
        self.assertIn("@<candidate SHA>", g4)
        self.assertIn("only after the tag", g4)
        checklist = section(RELEASING.read_text(), "## Release-prep checklist")
        self.assertIn("@<candidate SHA>", checklist)
        self.assertIn("**after** the tag, in step 7", checklist)

    def test_the_replaced_pin_is_labeled_with_its_limits(self):
        # #152 (F3): wherever the historical pin is still named, say it has no
        # `.submit()`, so nobody reinstalls it expecting detached executions.
        for page in user_facing_pages():
            text = page.read_text()
            if EARLY_ACCESS_PIN[:7] not in text:
                continue
            with self.subTest(page=page.name):
                self.assertIn(".submit()", text)

    # The Release Console values a5's upgrade path set (review of #232). They are
    # history: the deploy template moves on with later releases.
    A5_CONSOLE = (
        ("NEST_CONSOLE_HOSTED_PROFILE", "off"),
        ("NEST_CONSOLE_INSTALL_REF", "v0.1.0a5"),
    )

    def test_operator_steps_match_the_release_template(self):
        steps = section(self.notes(), "## Operator upgrade path")
        for name, value in self.A5_CONSOLE:
            stated = set(re.findall(rf"`{name}=([^`]+)`", steps))
            with self.subTest(setting=name):
                self.assertTrue(stated, f"the upgrade path names {name}")
                self.assertEqual(stated, {value})

    def test_r0_provenance_stays_in_the_notes(self):
        # Review of #153: R0 of 2026-12-05 stays recorded as provenance in the notes;
        # the pin replacement rests on the pre-tag check of the candidate (M3, G6(f)).
        notes = self.notes()
        self.assertIn("ad64942", notes)
        (g6,) = [
            line
            for line in section(notes, "## Release status: BLOCKED").splitlines()
            if line.startswith("| G6 |")
        ]
        self.assertIn("@<candidate SHA>", g6)
        # The maintainer's M3 record is linked wherever M3 is cited (review of #232).
        self.assertIn(f"[M3]({M3_DECISION})", g6)
        self.assertIn(f"[M3]({M3_DECISION})", section(notes, "## Evidence and outstanding gates"))
        self.assertIn(M3_DECISION, RELEASING.read_text())

    def test_draft_notes_do_not_exclude_h09_from_the_release(self):
        notes = self.notes()
        self.assertNotIn("not part of this release", notes)
        self.assertNotIn("open the public gateway as part of this release", notes)

    def test_the_console_install_command_is_the_release_pin_or_gated(self):
        # One constant serves both deployments. Until it is deployment-aware, a `@main`
        # value is allowed only while a blocking gate names the Release value it needs.
        from nest.auth.console import INSTALL_COMMAND

        release = release_pin()
        if release in INSTALL_COMMAND:
            return
        self.assertIn("cerulean-works/nest@main", INSTALL_COMMAND)
        gates = section(self.notes(), "## Release status: BLOCKED")
        (g6,) = [line for line in gates.splitlines() if line.startswith("| G6 |")]
        self.assertIn("INSTALL_COMMAND", g6)
        self.assertIn(f"`@v{self.VERSION}` on the Release deployment", g6)

    def test_the_checklist_prepares_release_first_installs(self):
        step = section(RELEASING.read_text(), "## Release-prep checklist")
        step = step[step.index("2. **Merges") : step.index("3. **Checks")]
        self.assertNotIn("Early Access path", step)
        self.assertNotIn("if the tagged docs should install", step)
        self.assertIn("release first", step)
        self.assertIn("INSTALL_COMMAND", step)

    def test_the_checklist_gates_the_tag(self):
        checklist = section(RELEASING.read_text(), "## Release-prep checklist")
        gates = checklist[
            checklist.index("**Release-specific gates.**") : checklist.index("**The tag.**")
        ]
        for gate in self.GATES:
            with self.subTest(gate=gate):
                self.assertIn(gate, gates)


def release_template() -> dict[str, str]:
    template = {}
    env_file = ROOT / "deploy" / "environments" / "release.env.example"
    for line in env_file.read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep and not line.startswith("#"):
            template[name.strip()] = value.strip().strip("'\"")
    return template


def schema_head_documented(head: str, notes: str, unreleased: str | None) -> bool:
    """#152: the notes of the version being prepared name the migration head. Once a
    later migration lands on `dev`, it belongs in `unreleased.md`, and released
    notes are never rewritten for it."""
    return f"`{head}`" in notes or (unreleased is not None and f"`{head}`" in unreleased)


class SchemaHeadRuleTests(unittest.TestCase):
    def test_a5_with_a_later_migration_in_unreleased(self):
        self.assertTrue(schema_head_documented("0042_x", "`0040_y`", "`0042_x`"))

    def test_a_candidate_names_its_head(self):
        self.assertTrue(schema_head_documented("0042_x", "schema `0042_x`", None))

    def test_a_release_then_a_new_migration_needs_unreleased(self):
        self.assertFalse(schema_head_documented("0043_z", "`0042_x`", None))
        self.assertFalse(schema_head_documented("0043_z", "`0042_x`", "nothing yet"))
        self.assertTrue(schema_head_documented("0043_z", "`0042_x`", "`0043_z`"))


@requires_docs
class ReleaseNotesTests(unittest.TestCase):
    """The notes of the version `pyproject.toml` names."""

    def notes(self) -> str:
        return (ROOT / "docs" / "release-notes" / f"v{package_version()}.md").read_text()

    def test_notes_name_the_schema_head(self):
        migrations = sorted((ROOT / "src" / "nest" / "db" / "migrations").glob("[0-9]*.sql"))
        unreleased = ROOT / "docs" / "release-notes" / "unreleased.md"
        self.assertTrue(
            schema_head_documented(
                migrations[-1].stem,
                self.notes(),
                unreleased.read_text() if unreleased.exists() else None,
            ),
            f"{migrations[-1].stem} is in neither v{package_version()}.md nor unreleased.md",
        )

    def test_notes_name_the_pypi_install(self):
        if not on_pypi():
            self.skipTest("installs from Git")
        self.assertIn(release_requirement(), self.notes())

    def test_notes_carry_a_release_status(self):
        if not on_pypi():
            self.skipTest("a5's status is checked by ReleaseGateTests")
        status = section(self.notes(), "## Release status: ")
        for item in ("Minimum Controller database schema", "PyPI", "Release deployment", "#329"):
            with self.subTest(item=item):
                self.assertIn(item, status)

    def test_a_beta_says_what_it_keeps_compatible(self):
        from packaging.version import Version

        version = Version(package_version())
        if version.pre is None or version.pre[0] != "b":
            self.skipTest("not a beta")
        notes = self.notes()
        self.assertIn("## What beta means", notes)
        self.assertIn(f"`{version.major}.{version.minor}.x`", notes)
        self.assertRegex(notes, r"(?m)^## Upgrading from v\d")

    def test_the_first_pypi_release_upgrades_from_a5(self):
        if package_version() != "0.1.0b1":
            self.skipTest("only the first PyPI release")
        notes = self.notes()
        self.assertIn(f"## Upgrading from v{ReleaseGateTests.VERSION}", notes)
        self.assertIn("uv remove nest", notes)

    def test_the_install_ref_the_notes_set_is_this_release_or_the_template(self):
        # The upgrade path names the Console value for this release; the deploy
        # template moves to it when the Release deployment is upgraded.
        if not on_pypi():
            self.skipTest("a5's values are checked by ReleaseGateTests")
        stated = re.findall(r"`NEST_CONSOLE_INSTALL_REF`[^`]*`(v[^`]+)`", self.notes())
        self.assertTrue(stated)
        allowed = {f"v{package_version()}", release_template()["NEST_CONSOLE_INSTALL_REF"]}
        self.assertLessEqual(set(stated), allowed)


@requires_docs
class PendingPyPIPathTests(unittest.TestCase):
    """While a first PyPI release may not be on PyPI yet, every page that installs it
    offers the last Git tag instead, and the onboarding check verifies whichever of
    the two was installed (#422)."""

    def setUp(self):
        if not on_pypi():
            self.skipTest("installs from Git")
        from nest.auth.console import GIT_ONLY_TAGS

        self.fallback = max(GIT_ONLY_TAGS)

    def test_each_release_install_offers_the_fallback_instead(self):
        for page in (README, QUICKSTART, INSTALLATION, DOCS / "hosted-connection.md"):
            text = page.read_text()
            with self.subTest(page=page.name):
                pin = text.index(f'uv add "{release_pin()}"')
                fallback = text.index(f"cerulean-works/nest@{self.fallback}", pin)
                between = " ".join(text[pin:fallback].split())
                self.assertIn("not on PyPI yet", between)
                self.assertIn("**instead of**", between)
                # The switch follows the Release Console, not PyPI alone (#422).
                self.assertIn("*Connect* page", between)

    def test_the_acceptance_check_verifies_both_installs(self):
        text = (DOCS / "early-access.md").read_text()
        step = text[text.index("3. Check the installed release") : text.index("4. After")]
        self.assertIn('name = "cerulean-nest"', step)
        self.assertIn(f'version = "{package_version()}"', step)
        self.assertIn("registry", step)
        self.assertIn('name = "nest"', step)
        self.assertIn(f'version = "{self.fallback[1:]}"', step)
        self.assertIn(f"rev={self.fallback}", step)
        self.assertIn("Exactly one", step)
        self.assertIn("*Connect* page", step)
        self.assertIn("still shows", step)


@requires_docs
class ReleaseSwitchTests(unittest.TestCase):
    def test_the_switch_is_never_gated_on_pypi_alone(self):
        # #422: between publication and the Release deploy, PyPI already lists the
        # release while the Release deployment still runs the previous one. Every
        # condition that offers the release names the Release Console too.
        if not on_pypi():
            self.skipTest("installs from Git")
        checked = 0
        pages = [*user_facing_pages(), *sorted((ROOT / "docs" / "channels").rglob("*.md"))]
        for page in pages:
            # Link targets, URLs and version numbers would split sentences at their dots.
            text = re.sub(r"\]\([^)]*\)", "]", " ".join(page.read_text().split()))
            text = re.sub(r"(\w)\.(?=\w)", r"\1_", text)
            pattern = r"\b[Oo]nce\b[^.]{0,60}(?:PyPI|is listed on https://github)[^.]*"
            for match in re.finditer(r"[^.]*" + pattern, text):
                sentence = match.group(0)
                checked += 1
                with self.subTest(page=page.name, sentence=sentence[:80]):
                    self.assertIn("Connect", sentence)
        self.assertGreater(checked, 0)


@requires_docs
class QuickstartGpuWordingTests(unittest.TestCase):
    def test_a_cpu_only_call_is_not_described_as_allocating_no_gpu(self):
        run = section(QUICKSTART.read_text(), "## 4. Run")
        self.assertNotRegex(run, r"\(`cpu=1`\) and no GPU")
        self.assertIn("holds", run)
        self.assertIn("admission-limits#what-is-reserved", run)

    def test_the_quoted_worker_default_matches_the_script(self):
        directive = re.search(
            r"^#SBATCH (--gpus-per-node=\d+)$", WORKER_SCRIPT.read_text(), re.MULTILINE
        )
        assert directive is not None, "scripts/worker.sbatch has no --gpus-per-node default"
        self.assertIn(f"`#SBATCH {directive.group(1)}`", QUICKSTART.read_text())


@requires_docs
class ReleaseSourceTests(unittest.TestCase):
    """Every page names the same Release source (#207 review).

    Release is deployed from the head of the `release` branch, only when the operator
    presses Deploy in Dokploy. Neither a merge into `release` nor a tag deploys it.
    """

    @classmethod
    def setUpClass(cls):
        # Read in setUpClass: the Controller image has no docs (see below).
        cls.pages = {
            "releasing.md": RELEASING.read_text(),
            "developing.md": (DOCS / "developing.md").read_text(),
            "multi-environment.md": (DOCS / "multi-environment.md").read_text(),
            # Comment markers removed, so a sentence wrapped across comment lines matches.
            "release.env.example": re.sub(
                r"^#\s?",
                "",
                (ROOT / "deploy" / "environments" / "release.env.example").read_text(),
                flags=re.MULTILINE,
            ),
            "docs.yml": (ROOT / ".github" / "workflows" / "docs.yml").read_text(),
            "README.md": README.read_text(),
            "v0.1.0a5.md": (ROOT / "docs" / "release-notes" / "v0.1.0a5.md").read_text(),
        }
        cls.flat = {name: " ".join(text.split()) for name, text in cls.pages.items()}

    def test_no_page_says_a_tag_deploys_release(self):
        tag_source = re.compile(
            r"approved,? immutable `v\*` tag"
            r"|Pushing the tag \*\*is\*\* the rollout trigger"
            r"|Pushing the tag is itself the Dokploy production rollout"
            r"|tag-triggered deployment"
            r"|configured it to follow tags"
            r"|If the Release application follows tags"
            r"|Release from its tag"
            r"|source is the approved tag",
            re.IGNORECASE,
        )
        for name, text in self.flat.items():
            with self.subTest(page=name):
                self.assertIsNone(tag_source.search(text))

    def test_every_source_statement_names_the_release_head_and_a_manual_deploy(self):
        for name in (
            "releasing.md",
            "developing.md",
            "multi-environment.md",
            "release.env.example",
        ):
            with self.subTest(page=name):
                text = self.flat[name]
                self.assertRegex(text, r"head of the `release`\s+branch|`release` branch head")
                self.assertRegex(text, r"(presses|pressing) \*{0,2}Deploy")

    def test_a_merge_does_not_deploy_and_deploy_is_gated(self):
        branch_docs = " ".join(
            section(self.pages["releasing.md"], "## Release branch docs").split()
        )
        self.assertIn("merging into `release` does not deploy by itself", branch_docs)
        self.assertIn("A `v*` tag is a label for a release, not the deploy source", branch_docs)
        for step in ("rollback target", "preflight", "backup", "restores", "approval"):
            with self.subTest(step=step):
                self.assertIn(step, branch_docs)
        # A tag is on `main`; Release deploys a `release` merge head. The checklist
        # must tie them together by tree (#209 review).
        checklist = self.flat["releasing.md"]
        self.assertIn("git merge-base --is-ancestor <candidate> origin/release", checklist)
        self.assertIn("git diff --quiet <candidate> origin/release", checklist)
        self.assertNotIn("Release deployment runs the tagged commit", checklist)
        self.assertNotIn("deployed from the tagged commit", self.flat["v0.1.0a5.md"])
        # The running revision is recorded from Dokploy, not hard-coded: the SDK pin
        # is not what the Release Controller runs (#209 review).
        self.assertNotIn(EARLY_ACCESS_PIN[:7], branch_docs)

    def test_the_moving_head_is_pinned_to_the_approved_sha(self):
        # Deploy takes whatever `release` is when pressed (#209 review, lkw50197).
        checklist = self.flat["releasing.md"]
        for guard in (
            "naming the exact `release` SHA",
            "merge no other promotion into `release` from the approval",
            "`git rev-parse origin/release` is still the approved SHA",
            "If it moved, do not Deploy",
            "confirm that the commit Dokploy deployed is the approved SHA",
            "Drain or reconcile",
            "Record the admission policy",
        ):
            with self.subTest(guard=guard):
                self.assertIn(guard, checklist)

    def test_rollback_is_a_recorded_prerequisite_not_a_redeploy(self):
        checklist = self.flat["releasing.md"]
        self.assertIn(
            "Code rollback is stop-only until an exact-commit rollback is verified.", checklist
        )
        self.assertNotIn("Rollback is a prerequisite, not a given.", checklist)
        self.assertIn("cannot bring back an earlier commit", checklist)
        self.assertIn("never start older code on the newer schema", checklist)
        self.assertIn("(database#back-up-and-restore)", checklist)
        rollback = section(self.pages["multi-environment.md"], "## Roll back one environment")
        rollback = " ".join(rollback.split())
        self.assertNotIn("previous `release` commit, and restore", rollback)
        self.assertIn("cannot bring back the previous commit", rollback)
        self.assertIn("stopping is the only rollback", rollback)

    def test_stop_only_rollback_is_accepted_and_recorded_before_the_first_deploy(self):
        # Maintainer decision on #209's review: the first Release Deploy may go
        # ahead with a stop-only code rollback once the operator accepts and records
        # it (G7); a verified exact-commit rollback is a follow-up, not a gate.
        checklist = self.flat["releasing.md"]
        self.assertIn("No verified exact-commit rollback exists", checklist)
        self.assertIn("explicitly accepts and records that risk", checklist)
        self.assertIn("recommended follow-up, not a gate", checklist)
        self.assertIn("recorded acceptance that the code rollback is stop-only", checklist)
        self.assertNotIn("Until that is recorded, there is no verified way", checklist)
        rollback = " ".join(
            section(self.pages["multi-environment.md"], "## Roll back one environment").split()
        )
        self.assertIn("recommended follow-up, not a gate", rollback)
        notes = self.flat["v0.1.0a5.md"]
        g7 = notes[notes.index("| G7 |") :]
        g7 = g7[: g7.index("**pending**")]
        self.assertIn("accepts and records that the code rollback is stop-only", g7)
        self.assertIn("restoring the pre-upgrade backup before any older code runs", g7)
        self.assertIn("not part of this gate", g7)
        upgrade = " ".join(section(self.pages["v0.1.0a5.md"], "## Operator upgrade path").split())
        self.assertIn("acceptance of the stop-only code rollback (gate G7)", upgrade)

    def test_the_upgrade_path_records_the_walltime_policy(self):
        upgrade = " ".join(section(self.pages["v0.1.0a5.md"], "## Operator upgrade path").split())
        self.assertIn("Choose and record the walltime policy before Deploy", upgrade)
        self.assertIn("it never means unlimited", upgrade)
        self.assertIn("unless the policy is `bounded`", upgrade)
        self.assertIn("verify that the backup restores", upgrade)

    def test_the_upgrade_path_names_the_worker_script_protocol(self):
        # Review of #209: the worker step said "protocol 2", the outcome record
        # protocol, not the protocol the promoted worker script declares.
        from nest.outcome import (
            DISTRIBUTED_PROTOCOL,
            SCRIPT_PROTOCOL,
            SOURCE_PROTOCOL,
            WORKER_PROTOCOL,
        )

        upgrade = " ".join(section(self.pages["v0.1.0a5.md"], "## Operator upgrade path").split())
        step = upgrade[upgrade.index("2. Update each Platform") : upgrade.index("3. **Choose")]
        self.assertNotIn("worker, protocol 2", step)
        # v0.1.0a5 promoted the protocol 4 script; later scripts declare more.
        self.assertIn(f"declares protocol {SOURCE_PROTOCOL}", step)
        self.assertGreaterEqual(SCRIPT_PROTOCOL, SOURCE_PROTOCOL)
        self.assertIn(f"calls carrying source need {SOURCE_PROTOCOL}", step)
        self.assertIn(f"distributed calls need at least {DISTRIBUTED_PROTOCOL}", step)
        self.assertIn(f"`nest.outcome.WORKER_PROTOCOL`, stays {WORKER_PROTOCOL}", step)


@requires_docs
class HostedRolloutApprovalTests(unittest.TestCase):
    """The hosted-default gate and its rollback (review of the docs cleanup, #188)."""

    @classmethod
    def setUpClass(cls):
        # Read in setUpClass, not the class body: the Controller image has no docs,
        # and unittest discovery imports this module there.
        cls.RUNBOOK = (DOCS / "hosted-rollout.md").read_text()

    def test_rollback_never_deletes_mains_route_for_the_production_name(self):
        # nest-grpc.yml is Main's only live route; the production name is served by
        # Release's nest-grpc-release.yml.
        step = " ".join(section(self.RUNBOOK, "## Roll back").split("\n2. ", 1)[0].split())
        production = step[step.index("- Production") : step.index("- Main")]
        self.assertIn("nest-grpc-release.yml", production)
        self.assertNotIn("nest-grpc.yml", production)
        self.assertIn("Never delete the other deployment's route file", step)
        self.assertIn("multi-environment#roll-back-one-environment", step)

    def test_gateway_rollback_and_r9_name_the_deployments_route(self):
        # The gateway page's rollback is linked from this runbook: on the shared
        # host it must not tell operators to delete Main's route for the production
        # name, and the R9 rehearsal must not either.
        gateway = (DOCS / "public-grpc-gateway.md").read_text()
        step = " ".join(section(gateway, "## Roll back").split("\n2. ", 1)[0].split())
        self.assertIn("nest-grpc-release.yml", step)
        self.assertIn("Never delete the other deployment's route file", step)
        self.assertIn("HostSNI", step)
        r9 = " ".join(section(self.RUNBOOK, "### R9.").split())
        self.assertIn("nest-grpc-release.yml", r9)
        self.assertIn("never Main's `nest-grpc.yml` for the production name", r9)

    def test_default_activation_needs_a_recorded_approval_and_linked_evidence(self):
        steps = " ".join(section(self.RUNBOOK, "## Turn on the hosted default").split())
        approve, rest = steps.split(" 2. ", 1)
        self.assertIn("in writing, recorded where the rollout is tracked", approve)
        self.assertIn("decision to scope it out is recorded", approve)
        self.assertIn("recorded live results and the approval linked", rest)
        self.assertIn("Record each step's sanitized result", self.RUNBOOK)

    def test_following_the_edge_proxy_needs_a_recorded_maintainer_sign_off(self):
        gateway = " ".join((DOCS / "public-grpc-gateway.md").read_text().split())
        trust = gateway[gateway.index("**Trust assumption.**") :].split(" - ", 1)[0]
        rollout = gateway[gateway.index("### Roll out to Main and Release") :]
        rollout = rollout.split(" 1. ", 1)[0]
        for text in (trust, rollout):
            # The sign-off for Main and Release is recorded on the PR (#469); each
            # deployment's rollout still needs its operator's approval.
            self.assertRegex(text, r"maintainers' (explicit )?sign-off")
            self.assertIn("recorded on #469", text)
            self.assertIn("operator's approval", text)
        recovery = " ".join((DOCS / "deployment-recovery.md").read_text().split())
        self.assertIn("maintainers have signed off", recovery)
        # The sign-off is for following by name; the pin, its rollback, needs none.
        pinned = gateway[gateway.index("**The rollback.**") :].split(" - ", 1)[0]
        self.assertNotIn("after a sign-off", pinned)
        self.assertIn("needs no sign-off", pinned)
        # Conditions of the sign-off: the residual risk is stated with its
        # mitigation, and edge_proxy_runtime is a required post-deploy check.
        self.assertIn("Accepted residual risk (#469)", gateway)
        self.assertIn("restrict Dokploy deploy rights", gateway)
        self.assertIn("required post-deploy check", rollout + gateway)

    def test_main_layout_says_to_start_from_the_running_values(self):
        layout = " ".join(
            section((DOCS / "multi-environment.md").read_text(), "## Current Main layout").split()
        )
        self.assertNotIn("so a deploy changes nothing", layout)
        self.assertIn("Phase 1 lines **plus** the Phase 2 block uncommented", layout)
        self.assertIn("not from the example", layout)


if __name__ == "__main__":
    unittest.main()
