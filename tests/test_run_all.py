"""Tests for scripts/run_all.sh (weekly automation wrapper)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "run_all.sh"


def _registry(tmp_path: Path) -> Path:
    reg = tmp_path / "reg.yaml"
    reg.write_text(
        "version: 1\n"
        "targets:\n"
        "  disk:\n"
        "    type: local\n"
        f"    path: {tmp_path / 'disk'}\n"
        "    enabled: always\n"
        "projects:\n"
        "  p1:\n"
        f"    path: {tmp_path / 'missing'}\n"
        '    include: ["a/**"]\n'
        "    targets: [disk]\n",
        encoding="utf-8",
    )
    return reg


def test_run_all_syntax() -> None:
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_run_all_fails_on_red_job(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    reg = _registry(tmp_path)
    (tmp_path / "disk").mkdir()
    env = {
        "PATH": os.pathsep.join(
            [str(Path(uv).parent), str(Path.home() / ".local/bin"), "/usr/bin", "/bin"]
        ),
        "HOME": str(tmp_path),
        "CRYO_BOX_CACHE": str(tmp_path / "cache"),
        "ARCHIVE_PASSPHRASE": "test-passphrase-not-real",
    }
    result = subprocess.run(
        ["bash", str(SCRIPT), str(reg)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "queued" in result.stdout or "dead" in result.stdout
    assert "FAILED" in result.stderr


def test_run_all_missing_registry(tmp_path: Path) -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), str(tmp_path / "absent.yaml")],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 3
    assert "registry not found" in result.stderr
