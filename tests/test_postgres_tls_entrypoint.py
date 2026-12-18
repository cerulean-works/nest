"""#414: the local-db postgres entrypoint checks the TLS source file modes itself.

Compose 5.7.1 applies `mode: 0400` to content-sourced configs; 5.8.1 leaves 0620.
The entrypoint is run here with the real script text, stub `docker-entrypoint.sh` and
`chown`, and a temporary directory in place of /run.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CERT = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
_LABEL = "PRIVATE " + "KEY"
KEY = f"-----BEGIN {_LABEL}-----\nMIIB\n-----END {_LABEL}-----\n"


def entrypoint_script() -> str:
    text = (ROOT / "compose.dokploy.yaml").read_text()
    start = text.index("      - -euc\n      - |\n", text.index("\n  postgres:")) + len(
        "      - -euc\n      - |\n"
    )
    end = text.index("\n    environment:", start)
    lines = text[start:end].splitlines()
    return "\n".join(line[8:] for line in lines).replace("$$", "$")


@unittest.skipUnless((ROOT / "compose.dokploy.yaml").is_file(), "needs the repository checkout")
class EntrypointModeTests(unittest.TestCase):
    def run_entrypoint(self, key_mode: int, cert_mode: int = 0o444):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source, tls, bin_dir = base / "source", base / "tls", base / "bin"
            for d in (source, tls, bin_dir):
                d.mkdir()
            (source / "server.crt").write_text(CERT)
            (source / "server.key").write_text(KEY)
            (source / "server.crt").chmod(cert_mode)
            (source / "server.key").chmod(key_mode)
            for name, body in (("chown", "exit 0"), ("docker-entrypoint.sh", "echo STARTED")):
                stub = bin_dir / name
                stub.write_text(f"#!/bin/sh\n{body}\n")
                stub.chmod(0o755)
            script = (
                entrypoint_script()
                .replace("/run/nest-postgres-tls-source", str(source))
                .replace("/run/nest-postgres-tls", str(tls))
            )
            env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
            result = subprocess.run(
                ["/bin/sh", "-euc", script], check=False, capture_output=True, text=True, env=env
            )
            installed = (
                (tls / "server.key").stat().st_mode & 0o777 if result.returncode == 0 else None
            )
            return result, installed

    def test_compose_5_7_mode_0400_starts_without_warning(self):
        result, installed = self.run_entrypoint(0o400, 0o400)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("STARTED", result.stdout)
        self.assertNotIn("warning", result.stderr)
        self.assertEqual(installed, 0o600)

    def test_compose_5_8_mode_0620_warns_and_starts(self):
        result, installed = self.run_entrypoint(0o620, 0o620)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("STARTED", result.stdout)
        self.assertIn("warning", result.stderr)
        self.assertEqual(installed, 0o600)

    def test_group_or_other_readable_key_is_refused(self):
        for mode in (0o440, 0o640, 0o604, 0o644, 0o666):
            with self.subTest(mode=oct(mode)):
                result, _ = self.run_entrypoint(mode)
                self.assertEqual(result.returncode, 64)
                self.assertIn("readable by group or other", result.stderr)
                self.assertNotIn("STARTED", result.stdout)


if __name__ == "__main__":
    unittest.main()
