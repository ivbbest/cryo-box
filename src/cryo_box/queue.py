"""SQLite job queue with priorities, retries and a 30-minute lease."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryo_box.clock import Clock, iso_utc, utc_now

SCHEMA_VERSION = 2
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
PRIORITY_CLOSING = 10
PRIORITY_CATCHUP = 8
PRIORITY_MANUAL = 5
PRIORITY_BACKGROUND = 3
MAX_ATTEMPTS = 3
BACKPRESSURE_LIMIT = 50
LEASE_TTL_MINUTES = 30
RETRY_DELAY_MINUTES = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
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
    retry_after TEXT,
    worker TEXT,
    snapshot TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status_priority
    ON jobs(status, priority DESC, id ASC);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_per_project
    ON jobs(project) WHERE status = 'running';
"""


class QueueError(Exception):
    """Queue cannot be opened or updated."""


class BackpressureError(QueueError):
    """Background work is refused while the queue is too large."""


class QueueStore:
    """Durable job queue in one SQLite file."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        with suppress(OSError):
            directory.chmod(PRIVATE_DIR_MODE)
        self.db_path = directory / "queue.db"
        self._initialize()
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.db_path.with_name(self.db_path.name + suffix)
            with suppress(OSError):
                if path.exists():
                    path.chmod(PRIVATE_FILE_MODE)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.db_path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        try:
            with self._connect() as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    connection.executescript(_SCHEMA)
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version < SCHEMA_VERSION:
                    if version < 2:
                        connection.execute("ALTER TABLE jobs ADD COLUMN retry_after TEXT")
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version > SCHEMA_VERSION:
                    raise QueueError(f"queue.db version {version} is newer than {SCHEMA_VERSION}")
        except sqlite3.Error as exc:
            raise QueueError(f"cannot initialize queue.db: {exc}") from exc

    def enqueue(
        self,
        project: str,
        *,
        priority: int = PRIORITY_MANUAL,
        background: bool = False,
        clock: Clock | None = None,
    ) -> int:
        if background and self.counts()["queued"] >= BACKPRESSURE_LIMIT:
            raise BackpressureError(
                f"queue is full ({BACKPRESSURE_LIMIT} queued); background job refused"
            )
        created_at = iso_utc(utc_now(clock))
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO jobs (project, priority, status, created_at, max_attempts)
                    VALUES (?, ?, 'queued', ?, ?)
                    """,
                    (project, priority, created_at, MAX_ATTEMPTS),
                )
                if cursor.lastrowid is None:
                    raise QueueError("enqueue returned no row id")
                return int(cursor.lastrowid)
        except sqlite3.Error as exc:
            raise QueueError(f"cannot enqueue job: {exc}") from exc

    def claim(self, worker: str, *, clock: Clock | None = None) -> dict[str, object] | None:
        self.expire_leases(clock=clock)
        now = iso_utc(utc_now(clock))
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'queued'
                      AND (retry_after IS NULL OR retry_after <= ?)
                      AND project NOT IN (
                          SELECT project FROM jobs WHERE status = 'running'
                      )
                    ORDER BY priority DESC, id ASC
                    LIMIT 1
                    """,
                    (now,),
                ).fetchone()
                if row is None:
                    connection.execute("COMMIT")
                    return None
                connection.execute(
                    """
                    UPDATE jobs
                    SET status = 'running', worker = ?, started_at = ?, heartbeat_at = ?,
                        finished_at = NULL, retry_after = NULL, error = NULL
                    WHERE id = ? AND status = 'queued'
                    """,
                    (worker, now, now, row["id"]),
                )
                connection.execute("COMMIT")
                job = dict(row)
                job.update(status="running", worker=worker, started_at=now, heartbeat_at=now)
                return job
        except sqlite3.Error as exc:
            raise QueueError(f"cannot claim job: {exc}") from exc

    def heartbeat(self, job_id: int, *, clock: Clock | None = None) -> None:
        now = iso_utc(utc_now(clock))
        try:
            with self._connect() as connection:
                connection.execute(
                    "UPDATE jobs SET heartbeat_at = ? WHERE id = ? AND status = 'running'",
                    (now, job_id),
                )
        except sqlite3.Error as exc:
            raise QueueError(f"cannot update heartbeat: {exc}") from exc

    def finish(
        self,
        job_id: int,
        *,
        status: str,
        snapshot: str | None = None,
        error: str | None = None,
        worker: str | None = None,
        clock: Clock | None = None,
    ) -> None:
        if status not in {"ok", "failed", "dead"}:
            raise QueueError(f"invalid finish status: {status}")
        now = iso_utc(utc_now(clock))
        query = """
            UPDATE jobs
            SET status = ?, snapshot = ?, error = ?, finished_at = ?,
                worker = NULL, heartbeat_at = NULL, retry_after = NULL
            WHERE id = ?
        """
        params: tuple[object, ...] = (status, snapshot, error, now, job_id)
        if worker is not None:
            query = query.replace(
                "WHERE id = ?", "WHERE id = ? AND status = 'running' AND worker = ?"
            )
            params = (*params, worker)
        try:
            with self._connect() as connection:
                cursor = connection.execute(query, params)
                if worker is not None and cursor.rowcount == 0:
                    raise QueueError(f"stale worker for job {job_id}")
        except sqlite3.Error as exc:
            raise QueueError(f"cannot finish job: {exc}") from exc

    def fail(
        self,
        job_id: int,
        error: str,
        *,
        worker: str | None = None,
        clock: Clock | None = None,
    ) -> str:
        """Record a failure; return queued or dead after retry exhaustion."""
        moment = utc_now(clock)
        now = iso_utc(moment)
        try:
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT attempts, max_attempts, status, worker FROM jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    connection.execute("COMMIT")
                    raise QueueError(f"job not found: {job_id}")
                if worker is not None and (row["status"] != "running" or row["worker"] != worker):
                    connection.execute("ROLLBACK")
                    raise QueueError(f"stale worker for job {job_id}")
                attempts = int(row["attempts"]) + 1
                status = "dead" if attempts >= int(row["max_attempts"]) else "queued"
                retry_after = (
                    None
                    if status == "dead"
                    else iso_utc(moment + timedelta(minutes=RETRY_DELAY_MINUTES * attempts))
                )
                connection.execute(
                    """
                    UPDATE jobs
                    SET attempts = ?, status = ?, error = ?, retry_after = ?,
                        finished_at = CASE WHEN ? = 'dead' THEN ? ELSE NULL END,
                        worker = NULL, heartbeat_at = NULL, started_at = NULL
                    WHERE id = ?
                    """,
                    (attempts, status, error, retry_after, status, now, job_id),
                )
                connection.execute("COMMIT")
                return status
        except sqlite3.Error as exc:
            raise QueueError(f"cannot fail job: {exc}") from exc

    def expire_leases(
        self,
        *,
        ttl_minutes: int = LEASE_TTL_MINUTES,
        clock: Clock | None = None,
    ) -> int:
        now = iso_utc(utc_now(clock))
        cutoff = iso_utc(utc_now(clock) - timedelta(minutes=ttl_minutes))
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    UPDATE jobs
                    SET attempts = attempts + 1,
                        status = CASE
                            WHEN attempts + 1 >= max_attempts THEN 'dead'
                            ELSE 'queued'
                        END,
                        finished_at = CASE
                            WHEN attempts + 1 >= max_attempts THEN ?
                            ELSE NULL
                        END,
                        worker = NULL, heartbeat_at = NULL,
                        started_at = NULL, retry_after = NULL,
                        error = COALESCE(error, 'lease expired')
                    WHERE status = 'running' AND heartbeat_at < ?
                    """,
                    (now, cutoff),
                )
                return cursor.rowcount
        except sqlite3.Error as exc:
            raise QueueError(f"cannot expire leases: {exc}") from exc

    def counts(self) -> dict[str, int]:
        result = {"queued": 0, "running": 0, "ok": 0, "failed": 0, "dead": 0}
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT status, COUNT(*) AS count FROM jobs GROUP BY status"
                ).fetchall()
        except sqlite3.Error as exc:
            raise QueueError(f"cannot read counts: {exc}") from exc
        for row in rows:
            result[str(row["status"])] = int(row["count"])
        return result

    def list_jobs(self, *, limit: int = 50) -> list[dict[str, object]]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        except sqlite3.Error as exc:
            raise QueueError(f"cannot list jobs: {exc}") from exc
        return [dict(row) for row in rows]

    def claimable(self) -> list[str]:
        """Projects that have at least one queued job and none running."""
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT DISTINCT project FROM jobs
                    WHERE status = 'queued'
                      AND project NOT IN (
                          SELECT project FROM jobs WHERE status = 'running'
                      )
                    ORDER BY project
                    """
                ).fetchall()
        except sqlite3.Error as exc:
            raise QueueError(f"cannot read claimable projects: {exc}") from exc
        return [str(row["project"]) for row in rows]


def now_utc() -> datetime:
    """Expose a UTC now helper for tests and callers."""
    return datetime.now(UTC)
