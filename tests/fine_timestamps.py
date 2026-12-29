"""A directory whose file times have more than whole seconds, for tests that need them."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


def _fits(directory: Path, executable: bool) -> bool:
    if executable and os.statvfs(directory).f_flag & getattr(os, "ST_NOEXEC", 0):
        return False
    probe = directory / "probe"
    probe.touch()
    try:
        os.utime(probe, ns=(1_500_000_000, 1_500_000_000))
        return probe.stat().st_mtime_ns == 1_500_000_000
    finally:
        probe.unlink()


@contextmanager
def fine_directory(preferred: Path | None = None, *, executable: bool = False) -> Generator[Path]:
    """`preferred`, or a temporary directory elsewhere where that has whole seconds only.

    An ext4 with 128-byte inodes has no room for the rest, and Kata Containers makes the
    disks of Evergreen's runners like that. `/dev/shm` comes before `/tmp`, which is slow
    there. `executable`: programs in it must run, which `/dev/shm` often forbids."""
    if preferred is not None and _fits(preferred, executable):
        yield preferred
        return
    for base in (None, "/dev/shm", "/tmp"):
        if base is not None and not os.path.isdir(base):
            continue
        directory = Path(tempfile.mkdtemp(dir=base))
        try:
            if _fits(directory, executable):
                yield directory
                return
        finally:
            shutil.rmtree(directory, ignore_errors=True)
    raise RuntimeError("no directory with file times below a second; set TMPDIR to one")
