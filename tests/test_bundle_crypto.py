"""Encrypted git bundles: publish, restore, legacy compatibility and prune."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
import yaml
from typer.testing import CliRunner

from cryo_box import run as run_module
from cryo_box.archive import find_seven_zip
from cryo_box.cli import app
from cryo_box.paths import Paths
from cryo_box.registry import Defaults, LocalTarget, Project, Retention
from cryo_box.restore import RestoreError, restore_project
from cryo_box.retention import IndexEntry, prune_target
from cryo_box.run import RunResult, run_project
from cryo_box.secrets import DEFAULT_SECRET_PATTERNS
from cryo_box.transport import TargetStore

SEVEN_ZIP = find_seven_zip() if (shutil.which("7zz") or shutil.which("7z")) else None
GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(
    SEVEN_ZIP is None or GIT is None, reason="7z/7zz or git is not installed"
)

PASSWORD = "test-passphrase-not-real"
MOMENT = datetime(2026, 11, 6, 12, 0, 0, tzinfo=UTC)
runner = CliRunner()


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _touch(root: Path, relative: str, payload: bytes = b"x") -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def _git_project(root: Path) -> str:
    _touch(root, "src/main.py", b"print('hi')\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True
    )
    subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _project(root: Path) -> Project:
    return Project(path=str(root), include=["src/**", ".git"], targets=["disk"])


def _targets(disk: Path) -> dict[str, LocalTarget]:
    return {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}


def _defaults(encryption: Literal["encrypt", "plain"] = "encrypt") -> Defaults:
    return Defaults(
        secret_patterns=list(DEFAULT_SECRET_PATTERNS),
        bundle_encryption=encryption,
    )


def _run(
    root: Path,
    disk: Path,
    tmp_path: Path,
    *,
    encryption: Literal["encrypt", "plain"] = "encrypt",
) -> RunResult:
    return run_project(
        "demo",
        _project(root),
        _defaults(encryption),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=_targets(disk),
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_run_uploads_encrypted_bundle_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "project"
    head = _git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()

    uploaded: list[str] = []
    original = TargetStore.publish_files

    def spy(self: TargetStore, files: dict[str, object], **kwargs: object):  # type: ignore[no-untyped-def]
        uploaded.extend(Path(name).name for name in files)
        return original(self, files, **kwargs)  # type: ignore[arg-type]

    manifests: list[dict[str, object]] = []
    original_manifest = run_module.write_manifest

    def capture_manifest(manifest: dict[str, object], path: Path) -> None:
        manifests.append(manifest)
        original_manifest(manifest, path)

    monkeypatch.setattr(TargetStore, "publish_files", spy)
    monkeypatch.setattr(run_module, "write_manifest", capture_manifest)
    result = _run(root, disk, tmp_path)

    assert result.status == "green"
    extras = manifests[0]["extras"]
    assert isinstance(extras, list)
    assert extras[0]["kind"] == "git-bundle-encrypted"
    target = disk / "demo"
    latest = json.loads((target / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["bundle"] == f"repo_{head[:7]}.bundle.7z"
    assert latest["bundle"] in latest["files"]
    assert not any(name.endswith(".bundle") for name in latest["files"])
    assert (target / f"repo_{head[:7]}.bundle.7z").is_file()
    assert not (target / f"repo_{head[:7]}.bundle").exists()
    assert f"repo_{head[:7]}.bundle.7z" in uploaded
    assert f"repo_{head[:7]}.bundle.7z.sha256" in uploaded
    assert not any(name.endswith(".bundle") for name in uploaded)


def test_restore_decrypts_bundle(tmp_path: Path) -> None:
    root = tmp_path / "project"
    head = _git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()
    result = _run(root, disk, tmp_path)
    assert result.status == "green"

    restored = restore_project(
        "demo",
        _project(root),
        _targets(disk),
        destination=tmp_path / "restore",
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert restored.bundle == "cloned"
    assert (restored.dest / "tree" / "src" / "main.py").is_file()
    assert _head(restored.dest / "repo") == head


def test_restore_accepts_legacy_plain_bundle(tmp_path: Path) -> None:
    root = tmp_path / "project"
    head = _git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()
    result = _run(root, disk, tmp_path, encryption="plain")
    assert result.status == "green"
    target = disk / "demo"
    plain = target / f"repo_{head[:7]}.bundle"
    assert plain.is_file()
    assert not (target / f"repo_{head[:7]}.bundle.7z").exists()

    restored = restore_project(
        "demo",
        _project(root),
        _targets(disk),
        destination=tmp_path / "restore",
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert restored.bundle == "cloned"
    assert _head(restored.dest / "repo") == head


def test_restore_rejects_legacy_bundle_sidecar_mismatch(tmp_path: Path) -> None:
    root = tmp_path / "project"
    head = _git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()
    result = _run(root, disk, tmp_path, encryption="plain")
    assert result.status == "green"
    target = disk / "demo"
    bundle = target / f"repo_{head[:7]}.bundle"
    assert bundle.is_file()
    (target / f"{bundle.name}.sha256").write_text("0" * 64 + f"  {bundle.name}\n", encoding="utf-8")

    with pytest.raises(RestoreError, match="sha256 mismatch"):
        restore_project(
            "demo",
            _project(root),
            _targets(disk),
            destination=tmp_path / "restore",
            passphrase=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_restore_rejects_substituted_legacy_bundle(tmp_path: Path) -> None:
    root = tmp_path / "project"
    head = _git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()
    result = _run(root, disk, tmp_path, encryption="plain")
    assert result.status == "green"
    bundle = disk / "demo" / f"repo_{head[:7]}.bundle"
    bundle.write_bytes(b"substituted bundle\n")

    with pytest.raises(RestoreError, match="sha256 mismatch"):
        restore_project(
            "demo",
            _project(root),
            _targets(disk),
            destination=tmp_path / "restore",
            passphrase=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_restore_reports_missing_legacy_bundle(tmp_path: Path) -> None:
    root = tmp_path / "project"
    head = _git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()
    result = _run(root, disk, tmp_path, encryption="plain")
    assert result.status == "green"
    (disk / "demo" / f"repo_{head[:7]}.bundle").unlink()

    with pytest.raises(RestoreError, match="cannot restore from any target"):
        restore_project(
            "demo",
            _project(root),
            _targets(disk),
            destination=tmp_path / "restore",
            passphrase=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_prune_moves_encrypted_bundle_to_trash(tmp_path: Path) -> None:
    disk = tmp_path / "disk"
    root = disk / "demo"
    root.mkdir(parents=True)
    entries: list[IndexEntry] = []
    for index in range(6):
        moment = MOMENT - timedelta(days=index)
        snapshot = f"demo_{moment.strftime('%Y%m%dT%H%M%SZ')}_g000000{index}"
        head = snapshot.rsplit("_g", 1)[1]
        payload = f"data-{index}".encode()
        (root / f"{snapshot}.7z").write_bytes(payload)
        (root / f"{snapshot}.7z.sha256").write_text(
            f"{hashlib.sha256(payload).hexdigest()}  {snapshot}.7z\n", encoding="utf-8"
        )
        (root / f"repo_{head}.bundle.7z").write_bytes(b"encrypted bundle")
        (root / f"repo_{head}.bundle.7z.sha256").write_text(
            f"{hashlib.sha256(b'encrypted bundle').hexdigest()}  repo_{head}.bundle.7z\n",
            encoding="utf-8",
        )
        entries.append(
            IndexEntry(
                snapshot=snapshot,
                verified_at=moment,
                sha256=hashlib.sha256(payload).hexdigest(),
                bytes=len(payload),
                target="disk",
                files=(f"{snapshot}.7z", f"repo_{head}.bundle.7z"),
            )
        )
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
                    "files": list(item.files),
                }
            )
            for item in entries
        )
        + "\n",
        encoding="utf-8",
    )
    store = TargetStore("disk", LocalTarget(type="local", path=str(disk), enabled="always"), "demo")

    result = prune_target(
        store,
        project="demo",
        policy=Retention(daily=1, weekly=1, monthly=1),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "ok", (result.reason, result.failed)
    assert result.delete
    for snapshot in result.delete:
        head = snapshot.rsplit("_g", 1)[1]
        assert not (root / f"repo_{head}.bundle.7z").exists()
        assert (root / "_trash" / str(result.run_id) / f"repo_{head}.bundle.7z").is_file()
    for snapshot in result.keep:
        head = snapshot.rsplit("_g", 1)[1]
        assert (root / f"repo_{head}.bundle.7z").is_file()


def test_bundle_encryption_plain_warns(tmp_path: Path) -> None:
    config = tmp_path / "registry.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "defaults": {"bundle_encryption": "plain"},
                "targets": {"disk": {"type": "local", "path": str(tmp_path / "disk")}},
                "projects": {
                    "demo": {
                        "path": str(tmp_path),
                        "include": ["**"],
                        "targets": ["disk"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    warned = runner.invoke(app, ["validate", "--config", str(config)])
    strict = runner.invoke(app, ["validate", "--config", str(config), "--strict"])

    assert warned.exit_code == 0
    assert "bundle_encryption=plain" in warned.output
    assert strict.exit_code == 2
