"""Regression tests for the 2026-11-02 review fixes."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cryo_box.archive import ArchiveError, find_seven_zip
from cryo_box.paths import Paths
from cryo_box.queue import QueueError, QueueStore
from cryo_box.registry import (
    Defaults,
    LocalTarget,
    Project,
    RegistryParseError,
    load_registry,
)
from cryo_box.restore import restore_project
from cryo_box.retention import (
    IndexEntry,
    parse_index,
    parse_index_all,
    prune_target,
)
from cryo_box.run import run_project
from cryo_box.scan import ScanError, scan_project
from cryo_box.transport import TargetStore

SEVEN_ZIP = find_seven_zip() if (shutil.which("7zz") or shutil.which("7z")) else None
pytestmark = pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")
PASSWORD = "test-passphrase-not-real"
MOMENT = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _touch(root: Path, relative: str, payload: bytes = b"x") -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def _project(root: Path, include: list[str] | None = None) -> Project:
    return Project(path=str(root), include=include or ["src/**"], targets=["disk"])


def _disk(path: Path, enabled: str = "always") -> dict[str, LocalTarget]:
    return {"disk": LocalTarget(type="local", path=str(path), enabled=enabled)}


def test_red_run_does_not_freeze_the_project(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"data\n")
    paths = Paths(tmp_path / "cache")
    targets = _disk(tmp_path / "disk")
    (tmp_path / "disk").mkdir()

    with pytest.raises(ArchiveError):
        run_project(
            "demo",
            _project(root, include=["empty/**"]),
            Defaults(),
            paths,
            passphrase=PASSWORD,
            targets=targets,
            clock=FixedClock(MOMENT),
            seven_zip=SEVEN_ZIP,
        )

    second = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT + timedelta(minutes=1)),
        seven_zip=SEVEN_ZIP,
    )

    assert second.status == "green"
    assert second.snapshot is not None
    assert (tmp_path / "disk" / "demo" / f"{second.snapshot}.7z").is_file()


def test_skip_keeps_outbox_and_resends_when_disk_appears(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"data\n")
    paths = Paths(tmp_path / "cache")
    disk = tmp_path / "disk"

    first = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=_disk(disk, enabled="auto"),
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )

    assert first.status == "skip"
    outbox = paths.outbox_dir("demo")
    assert (outbox / "manifest.json").is_file()
    assert list(outbox.glob("*.7z"))

    disk.mkdir()
    second = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=_disk(disk, enabled="auto"),
        clock=FixedClock(MOMENT + timedelta(minutes=1)),
        seven_zip=SEVEN_ZIP,
    )

    assert second.status == "green"
    assert second.message == "outbox resent"
    assert second.snapshot == first.snapshot
    assert not outbox.exists()
    assert len(list((disk / "demo").glob("*.7z"))) == 1


def _git_project(root: Path) -> None:
    _touch(root, "src/main.py", b"print('hi')\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True
    )
    subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)


def test_git_bundle_is_published_and_listed_in_latest(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root = tmp_path / "project"
    _git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()

    result = run_project(
        "demo",
        _project(root, include=["src/**", ".git"]),
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=_disk(disk),
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )

    assert result.status == "green"
    target_dir = disk / "demo"
    bundles = list(target_dir.glob("repo_*.bundle.7z"))
    assert len(bundles) == 1
    assert not list(target_dir.glob("repo_*.bundle"))
    latest = json.loads((target_dir / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["bundle"] == bundles[0].name
    assert bundles[0].name in latest["files"]


def _entry(snapshot: str, moment: datetime, payload: bytes = b"data") -> IndexEntry:
    import hashlib

    return IndexEntry(
        snapshot=snapshot,
        verified_at=moment,
        sha256=hashlib.sha256(payload).hexdigest(),
        bytes=len(payload),
        target="disk",
    )


def _snapshot(index: int) -> str:
    from cryo_box.clock import compact_utc

    return f"demo_{compact_utc(MOMENT - timedelta(days=index))}_gabcdef1"


def test_trash_is_reversible_by_run_age_not_file_mtime(tmp_path: Path) -> None:
    disk = tmp_path / "disk"
    store = TargetStore("disk", LocalTarget(type="local", path=str(disk), enabled="always"), "demo")
    root = disk / "demo"
    root.mkdir(parents=True)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        payload = f"data-{index}".encode()
        (root / f"{snapshot}.7z").write_bytes(payload)
        (root / f"{snapshot}.7z.sha256").write_text(
            f"{hashlib.sha256(payload).hexdigest()}  {snapshot}.7z\n",
            encoding="utf-8",
        )
        entries.append(_entry(snapshot, MOMENT - timedelta(days=index), payload))
    (root / "INDEX.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "snapshot": item.snapshot,
                    "target": "disk",
                    "status": "ok",
                    "verified_at": item.verified_at.isoformat().replace("+00:00", "Z"),
                    "sha256": item.sha256,
                    "bytes": item.bytes,
                    "deleted": False,
                }
            )
            for item in entries
        )
        + "\n",
        encoding="utf-8",
    )
    old = (MOMENT - timedelta(days=40)).timestamp()
    for archive in root.glob("*.7z"):
        os.utime(archive, (old, old))

    from cryo_box.registry import Retention

    result = prune_target(
        store,
        project="demo",
        policy=Retention(daily=1, weekly=1, monthly=1),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
        clock=FixedClock(MOMENT),
    )

    assert result.status == "ok"
    assert result.run_id is not None
    assert result.delete
    for snapshot in result.delete:
        assert (root / "_trash" / result.run_id / f"{snapshot}.7z").is_file()
    index_payload = (root / "INDEX.jsonl").read_text()
    tombstones = [entry for entry in parse_index_all(index_payload) if entry.deleted]
    assert {entry.snapshot for entry in tombstones} >= set(result.delete)
    live = parse_index(index_payload)
    assert not any(entry.snapshot in result.delete for entry in live)

    later = FixedClock(MOMENT + timedelta(days=8))
    removed = store.purge_trash(7, clock=later)
    assert removed >= 1
    assert not (root / "_trash" / result.run_id).exists()


def test_external_symlink_aborts_and_internal_symlink_is_visible(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    link = root / "src" / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not supported")

    with pytest.raises(ScanError, match="escapes project root"):
        scan_project("demo", _project(root), Defaults())

    link.unlink()
    link.symlink_to(root / "src" / "main.py")
    result = scan_project("demo", _project(root), Defaults())
    assert "src/link.txt" in result.skipped_symlinks


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read chmod 000 directories")
def test_unreadable_directory_aborts_instead_of_silent_skip(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/private/hidden.txt")
    private = root / "src" / "private"
    private.chmod(0)
    try:
        with pytest.raises(ScanError, match="cannot read directory"):
            scan_project("demo", _project(root, include=["**"]), Defaults())
    finally:
        private.chmod(0o755)


def test_stale_worker_cannot_overwrite_a_new_lease(tmp_path: Path) -> None:
    queue = QueueStore(tmp_path / "state")
    queue.enqueue("demo", clock=FixedClock(MOMENT))
    first = queue.claim("worker-a", clock=FixedClock(MOMENT))
    assert first is not None
    queue.expire_leases(ttl_minutes=30, clock=FixedClock(MOMENT + timedelta(minutes=31)))
    second = queue.claim("worker-b", clock=FixedClock(MOMENT + timedelta(minutes=32)))
    assert second is not None
    with pytest.raises(QueueError, match="stale worker"):
        queue.finish(int(first["id"]), status="ok", worker="worker-a")


def test_timeout_exception_does_not_leak_passphrase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cryo_box.archive as archive_module

    def boom(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(["7zz", "a", "-pSUPERSECRET"], 1)

    monkeypatch.setattr(archive_module.subprocess, "run", boom)
    _touch(tmp_path / "project", "src/main.py")

    with pytest.raises(ArchiveError) as excinfo:
        archive_module.create_archive(
            project_root=tmp_path / "project",
            files=[archive_module.ScannedFile("src/main.py", 1, 0)],
            destination=tmp_path / "out",
            snapshot="demo_20261102T190000Z_gabcdef1",
            password="SUPERSECRET",
            seven_zip="7zz",
        )

    assert "SUPERSECRET" not in str(excinfo.value)


def test_registry_rejects_retention_for_unknown_target(tmp_path: Path) -> None:
    config = tmp_path / "registry.yaml"
    config.write_text(
        """
version: 1
defaults:
  retention:
    ghost: {daily: 1, weekly: 1, monthly: 1}
targets:
  disk: {type: local, path: /tmp/disk}
projects:
  demo: {path: /tmp/demo, include: ["**"], targets: [disk]}
""",
        encoding="utf-8",
    )
    with pytest.raises(RegistryParseError, match="ghost"):
        load_registry(config)


def test_partial_skip_keeps_outbox_until_all_targets_deliver(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"data\n")
    paths = Paths(tmp_path / "cache")
    good = tmp_path / "good"
    good.mkdir()
    late = tmp_path / "late"
    targets = {
        "good": LocalTarget(type="local", path=str(good), enabled="always"),
        "late": LocalTarget(type="local", path=str(late), enabled="auto"),
    }

    first = run_project(
        "demo",
        Project(path=str(root), include=["src/**"], targets=["good", "late"]),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )

    assert first.status == "yellow"
    outbox = paths.outbox_dir("demo")
    assert (outbox / "manifest.json").is_file()
    assert not (late / "demo").exists()

    late.mkdir()
    second = run_project(
        "demo",
        Project(path=str(root), include=["src/**"], targets=["good", "late"]),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT + timedelta(minutes=1)),
        seven_zip=SEVEN_ZIP,
    )

    assert second.status == "green"
    assert not outbox.exists()
    assert (late / "demo" / "LATEST.json").is_file()


def test_unknown_selected_target_does_not_block_valid_targets(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"data\n")
    disk = tmp_path / "disk"
    disk.mkdir()

    result = run_project(
        "demo",
        _project(root),
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=_disk(disk),
        selected_targets=("ghost", "disk"),
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )

    assert result.status == "yellow"
    assert {item.target: item.status for item in result.targets} == {
        "ghost": "fail",
        "disk": "ok",
    }
    assert (disk / "demo" / "LATEST.json").is_file()


def test_restore_round_trip_and_check_cmd(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"print('restore')\n")
    disk = tmp_path / "disk"
    disk.mkdir()
    paths = Paths(tmp_path / "cache")
    project = Project(
        path=str(root),
        include=["src/**"],
        targets=["disk"],
        check_cmd="test -f src/main.py",
    )
    result = run_project(
        "demo",
        project,
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=_disk(disk),
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert result.status == "green"

    restored = restore_project(
        "demo",
        project,
        _disk(disk),
        destination=tmp_path / "restore",
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
        check=True,
    )

    assert restored.snapshot == result.snapshot
    assert (tmp_path / "restore" / "tree" / "src" / "main.py").read_text() == "print('restore')\n"
    assert restored.check == "ok"
