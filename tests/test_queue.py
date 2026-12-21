"""Tests for the SQLite job queue."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cryo_box.queue import (
    PRIORITY_CLOSING,
    PRIORITY_MANUAL,
    BackpressureError,
    QueueStore,
)


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def test_priority_order(tmp_path: Path) -> None:
    queue = QueueStore(tmp_path)
    queue.enqueue("low", priority=PRIORITY_MANUAL)
    queue.enqueue("high", priority=PRIORITY_CLOSING)

    job = queue.claim("worker")

    assert job is not None
    assert job["project"] == "high"


def test_one_running_job_per_project(tmp_path: Path) -> None:
    queue = QueueStore(tmp_path)
    queue.enqueue("demo")
    queue.enqueue("demo")

    first = queue.claim("worker-1")
    second = queue.claim("worker-2")

    assert first is not None
    assert first["project"] == "demo"
    assert second is None
    assert queue.counts()["running"] == 1
    assert queue.counts()["queued"] == 1


def test_parallel_claims_are_unique(tmp_path: Path) -> None:
    queue = QueueStore(tmp_path)
    for index in range(5):
        queue.enqueue(f"project-{index}")

    def claim() -> str | None:
        local = QueueStore(tmp_path)
        job = local.claim("worker")
        return str(job["project"]) if job else None

    with ThreadPoolExecutor(max_workers=5) as pool:
        projects = list(pool.map(lambda _: claim(), range(5)))

    assert len(set(projects)) == 5
    assert all(project is not None for project in projects)
    assert queue.counts()["running"] == 5


def test_lease_expiry_returns_job_to_queue(tmp_path: Path) -> None:
    moment = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)
    queue = QueueStore(tmp_path)
    queue.enqueue("demo", clock=FixedClock(moment))
    job = queue.claim("worker", clock=FixedClock(moment))
    assert job is not None

    expired = queue.expire_leases(
        ttl_minutes=30,
        clock=FixedClock(moment + timedelta(minutes=31)),
    )

    assert expired == 1
    assert queue.counts()["queued"] == 1
    assert queue.counts()["running"] == 0


def test_failure_retries_then_dead(tmp_path: Path) -> None:
    moment = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)
    clock = FixedClock(moment)
    queue = QueueStore(tmp_path)
    queue.enqueue("demo", clock=clock)

    for attempt in range(3):
        clock.moment = moment + timedelta(minutes=10 * attempt)
        job = queue.claim("worker", clock=clock)
        assert job is not None
        status = queue.fail(int(job["id"]), f"error {attempt}", clock=clock)
        assert status == ("dead" if attempt == 2 else "queued")
        # the job is not reclaimed before the backoff expires
        assert queue.claim("another", clock=clock) is None

    assert queue.counts()["dead"] == 1
    assert queue.list_jobs()[0]["attempts"] == 3


def test_backpressure_refuses_background_work(tmp_path: Path) -> None:
    queue = QueueStore(tmp_path)
    for index in range(50):
        queue.enqueue(f"p{index}")

    with pytest.raises(BackpressureError):
        queue.enqueue("background", background=True)


def test_heartbeat_and_finish(tmp_path: Path) -> None:
    queue = QueueStore(tmp_path)
    queue.enqueue("demo")
    job = queue.claim("worker")
    assert job is not None
    queue.heartbeat(int(job["id"]))
    queue.finish(int(job["id"]), status="ok", snapshot="demo_snapshot")

    stored = queue.list_jobs()[0]
    assert stored["status"] == "ok"
    assert stored["snapshot"] == "demo_snapshot"
    assert stored["heartbeat_at"] is None


def test_v1_queue_is_migrated_with_retry_column(tmp_path: Path) -> None:
    import sqlite3

    with sqlite3.connect(tmp_path / "queue.db") as connection:
        connection.executescript(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 5,
                status TEXT NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'running', 'ok', 'failed', 'dead')),
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                heartbeat_at TEXT,
                worker TEXT,
                snapshot TEXT,
                error TEXT
            );
            PRAGMA user_version=1;
            """
        )

    queue = QueueStore(tmp_path)
    queue.enqueue("demo")
    job = queue.claim("worker")
    assert job is not None
    with sqlite3.connect(tmp_path / "queue.db") as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute("SELECT retry_after FROM jobs").fetchone()[0] is None
