"""The public gRPC smoke's own time limit (tests/smoke_public_grpc_networks.sh, #490,
#492): past it, the body and everything it started are gone, even a TERM-ignoring
grandchild whose parent died first, and the run fails with 124 naming the stalled
command. Docker is a stub, so no daemon is needed."""

import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SMOKE = ROOT / "tests" / "smoke_public_grpc_networks.sh"
if not (ROOT / "compose.dokploy.yaml").is_file():
    # Inside the Controller image only tests/ is present.
    raise unittest.SkipTest("requires the repository checkout")

# `docker network create` is the body's first Docker call: it runs STUB_NETWORK_CREATE.
# Every other call (the outer part's ps, logs, rm, down) answers at once.
STUB = """#!/bin/bash
case "$*" in
"network create"*) eval "$STUB_NETWORK_CREATE" ;;
esac
exit 0
"""


def alive(marker: str) -> list[int]:
    """PIDs of live (not zombie) processes whose command line contains `marker`."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode()
            state = (entry / "stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            continue
        if marker in cmdline and state != "Z":
            found.append(int(entry.name))
    return found


@unittest.skipUnless(shutil.which("bash") and shutil.which("timeout"), "needs bash and timeout")
class SmokeStallLimitTest(unittest.TestCase):
    def run_smoke(self, network_create: str) -> tuple[subprocess.CompletedProcess, float]:
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "docker"
            stub.write_text(STUB)
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
            started = time.monotonic()
            result = subprocess.run(
                ["bash", str(SMOKE)],
                env={
                    "PATH": f"{tmp}:{os.environ['PATH']}",
                    "NEST_SMOKE_LIMIT_SECONDS": "3",
                    "STUB_NETWORK_CREATE": network_create,
                },
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            return result, time.monotonic() - started

    def assert_gone(self, marker: str) -> None:
        for _ in range(50):  # the KILL is sent; the process may not be reaped yet
            if not alive(marker):
                return
            time.sleep(0.1)
        # Not killed here: a command line doesn't prove that this test started it. What the
        # test left ends by itself, when its sleep does.
        self.fail(f"left running past the limit: {alive(marker)}")

    def test_only_another_group_than_the_scripts_own_is_killed(self):
        # The script's own check, alone; nothing is signalled.
        source = SMOKE.read_text()
        start = source.index("other_group() {")
        check = source[start : source.index("\n}\n", start) + 3]
        script = check + (
            "case $1 in\n"
            "group) set -- $(ps -o pgid= -p $$) ;;\n"
            "session) set -- $(ps -o sid= -p $$) ;;\n"
            "esac\n"
            'if other_group "$1"; then echo kill; else echo refuse; fi\n'
        )
        # No process can have the last one (the kernel's limit is 2**22).
        for group in ("", "0", "1", "-5", "text", "group", "session", "4999999"):
            with self.subTest(group=group):
                result = subprocess.run(
                    ["bash", "-c", script, "bash", group],
                    capture_output=True, text=True, check=False,
                )  # fmt: skip
                expected = "kill\n" if group == "4999999" else "refuse\n"
                self.assertEqual(result.stdout, expected, result.stderr)

    def test_a_reparented_grandchild_ignoring_term_is_gone_at_the_limit(self):
        # TERM ends the middle bash; its child ignores TERM, is re-parented and holds
        # the output pipe. Only the process group's KILL reaches it.
        result, took = self.run_smoke(
            'bash -c \'bash -c "trap \\"\\" TERM; exec sleep 81.31" & wait\''
        )
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertLess(took, 30, result.stderr)
        self.assertIn("stopped after 3 s in: docker network create", result.stderr)
        self.assert_gone("sleep 81.31")

    def test_a_plain_stall_is_named_and_stopped(self):
        result, took = self.run_smoke("sleep 81.32")
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertLess(took, 30, result.stderr)
        self.assertIn("stopped after 3 s in: docker network create", result.stderr)
        self.assert_gone("sleep 81.32")

    def test_a_failure_before_the_limit_keeps_its_status(self):
        result, took = self.run_smoke("exit 3")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertLess(took, 3, result.stderr)
        self.assertNotIn("stopped after", result.stderr)


if __name__ == "__main__":
    unittest.main()
