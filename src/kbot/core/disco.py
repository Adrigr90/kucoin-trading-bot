"""What has been written is on the disk. By itself, for who writes and needs nothing else."""

from __future__ import annotations

import os
from pathlib import Path


def sync(path: Path) -> None:
    """Flushes a file, or the entries of a directory, to the disk. Every error of the system
    is raised (review of E3b, E3b-02): a generation is published only after all its syncs.
    The one exception is a directory on Windows, which cannot be opened to sync it; the
    archive runs on the Linux server, and Windows is only the owner's PC for tests."""
    if path.is_dir() and os.name == "nt":
        return
    # A file is opened for writing too: Windows refuses to sync a read-only descriptor.
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) if path.is_dir() else os.O_RDWR
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
