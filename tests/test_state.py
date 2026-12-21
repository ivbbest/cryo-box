"""Tests for SQLite state and last_run.json."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from cryo_box.state import StateStore


def test_record_and_read_last_run(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    store.record_run(
        project="demo",
        status="green",
        created_at="2026-11-02T19:00:00Z",
        tree_hash="abc",
        snapshot="demo_20261102T190000Z_g1234567",
        sha256="deadbeef",
        bytes_arch=42,
    )

    last = store.last_run("demo")

    assert last is not None
    assert last["status"] == "green"
    assert last["tree_hash"] == "abc"
    assert last["bytes_arch"] == 42
    assert store.last_run("other") is None

    data = json.loads((tmp_path / "state" / "last_run.json").read_text(encoding="utf-8"))
    assert data["demo"]["snapshot"] == "demo_20261102T190000Z_g1234567"

    with sqlite3.connect(tmp_path / "state" / "state.db") as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_latest_run_wins(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    store.record_run(
        project="demo",
        status="green",
        created_at="2026-11-02T19:00:00Z",
        tree_hash="first",
    )
    store.record_run(
        project="demo",
        status="unchanged",
        created_at="2026-11-02T20:00:00Z",
        tree_hash="first",
    )

    last = store.last_run("demo")
    assert last is not None
    assert last["status"] == "unchanged"
    assert last["created_at"] == "2026-11-02T20:00:00Z"


def test_state_survives_reopen(tmp_path: Path) -> None:
    StateStore(tmp_path / "state").record_run(
        project="demo",
        status="green",
        created_at="2026-11-02T19:00:00Z",
        tree_hash="persisted",
    )

    reopened = StateStore(tmp_path / "state")
    last = reopened.last_run("demo")
    assert last is not None
    assert last["tree_hash"] == "persisted"


def test_v1_database_is_migrated_with_targets_column(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    with sqlite3.connect(directory / "state.db") as connection:
        connection.executescript(
            """
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT NOT NULL,
                snapshot TEXT,
                status TEXT NOT NULL,
                tree_hash TEXT,
                created_at TEXT NOT NULL,
                sha256 TEXT,
                bytes_arch INTEGER,
                message TEXT
            );
            PRAGMA user_version=1;
            """
        )

    store = StateStore(directory)
    store.record_run(
        project="demo",
        status="green",
        created_at="2026-11-03T12:00:00Z",
        tree_hash="abc",
        snapshot="demo_20261103T120000Z_g0000000",
        targets=["disk"],
    )

    last = store.last_success("demo")
    assert last is not None
    assert last["targets"] == "disk"
    with sqlite3.connect(directory / "state.db") as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
