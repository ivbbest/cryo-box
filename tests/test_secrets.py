"""Tests for the secret pre-check (paths and archive listings)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from cryo_box.cli import app
from cryo_box.registry import Defaults
from cryo_box.secrets import (
    DEFAULT_SECRET_ALLOW,
    SecretFoundError,
    archive_names_from_listing,
    check_archive_names,
    check_paths,
    find_secret_paths,
    secret_patterns,
)

runner = CliRunner()


def _touch(root: Path, relative: str, payload: bytes = b"x") -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def _patterns() -> tuple[str, ...]:
    return secret_patterns(Defaults())


def _registry(root: Path) -> dict[str, object]:
    return {
        "version": 1,
        "targets": {"disk": {"type": "local", "path": str(root / "backup")}},
        "projects": {"demo": {"path": str(root), "include": ["**"], "targets": ["disk"]}},
    }


def test_id_patterns_are_refined() -> None:
    patterns = _patterns()

    for name in ("id_rsa", "id_rsa.pub", "id_ed25519", "id_ecdsa", "id_dsa"):
        assert find_secret_paths([f"keys/{name}"], patterns) == (f"keys/{name}",)
    assert find_secret_paths(["keys/id_other"], patterns) == ()
    assert find_secret_paths(["keys/identity"], patterns) == ()


def test_env_examples_are_allowed() -> None:
    patterns = _patterns()

    for name in (".env.example", ".env.sample", ".env.template"):
        assert find_secret_paths([name], patterns) == ()
    assert find_secret_paths([".env"], patterns) == (".env",)
    assert find_secret_paths([".env.production"], patterns) == (".env.production",)
    assert find_secret_paths(["prod.env"], patterns) == ("prod.env",)
    assert find_secret_paths(["secrets.env.old"], patterns) == ("secrets.env.old",)


def test_common_cloud_and_infra_credentials_are_detected() -> None:
    patterns = _patterns()

    for name in (
        ".aws/credentials",
        ".config/gcloud/application_default_credentials.json",
        ".config/gh/hosts.yml",
        ".docker/config.json",
        ".kube/config",
        ".terraform/terraform.tfstate",
        "infra/prod.tfstate",
        "infra/prod.tfvars",
        "vpn/client.ovpn",
        "capture.pcapng",
        "key.ppk",
    ):
        assert find_secret_paths([name], patterns) == (name,), name


def test_check_paths_raises_with_all_matches() -> None:
    with pytest.raises(SecretFoundError) as excinfo:
        check_paths([".env", "keys/id_rsa", "src/main.py"], Defaults())

    assert ".env" in str(excinfo.value)
    assert "keys/id_rsa" in str(excinfo.value)
    assert "src/main.py" not in str(excinfo.value)


def test_archive_listing_detects_secret_names() -> None:
    listing = """\
Path = snapshot.7z
Path = project/src/main.py
Path = project/.env
Path = project/.env.example
Path = project/keys/id_ed25519
"""
    names = archive_names_from_listing(listing)

    assert "project/.env" in names
    assert "snapshot.7z" not in names
    with pytest.raises(SecretFoundError) as excinfo:
        check_archive_names(names, Defaults())
    message = str(excinfo.value)
    assert "project/.env" in message
    assert "project/keys/id_ed25519" in message
    assert "project/.env.example" not in message


def test_cli_scan_aborts_on_secret_path(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    _touch(root, "src/main.py")
    _touch(root, ".env", b"FAKE_SECRET=not-real\n")
    config = tmp_path / "registry.yaml"
    config.write_text(yaml.safe_dump(_registry(root)), encoding="utf-8")
    output = tmp_path / "scan.json"

    result = runner.invoke(
        app,
        ["scan", "demo", "--config", str(config), "--output", str(output)],
    )

    assert result.exit_code == 2
    assert "ABORT" in result.output
    assert "secret pre-check failed" in result.output
    assert not output.exists()


def test_cli_scan_allows_env_example(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    _touch(root, "src/main.py")
    _touch(root, ".env.example", b"ARCHIVE_PASSPHRASE=\n")
    config = tmp_path / "registry.yaml"
    config.write_text(yaml.safe_dump(_registry(root)), encoding="utf-8")
    output = tmp_path / "scan.json"

    result = runner.invoke(
        app,
        ["scan", "demo", "--config", str(config), "--output", str(output)],
    )

    assert result.exit_code == 0, result.output
    assert output.is_file()


def test_cli_scan_aborts_on_secret_in_name(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    _touch(root, "src/main.py")
    _touch(root, "keys/id_rsa")
    config = tmp_path / "registry.yaml"
    config.write_text(yaml.safe_dump(_registry(root)), encoding="utf-8")

    result = runner.invoke(app, ["scan", "demo", "--config", str(config)])

    assert result.exit_code == 2
    assert "keys/id_rsa" in result.output


def test_allow_list_is_exported() -> None:
    assert "**/.env.example" in DEFAULT_SECRET_ALLOW
