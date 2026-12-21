"""Tests for `bh doctor`."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cryo_box import cli, doctor
from cryo_box.doctor import Check, CommandResult, collect_checks, exit_code, render_table
from cryo_box.registry import load_registry

EXAMPLE = Path(__file__).resolve().parents[1] / "registry.example.yaml"
runner = CliRunner()


def _fake_which(name: str) -> str | None:
    return None if name == "missing-tool" else f"/usr/bin/{name}"


def _fake_runner(args: Sequence[str]) -> CommandResult:
    if args[1:] == ["i"]:
        return CommandResult(0, "7-Zip (z) 26.05 (x64) : Copyright\n")
    if args[-1] == "version":
        return CommandResult(0, "rclone v1.75.2\n")
    if args[1:] == ["--version"]:
        return CommandResult(0, "git version 2.43.0\n")
    return CommandResult(0, "")


def test_collect_checks_reports_ok_for_working_environment(tmp_path: Path) -> None:
    checks = collect_checks(
        registry_path=EXAMPLE,
        secrets_path=tmp_path / "secrets.env",
        staging_path=tmp_path / "staging",
        which=_fake_which,
        runner=_fake_runner,
        environ={},
    )
    by_name = {check.name: check for check in checks}

    assert by_name["python"].status == "ok"
    assert by_name["7z"].status == "ok"
    assert "26.05" in by_name["7z"].detail
    assert by_name["rclone"].status == "ok"
    assert by_name["git"].status == "ok"
    assert by_name["registry"].status == "ok"
    assert by_name["secrets"].status == "missing"
    assert by_name["quotas"].status == "skip"
    assert exit_code(checks) == 0
    assert "CHECK" in render_table(checks)
    assert "7z" in render_table(checks)


@pytest.mark.parametrize("hidden", [("7zz", "7z"), ("rclone",), ("git",)])
def test_missing_critical_tool_exits_three(tmp_path: Path, hidden: tuple[str, ...]) -> None:
    def which(name: str) -> str | None:
        return None if name in hidden else f"/usr/bin/{name}"

    checks = collect_checks(
        registry_path=EXAMPLE,
        secrets_path=tmp_path / "secrets.env",
        staging_path=tmp_path / "staging",
        which=which,
        runner=_fake_runner,
        environ={},
    )

    assert exit_code(checks) == 3


def test_missing_registry_exits_three(tmp_path: Path) -> None:
    checks = collect_checks(
        registry_path=tmp_path / "missing.yaml",
        secrets_path=tmp_path / "secrets.env",
        staging_path=tmp_path / "staging",
        which=_fake_which,
        runner=_fake_runner,
        environ={},
    )

    assert exit_code(checks) == 3


def _disk_registry(root: Path) -> object:
    import yaml

    payload = {
        "version": 1,
        "defaults": {"retention": {"disk": {"daily": 1, "weekly": 1, "monthly": 1, "prune": True}}},
        "targets": {"disk": {"type": "local", "path": str(root / "backup"), "enabled": "always"}},
        "projects": {
            "demo": {
                "path": str(root / "project"),
                "include": ["**"],
                "targets": ["disk"],
            }
        },
    }
    (root / "project").mkdir(exist_ok=True)
    path = root / "registry.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return load_registry(path)


def _mounts(root: Path, fstype: str) -> Path:
    mounts = root / "mounts"
    mounts.write_text(f"/dev/test {root.resolve()} {fstype} rw 0 0\n", encoding="utf-8")
    return mounts


def test_disk_target_on_root_filesystem_is_warned(tmp_path: Path) -> None:
    registry = _disk_registry(tmp_path)
    (tmp_path / "backup").mkdir()

    check = doctor._disk_target_check(registry, mounts_path=_mounts(tmp_path, "ext4"))

    assert check.status == "warn"
    assert "not removable" in check.detail


def test_disk_target_on_another_device_is_removable(tmp_path: Path, monkeypatch) -> None:
    registry = _disk_registry(tmp_path)
    (tmp_path / "backup").mkdir()
    monkeypatch.setattr(doctor, "_on_root_device", lambda path: False)

    check = doctor._disk_target_check(registry, mounts_path=_mounts(tmp_path, "ext4"))

    assert check.status == "ok"
    assert "removable" in check.detail


def test_network_mount_is_not_reported_as_removable(tmp_path: Path, monkeypatch) -> None:
    registry = _disk_registry(tmp_path)
    (tmp_path / "backup").mkdir()
    monkeypatch.setattr(doctor, "_on_root_device", lambda path: False)

    check = doctor._disk_target_check(registry, mounts_path=_mounts(tmp_path, "9p"))

    assert check.status == "warn"
    assert "network" in check.detail


def test_secrets_file_mode_is_checked_but_not_read(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets.env"
    secrets.write_text("ARCHIVE_PASSPHRASE=not-a-real-secret\n", encoding="utf-8")
    secrets.chmod(0o600)

    checks = collect_checks(
        registry_path=EXAMPLE,
        secrets_path=secrets,
        staging_path=tmp_path / "staging",
        which=_fake_which,
        runner=_fake_runner,
        environ={},
    )
    check = next(item for item in checks if item.name == "secrets")
    assert check.status == "ok"
    assert "0600" in check.detail
    assert "not-a-real-secret" not in check.detail


def test_doctor_cli_json_and_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = [
        Check("python", "ok", "3.12.3", critical=True),
        Check("7z", "missing", "not found", critical=True),
    ]
    monkeypatch.setattr(cli, "collect_checks", lambda **_: fake)

    result = runner.invoke(cli.app, ["doctor", "--json"])

    assert result.exit_code == 3
    assert '"name": "7z"' in result.output
    assert '"status": "missing"' in result.output


def test_quotas_uses_registry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = load_registry(EXAMPLE)
    seen: list[dict[str, str]] = []

    def fake_target_env(
        name: str, target: object, environ: object, **kwargs: object
    ) -> dict[str, str]:
        return {"RCLONE_CONFIG_TEST_TYPE": "s3"}

    def fake_runner(args: Sequence[str], *, env: dict[str, str] | None = None) -> CommandResult:
        seen.append(env or {})
        return CommandResult(0, "quota ok\n")

    monkeypatch.setattr(doctor, "target_environment", fake_target_env)
    check = doctor._quota_check(
        registry,
        which=lambda name: "/usr/bin/rclone",
        runner=fake_runner,
        environ={},
    )

    assert check.status == "ok"
    assert len(seen) == 2
    assert seen[0]["RCLONE_CONFIG_TEST_TYPE"] == "s3"
