"""Smoke tests for the CLI entry point."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cryo_box import __version__
from cryo_box.cli import app

runner = CliRunner()
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def test_help_lists_entrypoint() -> None:
    result = runner.invoke(app, ["--help"])
    output = ANSI.sub("", result.output)
    assert result.exit_code == 0
    assert "Usage: bh" in re.sub(r"\s+", " ", output)


def test_version_prints_package_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_scan_creates_private_cache_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    monkeypatch.setenv("CRYO_BOX_CACHE", str(cache))
    project = tmp_path / "proj"
    (project / "src").mkdir(parents=True)
    (project / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")
    registry = tmp_path / "registry.yaml"
    registry.write_text(
        "version: 1\n"
        "targets:\n"
        "  disk:\n"
        "    type: local\n"
        f"    path: {tmp_path / 'disk'}\n"
        "    enabled: always\n"
        "projects:\n"
        "  demo:\n"
        f"    path: {project}\n"
        '    include: ["src/**"]\n'
        "    targets: [disk]\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["scan", "demo", "--config", str(registry)])

    assert result.exit_code == 0
    assert (cache / "outbox" / "demo" / "scan.json").is_file()
    for directory in (cache, cache / "outbox", cache / "state", cache / "logs"):
        assert directory.stat().st_mode & 0o777 == 0o700
