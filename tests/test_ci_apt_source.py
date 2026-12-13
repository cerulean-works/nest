"""Tests for scripts/drop-microsoft-apt-source.sh, the CI step that removes the
packages.microsoft.com apt source before the Tests and Console jobs run apt-get."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "drop-microsoft-apt-source.sh"
if not SCRIPT.exists():
    # Inside the Controller image only tests/ is present (and sometimes scripts/).
    raise unittest.SkipTest("requires the repository's scripts/")

MICROSOFT = "deb [arch=amd64] https://packages.microsoft.com/ubuntu/26.04/prod resolute main\n"
UBUNTU = "deb http://archive.ubuntu.com/ubuntu resolute main\n"
PGDG = "Types: deb\nURIs: https://apt.postgresql.org/pub/repos/apt\nSuites: resolute-pgdg\n"


@unittest.skipUnless(shutil.which("bash") and shutil.which("awk"), "needs bash and awk")
class DropMicrosoftAptSourceTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text)
        return path

    def run_script(self, directory: Path | None = None) -> str:
        # The shell GitHub Actions uses for `run:` steps, with pipefail.
        result = subprocess.run(
            [
                "bash",
                "--noprofile",
                "--norc",
                "-eo",
                "pipefail",
                str(SCRIPT),
                str(directory or self.dir),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout

    def test_a_file_with_only_microsoft_sources_is_removed(self) -> None:
        listed = self.write("microsoft-prod.list", MICROSOFT)
        deb822 = self.write(
            "microsoft.sources",
            "Types: deb\nURIs: https://packages.microsoft.com/ubuntu/26.04/prod\nSuites: resolute\n",
        )
        commented = self.write(
            "vscode.list", "# see https://example.com/docs\n# deb file:/old main\n" + MICROSOFT
        )
        spaced_options = self.write(
            "azure-cli.list",
            "deb [ arch=amd64 signed-by=/usr/share/keyrings/microsoft.gpg ] "
            "https://packages.microsoft.com/repos/azure-cli/ resolute main\n",
        )
        no_space = self.write(
            "edge.sources", "Types: deb\nuris:https://packages.microsoft.com/repos/edge\n"
        )

        out = self.run_script()

        for path in (listed, deb822, commented, spaced_options, no_space):
            self.assertFalse(path.exists(), path.name)
            self.assertIn(f"Removing {path}", out)

    def test_a_file_that_also_lists_another_source_is_kept(self) -> None:
        mixed = self.write("mixed.list", MICROSOFT + UBUNTU)
        deb822 = self.write(
            "mixed.sources",
            "Types: deb\nURIs: https://packages.microsoft.com/x http://archive.ubuntu.com/ubuntu\n",
        )
        # Other sources count whatever their URI scheme.
        local = self.write("local.list", MICROSOFT + "deb file:/opt/localrepo stable main\n")
        cdrom = self.write("cdrom.list", MICROSOFT + "deb cdrom:[Ubuntu]/ noble main\n")
        # A deb822 URIs field continues on indented lines.
        continued = self.write(
            "continued.sources",
            "Types: deb\nURIs: https://packages.microsoft.com/x\n"
            " http://archive.ubuntu.com/ubuntu\nSuites: resolute\n",
        )
        # A host that only starts with Microsoft's name is another source.
        lookalike = self.write(
            "lookalike.list",
            MICROSOFT + "deb https://packages.microsoft.com.example.net/x r main\n",
        )

        out = self.run_script()

        for path in (mixed, deb822, local, cdrom, continued, lookalike):
            self.assertTrue(path.exists(), path.name)
            self.assertIn(f"::warning::{path} also lists another apt source", out)

    def test_a_microsoft_mention_only_in_comments_selects_nothing(self) -> None:
        local = self.write(
            "local.list",
            "# MS reference: packages.microsoft.com\ndeb file:/opt/localrepo stable main\n",
        )
        disabled = self.write("old-microsoft.list", "# " + MICROSOFT)

        self.assertEqual(self.run_script(), "")
        self.assertTrue(local.exists())
        self.assertTrue(disabled.exists())

    def test_a_signed_by_key_block_does_not_count_as_a_source(self) -> None:
        # Indented lines after a field other than URIs (an inline key) are not URIs.
        inline_key = self.write(
            "microsoft.sources",
            "Types: deb\nURIs: https://packages.microsoft.com/x\nSigned-By:\n"
            " -----BEGIN PGP PUBLIC KEY BLOCK-----\n .\n mQENBFxyz\n"
            " -----END PGP PUBLIC KEY BLOCK-----\n",
        )

        self.assertIn(f"Removing {inline_key}", self.run_script())
        self.assertFalse(inline_key.exists())

    def test_a_large_mixed_file_is_kept_under_pipefail(self) -> None:
        # The other source comes first and thousands of Microsoft lines follow it: an
        # early-exiting `grep -q` at the end of a pipe makes the upstream grep die of
        # SIGPIPE, pipefail turns that into "no other source", and the file was deleted.
        mixed = self.write("mixed.list", UBUNTU + MICROSOFT * 15000)

        self.run_script()

        self.assertTrue(mixed.exists())

    def test_files_without_microsoft_sources_are_untouched(self) -> None:
        pgdg = self.write("pgdg.sources", PGDG)
        ubuntu = self.write(
            "ubuntu.sources", "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\n"
        )
        (self.dir / "subdir").mkdir()

        self.assertEqual(self.run_script(), "")
        self.assertEqual(pgdg.read_text(), PGDG)
        self.assertTrue(ubuntu.exists())

    def test_an_empty_or_missing_directory_is_a_no_op(self) -> None:
        self.assertEqual(self.run_script(), "")
        self.assertEqual(self.run_script(self.dir / "missing"), "")


if __name__ == "__main__":
    unittest.main()
