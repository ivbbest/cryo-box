"""Delivery semantics: a target added later must still receive a snapshot."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cryo_box.archive import find_seven_zip
from cryo_box.paths import Paths
from cryo_box.registry import Defaults, LocalTarget, Project
from cryo_box.run import run_project

SEVEN_ZIP = find_seven_zip() if shutil.which("7zz") or shutil.which("7z") else None
pytestmark = pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")
PASSWORD = "test-passphrase-not-real"
MOMENT = datetime(2026, 11, 3, 12, 0, 0, tzinfo=UTC)


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _project(root: Path, targets: list[str]) -> Project:
    return Project(path=str(root), include=["src/**"], targets=targets)


def _touch(root: Path) -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")


def _disk(path: Path) -> LocalTarget:
    return LocalTarget(type="local", path=str(path), enabled="always")


def test_new_target_receives_snapshot_without_tree_change(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root)
    first_disk = tmp_path / "disk-one"
    second_disk = tmp_path / "disk-two"
    first_disk.mkdir()
    second_disk.mkdir()
    paths = Paths(tmp_path / "cache")

    first = run_project(
        "demo",
        _project(root, ["one"]),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets={"one": _disk(first_disk)},
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert first.status == "green"

    second = run_project(
        "demo",
        _project(root, ["one", "two"]),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets={"one": _disk(first_disk), "two": _disk(second_disk)},
        clock=FixedClock(MOMENT + timedelta(minutes=1)),
        seven_zip=SEVEN_ZIP,
    )

    assert second.status == "green", second.targets
    assert second.snapshot and second.snapshot != first.snapshot
    assert (second_disk / "demo" / "LATEST.json").is_file()
    assert (second_disk / "demo" / f"{second.snapshot}.7z").is_file()


def test_subset_delivery_keeps_outbox_for_remaining_targets(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root)
    good = tmp_path / "good"
    late = tmp_path / "late"
    good.mkdir()
    late.mkdir()
    paths = Paths(tmp_path / "cache")
    targets = {"good": _disk(good), "late": _disk(late)}

    first = run_project(
        "demo",
        _project(root, ["good", "late"]),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        selected_targets=("good",),
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert first.status == "green"
    outbox = paths.outbox_dir("demo")
    assert (outbox / "manifest.json").is_file()
    assert not (late / "demo").exists()

    second = run_project(
        "demo",
        _project(root, ["good", "late"]),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT + timedelta(minutes=1)),
        seven_zip=SEVEN_ZIP,
    )

    assert second.status == "green"
    assert second.message == "outbox resent"
    assert (late / "demo" / "LATEST.json").is_file()
    assert not outbox.exists()


def test_unchanged_run_refreshes_checked_at_but_not_verified_at(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root)
    disk = tmp_path / "disk"
    disk.mkdir()
    paths = Paths(tmp_path / "cache")
    targets = {"disk": _disk(disk)}

    first = run_project(
        "demo",
        _project(root, ["disk"]),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert first.status == "green"
    latest_path = disk / "demo" / "LATEST.json"
    first_latest = json.loads(latest_path.read_text(encoding="utf-8"))

    second = run_project(
        "demo",
        _project(root, ["disk"]),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT + timedelta(hours=1)),
        seven_zip=SEVEN_ZIP,
    )
    assert second.status == "unchanged"
    second_latest = json.loads(latest_path.read_text(encoding="utf-8"))

    assert second_latest["verified_at"] == first_latest["verified_at"]
    assert second_latest["checked_at"] == "2026-11-03T13:00:00Z"
