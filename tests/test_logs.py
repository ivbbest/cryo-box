"""Tests for structured JSONL logs and rotation."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryo_box.logs import log_event, purge_old_logs, read_events


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def test_log_event_is_jsonl(tmp_path: Path) -> None:
    moment = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)
    path = log_event(
        tmp_path,
        "demo",
        "run",
        clock=FixedClock(moment),
        status="green",
        files=3,
    )

    assert path.name == "demo-20261102.jsonl"
    events = read_events(path)
    assert events == [
        {
            "ts": "2026-11-02T19:00:00Z",
            "level": "info",
            "event": "run",
            "project": "demo",
            "status": "green",
            "files": 3,
        }
    ]

    log_event(tmp_path, "demo", "run", clock=FixedClock(moment), status="unchanged")
    assert len(read_events(path)) == 2


def test_rotation_removes_old_logs_only(tmp_path: Path) -> None:
    moment = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)
    old = tmp_path / "demo-20260101.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    recent = tmp_path / "demo-20261101.jsonl"
    recent.write_text("{}\n", encoding="utf-8")

    old_time = (moment - timedelta(days=40)).timestamp()
    os.utime(old, (old_time, old_time))
    recent_time = (moment - timedelta(days=1)).timestamp()
    os.utime(recent, (recent_time, recent_time))

    removed = purge_old_logs(tmp_path, now=moment, retention_days=30)

    assert removed == 1
    assert not old.exists()
    assert recent.exists()


def test_log_event_purges_on_write(tmp_path: Path) -> None:
    old = tmp_path / "demo-20250101.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    old_time = datetime(2025, 1, 1, tzinfo=UTC).timestamp()
    os.utime(old, (old_time, old_time))

    log_event(tmp_path, "demo", "run", clock=FixedClock(datetime(2026, 11, 2, tzinfo=UTC)))

    assert not old.exists()
