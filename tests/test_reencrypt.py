"""Re-encryption of legacy plain git bundles on the targets."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cryo_box.archive import find_seven_zip
from cryo_box.cli import app
from cryo_box.clock import compact_utc
from cryo_box.inventory import collect
from cryo_box.paths import Paths
from cryo_box.reencrypt import reencrypt
from cryo_box.registry import Defaults, LocalTarget, Project, Registry
from cryo_box.restore import restore_project
from cryo_box.run import run_project
from cryo_box.secrets import DEFAULT_SECRET_PATTERNS
from cryo_box.transport import TransportError

SEVEN_ZIP = find_seven_zip() if (shutil.which("7zz") or shutil.which("7z")) else None
GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(
    SEVEN_ZIP is None or GIT is None, reason="7z/7zz or git is not installed"
)

PASSWORD = "test-passphrase-not-real"
MOMENT = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
runner = CliRunner()


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _git_project(root: Path) -> str:
    target = root / "src" / "main.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("print('hi')\n", encoding="utf-8")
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


def _registry(root: Path, disk: Path) -> Registry:
    return Registry(
        targets={"disk": LocalTarget(type="local", path=str(disk), enabled="always")},
        projects={"demo": _project(root)},
    )


def _seed_plain_bundle(tmp_path: Path) -> tuple[Path, Path, str]:
    root = tmp_path / "project"
    head = _git_project(root)
    disk = tmp_path / "disk"
    disk.mkdir()
    project = _project(root)
    result = run_project(
        "demo",
        project,
        Defaults(
            secret_patterns=list(DEFAULT_SECRET_PATTERNS),
            bundle_encryption="plain",
        ),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets={"disk": LocalTarget(type="local", path=str(disk), enabled="always")},
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert result.status == "green"
    assert (disk / "demo" / f"repo_{head[:7]}.bundle").is_file()
    return root, disk, head


def test_reencrypt_dry_run_changes_nothing(tmp_path: Path) -> None:
    root, disk, head = _seed_plain_bundle(tmp_path)
    target = disk / "demo"
    plain = target / f"repo_{head[:7]}.bundle"

    rows, errors = reencrypt(_registry(root, disk), now=MOMENT)

    assert errors == []
    assert [row.action for row in rows] == ["would-encrypt"]
    assert plain.is_file()
    assert not (target / f"repo_{head[:7]}.bundle.7z").exists()
    assert not (target / "_trash").exists()
    latest = json.loads((target / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["bundle"] == f"repo_{head[:7]}.bundle"


def test_reencrypt_uses_read_key_dry_run_and_admin_key_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, disk, _head = _seed_plain_bundle(tmp_path)
    registry = _registry(root, disk)
    seen: list[str | None] = []

    def failing_store(*_args: object, **kwargs: object) -> object:
        purpose = kwargs.get("purpose")
        seen.append(str(purpose) if purpose is not None else None)
        raise TransportError("stop before target IO")

    monkeypatch.setattr("cryo_box.reencrypt.TargetStore", failing_store)

    _rows, dry_errors = reencrypt(registry, now=MOMENT)
    assert dry_errors
    assert seen == ["read"]

    seen.clear()
    _rows, apply_errors = reencrypt(
        registry,
        apply=True,
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
        now=MOMENT,
    )
    assert apply_errors
    assert seen == ["prune"]


def test_reencrypt_apply_uploads_verifies_and_trashes_plain(tmp_path: Path) -> None:
    root, disk, head = _seed_plain_bundle(tmp_path)
    target = disk / "demo"
    plain = target / f"repo_{head[:7]}.bundle"
    encrypted = target / f"repo_{head[:7]}.bundle.7z"

    rows, errors = reencrypt(
        _registry(root, disk),
        apply=True,
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
        now=MOMENT,
    )

    assert errors == []
    assert [row.action for row in rows] == ["encrypted"]
    assert encrypted.is_file()
    assert (target / f"{encrypted.name}.sha256").is_file()
    run_id = compact_utc(MOMENT)
    assert not plain.exists()
    assert (target / "_trash" / run_id / plain.name).is_file()
    assert (target / "_trash" / run_id / f"{plain.name}.sha256").is_file()
    latest = json.loads((target / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["bundle"] == encrypted.name
    assert encrypted.name in latest["files"]
    assert plain.name not in latest["files"]
    index_lines = (target / "INDEX.jsonl").read_text(encoding="utf-8").splitlines()
    last = json.loads(index_lines[-1])
    assert encrypted.name in last["files"]
    assert plain.name not in last["files"]
    assert collect(_registry(root, disk))[0] == []

    restored = restore_project(
        "demo",
        _project(root),
        {"disk": LocalTarget(type="local", path=str(disk), enabled="always")},
        destination=tmp_path / "restore",
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )
    assert restored.bundle == "cloned"
    assert (restored.dest / "tree" / "src" / "main.py").is_file()
    assert (
        subprocess.run(
            ["git", "-C", str(restored.dest / "repo"), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == head
    )


def test_reencrypt_fails_closed_on_plain_sidecar_mismatch(tmp_path: Path) -> None:
    root, disk, head = _seed_plain_bundle(tmp_path)
    target = disk / "demo"
    plain = target / f"repo_{head[:7]}.bundle"
    (target / f"{plain.name}.sha256").write_text("0" * 64 + f"  {plain.name}\n", encoding="utf-8")

    rows, errors = reencrypt(
        _registry(root, disk),
        apply=True,
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
        now=MOMENT,
    )

    assert errors == []
    assert [row.action for row in rows] == ["failed"]
    assert "sidecar mismatch" in (rows[0].detail or "")
    assert plain.is_file()
    assert not (target / f"{plain.name}.7z").exists()
    assert not (target / "_trash").exists()
    latest = json.loads((target / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["bundle"] == plain.name


def test_reencrypt_skips_orphan_plain_bundle(tmp_path: Path) -> None:
    root, disk, _head = _seed_plain_bundle(tmp_path)
    target = disk / "demo"
    orphan = target / "repo_abcdef0.bundle"
    orphan.write_bytes(b"not referenced")

    rows, errors = reencrypt(
        _registry(root, disk),
        apply=True,
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
        now=MOMENT,
    )

    assert errors == []
    actions = {row.name: row.action for row in rows}
    assert actions["repo_abcdef0.bundle"] == "skip"
    assert orphan.is_file()
    assert not (target / "repo_abcdef0.bundle.7z").exists()


def test_reencrypt_trash_orphans_dry_run_and_apply(tmp_path: Path) -> None:
    root, disk, head = _seed_plain_bundle(tmp_path)
    target = disk / "demo"
    orphan = target / "repo_abcdef0.bundle"
    orphan.write_bytes(b"not referenced")
    orphan_sidecar = target / f"{orphan.name}.sha256"
    orphan_sidecar.write_text("0" * 64 + f"  {orphan.name}\n", encoding="utf-8")
    referenced = target / f"repo_{head[:7]}.bundle"

    dry_rows, dry_errors = reencrypt(
        _registry(root, disk),
        trash_orphans=True,
        now=MOMENT,
    )
    assert dry_errors == []
    dry_actions = {row.name: row.action for row in dry_rows}
    assert dry_actions["repo_abcdef0.bundle"] == "would-trash-orphan"
    assert dry_actions[referenced.name] == "would-encrypt"
    assert orphan.is_file()
    assert not (target / "_trash").exists()

    rows, errors = reencrypt(
        _registry(root, disk),
        apply=True,
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
        now=MOMENT,
        trash_orphans=True,
    )
    assert errors == []
    actions = {row.name: row.action for row in rows}
    assert actions["repo_abcdef0.bundle"] == "trashed-orphan"
    assert actions[referenced.name] == "encrypted"
    run_id = compact_utc(MOMENT)
    assert (target / "_trash" / run_id / orphan.name).is_file()
    assert (target / "_trash" / run_id / orphan_sidecar.name).is_file()
    assert not orphan.exists()
    assert not orphan_sidecar.exists()
    assert (target / f"{referenced.name}.7z").is_file()


def _cli_config(tmp_path: Path, root: Path, disk: Path) -> Path:
    config = tmp_path / "registry.yaml"
    config.write_text(
        "version: 1\n"
        "targets:\n"
        "  disk:\n"
        "    type: local\n"
        f"    path: {disk}\n"
        "    enabled: always\n"
        "projects:\n"
        "  demo:\n"
        f"    path: {root}\n"
        '    include: ["src/**", ".git"]\n'
        "    targets: [disk]\n",
        encoding="utf-8",
    )
    return config


def test_cli_reencrypt_orphan_cleanup_requires_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, disk, _head = _seed_plain_bundle(tmp_path)
    target = disk / "demo"
    orphan = target / "repo_abcdef0.bundle"
    orphan.write_bytes(b"not referenced")
    config = _cli_config(tmp_path, root, disk)
    monkeypatch.setenv("ARCHIVE_PASSPHRASE", PASSWORD)

    refused = runner.invoke(
        app,
        [
            "reencrypt",
            "--config",
            str(config),
            "--project",
            "demo",
            "--apply",
            "--trash-orphans",
        ],
        input="n\n",
    )
    assert refused.exit_code != 0
    assert orphan.is_file()
    assert not (target / "_trash").exists()

    approved = runner.invoke(
        app,
        [
            "reencrypt",
            "--config",
            str(config),
            "--project",
            "demo",
            "--apply",
            "--trash-orphans",
            "--yes",
        ],
    )
    assert approved.exit_code == 0, approved.output
    assert not orphan.exists()
    moved = list((target / "_trash").glob("*/repo_abcdef0.bundle"))
    assert len(moved) == 1


def test_reencrypt_uses_snapshot_pass_v(tmp_path: Path) -> None:
    root, disk, head = _seed_plain_bundle(tmp_path)
    target = disk / "demo"
    plain = target / f"repo_{head[:7]}.bundle"
    for name in ("INDEX.jsonl", "LATEST.json"):
        path = target / name
        if name == "INDEX.jsonl":
            lines = [
                json.dumps({**json.loads(line), "pass_v": 2})
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["pass_v"] = 2
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    env = {
        "ARCHIVE_PASSPHRASE_VERSION": "3",
        "ARCHIVE_PASSPHRASE": "current-wrong-not-real",
        "ARCHIVE_PASSPHRASE_V2": PASSWORD,
    }
    rows, errors = reencrypt(
        _registry(root, disk),
        apply=True,
        environ=env,
        seven_zip=SEVEN_ZIP,
        now=MOMENT,
    )

    assert errors == []
    assert [row.action for row in rows] == ["encrypted"]
    assert not plain.exists()
    index_lines = (target / "INDEX.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(index_lines[-1])["pass_v"] == 2

    restored = restore_project(
        "demo",
        _project(root),
        {"disk": LocalTarget(type="local", path=str(disk), enabled="always")},
        destination=tmp_path / "restore",
        environ=env,
        seven_zip=SEVEN_ZIP,
    )
    assert restored.bundle == "cloned"


def test_cli_reencrypt_dry_run_and_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, disk, head = _seed_plain_bundle(tmp_path)
    target = disk / "demo"
    plain = target / f"repo_{head[:7]}.bundle"
    config = tmp_path / "registry.yaml"
    config.write_text(
        "version: 1\n"
        "targets:\n"
        "  disk:\n"
        "    type: local\n"
        f"    path: {disk}\n"
        "    enabled: always\n"
        "projects:\n"
        "  demo:\n"
        f"    path: {root}\n"
        '    include: ["src/**", ".git"]\n'
        "    targets: [disk]\n",
        encoding="utf-8",
    )

    dry = runner.invoke(app, ["reencrypt", "--config", str(config), "--project", "demo"])
    assert dry.exit_code == 0, dry.output
    assert "dry-run" in dry.output
    assert "would-encrypt" in dry.output
    assert plain.is_file()

    monkeypatch.setenv("ARCHIVE_PASSPHRASE", PASSWORD)
    applied = runner.invoke(
        app, ["reencrypt", "--config", str(config), "--project", "demo", "--apply"]
    )
    assert applied.exit_code == 0, applied.output
    assert "encrypted" in applied.output
    assert (target / f"{plain.name}.7z").is_file()
    assert not plain.exists()
