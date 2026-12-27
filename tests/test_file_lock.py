"""The lock between processes that protects the stored login (#509), with real
processes. On POSIX every test runs twice: with `flock`, and with a stand-in for
Windows' `msvcrt`. On Windows it runs with the real `msvcrt`."""

import contextlib
import errno
import multiprocessing
import os
import tempfile
import time
import unittest
import unittest.mock

from nest import file_lock

LOCKS = ("msvcrt",) if os.name == "nt" else ("fcntl", "msvcrt")


class FakeMsvcrt:
    """`msvcrt.locking` by POSIX record locks: held per process, refused with
    `EACCES` when taken, and ended with the process."""

    LK_NBLCK, LK_UNLCK = 2, 0

    def locking(self, fd: int, mode: int, count: int) -> None:
        import fcntl

        flags = fcntl.LOCK_UN if mode == self.LK_UNLCK else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.lockf(fd, flags, count)
        except BlockingIOError:
            raise PermissionError(errno.EACCES, "Permission denied") from None


def use_lock(name: str) -> None:
    """Makes this process lock by `name`. For child processes; tests use `locking`."""
    if name == "msvcrt" and os.name != "nt":
        file_lock.fcntl = None
        file_lock.msvcrt = FakeMsvcrt()


def _hold(name: str, path: str, held, release) -> None:
    use_lock(name)
    with file_lock.hold(path, wait=True):
        held.set()
        release.wait(60)


def _count(name: str, path: str, counter: str, barrier) -> None:
    """Adds 1 to `counter` 20 times, reading and writing it under the lock."""
    use_lock(name)
    barrier.wait(60)
    for _ in range(20):
        with file_lock.hold(path, wait=True):
            with open(counter) as handle:
                value = int(handle.read())
            time.sleep(0.001)
            with open(counter, "w") as handle:
                handle.write(str(value + 1))


class FileLockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "credentials.json.lock")
        self.context = multiprocessing.get_context("spawn")

    def locking(self, name: str):
        """Makes this process lock by `name` for one test."""
        if name == "msvcrt" and os.name != "nt":
            return unittest.mock.patch.multiple(file_lock, fcntl=None, msvcrt=FakeMsvcrt())
        return contextlib.nullcontext()

    def holder(self, name: str):
        """A process that has the lock. Returns it and the event that ends it."""
        held, release = self.context.Event(), self.context.Event()
        process = self.context.Process(target=_hold, args=(name, self.path, held, release))
        process.start()
        self.addCleanup(process.join, 60)
        self.addCleanup(process.kill)
        self.assertTrue(held.wait(60))
        return process, release

    def test_processes_exclude_each_other(self):
        for name in LOCKS:
            with self.subTest(lock=name):
                counter = self.path + f".{name}"
                with open(counter, "w") as handle:
                    handle.write("0")
                barrier = self.context.Barrier(4)
                arguments = (name, self.path, counter, barrier)
                processes = [self.context.Process(target=_count, args=arguments) for _ in range(4)]
                for process in processes:
                    process.start()
                for process in processes:
                    process.join(60)
                    self.assertEqual(process.exitcode, 0)
                with open(counter) as handle:
                    self.assertEqual(handle.read(), "80")

    def test_a_single_try_gives_up_at_once_and_works_after_the_release(self):
        for name in LOCKS:
            with self.subTest(lock=name), self.locking(name):
                process, release = self.holder(name)
                started = time.monotonic()
                with self.assertRaises(BlockingIOError), file_lock.hold(self.path, wait=False):
                    self.fail("held twice")
                self.assertLess(time.monotonic() - started, 5)
                release.set()
                process.join(60)
                with file_lock.hold(self.path, wait=False):
                    pass

    def test_a_killed_holder_does_not_block_the_next(self):
        for name in LOCKS:
            with self.subTest(lock=name), self.locking(name):
                process, _ = self.holder(name)
                process.kill()
                process.join(60)
                started = time.monotonic()
                with file_lock.hold(self.path, wait=True):
                    pass
                self.assertLess(time.monotonic() - started, 30)

    def test_an_error_inside_releases_the_lock(self):
        for name in LOCKS:
            with self.subTest(lock=name), self.locking(name):
                with self.assertRaises(ZeroDivisionError), file_lock.hold(self.path, wait=True):
                    raise ZeroDivisionError
                process, _ = self.holder(name)
                self.assertTrue(process.is_alive())
                process.kill()
                process.join(60)

    def test_the_windows_wait_has_a_limit(self):
        with (
            self.locking("msvcrt"),
            unittest.mock.patch.object(file_lock, "WINDOWS_WAIT_LIMIT", 0.5),
        ):
            self.holder("msvcrt")
            started = time.monotonic()
            with (
                self.assertRaises(file_lock.LockTimeoutError),
                file_lock.hold(self.path, wait=True),
            ):
                self.fail("held twice")
            self.assertGreaterEqual(time.monotonic() - started, 0.5)

    def test_an_error_that_is_not_a_busy_lock_is_not_waited_out(self):
        broken = unittest.mock.Mock(LK_NBLCK=2, LK_UNLCK=0)
        broken.locking.side_effect = OSError(errno.EINVAL, "Invalid argument")
        with (
            unittest.mock.patch.multiple(file_lock, fcntl=None, msvcrt=broken),
            self.assertRaises(OSError) as caught,
            file_lock.hold(self.path, wait=True),
        ):
            self.fail("held")
        self.assertEqual(caught.exception.errno, errno.EINVAL)
        broken.locking.assert_called_once()

    def test_no_lock_on_the_system_is_an_error(self):
        with (
            unittest.mock.patch.multiple(file_lock, fcntl=None, msvcrt=None),
            self.assertRaises(file_lock.LockUnavailableError),
            file_lock.hold(self.path, wait=True),
        ):
            self.fail("held")
        self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main()
