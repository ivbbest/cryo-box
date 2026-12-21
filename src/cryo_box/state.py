"""SQLite state and last_run.json."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from cryo_box.manifest import write_private

SCHEMA_VERSION = 2
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    snapshot TEXT,
    status TEXT NOT NULL,
    tree_hash TEXT,
    created_at TEXT NOT NULL,
    sha256 TEXT,
    bytes_arch INTEGER,
    message TEXT,
    targets TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_project_id ON runs(project, id DESC);
"""


class StateError(Exception):
    """The state database cannot be read or written."""


def _format_targets(targets: Iterable[str] | None) -> str | None:
    if targets is None:
        return None
    return ",".join(sorted({name for name in targets if name}))


def delivered_targets(record: dict[str, object] | None) -> set[str]:
    """Return the target names a successful run delivered to.

    Records written before schema v2 have no ``targets`` column; an empty set
    forces one fresh snapshot after an upgrade instead of freezing a target.
    """
    if not record:
        return set()
    raw = record.get("targets")
    if not isinstance(raw, str) or not raw:
        return set()
    return {name for name in raw.split(",") if name}


def _restrict_dir(path: Path) -> None:
    with suppress(OSError):
        os.chmod(path, PRIVATE_DIR_MODE)


def _restrict_file(path: Path) -> None:
    with suppress(OSError):
        if path.exists():
            os.chmod(path, PRIVATE_FILE_MODE)


class StateStore:
    """Small SQLite store for run history plus a human-readable last_run.json."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        _restrict_dir(self.directory)
        self.db_path = directory / "state.db"
        self.last_run_path = directory / "last_run.json"
        self._initialize()
        self._restrict_files()

    def _restrict_files(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            _restrict_file(self.db_path.with_name(self.db_path.name + suffix))
        _restrict_file(self.last_run_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            yield connection
            connection.commit()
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
                        connection.execute("ALTER TABLE runs ADD COLUMN targets TEXT")
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version > SCHEMA_VERSION:
                    raise StateError(f"state.db version {version} is newer than {SCHEMA_VERSION}")
        except sqlite3.Error as exc:
            raise StateError(f"cannot initialize state.db: {exc}") from exc

    def record_run(
        self,
        *,
        project: str,
        status: str,
        created_at: str,
        tree_hash: str | None = None,
        snapshot: str | None = None,
        sha256: str | None = None,
        bytes_arch: int | None = None,
        targets: Iterable[str] | None = None,
        message: str | None = None,
    ) -> dict[str, object]:
        delivered = _format_targets(targets)
        record: dict[str, object] = {
            "project": project,
            "status": status,
            "created_at": created_at,
            "tree_hash": tree_hash,
            "snapshot": snapshot,
            "sha256": sha256,
            "bytes_arch": bytes_arch,
            "targets": delivered,
            "message": message,
        }
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO runs
                        (project, snapshot, status, tree_hash, created_at,
                         sha256, bytes_arch, message, targets)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        project,
                        snapshot,
                        status,
                        tree_hash,
                        created_at,
                        sha256,
                        bytes_arch,
                        message,
                        delivered,
                    ),
                )
        except sqlite3.Error as exc:
            raise StateError(f"cannot record run: {exc}") from exc
        try:
            self._write_last_run(record)
        except OSError as exc:
            raise StateError(f"cannot write last_run.json: {exc}") from exc
        self._restrict_files()
        return record

    def last_run(self, project: str) -> dict[str, object] | None:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM runs WHERE project = ? ORDER BY id DESC LIMIT 1",
                    (project,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise StateError(f"cannot read last run: {exc}") from exc
        return dict(row) if row is not None else None

    def last_success(self, project: str) -> dict[str, object] | None:
        """Return the latest delivered (green) run with a real snapshot.

        Only this record may satisfy ``--if-changed``. A red, skipped or
        unchanged attempt must never freeze the project.
        """
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    SELECT * FROM runs
                    WHERE project = ?
                      AND status = 'green'
                      AND tree_hash IS NOT NULL
                      AND snapshot IS NOT NULL
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (project,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise StateError(f"cannot read last successful run: {exc}") from exc
        return dict(row) if row is not None else None

    def _write_last_run(self, record: dict[str, object]) -> None:
        data: dict[str, object] = {}
        if self.last_run_path.is_file():
            try:
                loaded = json.loads(self.last_run_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}
        data[str(record["project"])] = record
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        write_private(self.last_run_path, payload)
