"""Tests for git bundle creation and verification."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cryo_box import gitsnapshot
from cryo_box.gitsnapshot import GitError, create_bundle, git_head, git_is_dirty, is_git_repo


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.invalid")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def test_create_bundle_and_clone(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    head = _git(repo, "rev-parse", "HEAD")

    bundle = create_bundle(repo, tmp_path / "outbox")

    assert bundle is not None
    assert bundle.verified is True
    assert bundle.head == head
    assert bundle.short_head == head[:7]
    assert bundle.path.name == f"repo_{head[:7]}.bundle"
    assert bundle.dirty is False

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", str(bundle.path), str(clone)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert _git(clone, "rev-parse", "HEAD") == head
    assert (clone / "src" / "main.py").is_file()


def test_dirty_flag(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    (repo / "untracked.txt").write_text("dirty\n", encoding="utf-8")

    assert git_is_dirty(repo) is True
    bundle = create_bundle(repo, tmp_path / "outbox")

    assert bundle is not None
    assert bundle.dirty is True


def test_broken_fsmonitor_does_not_hide_dirty_tree(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    _git(repo, "config", "core.fsmonitor", str(tmp_path / "missing-hook"))
    (repo / "src" / "main.py").write_text("print('changed')\n", encoding="utf-8")

    assert git_is_dirty(repo) is True


def test_incremental_bundle_chains_from_base_head(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    base = _git(repo, "rev-parse", "HEAD")
    first = create_bundle(repo, tmp_path / "first")
    assert first is not None
    assert first.base_head is None

    (repo / "src" / "main.py").write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "second")
    head = _git(repo, "rev-parse", "HEAD")
    second = create_bundle(repo, tmp_path / "second", base_head=base)

    assert second is not None
    assert second.head == head
    assert second.base_head == base
    assert f"-{base}".encode() in second.path.read_bytes()[:4096]

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", str(first.path), str(clone)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "-C", str(clone), "fetch", str(second.path), "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(clone, "reset", "--hard", "FETCH_HEAD")
    assert _git(clone, "rev-parse", "HEAD") == head


def test_non_ancestor_base_falls_back_to_full_bundle(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    main_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "side.txt").write_text("side\n", encoding="utf-8")
    _git(repo, "add", "side.txt")
    _git(repo, "commit", "-q", "-m", "side")
    side_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-")

    bundle = create_bundle(repo, tmp_path / "fallback", base_head=side_head)

    assert bundle is not None
    assert bundle.head == main_head
    assert bundle.base_head is None
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", str(bundle.path), str(clone)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert _git(clone, "rev-parse", "HEAD") == main_head


def test_bundle_creation_uses_a_long_timeout(tmp_path: Path, monkeypatch) -> None:
    repo = _make_repo(tmp_path / "repo")
    seen: dict[tuple[str, ...], float] = {}
    real = gitsnapshot._run

    def spy(repo_path, args, *, git=None, timeout=120.0):  # type: ignore[no-untyped-def]
        seen[tuple(args[:2])] = timeout
        return real(repo_path, args, git=git, timeout=timeout)

    monkeypatch.setattr(gitsnapshot, "_run", spy)
    create_bundle(repo, tmp_path / "outbox")

    assert seen[("bundle", "create")] >= 3600


def test_timeout_message_names_the_limit(monkeypatch) -> None:
    def boom(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=3600, stderr="hint")

    monkeypatch.setattr(gitsnapshot.subprocess, "run", boom)

    with pytest.raises(GitError, match="timed out after 3600s: hint"):
        gitsnapshot._run(Path("."), ["bundle", "create"], timeout=3600)


def test_git_status_failure_is_not_reported_as_clean(tmp_path: Path, monkeypatch) -> None:
    repo = _make_repo(tmp_path / "repo")

    def broken(repo_path, args, *, git=None, timeout=120.0):  # type: ignore[no-untyped-def]
        return subprocess.CompletedProcess(args=args, returncode=128, stdout="", stderr="fatal")

    monkeypatch.setattr(gitsnapshot, "_run", broken)

    with pytest.raises(GitError, match="git status failed"):
        git_is_dirty(repo)
    assert git_is_dirty(repo, missing_ok=True) is False


def test_non_git_directory_is_skipped(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    assert is_git_repo(plain) is False
    assert git_head(plain) is None
    assert create_bundle(plain, tmp_path / "outbox") is None


def test_empty_git_repository_is_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    _git(repo, "init", "-q")

    assert is_git_repo(repo) is True
    assert git_head(repo) is None
    assert create_bundle(repo, tmp_path / "outbox") is None
