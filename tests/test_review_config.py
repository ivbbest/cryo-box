"""Tests for review job configuration loading and validation (F1)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from cryo_box.cli import app
from cryo_box.review import (
    ReviewConfigError,
    ReviewJob,
    ReviewNotFoundError,
    discover_review_configs,
    load_review_job,
)

runner = CliRunner()


def _job_data(tmp_path: Path) -> dict[str, Any]:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("review prompt\n", encoding="utf-8")
    return {
        "name": "example-project",
        "enabled": True,
        "project_dir": str(tmp_path / "project"),
        "prompt_file": str(prompt),
        "context_command": "python3 work/review_context.py",
        "agent": {
            "command": "run",
            "model": "provider/model-name",
            "timeout_min": 20,
            "max_cost_usd": 0.5,
            "extra_args": [],
            "opencode_bin": str(tmp_path / "opencode"),
        },
        "quotes": {
            "source_priority": ["moex_iss"],
            "ticker_map": {"EXAMPLE": {"board": "TQBR", "secid": "EXAMPLE"}},
            "timeout_sec": 15,
            "max_age_min": 30,
            "ca_bundle": None,
            "allow_insecure": False,
        },
        "delivery": {"channel": "telegram", "title": "Example review"},
        "schedule": {
            "timezone": "Europe/Moscow",
            "catchup_window_h": 24,
            "until": "2027-01-05",
            "slots": [
                {"at": "2026-12-11 19:00", "mode": "full"},
                {"at": "19:00", "mode": "silent"},
            ],
        },
        "state_dir": str(tmp_path / "state"),
    }


def _write(tmp_path: Path, data: dict[str, Any], name: str = "job.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _load_error(tmp_path: Path, data: dict[str, Any]) -> str:
    path = _write(tmp_path, data)
    with pytest.raises(ReviewConfigError) as caught:
        load_review_job(path)
    return str(caught.value)


def test_loads_valid_job(tmp_path: Path) -> None:
    job = load_review_job(_write(tmp_path, _job_data(tmp_path)))

    assert isinstance(job, ReviewJob)
    assert job.name == "example-project"
    assert job.agent.model == "provider/model-name"
    assert [slot.mode for slot in job.schedule.slots] == ["full", "silent"]


def test_rejects_broken_yaml(tmp_path: Path) -> None:
    path = tmp_path / "job.yaml"
    path.write_text("name: [unclosed\n", encoding="utf-8")

    with pytest.raises(ReviewConfigError, match="invalid YAML"):
        load_review_job(path)


def test_rejects_non_mapping(tmp_path: Path) -> None:
    path = tmp_path / "job.yaml"
    path.write_text("- just\n- a list\n", encoding="utf-8")

    with pytest.raises(ReviewConfigError, match="must be a mapping"):
        load_review_job(path)


def test_rejects_relative_project_dir(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["project_dir"] = "relative/project"

    message = _load_error(tmp_path, data)

    assert "project_dir must be an absolute path" in message


def test_rejects_duplicate_slot(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["schedule"]["slots"] = [
        {"at": "19:00", "mode": "full"},
        {"at": "19:00", "mode": "silent"},
    ]

    message = _load_error(tmp_path, data)

    assert "duplicate slot: 19:00" in message


def test_rejects_empty_model(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["agent"]["model"] = "   "

    message = _load_error(tmp_path, data)

    assert "agent.model must not be empty" in message


def test_rejects_missing_prompt_file(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["prompt_file"] = str(tmp_path / "missing.md")

    message = _load_error(tmp_path, data)

    assert "prompt_file not found" in message


def test_rejects_unknown_timezone(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["schedule"]["timezone"] = "Not/AZone"

    message = _load_error(tmp_path, data)

    assert "valid IANA timezone" in message


def test_rejects_until_before_dated_slot(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["schedule"]["until"] = "2026-12-10"

    message = _load_error(tmp_path, data)

    assert "is earlier than slot 2026-12-11 19:00" in message


def test_missing_config_raises_not_found(tmp_path: Path) -> None:
    with pytest.raises(ReviewNotFoundError):
        load_review_job(tmp_path / "absent.yaml")


def test_discover_sorts_yaml_and_yml(tmp_path: Path) -> None:
    directory = tmp_path / "reviews"
    directory.mkdir()
    (directory / "b.yaml").write_text("name: b\n", encoding="utf-8")
    (directory / "a.yml").write_text("name: a\n", encoding="utf-8")
    (directory / "skip.txt").write_text("ignore me\n", encoding="utf-8")

    found = discover_review_configs(directory)

    assert [path.name for path in found] == ["a.yml", "b.yaml"]


def test_discover_accepts_single_file(tmp_path: Path) -> None:
    path = _write(tmp_path, _job_data(tmp_path))

    assert discover_review_configs(path) == [path]


def test_cli_check_is_green(tmp_path: Path) -> None:
    path = _write(tmp_path, _job_data(tmp_path))

    result = runner.invoke(app, ["review", "example-project", "--config", str(path), "--check"])

    assert result.exit_code == 0
    assert "ok: review job 'example-project'" in result.output


def test_cli_config_error_exits_three(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["agent"]["model"] = ""
    path = _write(tmp_path, data)

    result = runner.invoke(app, ["review", "example-project", "--config", str(path), "--check"])

    assert result.exit_code == 3
    assert "agent.model must not be empty" in result.output


def test_cli_tick_validates_directory(tmp_path: Path) -> None:
    directory = tmp_path / "reviews"
    directory.mkdir()
    _write(tmp_path, _job_data(tmp_path), name="reviews/example-project.yaml")

    result = runner.invoke(app, ["review", "tick", "--config", str(directory), "--check"])

    assert result.exit_code == 0
    assert "ok: example-project (enabled)" in result.output


def test_cli_tick_bad_config_exits_three(tmp_path: Path) -> None:
    directory = tmp_path / "reviews"
    directory.mkdir()
    broken = copy.deepcopy(_job_data(tmp_path))
    broken["schedule"]["slots"] = []
    _write(tmp_path, broken, name="reviews/example-project.yaml")

    result = runner.invoke(app, ["review", "tick", "--config", str(directory)])

    assert result.exit_code == 3


def test_cli_job_not_due_is_a_noop(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["schedule"]["slots"] = [{"at": "2026-12-11 19:00", "mode": "full"}]
    path = _write(tmp_path, data)

    result = runner.invoke(
        app,
        [
            "review",
            "example-project",
            "--config",
            str(path),
            "--at",
            "2026-12-04T12:00:00+03:00",
        ],
    )

    assert result.exit_code == 0
    assert "not_due" in result.output


def test_rejects_missing_ca_bundle(tmp_path: Path) -> None:
    data = _job_data(tmp_path)
    data["quotes"]["ca_bundle"] = str(tmp_path / "missing-ca.pem")

    message = _load_error(tmp_path, data)

    assert "quotes.ca_bundle not found" in message
