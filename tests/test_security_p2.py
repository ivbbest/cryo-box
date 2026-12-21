"""P2 hardening: metadata whitelist, INDEX read-back, large-object proof and TOCTOU."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from cryo_box import doctor
from cryo_box import run as run_module
from cryo_box.archive import find_seven_zip
from cryo_box.cli import app
from cryo_box.logs import log_event
from cryo_box.manifest import hash_file, write_private, write_sidecar
from cryo_box.paths import Paths
from cryo_box.registry import Defaults, LocalTarget, Project, Registry, WebdavTarget
from cryo_box.run import TreeChangedDuringArchive, run_project
from cryo_box.scan import scan_project, write_scan
from cryo_box.state import StateStore
from cryo_box.transport import TargetStore

runner = CliRunner()
SEVEN_ZIP = find_seven_zip() if (shutil.which("7zz") or shutil.which("7z")) else None


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _registry(config: Path, target: Path) -> None:
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "targets": {"disk": {"type": "local", "path": str(target), "enabled": "always"}},
                "projects": {
                    "demo": {
                        "path": str(target / "source"),
                        "include": ["src/**"],
                        "targets": ["disk"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def test_status_remote_sanitizes_untrusted_fields(tmp_path: Path) -> None:
    target = tmp_path / "disk"
    project_dir = target / "demo"
    project_dir.mkdir(parents=True)
    planted = {
        "project": "demo",
        "snapshot": 'x"], "body": "pwn\n\ngh issue create --title pwn',
        "verified_at": "not-a-date",
        "checked_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "targets": ["disk", "evil"],
        "bytes": 12,
        "sha256": "a" * 64,
        "bundle": "repo_abcdef1.bundle.7z",
        "evil": "gh issue create --title pwn",
    }
    (project_dir / "LATEST.json").write_text(json.dumps(planted), encoding="utf-8")
    config = tmp_path / "registry.yaml"
    _registry(config, target)

    text = runner.invoke(app, ["status", "--remote", "--config", str(config)])
    machine = runner.invoke(app, ["status", "--remote", "--config", str(config), "--json"])

    assert text.exit_code == 0
    assert "gh issue create" not in text.output
    assert "pwn" not in text.output
    assert "snapshot=-" in text.output
    assert machine.exit_code == 0
    payload = json.loads(machine.output)
    row = payload["projects"]["demo"][0]
    assert "evil" not in row
    assert "snapshot" not in row
    assert row["targets"] == ["disk"]
    assert row["bundle"] == "repo_abcdef1.bundle.7z"


def _local_store(tmp_path: Path) -> TargetStore:
    disk = tmp_path / "disk"
    (disk / "demo").mkdir(parents=True)
    return TargetStore("disk", LocalTarget(type="local", path=str(disk), enabled="always"), "demo")


def test_index_readback_mismatch_is_yellow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _local_store(tmp_path)
    real_read = store.read_text

    def losing_read(name: str) -> str | None:
        if name == "INDEX.jsonl":
            # The backend silently drops the appended block.
            return ""
        return real_read(name)

    monkeypatch.setattr(store, "read_text", losing_read)
    result = store.publish_metadata(
        snapshot="demo_20261106T120000Z_gabcdef1",
        verified_at="2026-11-06T12:00:00Z",
        sha256="0" * 64,
        bytes_arch=1,
        latest={"snapshot": "demo_20261106T120000Z_gabcdef1"},
        restore="# restore\n",
    )

    assert result.status == "fail"
    assert result.detail == "index read-back mismatch"


def test_touch_latest_does_not_overwrite_foreign_snapshot(tmp_path: Path) -> None:
    store = _local_store(tmp_path)
    latest = {
        "project": "demo",
        "snapshot": "demo_20261106T120000Z_gabcdef1",
        "verified_at": "2026-11-06T12:00:00Z",
    }
    path = tmp_path / "disk" / "demo" / "LATEST.json"
    path.write_text(json.dumps(latest), encoding="utf-8")

    touched = store.touch_latest(
        "2026-11-06T13:00:00Z",
        expected_snapshot="demo_20261106T130000Z_g1234567",
    )

    assert touched is False
    assert json.loads(path.read_text(encoding="utf-8")) == latest


def _webdav_store() -> TargetStore:
    target = WebdavTarget(
        type="webdav",
        url="https://example.invalid/",
        user="user@example.invalid",
        password_env="TEST_PASSWORD",
        root="/My-AI-Projects",
    )
    return TargetStore(
        "mail",
        target,
        "demo",
        environ={"TEST_PASSWORD": "not-a-real-secret"},
        rclone="/bin/true",
    )


def _fake_rclone(
    calls: list[list[str]],
    sidecar: str,
    *,
    check_rc: int = 0,
):  # type: ignore[no-untyped-def]
    def fake(rclone, args, *, env, timeout=1200.0):  # type: ignore[no-untyped-def]
        calls.append(list(args))
        if args[0] == "check":
            return subprocess.CompletedProcess(args, check_rc, "", "mismatch")
        if args[0] == "lsjson":
            return subprocess.CompletedProcess(args, 0, json.dumps({"Size": 10}), "")
        if args[0] == "cat":
            return subprocess.CompletedProcess(args, 0, sidecar, "")
        return subprocess.CompletedProcess(args, 0, "", "")

    return fake


@pytest.mark.parametrize(("threshold", "expected"), [(5, True), (0, False)])
def test_large_objects_are_proved_with_download_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    threshold: int,
    expected: bool,
) -> None:
    source = tmp_path / "object.7z"
    source.write_bytes(b"0123456789")
    sidecar = f"{hash_file(source).sha256}  object.7z\n"
    (tmp_path / "object.7z.sha256").write_text(sidecar, encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr("cryo_box.transport._run_rclone", _fake_rclone(calls, sidecar))
    store = _webdav_store()

    result = store.publish_files({str(source): hash_file(source)}, verify_download_bytes=threshold)

    assert result.status == "ok", result.detail
    checked = [args for args in calls if args[0] == "check"]
    assert bool(checked) is expected
    if expected:
        assert "--download" in checked[0]


def test_large_object_download_check_failure_is_red(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "object.7z"
    source.write_bytes(b"0123456789")
    sidecar = f"{hash_file(source).sha256}  object.7z\n"
    (tmp_path / "object.7z.sha256").write_text(sidecar, encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "cryo_box.transport._run_rclone",
        _fake_rclone(calls, sidecar, check_rc=1),
    )

    result = _webdav_store().publish_files(
        {str(source): hash_file(source)}, verify_download_bytes=5
    )

    assert result.status == "fail"
    assert "byte check failed" in result.detail
    assert "mismatch" in result.detail


@pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")
def test_run_aborts_when_tree_changes_during_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_bytes(b"print('hi')\n")
    disk = tmp_path / "disk"
    disk.mkdir()
    paths = Paths(tmp_path / "cache")
    original = run_module.create_archive

    def racing(**kwargs: object):  # type: ignore[no-untyped-def]
        result = original(**kwargs)  # type: ignore[arg-type]
        (root / "src" / "late.py").write_bytes(b"appeared during archive")
        return result

    monkeypatch.setattr(run_module, "create_archive", racing)

    with pytest.raises(TreeChangedDuringArchive):
        run_project(
            "demo",
            Project(path=str(root), include=["src/**"], targets=["disk"]),
            Defaults(),
            paths,
            passphrase="test-passphrase-not-real",
            targets={"disk": LocalTarget(type="local", path=str(disk), enabled="always")},
            clock=FixedClock(datetime(2026, 11, 6, 12, 0, 0, tzinfo=UTC)),
            seven_zip=SEVEN_ZIP,
        )

    assert not (disk / "demo" / "LATEST.json").exists()
    assert (paths.outbox_dir("demo") / "scan.json").is_file()


def test_private_files_are_created_with_owner_only_mode(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    (project_root / "src").mkdir(parents=True)
    (project_root / "src" / "main.py").write_bytes(b"x")
    project = Project(path=str(project_root), include=["src/**"], targets=["disk"])
    scan = scan_project("demo", project, Defaults())
    scan_path = tmp_path / "scan.json"
    state = StateStore(tmp_path / "state")

    previous = os.umask(0o022)
    try:
        archive = tmp_path / "demo.7z"
        archive.write_bytes(b"x")
        sidecar = write_sidecar(archive)
        manifest = tmp_path / "manifest.json"
        write_private(manifest, "{}\n")
        journal = log_event(tmp_path / "logs", "demo", "run")
        write_scan(scan, scan_path)
        state.record_run(project="demo", status="ok", created_at="2026-11-06T12:00:00Z")
    finally:
        os.umask(previous)

    last_run = tmp_path / "state" / "last_run.json"
    for path in (sidecar, manifest, journal, scan_path, last_run):
        mode = path.stat().st_mode & 0o777
        assert mode & 0o077 == 0, f"{path}: {mode:04o}"


def test_status_remote_prints_target_path(tmp_path: Path) -> None:
    target = tmp_path / "disk"
    project_dir = target / "demo"
    project_dir.mkdir(parents=True)
    latest = {
        "project": "demo",
        "snapshot": "demo_20261106T120000Z_gabcdef1",
        "verified_at": "2026-11-06T12:00:00Z",
        "targets": ["disk"],
    }
    (project_dir / "LATEST.json").write_text(json.dumps(latest), encoding="utf-8")
    config = tmp_path / "registry.yaml"
    _registry(config, target)

    text = runner.invoke(app, ["status", "--remote", "--config", str(config)])
    machine = runner.invoke(app, ["status", "--remote", "--config", str(config), "--json"])

    assert text.exit_code == 0
    assert f"path={project_dir}" in text.output
    row = json.loads(machine.output)["projects"]["demo"][0]
    assert row["path"] == str(project_dir)


def _disk_registry(disk: Path) -> Registry:
    return Registry.model_validate(
        {
            "version": 1,
            "targets": {"disk": {"type": "local", "path": str(disk), "enabled": "always"}},
            "projects": {"demo": {"path": str(disk), "include": ["**"], "targets": ["disk"]}},
        }
    )


def test_doctor_flags_non_removable_disk_target(tmp_path: Path) -> None:
    disk = tmp_path / "disk"
    disk.mkdir()
    mounts = tmp_path / "mounts"
    mounts.write_text("/ / ext4 rw 0 0\n", encoding="utf-8")

    check = doctor._disk_target_check(
        _disk_registry(disk),
        mounts_path=mounts,
        statvfs_fn=lambda path: SimpleNamespace(f_blocks=1000, f_frsize=4096),
    )

    assert check.status == "warn"
    assert "not removable" in check.detail
    assert "backup_disk.sh" in check.detail
