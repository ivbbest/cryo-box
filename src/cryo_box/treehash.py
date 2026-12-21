"""Deterministic tree hash for change detection."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

from cryo_box.scan import ScannedFile


def tree_hash(files: Iterable[ScannedFile]) -> str:
    """Hash (path, size, mtime_ns, ctime_ns) tuples in a stable order.

    This is intentionally cheap: it never reads file contents. Including
    ctime_ns catches the case where a tool preserves mtime while the content
    changed (rsync -t, cp -a, restoring an old snapshot).
    """
    ordered = sorted(files, key=lambda item: item.path)
    digest = hashlib.sha256()
    for item in ordered:
        digest.update(f"{item.path}\0{item.size}\0{item.mtime_ns}\0{item.ctime_ns}\n".encode())
    return digest.hexdigest()


def is_unchanged(files: Iterable[ScannedFile], last_tree_hash: str | None) -> bool:
    """Return True when the current tree matches the last recorded hash."""
    return last_tree_hash is not None and tree_hash(files) == last_tree_hash
