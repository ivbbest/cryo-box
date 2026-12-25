"""Restore: target fallback and corrupt-sidecar handling."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cryo_box.archive import find_seven_zip
from cryo_box.paths import Paths
from cryo_box.registry import Defaults, LocalTarget, Project
from cryo_box.restore import RestoreError, restore_project
from cryo_box.run import run_project

SEVEN_ZIP = find_seven_zip() if shutil.which("7zz") or shutil.which("7z") else None
GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")
PASSWORD = "test-passphrase-not-real"
MOMENT = datetime(2026, 11, 3, 12, 0, 0, tzinfo=UTC)


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_git_project(root: Path) -> str:
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    assert GIT is not None
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Restore Test")
    _git(root, "config", "user.email", "restore@example.invalid")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "first")
    return _git(root, "rev-parse", "HEAD")


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_restore_follows_incremental_bundle_chain(tmp_path: Path) -> None:
    root = tmp_path / "project"
    fork_point = _init_git_project(root)
    branch = _git(root, "symbolic-ref", "--short", "HEAD")
    (root / "src" / "main.py").write_text("print(2)\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base snapshot")
    base_head = _git(root, "rev-parse", "HEAD")
    disk = tmp_path / "disk"
    disk.mkdir()
    project = Project(path=str(root), include=["src/**", ".git"], targets=["disk"])
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}

    first = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert first.status == "green"

    # A later merge of a side branch that forked before the base snapshot
    # makes the incremental range need two prerequisites. The recorded
    # bundle_base must still pick the single base snapshot chain.
    _git(root, "switch", "-q", "-c", "side", fork_point)
    (root / "src" / "side.py").write_text("SIDE = 1\n", encoding="utf-8")
    _git(root, "add", "src/side.py")
    _git(root, "commit", "-q", "-m", "side")
    _git(root, "switch", "-q", branch)
    _git(root, "merge", "-q", "--no-ff", "side", "-m", "merge side")
    head2 = _git(root, "rev-parse", "HEAD")
    second = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT.replace(minute=1)),
        seven_zip=SEVEN_ZIP,
    )
    assert second.status == "green"
    latest = json.loads((disk / "demo" / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["bundle"] == f"repo_{head2[:7]}.bundle.7z"
    assert latest["bundle_base"] == base_head
    assert (disk / "demo" / f"repo_{base_head[:7]}.bundle.7z").is_file()
    index_lines = (disk / "demo" / "INDEX.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(index_lines[-1])["bundle_base"] == base_head

    restored = restore_project(
        "demo",
        project,
        targets,
        destination=tmp_path / "restore",
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert restored.snapshot == second.snapshot
    assert restored.bundle == "cloned"
    assert _git(tmp_path / "restore" / "repo", "rev-parse", "HEAD") == head2
    assert (tmp_path / "restore" / "repo" / "src" / "main.py").read_text(
        encoding="utf-8"
    ) == "print(2)\n"
    assert (tmp_path / "restore" / "repo" / "src" / "side.py").is_file()


@pytest.mark.skipif(GIT is None, reason="git is not installed")
def test_restore_incremental_chain_uses_each_snapshot_passphrase(tmp_path: Path) -> None:
    root = tmp_path / "project"
    head1 = _init_git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()
    project = Project(path=str(root), include=["src/**", ".git"], targets=["disk"])
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}
    old_password = "old-passphrase-not-real"

    first = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=old_password,
        targets=targets,
        environ={"ARCHIVE_PASSPHRASE_VERSION": "1"},
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert first.status == "green"
    (root / "src" / "main.py").write_text("print(2)\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "second")
    head2 = _git(root, "rev-parse", "HEAD")
    second = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        environ={"ARCHIVE_PASSPHRASE_VERSION": "2"},
        clock=FixedClock(MOMENT.replace(minute=1)),
        seven_zip=SEVEN_ZIP,
    )
    assert second.status == "green"
    assert head1 != head2
    latest = json.loads((disk / "demo" / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["pass_v"] == 2
    assert latest["bundle_base"] == head1

    restored = restore_project(
        "demo",
        project,
        targets,
        destination=tmp_path / "restore",
        environ={
            "ARCHIVE_PASSPHRASE_VERSION": "2",
            "ARCHIVE_PASSPHRASE": PASSWORD,
            "ARCHIVE_PASSPHRASE_V1": old_password,
        },
        seven_zip=SEVEN_ZIP,
    )

    assert restored.bundle == "cloned"
    assert _git(tmp_path / "restore" / "repo", "rev-parse", "HEAD") == head2


def test_restore_falls_back_to_the_next_target(tmp_path: Path) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    first = tmp_path / "mail"
    second = tmp_path / "s3"
    first.mkdir()
    second.mkdir()
    project = Project(path=str(root), include=["src/**"], targets=["mail", "s3"])
    targets = {
        "mail": LocalTarget(type="local", path=str(first), enabled="always"),
        "s3": LocalTarget(type="local", path=str(second), enabled="always"),
    }
    result = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert result.status == "green"

    snapshot = result.snapshot
    assert snapshot is not None
    (first / "demo" / f"{snapshot}.7z").unlink()
    (first / "demo" / f"{snapshot}.7z.sha256").unlink()

    restored = restore_project(
        "demo",
        project,
        targets,
        destination=tmp_path / "restore",
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert restored.target == "s3"
    assert (tmp_path / "restore" / "tree" / "src" / "main.py").is_file()


def test_check_cmd_does_not_inherit_provider_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("S3_RW_KEY", "must-not-leak")
    monkeypatch.setenv("ARCHIVE_PASSPHRASE", "must-not-leak-either")
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    disk = tmp_path / "disk"
    disk.mkdir()
    project = Project(
        path=str(root),
        include=["src/**"],
        targets=["disk"],
        check_cmd='test -z "$S3_RW_KEY" -a -z "$ARCHIVE_PASSPHRASE"',
    )
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}
    result = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert result.status == "green"

    restored = restore_project(
        "demo",
        project,
        targets,
        destination=tmp_path / "restore",
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
        check=True,
    )

    assert restored.check == "ok"


def test_restore_selects_passphrase_by_manifest_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ARCHIVE_PASSPHRASE_VERSION", raising=False)
    monkeypatch.delenv("ARCHIVE_PASSPHRASE", raising=False)
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    disk = tmp_path / "disk"
    disk.mkdir()
    project = Project(path=str(root), include=["src/**"], targets=["disk"])
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}
    result = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert result.status == "green"
    latest = json.loads((disk / "demo" / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["pass_v"] == 1

    rotated = {
        "ARCHIVE_PASSPHRASE": "new-passphrase-not-real",
        "ARCHIVE_PASSPHRASE_VERSION": "2",
        "ARCHIVE_PASSPHRASE_V1": PASSWORD,
    }
    restored = restore_project(
        "demo",
        project,
        targets,
        destination=tmp_path / "restore",
        environ=rotated,
        seven_zip=SEVEN_ZIP,
    )

    assert restored.snapshot == result.snapshot
    assert (tmp_path / "restore" / "tree" / "src" / "main.py").is_file()


def test_empty_sidecar_fails_with_restore_error(tmp_path: Path) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    disk = tmp_path / "disk"
    disk.mkdir()
    project = Project(path=str(root), include=["src/**"], targets=["disk"])
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}
    result = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    snapshot = result.snapshot
    assert snapshot is not None
    (disk / "demo" / f"{snapshot}.7z.sha256").write_text("", encoding="utf-8")

    with pytest.raises(RestoreError, match="sha256 mismatch"):
        restore_project(
            "demo",
            project,
            targets,
            destination=tmp_path / "restore",
            passphrase=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_latest_without_sha256_anchor_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    disk = tmp_path / "disk"
    disk.mkdir()
    project = Project(path=str(root), include=["src/**"], targets=["disk"])
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}
    result = run_project(
        "demo",
        project,
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    snapshot = result.snapshot
    assert snapshot is not None

    latest_path = disk / "demo" / "LATEST.json"
    latest = json.loads(latest_path.read_text(encoding="utf-8"))
    latest.pop("sha256", None)
    latest_path.write_text(json.dumps(latest), encoding="utf-8")

    with pytest.raises(RestoreError, match="no sha256 anchor"):
        restore_project(
            "demo",
            project,
            targets,
            destination=tmp_path / "restore",
            passphrase=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_older_snapshot_is_anchored_by_index(tmp_path: Path) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    disk = tmp_path / "disk"
    disk.mkdir()
    project = Project(path=str(root), include=["src/**"], targets=["disk"])
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}
    paths = Paths(tmp_path / "cache")

    first = run_project(
        "demo",
        project,
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    (root / "src" / "main.py").write_text("print(2)\n", encoding="utf-8")
    second = run_project(
        "demo",
        project,
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(datetime(2026, 11, 3, 13, 0, 0, tzinfo=UTC)),
        seven_zip=SEVEN_ZIP,
    )
    assert first.snapshot and second.snapshot and first.snapshot != second.snapshot

    # The newest snapshot's sha256 must not be compared with an older archive;
    # INDEX.jsonl is the anchor for the explicitly requested one.
    restored = restore_project(
        "demo",
        project,
        targets,
        destination=tmp_path / "restore-old",
        snapshot=first.snapshot,
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert restored.snapshot == first.snapshot
    assert (tmp_path / "restore-old" / "tree" / "src" / "main.py").is_file()
