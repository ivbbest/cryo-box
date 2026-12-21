"""Per-project file locks using flock."""

from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from cryo_box.paths import Paths


class ProjectBusyError(Exception):
    """Another process already holds the project lock."""


@contextmanager
def project_lock(
    project: str,
    paths: Paths,
    *,
    blocking: bool = False,
) -> Iterator[Path]:
    """Hold an exclusive lock for one project.

    Non-blocking by default: a second run is a no-op rather than a queue.
    """
    paths.ensure()
    lock_path = paths.locks_dir() / f"{project}.lock"
    handle = lock_path.open("a+", encoding="utf-8")
    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    try:
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError as exc:
            raise ProjectBusyError(f"project is already running: {project}") from exc
        yield lock_path
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
