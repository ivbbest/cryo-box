"""Tests for the registry schema, loader and `bh validate`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from cryo_box.cli import app
from cryo_box.registry import (
    LocalTarget,
    RegistryParseError,
    S3Target,
    WebdavTarget,
    load_registry,
    storage_name,
)
from cryo_box.transport import TargetStore

EXAMPLE = Path(__file__).resolve().parents[1] / "registry.example.yaml"
runner = CliRunner()


def _example_data() -> dict[str, Any]:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_example_registry_is_valid() -> None:
    registry = load_registry(EXAMPLE)

    assert set(registry.targets) == {"mail", "s3", "disk"}
    assert isinstance(registry.targets["mail"], WebdavTarget)
    assert isinstance(registry.targets["s3"], S3Target)
    assert isinstance(registry.targets["disk"], LocalTarget)
    assert set(registry.projects) == {"example-app", "project-a"}


def test_retention_typo_reports_full_path(tmp_path: Path) -> None:
    data = _example_data()
    mail_retention = data["defaults"]["retention"]["mail"]
    mail_retention["daly"] = mail_retention.pop("daily")
    broken = tmp_path / "registry.yaml"
    broken.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(RegistryParseError) as excinfo:
        load_registry(broken)

    message = str(excinfo.value)
    assert "defaults.retention.mail.daly" in message
    assert "Extra inputs are not permitted" in message


def test_unknown_project_target_is_rejected(tmp_path: Path) -> None:
    data = _example_data()
    data["projects"]["example-app"]["targets"].append("nowhere")
    broken = tmp_path / "registry.yaml"
    broken.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(RegistryParseError, match="unknown targets: nowhere"):
        load_registry(broken)


def test_layered_project_requires_layers(tmp_path: Path) -> None:
    data = _example_data()
    data["projects"]["example-app"]["mode"] = "layered"
    broken = tmp_path / "registry.yaml"
    broken.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(RegistryParseError, match=r"layered.*without layers"):
        load_registry(broken)


def test_validate_command_accepts_example() -> None:
    result = runner.invoke(app, ["validate", "--config", str(EXAMPLE)])

    assert result.exit_code == 0
    assert "ok: 2 project(s), 3 target(s)" in result.output


def test_validate_command_rejects_typo(tmp_path: Path) -> None:
    data = _example_data()
    mail_retention = data["defaults"]["retention"]["mail"]
    mail_retention["daly"] = mail_retention.pop("daily")
    broken = tmp_path / "registry.yaml"
    broken.write_text(yaml.safe_dump(data), encoding="utf-8")

    result = runner.invoke(app, ["validate", "--config", str(broken)])

    assert result.exit_code == 2
    assert "defaults.retention.mail.daly" in result.output


def test_validate_command_reports_missing_file(tmp_path: Path) -> None:
    result = runner.invoke(app, ["validate", "--config", str(tmp_path / "absent.yaml")])

    assert result.exit_code == 3
    assert "registry not found" in result.output


def test_warnings_flag_dead_and_ignored_fields(tmp_path: Path) -> None:
    data = _example_data()
    demo = data["projects"]["example-app"]
    demo["databases"] = [{"path": "db.sqlite", "type": "sqlite"}]
    demo["hooks"] = {"pre_archive": ["dump.sh"], "check_cmd": "pytest -q"}
    registry_file = tmp_path / "registry.yaml"
    registry_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    registry = load_registry(registry_file)

    joined = "\n".join(registry.warnings())
    assert "example-app: databases are accepted but not dumped in v1" in joined
    assert "hooks.pre_archive/post_archive are accepted but not executed in v1" in joined
    assert "hooks.check_cmd is ignored" in joined
    assert "prune_schedule is advisory" in joined


def test_validate_strict_fails_on_warnings(tmp_path: Path) -> None:
    data = _example_data()
    data["projects"]["example-app"]["databases"] = [{"path": "db.sqlite", "type": "sqlite"}]
    registry_file = tmp_path / "registry.yaml"
    registry_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    result = runner.invoke(app, ["validate", "--config", str(registry_file), "--strict"])

    assert result.exit_code == 2
    assert "warning:" in result.output


def test_group_nests_storage_path(tmp_path: Path) -> None:
    data = _example_data()
    data["projects"]["example-app"]["group"] = "group-a"
    registry_file = tmp_path / "registry.yaml"
    registry_file.write_text(yaml.safe_dump(data), encoding="utf-8")

    project = load_registry(registry_file).projects["example-app"]
    assert project.group == "group-a"
    assert storage_name("example-app", project) == "group-a/example-app"

    flat = load_registry(EXAMPLE).projects["example-app"]
    assert flat.group is None
    assert storage_name("example-app", flat) == "example-app"

    store = TargetStore(
        "disk",
        LocalTarget(type="local", path=str(tmp_path), enabled="always"),
        storage_name("example-app", project),
    )
    assert store.local_root == tmp_path / "group-a" / "example-app"


def test_group_rejects_path_characters(tmp_path: Path) -> None:
    for bad in ("", ".hidden", "a/b", "../x", "a\\b"):
        data = _example_data()
        data["projects"]["example-app"]["group"] = bad
        broken = tmp_path / "registry.yaml"
        broken.write_text(yaml.safe_dump(data), encoding="utf-8")
        with pytest.raises(RegistryParseError):
            load_registry(broken)


def test_webdav_requires_exactly_one_user_source() -> None:
    with pytest.raises(ValueError, match="user or user_env"):
        WebdavTarget(type="webdav", url="https://x/", password_env="PW", root="/r")
    with pytest.raises(ValueError, match="user or user_env"):
        WebdavTarget(
            type="webdav",
            url="https://x/",
            user="a@b.c",
            user_env="MAIL_USER",
            password_env="PW",
            root="/r",
        )
    literal = WebdavTarget(
        type="webdav", url="https://x/", user="a@b.c", password_env="PW", root="/r"
    )
    indirect = WebdavTarget(
        type="webdav", url="https://x/", user_env="MAIL_USER", password_env="PW", root="/r"
    )
    assert literal.user == "a@b.c"
    assert indirect.user_env == "MAIL_USER"


def test_s3_requires_exactly_one_coordinate_source() -> None:
    base: dict[str, Any] = {
        "type": "s3",
        "bucket": "b",
        "upload_key_env": "K",
        "prune_key_env": "K",
        "root": "r",
    }
    with pytest.raises(ValueError, match="endpoint or endpoint_env"):
        S3Target(**base, region="x")
    with pytest.raises(ValueError, match="region or region_env"):
        S3Target(**base, endpoint="https://e", region="x", region_env="S3_REGION")
    indirect = S3Target(**base, endpoint_env="S3_ENDPOINT", region_env="S3_REGION")
    assert indirect.endpoint_env == "S3_ENDPOINT"
    assert indirect.region == ""


def test_webdav_url_accepts_literal_or_env() -> None:
    with pytest.raises(ValueError, match="url or url_env"):
        WebdavTarget(type="webdav", password_env="PW", root="/r")
    with pytest.raises(ValueError, match="url or url_env"):
        WebdavTarget(
            type="webdav", url="https://x/", url_env="MAIL_URL", password_env="PW", root="/r"
        )
    indirect = WebdavTarget(
        type="webdav", url_env="MAIL_URL", user="a@b.c", password_env="PW", root="/r"
    )
    assert indirect.url_env == "MAIL_URL"


def test_embedded_url_credentials_are_rejected() -> None:
    with pytest.raises(ValueError, match="must not contain credentials"):
        WebdavTarget(
            type="webdav",
            url="https://user:pass@example.test/",
            user="u",
            password_env="PW",
            root="/r",
        )
    with pytest.raises(ValueError, match="must not contain credentials"):
        S3Target(
            type="s3",
            endpoint="https://key:secret@example.test",
            region="r",
            bucket="b",
            upload_key_env="K",
            prune_key_env="K",
            root="root",
        )
