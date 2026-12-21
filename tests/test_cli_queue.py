"""CLI smoke tests for queue and status."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cryo_box.cli import app
from cryo_box.paths import Paths
from cryo_box.queue import QueueStore

runner = CliRunner()


def _broken_registry(tmp_path: Path) -> Path:
    reg = tmp_path / "reg.yaml"
    reg.write_text(
        "version: 1\n"
        "targets:\n"
        "  disk:\n"
        "    type: local\n"
        f"    path: {tmp_path / 'disk'}\n"
        "    enabled: always\n"
        "projects:\n"
        "  demo:\n"
        f"    path: {tmp_path / 'missing'}\n"
        '    include: ["src/**"]\n'
        "    targets: [disk]\n",
        encoding="utf-8",
    )
    (tmp_path / "disk").mkdir()
    return reg


def test_queue_and_status_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRYO_BOX_CACHE", str(tmp_path / "cache"))
    QueueStore(Paths(tmp_path / "cache").state_dir()).enqueue("demo")

    queue_result = runner.invoke(app, ["queue", "--json"])
    assert queue_result.exit_code == 0, queue_result.output
    payload = json.loads(queue_result.output)
    assert payload["counts"]["queued"] == 1
    assert payload["jobs"][0]["project"] == "demo"

    status_result = runner.invoke(app, ["status", "--json"])
    assert status_result.exit_code == 0, status_result.output
    status = json.loads(status_result.output)
    assert status["queue"]["queued"] == 1
    assert "last_runs" in status


def test_catch_up_exits_2_on_dead_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRYO_BOX_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("ARCHIVE_PASSPHRASE", "test-passphrase-not-real")
    reg = _broken_registry(tmp_path)

    result = runner.invoke(app, ["catch-up", "--all", "--config", str(reg)])

    assert result.exit_code == 2, result.output
    assert "queued" in result.output or "dead" in result.output


def test_worker_exits_2_on_failing_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    monkeypatch.setenv("CRYO_BOX_CACHE", str(cache))
    monkeypatch.setenv("ARCHIVE_PASSPHRASE", "test-passphrase-not-real")
    reg = _broken_registry(tmp_path)
    QueueStore(Paths(cache).state_dir()).enqueue("demo")

    result = runner.invoke(app, ["worker", "--once", "--config", str(reg)])

    assert result.exit_code == 2, result.output
    assert "failed job" in result.output


def test_prune_apply_requires_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRYO_BOX_CACHE", str(tmp_path / "cache"))
    reg = tmp_path / "reg.yaml"
    reg.write_text(
        "version: 1\n"
        "defaults:\n"
        "  retention:\n"
        "    disk: {daily: 1, weekly: 1, monthly: 1, prune: true}\n"
        "targets:\n"
        "  disk:\n"
        "    type: local\n"
        f"    path: {tmp_path / 'disk'}\n"
        "    enabled: always\n"
        "projects:\n"
        "  demo:\n"
        f"    path: {tmp_path / 'project'}\n"
        '    include: ["src/**"]\n'
        "    targets: [disk]\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["prune", "demo", "--apply", "--config", str(reg)], input="n\n")

    assert result.exit_code == 1
    assert "Aborted" in result.output
    assert not (tmp_path / "disk" / "demo" / "RETENTION.json").exists()


def test_prune_exits_2_when_target_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CRYO_BOX_CACHE", str(tmp_path / "cache"))
    reg = tmp_path / "reg.yaml"
    reg.write_text(
        "version: 1\n"
        "defaults:\n"
        "  retention:\n"
        "    cloud: {daily: 1, weekly: 1, monthly: 1, prune: true}\n"
        "targets:\n"
        "  cloud:\n"
        "    type: webdav\n"
        "    url: https://example.invalid/\n"
        "    user: user@example.invalid\n"
        "    password_env: NO_SUCH_PASSWORD_ENV\n"
        "    root: /cryo-box\n"
        "projects:\n"
        "  demo:\n"
        f"    path: {tmp_path / 'missing'}\n"
        '    include: ["src/**"]\n'
        "    targets: [cloud]\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["prune", "demo", "--config", str(reg)])

    assert result.exit_code == 2, result.output
    assert "prune error" in result.output
