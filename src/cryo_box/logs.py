"""Structured JSONL logs with 30-day rotation."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryo_box.clock import Clock, utc_now
from cryo_box.manifest import append_private

RETENTION_DAYS = 30
PRIVATE_FILE_MODE = 0o600


def _log_path(logs_dir: Path, project: str, moment: datetime) -> Path:
    day = moment.astimezone(UTC).strftime("%Y%m%d")
    return logs_dir / f"{project}-{day}.jsonl"


def purge_old_logs(
    logs_dir: Path,
    *,
    now: datetime | None = None,
    retention_days: int = RETENTION_DAYS,
) -> int:
    """Remove *.jsonl logs older than retention_days."""
    if not logs_dir.is_dir():
        return 0
    reference = (now or utc_now()).timestamp()
    cutoff = reference - retention_days * 86400
    removed = 0
    for path in logs_dir.glob("*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def log_event(
    logs_dir: Path,
    project: str,
    event: str,
    *,
    level: str = "info",
    clock: Clock | None = None,
    **fields: Any,
) -> Path:
    """Append one JSON object to the project's daily log."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    moment = utc_now(clock)
    purge_old_logs(logs_dir, now=moment)
    path = _log_path(logs_dir, project, moment)
    record = {
        "ts": moment.isoformat().replace("+00:00", "Z"),
        "level": level,
        "event": event,
        "project": project,
        **fields,
    }
    append_private(path, json.dumps(record, ensure_ascii=False) + "\n")
    return path


def read_events(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL log file for tests and diagnostics."""
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def ensure_old_log(path: Path, days: int = RETENTION_DAYS) -> None:
    """Backdate a log file for rotation tests."""
    old = time.time() - (days + 1) * 86400
    os.utime(path, (old, old))
