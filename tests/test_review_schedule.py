"""Tests for review slot scheduling, catch-up and full/silent de-duplication."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cryo_box.review import ReviewJob, due_slots, run_job, slot_datetime


def _job(
    tmp_path: Path,
    slots: list[dict[str, Any]],
    *,
    catchup_window_h: int = 24,
    until: str | None = None,
) -> ReviewJob:
    schedule: dict[str, Any] = {
        "timezone": "Europe/Moscow",
        "catchup_window_h": catchup_window_h,
        "slots": slots,
    }
    if until is not None:
        schedule["until"] = until
    return ReviewJob.model_validate(
        {
            "name": "example-project",
            "project_dir": str(tmp_path / "project"),
            "prompt_file": str(tmp_path / "prompt.md"),
            "context_command": "true",
            "agent": {
                "command": "market-reviewer",
                "model": "provider/model-name",
                "timeout_min": 20,
                "opencode_bin": str(tmp_path / "opencode"),
            },
            "quotes": {
                "source_priority": ["none"],
                "timeout_sec": 5,
                "max_age_min": 30,
            },
            "delivery": {"channel": "telegram", "title": "Example review"},
            "schedule": schedule,
            "state_dir": str(tmp_path / "state"),
        }
    )


def _msk(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_slot_datetime_daily_and_dated(tmp_path: Path) -> None:
    tz = ZoneInfo("Europe/Moscow")
    job = _job(
        tmp_path,
        [
            {"at": "19:00", "mode": "silent"},
            {"at": "2026-12-11 19:30", "mode": "full"},
        ],
    )

    daily = slot_datetime(job.schedule.slots[0], date(2026, 12, 4), tz)
    dated = slot_datetime(job.schedule.slots[1], date(2026, 1, 1), tz)

    assert daily is not None and daily.hour == 19
    assert dated is not None and dated.date() == date(2026, 12, 11)


def test_due_exact_time(tmp_path: Path) -> None:
    job = _job(tmp_path, [{"at": "19:00", "mode": "full"}])

    due = due_slots(job, _msk(2026, 12, 4, 16, 0))

    assert len(due) == 1
    assert due[0].key == "20261204T1900"
    assert due[0].late is False


def test_not_due_before_slot(tmp_path: Path) -> None:
    job = _job(
        tmp_path,
        [{"at": "19:00", "mode": "full"}],
        catchup_window_h=1,
    )

    assert due_slots(job, _msk(2026, 12, 4, 15, 0)) == []


def test_catch_up_marks_late(tmp_path: Path) -> None:
    job = _job(tmp_path, [{"at": "19:00", "mode": "full"}])

    due = due_slots(job, _msk(2026, 12, 4, 17, 0))

    assert len(due) == 1
    assert due[0].late is True


def test_outside_catchup_window_is_not_due(tmp_path: Path) -> None:
    job = _job(tmp_path, [{"at": "19:00", "mode": "full"}], catchup_window_h=1)

    due = due_slots(job, _msk(2026, 12, 4, 21, 0))

    assert due == []


def test_previous_day_caught_up_next_morning(tmp_path: Path) -> None:
    job = _job(tmp_path, [{"at": "19:00", "mode": "full"}])

    due = due_slots(job, _msk(2026, 12, 5, 7, 0))

    assert len(due) == 1
    assert due[0].key == "20261204T1900"


def test_full_wins_over_silent_same_moment(tmp_path: Path) -> None:
    job = _job(
        tmp_path,
        [
            {"at": "2026-12-11 19:00", "mode": "full"},
            {"at": "19:00", "mode": "silent"},
        ],
    )

    due = due_slots(job, _msk(2026, 12, 11, 16, 0))

    assert len(due) == 1
    assert due[0].slot.mode == "full"


def test_until_excludes_later_dates(tmp_path: Path) -> None:
    job = _job(tmp_path, [{"at": "19:00", "mode": "silent"}], until="2026-12-04")

    assert due_slots(job, _msk(2026, 12, 4, 16, 0)) != []
    assert due_slots(job, _msk(2026, 12, 5, 16, 0)) == []


def test_run_job_not_due_is_noop(tmp_path: Path) -> None:
    job = _job(
        tmp_path,
        [{"at": "19:00", "mode": "full"}],
        catchup_window_h=1,
    )

    result = run_job(job, now=_msk(2026, 12, 4, 15, 0))

    assert result.exit_code == 0
    assert result.status == "not_due"
