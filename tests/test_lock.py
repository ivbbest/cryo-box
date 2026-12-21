"""Tests for locks and tree hashes."""

from __future__ import annotations

from pathlib import Path

import pytest

from cryo_box.lock import ProjectBusyError, project_lock
from cryo_box.paths import Paths
from cryo_box.scan import ScannedFile
from cryo_box.treehash import is_unchanged, tree_hash


def _file(path: str, size: int = 1, mtime: int = 100) -> ScannedFile:
    return ScannedFile(path=path, size=size, mtime_ns=mtime)


def test_tree_hash_is_order_independent() -> None:
    first = [_file("a", 1, 10), _file("b", 2, 20)]
    second = list(reversed(first))

    assert tree_hash(first) == tree_hash(second)
    assert is_unchanged(first, tree_hash(second)) is True
    assert is_unchanged(first, None) is False


def test_tree_hash_changes_with_size_or_mtime() -> None:
    base = [_file("a", 1, 10)]
    assert tree_hash(base) != tree_hash([_file("a", 2, 10)])
    assert tree_hash(base) != tree_hash([_file("a", 1, 11)])
    assert tree_hash(base) != tree_hash([_file("b", 1, 10)])


def test_lock_is_exclusive_and_released(tmp_path: Path) -> None:
    paths = Paths(tmp_path / "cache")

    with project_lock("demo", paths) as lock_path:
        assert lock_path.is_file()
        with (
            pytest.raises(ProjectBusyError, match="already running"),
            project_lock("demo", paths),
        ):
            pass

    with project_lock("demo", paths):
        pass


def test_locks_are_per_project(tmp_path: Path) -> None:
    paths = Paths(tmp_path / "cache")

    with project_lock("first", paths), project_lock("second", paths):
        pass
