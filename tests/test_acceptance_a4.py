"""Explicit acceptance tests for stage 3 retention refusals (T2/T3/T13/T16/T22)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryo_box.clock import compact_utc
from cryo_box.registry import LocalTarget, Retention
from cryo_box.retention import IndexEntry, prune_guard, prune_target
from cryo_box.transport import TargetStore

NOW = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)
POLICY = Retention(daily=1, weekly=1, monthly=1, prune=True)


def _snapshot(index: int) -> str:
    return f"demo_{compact_utc(NOW - timedelta(days=index))}_gabcdef1"


def _entry(index: int, *, days_old: int | None = None) -> IndexEntry:
    moment = NOW - timedelta(days=days_old if days_old is not None else index)
    return IndexEntry(_snapshot(index), moment, "a" * 64, 1, "disk")


def _store(tmp_path: Path) -> tuple[TargetStore, Path]:
    store = TargetStore(
        "disk",
        LocalTarget(type="local", path=str(tmp_path / "disk"), enabled="always"),
        "demo",
    )
    root = tmp_path / "disk" / "demo"
    root.mkdir(parents=True)
    return store, root


def _write_index(root: Path, entries: list[IndexEntry]) -> None:
    lines = [
        json.dumps(
            {
                "snapshot": entry.snapshot,
                "target": "disk",
                "status": "ok",
                "verified_at": entry.verified_at.isoformat().replace("+00:00", "Z"),
                "sha256": entry.sha256,
                "bytes": entry.bytes,
                "deleted": False,
            }
        )
        for entry in entries
    ]
    (root / "INDEX.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_t2_two_snapshots_abort() -> None:
    entries = (_entry(0), _entry(1))
    assert "need 3" in (prune_guard(entries, now=NOW, keep_min=3, max_age_hours=72) or "")


def test_t3_stale_latest_aborts() -> None:
    entries = tuple(_entry(index, days_old=index + 4) for index in range(5))
    assert "older than" in (prune_guard(entries, now=NOW, keep_min=3, max_age_hours=72) or "")


def test_t13_empty_target_is_not_touched(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    (root / "INDEX.jsonl").write_text("", encoding="utf-8")

    result = prune_target(
        store,
        project="demo",
        policy=POLICY,
        now=NOW,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "skip"
    assert result.delete == ()


def test_t16_foreign_file_is_untouched(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        (root / f"{snapshot}.7z").write_bytes(b"x")
        (root / f"{snapshot}.7z.sha256").write_text("x\n", encoding="utf-8")
        entries.append(IndexEntry(snapshot, NOW - timedelta(days=index), "a" * 64, 1, "disk"))
    _write_index(root, entries)
    (root / "foreign.7z").write_bytes(b"foreign")

    prune_target(
        store,
        project="demo",
        policy=POLICY,
        now=NOW,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert (root / "foreign.7z").is_file()


def test_t22_missing_indexed_object_is_divergence(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        (root / f"{snapshot}.7z").write_bytes(b"x")
        entries.append(IndexEntry(snapshot, NOW - timedelta(days=index), "a" * 64, 1, "disk"))
    _write_index(root, entries)
    (root / f"{_snapshot(0)}.7z").unlink()

    result = prune_target(
        store,
        project="demo",
        policy=POLICY,
        now=NOW,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "abort"
    assert "divergence" in (result.reason or "")
