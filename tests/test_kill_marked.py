"""tests/kill_marked.sh: ends only processes that carry the caller's own mark.

Every process here is started, and ended, through its own `Popen`.
"""

import os
import shutil
import signal
import subprocess
import sys
import unittest
from pathlib import Path

HELPER = Path(__file__).with_name("kill_marked.sh")
MARK = "NEST_TEST_MARK=/tmp/one"
# Writes its signals down instead of sending them.
RECORD = 'pkill() { echo "signal $*"; }\n'


@unittest.skipUnless(
    Path("/proc/self/environ").exists()
    and all(shutil.which(c) for c in ("bash", "pgrep", "pkill", "ps")),
    "needs /proc, bash and procps",
)
class KillMarkedTest(unittest.TestCase):
    def start(self, mark: str = MARK, group: int = 0, command=("sleep", "60")) -> subprocess.Popen:
        """A process that leads a session of its own, or joins `group`."""
        name, _, value = mark.partition("=")
        process = subprocess.Popen(
            command,
            env={"PATH": os.environ["PATH"], name: value},
            start_new_session=not group,
            process_group=group or None,
            stdout=subprocess.PIPE,
        )
        assert process.stdout is not None
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def start_group(self, mark: str = MARK) -> subprocess.Popen:
        """The leader of a group in this session, which others can join."""
        process = subprocess.Popen(
            ["sleep", "60"],
            env={"PATH": os.environ["PATH"], **dict([mark.split("=", 1)])},
            process_group=0,
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def kill_marked(self, kind: str, number: object, before: str = "") -> tuple[int, str]:
        """Its status, and what it wrote."""
        result = subprocess.run(
            ["bash", "-c", f'. "$1"\n{before}kill_marked "$2" "$3" "$4"', "bash"]
            + [str(HELPER), kind, str(number), MARK],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        return result.returncode, result.stdout + result.stderr

    def assert_refused(self, kind: str, number: object, *alive: subprocess.Popen) -> None:
        # First without sending anything, then for real.
        for before in (RECORD, ""):
            status, out = self.kill_marked(kind, number, before)
            self.assertEqual(status, 1, out)
            self.assertIn("refused to kill", out)
            self.assertNotIn("signal", out)
        for process in alive:
            self.assertIsNone(process.poll())

    def test_a_number_that_cannot_be_the_callers_is_refused(self):
        own = {"own session": os.getsid(0), "own group": os.getpgrp()}
        bad = {n: n for n in ("", "0", "1", "-5", "text", "7\n8", " 7", "99999999999")}
        for kind in ("session", "group"):
            for name, number in (bad | own).items():
                with self.subTest(kind=kind, number=name):
                    status, out = self.kill_marked(kind, number, RECORD)
                    self.assertEqual(status, 1, out)
                    self.assertIn("refused to kill", out)
                    self.assertNotIn("signal", out)

    def test_a_reused_number_is_refused(self):
        # What has the number now was started by someone else: no mark, or a similar one.
        for mark in ("OTHER=1", f"{MARK}-more", f"X{MARK}", MARK[:-1], f"OTHER={MARK}"):
            for kind in ("session", "group"):
                with self.subTest(mark=mark, kind=kind):
                    stranger = self.start(mark)
                    self.assert_refused(kind, stranger.pid, stranger)

    def test_one_stranger_keeps_all_from_being_signalled(self):
        leader = self.start_group()
        stranger = self.start("OTHER=1", group=leader.pid)
        self.assert_refused("group", leader.pid, leader, stranger)

    @unittest.skipIf(os.geteuid() == 0, "root can read every environment")
    def test_an_unreadable_environment_is_refused(self):
        # PR_SET_DUMPABLE 0 gives /proc/PID/environ to root, as another user's would be.
        code = (
            "import ctypes, time; ctypes.CDLL(None).prctl(4, 0); print(flush=True); time.sleep(60)"
        )
        hidden = self.start(command=[sys.executable, "-IS", "-c", code])
        assert hidden.stdout is not None
        hidden.stdout.readline()
        with self.assertRaises(PermissionError):
            Path(f"/proc/{hidden.pid}/environ").read_bytes()
        self.assert_refused("session", hidden.pid, hidden)

    def test_marked_processes_are_ended(self):
        for kind in ("session", "group"):
            with self.subTest(kind=kind):
                process = self.start()
                status, out = self.kill_marked(kind, process.pid, RECORD)
                self.assertEqual((status, out.count("signal")), (0, 1), out)
                self.assertEqual(self.kill_marked(kind, process.pid), (0, ""))
                self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)

    def test_a_member_is_ended_after_its_leader(self):
        for reaped in (True, False):
            # Not reaped, the leader is a zombie, without the mark: that is no stranger.
            with self.subTest(reaped=reaped):
                leader = self.start_group("OTHER=1")
                member = self.start(group=leader.pid)
                leader.kill()
                os.waitid(os.P_PID, leader.pid, os.WEXITED | os.WNOWAIT)
                if reaped:
                    leader.wait()
                self.assertEqual(self.kill_marked("group", leader.pid), (0, ""))
                self.assertEqual(member.wait(timeout=5), -signal.SIGKILL)

    def test_nothing_is_signalled_when_all_have_ended(self):
        process = self.start()
        process.kill()
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        for state in ("zombie", "gone"):
            with self.subTest(state):
                self.assertEqual(self.kill_marked("session", process.pid, RECORD), (0, ""))
                process.wait()


if __name__ == "__main__":
    unittest.main()
