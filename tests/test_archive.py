"""The run archive's pieces that need no database (#392 a, b; #431 Phase 1).

The local store's write, verification and reads; excerpts; the archiver's
bounded capture of a cluster file; the reader's windows over archived segments
and excerpts; and the settings. The archiver and the fallback reads against a
real PostgreSQL and the fake login node are in `test_run_archive.py`.
"""

import hashlib
import io
import os
import tempfile
import unittest
from typing import IO, Any, ClassVar, cast
from unittest import mock
from uuid import uuid4

from nest import _logging, archive
from nest.archive import (
    EXCERPT_BYTES,
    MAX_STREAM_BYTES,
    ArchiveError,
    ArchiveReader,
    LocalArchiveStore,
    RunArchiver,
    check_key,
    make_excerpt,
)
from nest.backends.slurm import LogWindow, SlurmBackend
from nest.config import ConfigError, load_controller_config
from nest.controller import build_archive
from nest.db.archive import (
    ArchivedObject,
    ArchivedStream,
    ArchiveIndex,
    ArchiveJob,
    LeaseLost,
    LogExcerpt,
)
from nest.db.connection import DatabaseError
from nest.outcome import WORKER_PROTOCOL


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LocalStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.store = LocalArchiveStore(self.root)

    def put(self, key: str, data: bytes, **kw):
        return self.store.put(
            key, io.BytesIO(data), size=kw.get("size", len(data)), sha256=kw.get("sha", sha(data))
        )

    def test_write_verify_and_read(self):
        data = b"line 1\nline 2\n"
        info = self.put("runs/p/e/1/logs/output/0", data)
        self.assertEqual((info.size, info.sha256), (len(data), sha(data)))
        head = self.store.head("runs/p/e/1/logs/output/0")
        assert head is not None
        self.assertEqual((head.size, head.sha256), (len(data), sha(data)))
        self.assertEqual(self.store.get_range("runs/p/e/1/logs/output/0", 5, 3), b"1\nl")
        self.assertEqual(self.store.get_range("runs/p/e/1/logs/output/0", 100, 3), b"")
        self.assertIsNone(self.store.head("runs/p/e/1/logs/output/9"))
        self.put("runs/p/e/1/result/output.pkl", b"pickle")
        self.assertEqual(
            self.store.list_prefix("runs/p/e/1"),
            ["runs/p/e/1/logs/output/0", "runs/p/e/1/result/output.pkl"],
        )
        mode = os.stat(os.path.join(self.root, "runs/p/e/1/logs/output/0")).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def racing(self):
        """`_head_at` that first answers no object, as when two writers both saw none."""
        original, calls = self.store._head_at, []

        def head_at(directory, name):
            calls.append(name)
            return None if len(calls) == 1 else original(directory, name)

        return mock.patch.object(self.store, "_head_at", side_effect=head_at)

    def test_a_racing_writer_never_replaces_another_object(self):
        key = "runs/p/e/1/logs/output/0"
        self.put(key, b"first")
        # Both writers saw no object: the second links, finds the first, and refuses.
        with self.racing(), self.assertRaises(ArchiveError):
            self.put(key, b"other")
        self.assertEqual(self.store.get_range(key, 0, 100), b"first")
        with self.racing():
            self.assertEqual(self.put(key, b"first").size, 5)  # Same bytes: idempotent.
        self.assertEqual(os.listdir(os.path.dirname(os.path.join(self.root, key))), ["0"])

    def test_no_more_than_the_declared_size_is_written(self):
        class Endless(io.RawIOBase):
            read_bytes = 0

            def readable(self):
                return True

            def read(self, n=-1):
                n = 1024 * 1024 if n is None or n < 0 else n
                self.read_bytes += n
                return b"x" * n

        source = Endless()
        with self.assertRaises(ArchiveError):
            self.store.put("a/b", cast(IO[bytes], source), size=10, sha256=sha(b"x" * 10))
        self.assertLessEqual(source.read_bytes, 11)
        self.assertEqual(os.listdir(os.path.join(self.root, "a")), [])

    def test_only_regular_files_are_objects(self):
        os.makedirs(os.path.join(self.root, "a"))
        os.mkfifo(os.path.join(self.root, "a", "fifo"))
        for read in (
            lambda: self.store.get_range("a/fifo", 0, 1),
            lambda: self.store.head("a/fifo"),
            lambda: self.put("a/fifo", b"x"),
        ):
            with self.assertRaises(ArchiveError):
                read()
        self.assertEqual(self.store.list_prefix("a"), [])

    def test_a_directory_swapped_for_a_link_is_refused(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        self.put("runs/p/x", b"data")
        os.rename(os.path.join(self.root, "runs", "p"), os.path.join(self.root, "runs", "old"))
        os.symlink(outside, os.path.join(self.root, "runs", "p"))
        for call in (
            lambda: self.put("runs/p/y", b"data"),
            lambda: self.store.get_range("runs/p/x", 0, 4),
            lambda: self.store.list_prefix("runs/p"),
        ):
            with self.assertRaises(ArchiveError):
                call()
        self.assertEqual(os.listdir(outside), [])
        self.assertEqual(self.store.list_prefix("runs"), ["runs/old/x"])  # Links not walked.

    def test_bytes_that_do_not_match_are_refused_and_leave_nothing(self):
        with self.assertRaises(ArchiveError):
            self.put("a/b", b"actual", sha=sha(b"declared"))
        with self.assertRaises(ArchiveError):
            self.put("a/b", b"actual", size=99)
        self.assertIsNone(self.store.head("a/b"))
        self.assertEqual(os.listdir(os.path.join(self.root, "a")), [])

    def test_an_object_is_never_changed(self):
        self.put("a/b", b"first")
        self.put("a/b", b"first")  # The same bytes again: nothing changes.
        with self.assertRaises(ArchiveError):
            self.put("a/b", b"second")
        self.assertEqual(self.store.get_range("a/b", 0, 100), b"first")

    def test_keys_are_plain_relative_paths(self):
        for key in (
            "",
            "/abs",
            "a/../b",
            "a//b",
            ".hidden",
            "a/.tmp-x",
            "a b",
            "a/b/",
            "é",
            "x" * 1025,
        ):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    check_key(key)
                with self.assertRaises(ValueError):
                    self.put(key, b"x")
        self.assertEqual(check_key("runs/1-2/a_b.c/0"), "runs/1-2/a_b.c/0")

    def test_a_symbolic_link_is_never_followed(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        os.symlink(outside, os.path.join(self.root, "runs"))
        with self.assertRaises(ArchiveError):
            self.put("runs/p/x", b"data")
        self.assertEqual(os.listdir(outside), [])
        with open(os.path.join(outside, "f"), "wb") as f:
            f.write(b"secret")
        with self.assertRaises(ArchiveError):
            self.store.get_range("runs/f", 0, 6)
        # A link as the object itself is not opened either.
        os.makedirs(os.path.join(self.root, "b"))
        os.symlink(os.path.join(outside, "f"), os.path.join(self.root, "b", "f"))
        with self.assertRaises(ArchiveError):
            self.store.get_range("b/f", 0, 6)

    def test_the_root_must_be_an_existing_absolute_directory(self):
        for root in ("relative", os.path.join(self.root, "missing")):
            with self.subTest(root=root), self.assertRaises(ValueError):
                LocalArchiveStore(root)


class ExcerptTests(unittest.TestCase):
    def test_a_file_within_the_cap_is_kept_whole(self):
        data = b"a\n" * (EXCERPT_BYTES // 2 - 20) + b"no newline at the end"
        self.assertLessEqual(len(data), EXCERPT_BYTES)
        excerpt = make_excerpt(len(data), data)
        self.assertEqual(excerpt.head, data.decode())
        self.assertEqual(
            (excerpt.tail, excerpt.tail_offset, excerpt.size), ("", len(data), len(data))
        )

    def test_nul_bytes_are_replaced_because_postgresql_text_cannot_hold_them(self):
        short = make_excerpt(5, b"a\x00b\n\x00")
        self.assertEqual(short.head, "a\ufffdb\n\ufffd")
        data = b"\x00\n" * EXCERPT_BYTES
        long = make_excerpt(len(data), data[: EXCERPT_BYTES // 2], data[-EXCERPT_BYTES // 2 :])
        self.assertNotIn("\x00", long.head + long.tail)

    def test_a_longer_file_keeps_whole_lines_of_its_head_and_tail_within_64_kib(self):
        lines = [f"line {n:06d}\n".encode() for n in range(30000)]
        data = b"".join(lines)
        half = EXCERPT_BYTES // 2
        tail_offset = len(data) - half
        excerpt = make_excerpt(len(data), data[:half], data[tail_offset:], tail_offset)
        self.assertTrue(excerpt.head.startswith("line 000000\n"))
        self.assertTrue(excerpt.head.endswith("\n"))
        self.assertTrue(excerpt.tail.startswith("line "))
        self.assertTrue(excerpt.tail.endswith("line 029999\n"))
        self.assertLessEqual(len(excerpt.head.encode()) + len(excerpt.tail.encode()), EXCERPT_BYTES)
        # The tail's offset is where its first whole line starts in the file.
        self.assertEqual(data[excerpt.tail_offset :].decode(), excerpt.tail)

    def test_the_cap_holds_after_replacement_and_masking(self):
        # Each invalid byte decodes to U+FFFD, three bytes of UTF-8.
        data = b"\xff" * EXCERPT_BYTES
        whole = make_excerpt(len(data), data)
        self.assertLessEqual(len(whole.head.encode()), EXCERPT_BYTES)
        longer = b"\xff" * (4 * EXCERPT_BYTES)
        half = EXCERPT_BYTES // 2
        split = make_excerpt(len(longer), longer[:half], longer[-half:], len(longer) - half)
        self.assertLessEqual(len(split.head.encode()) + len(split.tail.encode()), EXCERPT_BYTES)

    def test_secrets_are_masked_when_written(self):
        secret = f"s3cr3t-{uuid4().hex}"
        _logging.register_secret(secret)
        self.addCleanup(_logging._secrets.discard, secret)
        data = f"token={secret}\n".encode() + b"\xff\n"
        excerpt = make_excerpt(len(data), data)
        self.assertNotIn(secret, excerpt.head)
        self.assertEqual(excerpt.head, "token=***\n\ufffd\n")


class ArchivedFilesTests(unittest.TestCase):
    def test_input_pkl_is_never_read_for_the_archive(self):
        self.assertEqual(SlurmBackend.ARCHIVED_FILES, ("output.pkl", "source.tar.gz"))
        backend = mock.Mock(ARCHIVED_FILES=SlurmBackend.ARCHIVED_FILES)
        for name in ("input.pkl", "../input.pkl", "user.out"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                SlurmBackend.read_artifact_window(backend, "e" * 32, 1, name)
        backend._read_window.assert_not_called()


class _Cluster:
    """A file read in bounded windows, as the backend reads one over SSH."""

    def __init__(self, data: bytes | None, identity: str | None = "1:2@t0@t0"):
        self.data = data
        self.identity = identity
        self.reads: list[tuple[int, int]] = []

    def read(self, offset: int, limit: int) -> LogWindow | None:
        self.reads.append((offset, limit))
        if self.data is None:
            return None
        return LogWindow(
            self.data[offset : offset + limit],
            offset,
            len(self.data),
            identity=self.identity,
            age=None if self.identity is None else 60,
        )


def archiver(cap: int = 4 * EXCERPT_BYTES) -> RunArchiver:
    backend = mock.Mock()
    backend.MAX_LOG_BYTES = 64 * 1024
    return RunArchiver(
        mock.Mock(), mock.Mock(), backend, uuid4(), interval=1, batch=1, max_stream_bytes=cap
    )


class CaptureTests(unittest.TestCase):
    def test_a_file_within_the_cap_is_read_whole_in_bounded_windows(self):
        data = os.urandom(200 * 1024)
        cluster = _Cluster(data)
        captured = archiver(cap=1024 * 1024)._capture(cluster.read, 1024 * 1024)
        assert captured is not None
        self.assertEqual(
            (captured.size, captured.gap, captured.whole_sha256), (len(data), None, sha(data))
        )
        self.assertEqual(len(captured.parts), 1)
        self.assertEqual(captured.parts[0].file.read(), data)
        self.assertTrue(all(limit <= 64 * 1024 for _, limit in cluster.reads))

    def test_a_longer_file_keeps_its_first_and_last_halves(self):
        cap = 4 * EXCERPT_BYTES
        data = os.urandom(3 * cap + 17)
        captured = archiver(cap)._capture(_Cluster(data).read, cap)
        assert captured is not None
        self.assertEqual(captured.gap, (cap // 2, len(data) - cap // 2))
        self.assertIsNone(captured.whole_sha256)
        head, tail = captured.parts
        self.assertEqual((head.offset, head.file.read()), (0, data[: cap // 2]))
        self.assertEqual((tail.offset, tail.file.read()), (len(data) - cap // 2, data[-cap // 2 :]))
        self.assertEqual(
            (head.sha256(), tail.sha256()), (sha(data[: cap // 2]), sha(data[-cap // 2 :]))
        )

    def test_kept_ranges_are_stored_as_bounded_segments(self):
        cap = 4 * EXCERPT_BYTES
        data = os.urandom(3 * cap + 17)
        with mock.patch.object(archive, "SEGMENT_BYTES", 40 * 1024):
            captured = archiver(cap)._capture(_Cluster(data).read, cap)
        assert captured is not None
        self.assertEqual(captured.gap, (cap // 2, len(data) - cap // 2))
        self.assertTrue(all(p.size <= 40 * 1024 for p in captured.parts))
        rebuilt = {p.offset: p.file.read() for p in captured.parts}
        self.assertEqual(
            sorted(rebuilt),
            [*range(0, cap // 2, 40960), *range(len(data) - cap // 2, len(data), 40960)],
        )
        self.assertEqual(
            b"".join(v for k, v in sorted(rebuilt.items()) if k < cap), data[: cap // 2]
        )
        self.assertEqual(
            b"".join(v for k, v in sorted(rebuilt.items()) if k >= cap), data[-cap // 2 :]
        )
        for part in captured.parts:
            part.file.seek(0)
        # The excerpt's tail spans the trailing segments, however short the last.
        tail, start = archive._tail(captured.parts, EXCERPT_BYTES // 2)
        self.assertEqual(
            (tail, start), (data[-EXCERPT_BYTES // 2 :], len(data) - EXCERPT_BYTES // 2)
        )

    def test_a_missing_file_and_an_empty_one_differ(self):
        self.assertIsNone(archiver()._capture(_Cluster(None).read, 4 * EXCERPT_BYTES))
        empty = archiver()._capture(_Cluster(b"").read, 4 * EXCERPT_BYTES)
        assert empty is not None
        self.assertEqual((empty.size, empty.parts[0].size, empty.whole_sha256), (0, 0, sha(b"")))

    def test_a_file_that_changes_while_read_is_refused(self):
        cluster = _Cluster(os.urandom(200 * 1024))
        original = cluster.read

        def growing(offset, limit):
            window = original(offset, limit)
            assert cluster.data is not None
            cluster.data += b"more"
            return window

        with self.assertRaises(ArchiveError):
            archiver(1024 * 1024)._capture(growing, 1024 * 1024)

    def rewritten_after(self, reads: int) -> _Cluster:
        """A file rewritten in place at the same size after `reads` reads."""
        cluster = _Cluster(os.urandom(200 * 1024))
        original = cluster.read

        def read(offset, limit):
            window = original(offset, limit)
            if len(cluster.reads) == reads:
                cluster.data, cluster.identity = os.urandom(200 * 1024), "1:2@t1@t1"
            return window

        cluster.read = read
        return cluster

    def test_a_same_size_rewrite_while_read_is_refused(self):
        cluster = self.rewritten_after(1)  # Between the first and second window.
        with self.assertRaises(ArchiveError):
            archiver(1024 * 1024)._capture(cluster.read, 1024 * 1024)

    def test_a_rewrite_during_the_last_window_is_refused(self):
        windows = -(-200 * 1024 // (64 * 1024))  # The closing read comes after these.
        cluster = self.rewritten_after(windows)
        with self.assertRaises(ArchiveError):
            archiver(1024 * 1024)._capture(cluster.read, 1024 * 1024)
        self.assertEqual(len(cluster.reads), windows + 1)

    def test_a_file_the_login_node_cannot_identify_is_refused(self):
        with self.assertRaises(ArchiveError):
            archiver()._capture(_Cluster(b"data", identity=None).read, 4 * EXCERPT_BYTES)

    def test_the_identity_holds_nanoseconds_so_a_same_second_rewrite_shows(self):
        import shutil
        import subprocess

        def make_ns_dir() -> str:
            for base in (None, "/dev/shm"):
                if base is not None and not os.path.isdir(base):
                    continue
                candidate = tempfile.mkdtemp(dir=base)
                self.addCleanup(shutil.rmtree, candidate, ignore_errors=True)
                probe = os.path.join(candidate, "probe")
                with open(probe, "wb") as f:
                    f.write(b"x")
                sec = os.stat(probe).st_mtime_ns // 1_000_000_000
                os.utime(probe, ns=(sec * 1_000_000_000, sec * 1_000_000_000 + 123_456_789))
                if os.stat(probe).st_mtime_ns % 1_000_000_000 != 0:
                    os.unlink(probe)
                    return candidate
            raise unittest.SkipTest("no filesystem with sub-second mtime granularity available")

        root = make_ns_dir()
        path = os.path.join(root, "worker-1.out")
        with open(path, "wb") as f:
            f.write(b"first line\n")
        before_ns = os.stat(path).st_mtime_ns
        backend = object.__new__(SlurmBackend)
        backend._ssh_bounded = lambda command, limit: subprocess.run(
            ["sh", "-c", command], capture_output=True, check=False
        ).stdout[:limit]
        before = backend._read_window(root, "worker-1.out", offset=0, limit=100, job_id=None)
        with open(path, "r+b") as f:  # Same inode, same size, within the second.
            f.write(b"FIRST")
        if os.stat(path).st_mtime_ns == before_ns:
            sec = before_ns // 1_000_000_000
            sub = (before_ns % 1_000_000_000 + 100_000_000) % 1_000_000_000
            new_ns = sec * 1_000_000_000 + sub
            os.utime(path, ns=(new_ns, new_ns))
        after = backend._read_window(root, "worker-1.out", offset=0, limit=100, job_id=None)
        assert before is not None and after is not None
        self.assertEqual((before.size, after.size), (11, 11))
        self.assertIsNotNone(before.identity)
        self.assertNotEqual(before.identity, after.identity)


class _Index:
    def __init__(self, stream=None, excerpt=None, result=None):
        self._stream, self._excerpt, self._result = stream, excerpt, result

    def stream(self, *args):
        return self._stream

    def excerpt(self, *args):
        return self._excerpt

    def result(self, *args):
        return self._result


class ReaderTests(unittest.TestCase):
    def reader(self, index: _Index) -> ArchiveReader:
        return ArchiveReader(cast(ArchiveIndex, index), self.store)

    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        self.store = LocalArchiveStore(root)

    def segment(self, key, data, offset):
        self.store.put(key, io.BytesIO(data), size=len(data), sha256=sha(data))
        return ArchivedObject(key, len(data), sha(data), offset)

    def test_windows_of_a_truncated_stream_never_span_its_gap(self):
        data = bytes(range(256)) * 40  # 10240 bytes; 1000 to 9000 not archived.
        head = self.segment("s/0", data[:1000], 0)
        tail = self.segment("s/9000", data[9000:], 9000)
        reader = self.reader(
            _Index(
                ArchivedStream("complete_truncated", None, len(data), (1000, 9000), (head, tail))
            )
        )

        def window(offset, limit):
            found = reader.log_window(1, "output", None, offset=offset, limit=limit)
            assert found is not None
            return found

        last = window(None, 100)
        self.assertEqual(
            (last.data, last.offset, last.size), (data[-100:], len(data) - 100, len(data))
        )
        self.assertEqual(window(None, 5000).data, data[9000:])  # Not past the gap.
        self.assertEqual((window(10, 20).data, window(10, 20).offset), (data[10:30], 10))
        self.assertEqual(window(990, 100).data, data[990:1000])  # Ends at the gap.
        inside = window(5000, 10)
        self.assertEqual((inside.data, inside.offset), (data[9000:9010], 9000))
        past = window(len(data) + 5, 10)
        self.assertEqual((past.data, past.offset), (b"", len(data) + 5))

    def test_an_incomplete_or_unknown_stream_is_not_read(self):
        for stream in (None, ArchivedStream("incomplete", "file_missing", None, None)):
            with self.subTest(stream=stream):
                reader = self.reader(_Index(stream))
                self.assertIsNone(reader.log_window(1, "worker", None, offset=None, limit=10))

    def test_excerpt_windows(self):
        excerpt = LogExcerpt(size=1000, head="first\n", tail="last line\n", tail_offset=990)
        reader = self.reader(_Index(excerpt=excerpt))
        end = reader.excerpt_window(1, "output", None, offset=None, limit=100)
        assert end is not None
        self.assertEqual((end.data, end.offset, end.next_offset), (b"last line\n", 990, 1000))
        start = reader.excerpt_window(1, "output", None, offset=0, limit=100)
        assert start is not None
        self.assertEqual((start.data, start.offset), (b"first\n", 0))
        past = reader.excerpt_window(1, "output", None, offset=1000, limit=9)
        assert past is not None
        self.assertEqual(past.data, b"")
        self.assertIsNone(
            self.reader(_Index()).excerpt_window(1, "output", None, offset=None, limit=9)
        )

    def test_a_tampered_log_segment_is_not_served(self):
        data = b"0123456789" * 10
        segment = self.segment("s/0", data, 0)
        reader = self.reader(_Index(ArchivedStream("complete", None, len(data), None, (segment,))))
        window = reader.log_window(1, "output", None, offset=0, limit=10)
        assert window is not None
        self.assertEqual(window.data, data[:10])
        path = os.path.join(self.store.root, "s/0")
        os.chmod(path, 0o600)
        with open(path, "r+b") as f:  # Same length, other bytes.
            f.seek(50)
            f.write(b"X")
        with self.assertRaises(ArchiveError):
            reader.log_window(1, "output", None, offset=0, limit=10)

    def follow(self, excerpt: LogExcerpt) -> list[LogWindow]:
        """Follows `next_offset` from 0, as `nest logs --follow` does, until the end."""
        reader, windows, offset = self.reader(_Index(excerpt=excerpt)), [], 0
        while True:
            window = reader.excerpt_window(1, "output", None, offset=offset, limit=64 * 1024)
            assert window is not None
            windows.append(window)
            self.assertGreater(window.next_offset, offset)  # Always progresses.
            offset = window.next_offset
            if offset >= window.size:
                return windows
            self.assertLess(len(windows), 3)

    def test_following_a_long_excerpt_reads_head_then_tail_and_stops(self):
        data = b"".join(f"line {n:06d}\n".encode() for n in range(20000))
        half = EXCERPT_BYTES // 2
        excerpt = make_excerpt(len(data), data[:half], data[-half:], len(data) - half)
        head, tail = self.follow(excerpt)
        self.assertEqual((head.data, head.offset), (excerpt.head.encode(), 0))
        self.assertEqual((head.next_offset, tail.offset), (excerpt.tail_offset,) * 2)
        self.assertEqual((tail.data, tail.next_offset), (excerpt.tail.encode(), len(data)))
        reader = self.reader(_Index(excerpt=excerpt))
        middle = reader.excerpt_window(1, "output", None, offset=len(data) // 2, limit=100)
        assert middle is not None
        self.assertEqual(middle.offset, excerpt.tail_offset)  # The unkept middle reads the tail.

    def test_following_a_masked_whole_file_excerpt_stops(self):
        secret = f"s3cr3t-{uuid4().hex}"
        _logging.register_secret(secret)
        self.addCleanup(_logging._secrets.discard, secret)
        data = f"hello {secret}\nbye\n".encode()
        [window] = self.follow(make_excerpt(len(data), data))
        self.assertEqual((window.data, window.next_offset), (b"hello ***\nbye\n", len(data)))

    def test_a_result_is_checked_against_its_record(self):
        good = self.segment("r/output.pkl", b"pickled", 0)
        self.assertEqual(self.reader(_Index(result=good)).result(1), b"pickled")
        forged = ArchivedObject("r/output.pkl", 7, sha(b"another"))
        with self.assertRaises(ArchiveError):
            self.reader(_Index(result=forged)).result(1)
        self.assertIsNone(self.reader(_Index()).result(1))


class BatchTests(unittest.TestCase):
    def test_a_database_error_on_one_attempt_is_retried_and_the_batch_goes_on(self):
        jobs = [
            ArchiveJob(
                n, "e" * 32, 1, uuid4(), uuid4(), n, "succeeded", None, 7, None, None, None, 0
            )
            for n in (1, 2)
        ]
        index = mock.Mock()
        index.claim.return_value = jobs
        index.retry.return_value = "pending"
        index.backlog.return_value = (0, 0)
        runner = RunArchiver(index, mock.Mock(), mock.Mock(), uuid4(), interval=1, batch=2)
        with mock.patch.object(
            runner, "archive_attempt", side_effect=[DatabaseError("Cannot ... in host/db"), None]
        ) as attempt:
            self.assertEqual(runner.archive(), 2)
        self.assertEqual(attempt.call_count, 2)
        index.retry.assert_called_once()
        self.assertEqual(index.retry.call_args.args, (1, None, "DatabaseError"))  # No DB name.
        index.archived.assert_called_once_with(2, None)

    def test_a_lost_lease_writes_nothing_more_and_a_refusal_is_not_retried(self):
        jobs = [
            ArchiveJob(
                n, "e" * 32, 1, uuid4(), uuid4(), n, "succeeded", None, 7, None, None, None, 0
            )
            for n in (1, 2)
        ]
        index = mock.Mock()
        index.claim.return_value = jobs
        index.backlog.return_value = (0, 0)
        runner = RunArchiver(index, mock.Mock(), mock.Mock(), uuid4(), interval=1, batch=2)
        failures = [LeaseLost("claimed again"), archive.ProvenanceRefused("provenance_mismatch")]
        with mock.patch.object(runner, "archive_attempt", side_effect=failures):
            self.assertEqual(runner.archive(), 2)
        index.retry.assert_not_called()
        index.archived.assert_not_called()
        index.refuse.assert_called_once_with(2, None, "provenance_mismatch")


class AttemptLogPathTests(unittest.TestCase):
    def job(self, protocol=WORKER_PROTOCOL, **flags) -> ArchiveJob:
        return ArchiveJob(
            1,
            "e" * 32,
            3,
            uuid4(),
            uuid4(),
            9,
            "succeeded",
            None,
            protocol,
            None,
            5,
            "a" * 64,
            0,
            **flags,
        )

    def test_only_a_log_in_the_attempts_own_directory_is_its_own(self):
        legacy = self.job()
        self.assertIsNone(legacy.worker_log_owner)
        self.assertIsNone(legacy.build_log_owner)
        own = self.job(worker_log_in_attempt=True, build_log_in_attempt=True)
        self.assertEqual(own.worker_log_owner, ("e" * 32, 3))
        self.assertEqual(own.build_log_owner, ("e" * 32, 3))
        # A legacy worker's attempt shares its execution's directory.
        self.assertEqual(self.job(1, worker_log_in_attempt=True).worker_log_owner, ("e" * 32, None))

    def backend(self) -> SlurmBackend:
        backend = object.__new__(SlurmBackend)
        backend.config = mock.Mock(worker_workdir="/nest", work_root="/nest/jobs")
        return backend

    def test_the_path_comes_from_validated_ids_only(self):
        backend = self.backend()
        self.assertEqual(
            backend.log_path(7, in_attempt=("e" * 32, 3)),
            ("/nest/jobs", f"{'e' * 32}/attempts/3/worker-7.out"),
        )
        self.assertEqual(
            backend.log_path(7, job="environment", in_attempt=("e" * 32, 3)),
            ("/nest/jobs", f"{'e' * 32}/attempts/3/env-7.out"),
        )
        self.assertEqual(backend.log_path(7, in_attempt=None), ("/nest", "worker-7.out"))
        for bad in (("../x", 1), ("e" * 32, 0), ("e" * 32, "1")):
            with self.assertRaises(ValueError):
                backend.log_path(7, in_attempt=cast(Any, bad))
        for job_id in (0, "7", True):
            with self.assertRaises(ValueError):
                backend.log_path(cast(Any, job_id), in_attempt=None)

    def test_a_legacy_log_is_refused_unread_whether_or_not_it_exists(self):
        for data in (b"someone else's log\n", None):
            with self.subTest(exists=data is not None):
                index = mock.Mock()
                runner = RunArchiver(
                    index,
                    mock.Mock(),
                    mock.Mock(MAX_LOG_BYTES=1024 * 1024),
                    uuid4(),
                    interval=1,
                    batch=1,
                )
                cluster = _Cluster(data)
                refused: list[str] = []
                found = runner._archive_stream(
                    self.job(),
                    "worker",
                    None,
                    "k",
                    cluster.read,
                    provenance=False,
                    refused=refused,
                )
                self.assertFalse(found)
                self.assertEqual(cluster.reads, [])  # Never read at all.
                self.assertEqual(refused, ["worker"])
                index.record_excerpt.assert_not_called()
                index.record_object.assert_not_called()
                self.assertEqual(
                    index.record_stream.call_args.kwargs["reason"], "provenance_mismatch"
                )


class SettingsTests(unittest.TestCase):
    BASE: ClassVar[dict[str, str]] = {
        "NEST_EXECUTOR": "slurm",
        "NEST_SLURM_HOST": "login",
        "NEST_SLURM_ACCOUNT": "acct",
        "NEST_SLURM_WORKDIR": "/w",
        "NEST_SLURM_SSH_USER": "op",
        "NEST_DATABASE_URL": "postgresql://nest@db.example.internal:5432/nest",
        "NEST_CONTROLLER_BIND": "127.0.0.1:50051",
    }

    def problems(self, settings) -> str:
        with self.assertRaises(ConfigError) as caught:
            load_controller_config(settings)
        return str(caught.exception)

    def test_the_archive_is_off_by_default(self):
        config = load_controller_config(self.BASE)
        self.assertEqual((config.archive_backend, config.archive_local_dir), ("none", None))
        self.assertEqual(config.summary()["archive_backend"], "none")
        # Nothing is built: no archiver, and the admission keeps reading the cluster only.
        admission = mock.Mock(archive=None)
        self.assertIsNone(build_archive(config, mock.Mock(), admission))
        self.assertIsNone(admission.archive)

    def test_the_local_backend(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, directory)
        config = load_controller_config(
            {
                **self.BASE,
                "NEST_ARCHIVE_BACKEND": "local",
                "NEST_ARCHIVE_LOCAL_DIR": directory,
                "NEST_ARCHIVE_ALLOW_UNSAFE": "1",
                "NEST_ARCHIVE_INTERVAL": "5",
                "NEST_ARCHIVE_BATCH": "7",
            }
        )
        self.assertEqual(
            (
                config.archive_backend,
                config.archive_local_dir,
                config.archive_interval,
                config.archive_batch,
            ),
            ("local", directory, 5.0, 7),
        )
        admission = mock.Mock(archive=None)
        archiver = build_archive(config, mock.Mock(), admission)
        assert archiver is not None
        self.assertIsInstance(admission.archive, ArchiveReader)
        # The stream cap is the maintainer's 256 MiB, not a setting.
        self.assertEqual((archiver.batch, archiver.max_stream_bytes), (7, MAX_STREAM_BYTES))
        self.assertEqual(MAX_STREAM_BYTES, 256 * 1024 * 1024)

    def test_an_archive_is_refused_without_the_unsafe_override(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, directory)
        local = {**self.BASE, "NEST_ARCHIVE_BACKEND": "local", "NEST_ARCHIVE_LOCAL_DIR": directory}
        # `local` always needs the override; only `s3` is lifted (test_archive_s3.py).
        problems = self.problems(local)
        self.assertIn("not a durable deployment archive", problems)
        self.assertIn("NEST_ARCHIVE_ALLOW_UNSAFE=1", problems)
        allowed = load_controller_config({**local, "NEST_ARCHIVE_ALLOW_UNSAFE": "1"})
        self.assertEqual(allowed.archive_backend, "local")
        # Off needs nothing.
        self.assertEqual(load_controller_config(self.BASE).archive_backend, "none")

    def test_invalid_settings_are_refused(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, directory)
        local = {
            **self.BASE,
            "NEST_ARCHIVE_BACKEND": "local",
            "NEST_ARCHIVE_LOCAL_DIR": directory,
            "NEST_ARCHIVE_ALLOW_UNSAFE": "1",
        }
        for settings, message in (
            ({**self.BASE, "NEST_ARCHIVE_BACKEND": "gcs"}, "NEST_ARCHIVE_BACKEND must be one of"),
            ({**self.BASE, "NEST_ARCHIVE_BACKEND": "s3"}, "needs NEST_ARCHIVE_S3_BUCKET"),
            ({**self.BASE, "NEST_ARCHIVE_BACKEND": "local"}, "needs NEST_ARCHIVE_LOCAL_DIR"),
            ({**local, "NEST_ARCHIVE_LOCAL_DIR": "relative"}, "existing absolute directory"),
            (
                {**self.BASE, "NEST_ARCHIVE_LOCAL_DIR": directory},
                "needs NEST_ARCHIVE_BACKEND=local",
            ),
            (
                {**local, "NEST_EXECUTION_REGISTRY": "legacy"},
                "needs NEST_EXECUTION_REGISTRY=required",
            ),
            ({**local, "NEST_ARCHIVE_BATCH": "501"}, "NEST_ARCHIVE_BATCH"),
            ({**local, "NEST_ARCHIVE_INTERVAL": "0"}, "NEST_ARCHIVE_INTERVAL"),
            ({**local, "NEST_ARCHIVE_ALLOW_UNSAFE": "maybe"}, "NEST_ARCHIVE_ALLOW_UNSAFE"),
        ):
            with self.subTest(message=message):
                self.assertIn(message, self.problems(settings))


if __name__ == "__main__":
    unittest.main()
