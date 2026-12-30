"""scripts/run-parallel.sh, which runs several checks side by side in one CI job: a
failure, a hang or a crash of one must fail the job and never hide the others."""

import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "run-parallel.sh"


@unittest.skipUnless(
    SCRIPT.is_file() and shutil.which("bash") and shutil.which("timeout"),
    "needs the repository, bash and timeout",
)
class RunParallelTest(unittest.TestCase):
    def run_all(self, body: str, *args: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as directory:
            command = Path(directory) / "command"
            command.write_text("#!/usr/bin/env bash\n" + body)
            command.chmod(0o755)
            names = [a for a in args if not a.startswith("--")]
            options = [part for a in args if a.startswith("--") for part in a.split("=")]
            return subprocess.run(
                ["bash", str(SCRIPT), *options, str(command), *names],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )

    def test_every_run_passes(self) -> None:
        result = self.run_all('echo "out of $1"; echo "err of $1" >&2', "a", "b", "c")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in "abc":
            self.assertIn(f"::group::{name} (exit 0", result.stdout)
            self.assertIn(f"out of {name}\nerr of {name}\n::endgroup::", result.stdout)

    def test_one_failure_fails_the_job_and_the_others_still_finish(self) -> None:
        for bad in ("a", "b", "c"):
            with self.subTest(bad=bad):
                result = self.run_all(f'echo "ran $1"; [ "$1" != {bad} ] || exit 7', "a", "b", "c")
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"::error::{bad} failed (exit 7)", result.stdout)
                self.assertEqual(result.stdout.count("::error::"), 1)
                self.assertEqual(result.stdout.count("\nran "), 3)
                self.assertIn(f"failed: {bad}\n", result.stderr)

    def test_a_hang_is_stopped_with_its_output(self) -> None:
        result = self.run_all(
            'echo "started $1"; [ "$1" != b ] || sleep 50', "--timeout=1", "a", "b"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("started b", result.stdout)
        self.assertIn("b was stopped after 1 s", result.stdout)

    def test_jobs_caps_how_many_run_at_once(self) -> None:
        with tempfile.TemporaryDirectory() as running:
            body = f'touch "{running}/$1"; ls "{running}" | wc -l; sleep 0.3; rm "{running}/$1"'
            started = time.monotonic()
            result = self.run_all(body, "--jobs=2", "a", "b", "c", "d")
        self.assertGreaterEqual(time.monotonic() - started, 0.6)
        self.assertEqual(result.returncode, 0, result.stderr)
        counts = [int(line) for line in result.stdout.splitlines() if line.isdigit()]
        self.assertEqual(len(counts), 4)
        self.assertLessEqual(max(counts), 2)

    def test_wrong_usage_fails(self) -> None:
        for args in ([], ["true"], ["--unknown", "1", "true", "a"]):
            with self.subTest(args=args):
                result = subprocess.run(
                    ["bash", str(SCRIPT), *args], capture_output=True, check=False
                )
                self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
