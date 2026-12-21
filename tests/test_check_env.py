"""Tests for the run_all environment preflight."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_env.py"
NAMES = (
    "S3_ENDPOINT",
    "S3_REGION",
    "S3_RW_KEY",
    "S3_RW_SECRET",
    "S3_ADMIN_KEY",
    "S3_ADMIN_SECRET",
    "MAIL_URL",
    "MAIL_USER",
    "MAIL_APP_PASSWORD",
)


def _run(config: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(config)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in NAMES:
        env.pop(name, None)
    return env


def _write_config(tmp_path: Path, targets: dict[str, object], project_targets: list[str]) -> Path:
    config = tmp_path / "registry.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "defaults": {"secret_patterns": []},
                "targets": targets,
                "projects": {
                    "demo": {
                        "path": str(tmp_path / "project"),
                        "include": ["**/*"],
                        "targets": project_targets,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return config


def _s3() -> dict[str, object]:
    return {
        "type": "s3",
        "endpoint_env": "S3_ENDPOINT",
        "region_env": "S3_REGION",
        "bucket": "bucket",
        "upload_key_env": "S3_RW_KEY",
        "prune_key_env": "S3_ADMIN_KEY",
        "root": "root",
    }


def test_s3_missing_credentials_fail(tmp_path: Path) -> None:
    config = _write_config(tmp_path, {"s3": _s3()}, ["s3"])

    result = _run(config, _clean_env())

    assert result.returncode == 2
    assert "S3_RW_KEY" in result.stderr
    assert "secret-value" not in result.stderr


def test_s3_complete_credentials_pass(tmp_path: Path) -> None:
    config = _write_config(tmp_path, {"s3": _s3()}, ["s3"])
    env = _clean_env()
    for name in NAMES:
        if name.startswith("S3_"):
            env[name] = "test-value"

    result = _run(config, env)

    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_missing_prune_key_does_not_block_backup(tmp_path: Path) -> None:
    config = _write_config(tmp_path, {"s3": _s3()}, ["s3"])
    env = _clean_env()
    for name in ("S3_ENDPOINT", "S3_REGION", "S3_RW_KEY", "S3_RW_SECRET"):
        env[name] = "test-value"

    result = _run(config, env)

    assert result.returncode == 0, result.stderr


def test_local_target_needs_no_credentials(tmp_path: Path) -> None:
    target = tmp_path / "disk"
    target.mkdir()
    config = _write_config(
        tmp_path,
        {"disk": {"type": "local", "path": str(target), "enabled": "always"}},
        ["disk"],
    )

    result = _run(config, _clean_env())

    assert result.returncode == 0, result.stderr


def test_webdav_password_is_required(tmp_path: Path) -> None:
    target = {
        "type": "webdav",
        "url_env": "MAIL_URL",
        "user_env": "MAIL_USER",
        "password_env": "MAIL_APP_PASSWORD",
        "root": "/backup",
    }
    config = _write_config(tmp_path, {"mail": target}, ["mail"])
    env = _clean_env()
    env["MAIL_URL"] = "https://example.invalid"
    env["MAIL_USER"] = "user"

    result = _run(config, env)

    assert result.returncode == 2
    assert "MAIL_APP_PASSWORD" in result.stderr
