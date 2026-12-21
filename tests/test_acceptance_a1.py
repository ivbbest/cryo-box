"""Explicit acceptance tests for stage 1 refusal cases (T4/T8/T15/T21)."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cryo_box.archive import find_seven_zip
from cryo_box.paths import Paths
from cryo_box.registry import Defaults, LocalTarget, Project
from cryo_box.run import run_project
from cryo_box.secrets import SecretFoundError, check_archive_names
from cryo_box.state import StateStore

SEVEN_ZIP = find_seven_zip() if (shutil.which("7zz") or shutil.which("7z")) else None
pytestmark = pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")
PASSWORD = "test-passphrase-not-real"


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _touch(root: Path, relative: str, payload: bytes = b"x") -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def _project(root: Path) -> Project:
    return Project(path=str(root), include=["**"], targets=["disk"])


def _moment() -> datetime:
    return datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)


def test_t4_env_in_include_aborts_without_archive(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    _touch(root, ".env", b"FAKE=not-real\n")
    paths = Paths(tmp_path / "cache")
    assert SEVEN_ZIP is not None

    with pytest.raises(SecretFoundError, match=r"\.env"):
        run_project(
            "demo",
            _project(root),
            Defaults(),
            paths,
            passphrase=PASSWORD,
            clock=FixedClock(_moment()),
            seven_zip=SEVEN_ZIP,
        )

    assert not list(paths.outbox_dir("demo").glob("*.7z"))


def test_t8_repeat_run_is_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"same\n")
    paths = Paths(tmp_path / "cache")
    disk = tmp_path / "disk"
    disk.mkdir()
    targets = {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}
    assert SEVEN_ZIP is not None

    first = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(_moment()),
        seven_zip=SEVEN_ZIP,
    )
    second = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(_moment() + timedelta(minutes=1)),
        seven_zip=SEVEN_ZIP,
    )

    assert first.status == "green"
    assert second.status == "unchanged"
    assert second.archives == ()


def test_t15_secret_path_segment_aborts(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    _touch(root, "keys/id_rsa", b"not-a-real-key\n")
    paths = Paths(tmp_path / "cache")
    assert SEVEN_ZIP is not None

    with pytest.raises(SecretFoundError, match="id_rsa"):
        run_project(
            "demo",
            _project(root),
            Defaults(),
            paths,
            passphrase=PASSWORD,
            clock=FixedClock(_moment()),
            seven_zip=SEVEN_ZIP,
        )

    last = StateStore(paths.state_dir()).last_run("demo")
    assert last is not None
    assert last["status"] == "red"


def test_t21_secret_in_archive_listing_aborts() -> None:
    with pytest.raises(SecretFoundError, match=r"\.env"):
        check_archive_names(["project/src/main.py", "project/.env"], Defaults())
