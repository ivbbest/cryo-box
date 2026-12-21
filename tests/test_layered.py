"""Layered mode: archive coverage, retention metadata and explicit restore."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cryo_box.archive import ArchiveError, find_seven_zip
from cryo_box.paths import Paths
from cryo_box.registry import (
    Defaults,
    LocalTarget,
    Project,
    RegistryParseError,
    load_registry,
)
from cryo_box.restore import restore_project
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


def _project(root: Path) -> Project:
    return Project(
        path=str(root),
        include=["src/**", "notes/**"],
        targets=["disk"],
        mode="layered",
        layers={"source": ["src/**"], "state": ["notes/**"]},
    )


def _touch(root: Path, relative: str, payload: bytes) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def test_layers_must_cover_every_selected_file(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"src")
    _touch(root, "docs/readme.md", b"docs")
    disk = tmp_path / "disk"
    disk.mkdir()
    project = Project(
        path=str(root),
        include=["src/**", "docs/**"],
        targets=["disk"],
        mode="layered",
        layers={"source": ["src/**"]},
    )

    with pytest.raises(ArchiveError, match="layers do not cover"):
        run_project(
            "demo",
            project,
            Defaults(),
            Paths(tmp_path / "cache"),
            passphrase=PASSWORD,
            targets={"disk": LocalTarget(type="local", path=str(disk), enabled="always")},
            clock=FixedClock(MOMENT),
            seven_zip=SEVEN_ZIP,
        )


def test_layer_names_are_validated(tmp_path: Path) -> None:
    config = tmp_path / "registry.yaml"
    config.write_text(
        "version: 1\n"
        "targets:\n"
        "  disk: {type: local, path: /tmp/disk}\n"
        "projects:\n"
        "  demo:\n"
        "    path: /tmp/demo\n"
        '    include: ["src/**"]\n'
        "    mode: layered\n"
        "    layers: {'../escape': ['src/**']}\n"
        "    targets: [disk]\n",
        encoding="utf-8",
    )
    with pytest.raises(RegistryParseError):
        load_registry(config)


def test_explicit_restore_of_an_older_layered_snapshot(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"one")
    _touch(root, "notes/n.md", b"note")
    disk = tmp_path / "disk"
    disk.mkdir()
    paths = Paths(tmp_path / "cache")
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}

    first = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert first.status == "green"

    _touch(root, "src/main.py", b"two")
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
    assert second.snapshot != first.snapshot

    restored = restore_project(
        "demo",
        _project(root),
        targets,
        destination=tmp_path / "restore-old",
        snapshot=first.snapshot,
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert restored.snapshot == first.snapshot
    assert (tmp_path / "restore-old" / "tree" / "src" / "main.py").read_bytes() == b"one"
    assert (tmp_path / "restore-old" / "tree" / "notes" / "n.md").is_file()
