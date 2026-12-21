"""End-to-end tests for the local run pipeline and T8 unchanged."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from cryo_box.archive import find_seven_zip
from cryo_box.cli import app
from cryo_box.paths import Paths
from cryo_box.registry import Defaults, Project
from cryo_box.run import _status, run_project
from cryo_box.secrets import SecretFoundError

SEVEN_ZIP = find_seven_zip() if (shutil.which("7zz") or shutil.which("7z")) else None
pytestmark = pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")

runner = CliRunner()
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


def _project(root: Path, include: list[str] | None = None) -> Project:
    return Project(
        path=str(root),
        include=include or ["src/**"],
        targets=["disk"],
    )


def _registry(root: Path) -> dict[str, object]:
    return {
        "version": 1,
        "defaults": {"secret_patterns": []},
        "targets": {"disk": {"type": "local", "path": str(root / "backup")}},
        "projects": {
            "demo": {
                "path": str(root),
                "include": ["src/**"],
                "targets": ["disk"],
            }
        },
    }


def test_first_run_creates_archive_without_targets_is_red(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"print('hi')\n")
    paths = Paths(tmp_path / "cache")
    moment = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)
    assert SEVEN_ZIP is not None

    first = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        clock=FixedClock(moment),
        seven_zip=SEVEN_ZIP,
    )

    # No targets: the snapshot is archived locally but nothing was delivered,
    # so the defensive status guard must not report green.
    assert first.status == "red"
    assert first.snapshot == "demo_20261102T190000Z_g0000000"
    assert len(first.archives) == 1
    assert first.archives[0].path.is_file()
    assert first.manifest_path is not None and first.manifest_path.is_file()
    outbox = paths.outbox_dir("demo")
    assert (outbox / "scan.json").is_file()
    assert (outbox / "manifest.json").is_file()
    assert len(list(outbox.glob("*.7z"))) == 1
    last = json.loads((paths.state_dir() / "last_run.json").read_text(encoding="utf-8"))
    assert last["demo"]["status"] == "red"


def test_changed_tree_creates_new_archive(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"one\n")
    paths = Paths(tmp_path / "cache")
    moment = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)
    assert SEVEN_ZIP is not None

    first = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        clock=FixedClock(moment),
        seven_zip=SEVEN_ZIP,
    )
    _touch(root, "src/main.py", b"two\n")
    second = run_project(
        "demo",
        _project(root),
        Defaults(),
        paths,
        passphrase=PASSWORD,
        clock=FixedClock(moment + timedelta(minutes=1)),
        seven_zip=SEVEN_ZIP,
    )

    # No targets: red is the expected status for "archived but not delivered".
    assert first.status == "red"
    assert second.status == "red"
    assert second.snapshot != first.snapshot
    assert len(list(paths.outbox_dir("demo").glob("*.7z"))) == 2


def test_secret_path_aborts_before_archive(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    _touch(root, ".env", b"FAKE=not-real\n")
    paths = Paths(tmp_path / "cache")
    assert SEVEN_ZIP is not None

    with pytest.raises(SecretFoundError):
        run_project(
            "demo",
            _project(root, include=["**"]),
            Defaults(),
            paths,
            passphrase=PASSWORD,
            clock=FixedClock(datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)),
            seven_zip=SEVEN_ZIP,
        )

    outbox = paths.outbox_dir("demo")
    assert not list(outbox.glob("*.7z"))
    last = json.loads((paths.state_dir() / "last_run.json").read_text(encoding="utf-8"))
    assert last["demo"]["status"] == "red"


def test_cli_run_json_and_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"hi\n")
    (root / "backup").mkdir()
    config = tmp_path / "registry.yaml"
    config.write_text(yaml.safe_dump(_registry(root)), encoding="utf-8")
    monkeypatch.setenv("ARCHIVE_PASSPHRASE", PASSWORD)
    monkeypatch.setenv("CRYO_BOX_CACHE", str(tmp_path / "cache"))

    first = runner.invoke(app, ["run", "demo", "--config", str(config), "--json"])
    assert first.exit_code == 0, first.output
    payload = json.loads(first.output)
    assert payload["status"] == "green"
    assert payload["archives"][0]["files"] == 1

    second = runner.invoke(app, ["run", "demo", "--config", str(config), "--json"])
    assert second.exit_code == 0, second.output
    assert json.loads(second.output)["status"] == "unchanged"


def test_cli_run_without_passphrase_exits_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    config = tmp_path / "registry.yaml"
    config.write_text(yaml.safe_dump(_registry(root)), encoding="utf-8")
    monkeypatch.delenv("ARCHIVE_PASSPHRASE", raising=False)
    monkeypatch.setenv("CRYO_BOX_CACHE", str(tmp_path / "cache"))

    result = runner.invoke(app, ["run", "demo", "--config", str(config)])

    assert result.exit_code == 3
    assert "ARCHIVE_PASSPHRASE" in result.output


def test_status_is_not_green_without_results() -> None:
    assert _status(()) == "red"
