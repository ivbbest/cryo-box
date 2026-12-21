"""Retention tests: GFS, guard, trash and divergence."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryo_box.clock import compact_utc
from cryo_box.registry import LocalTarget, Retention
from cryo_box.retention import (
    IndexEntry,
    gfs_select,
    parse_index,
    prune_guard,
    prune_target,
    snapshot_name_matches,
)
from cryo_box.transport import TargetStore

MOMENT = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)


def _entry(
    snapshot: str,
    moment: datetime,
    payload: bytes = b"data",
    *,
    files: tuple[str, ...] = (),
) -> IndexEntry:
    return IndexEntry(
        snapshot=snapshot,
        verified_at=moment,
        sha256=hashlib.sha256(payload).hexdigest(),
        bytes=len(payload),
        target="disk",
        files=files,
    )


def _snapshot(index: int) -> str:
    return f"demo_{compact_utc(MOMENT - timedelta(days=index))}_gabcdef1"


def _policy(daily: int = 2, weekly: int = 2, monthly: int = 2) -> Retention:
    return Retention(daily=daily, weekly=weekly, monthly=monthly, prune=True)


def _store(tmp_path: Path) -> tuple[TargetStore, Path]:
    disk = tmp_path / "disk"
    store = TargetStore(
        "disk",
        LocalTarget(type="local", path=str(disk), enabled="always"),
        "demo",
    )
    root = disk / "demo"
    root.mkdir(parents=True)
    return store, root


def _write_snapshot(root: Path, snapshot: str, payload: bytes = b"data") -> None:
    (root / f"{snapshot}.7z").write_bytes(payload)
    (root / f"{snapshot}.7z.sha256").write_text(
        f"{hashlib.sha256(payload).hexdigest()}  {snapshot}.7z\n", encoding="utf-8"
    )


def _write_index(root: Path, entries: list[IndexEntry]) -> None:
    lines = []
    for entry in entries:
        lines.append(
            json.dumps(
                {
                    "version": 1,
                    "snapshot": entry.snapshot,
                    "target": "disk",
                    "status": "ok",
                    "verified_at": entry.verified_at.isoformat().replace("+00:00", "Z"),
                    "sha256": entry.sha256,
                    "bytes": entry.bytes,
                    "deleted": False,
                    "files": list(entry.files),
                }
            )
        )
    (root / "INDEX.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_gfs_select_keeps_daily_weekly_monthly_and_minimum() -> None:
    entries = tuple(_entry(_snapshot(index), MOMENT - timedelta(days=index)) for index in range(40))
    keep = gfs_select(entries, _policy(daily=3, weekly=2, monthly=2), now=MOMENT, keep_min=3)

    assert _snapshot(0) in keep
    assert _snapshot(1) in keep
    assert _snapshot(2) in keep
    assert len(keep) >= 3
    assert len(keep) < len(entries)


def test_guard_blocks_two_copies_stale_and_empty() -> None:
    two = (_entry(_snapshot(0), MOMENT), _entry(_snapshot(1), MOMENT - timedelta(days=1)))
    assert "need 3" in (prune_guard(two, now=MOMENT, keep_min=3, max_age_hours=72) or "")

    stale = tuple(
        _entry(_snapshot(index), MOMENT - timedelta(days=index + 1)) for index in range(5)
    )
    assert "older than" in (prune_guard(stale, now=MOMENT, keep_min=3, max_age_hours=12) or "")
    assert prune_guard((), now=MOMENT, keep_min=3, max_age_hours=72) == "empty index"


def test_name_mask_rejects_foreign_snapshots() -> None:
    assert snapshot_name_matches("demo_20261102T190000Z_gabcdef1", "demo") is True
    assert snapshot_name_matches("other_20261102T190000Z_gabcdef1", "demo") is False
    assert snapshot_name_matches("demo_backup.7z", "demo") is False


def test_parse_index_ignores_deleted_and_invalid() -> None:
    payload = "\n".join(
        [
            json.dumps(
                {
                    "snapshot": _snapshot(0),
                    "status": "ok",
                    "verified_at": MOMENT.isoformat(),
                    "sha256": "a" * 64,
                    "bytes": 1,
                }
            ),
            json.dumps({"snapshot": _snapshot(1), "status": "ok", "deleted": True}),
            "not json",
        ]
    )
    entries = parse_index(payload)
    assert len(entries) == 1
    assert entries[0].snapshot == _snapshot(0)


def test_prune_dry_run_does_not_delete(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        _write_snapshot(root, snapshot, f"data-{index}".encode())
        entries.append(_entry(snapshot, MOMENT - timedelta(days=index), f"data-{index}".encode()))
    _write_index(root, entries)

    result = prune_target(
        store,
        project="demo",
        policy=_policy(daily=1, weekly=1, monthly=1),
        now=MOMENT,
        apply=False,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "dry-run"
    assert result.delete
    assert all((root / f"{snapshot}.7z").is_file() for snapshot in result.delete)
    assert (root / "RETENTION.json").is_file()


def test_prune_apply_moves_to_trash_and_keeps_foreign(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        payload = f"data-{index}".encode()
        _write_snapshot(root, snapshot, payload)
        entries.append(_entry(snapshot, MOMENT - timedelta(days=index), payload))
    _write_index(root, entries)
    (root / "foreign.7z").write_bytes(b"do-not-touch")

    result = prune_target(
        store,
        project="demo",
        policy=_policy(daily=1, weekly=1, monthly=1),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "ok"
    assert result.run_id
    for snapshot in result.delete:
        assert not (root / f"{snapshot}.7z").exists()
        assert (root / "_trash" / result.run_id / f"{snapshot}.7z").is_file()
    assert (root / "foreign.7z").is_file()


def test_prune_partial_does_not_purge_the_recovery_window(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        payload = f"data-{index}".encode()
        _write_snapshot(root, snapshot, payload)
        entries.append(_entry(snapshot, MOMENT - timedelta(days=index), payload))
    _write_index(root, entries)
    (root / f"{_snapshot(5)}.7z").unlink()
    old_trash = root / "_trash" / "20200101T000000Z"
    old_trash.mkdir(parents=True)
    (old_trash / "old.7z").write_bytes(b"recoverable")

    result = prune_target(
        store,
        project="demo",
        policy=_policy(daily=1, weekly=1, monthly=1),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "partial"
    assert any("archive not found" in item for item in result.failed)
    assert old_trash.is_dir(), "a partial run must keep the old trash window"


def test_prune_apply_aborts_on_corrupt_kept_sidecar(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        payload = f"data-{index}".encode()
        _write_snapshot(root, snapshot, payload)
        entries.append(_entry(snapshot, MOMENT - timedelta(days=index), payload))
    _write_index(root, entries)
    (root / f"{_snapshot(0)}.7z.sha256").write_text("0" * 64 + "  wrong\n", encoding="utf-8")

    result = prune_target(
        store,
        project="demo",
        policy=_policy(),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "abort"
    assert "deep verify failed" in (result.reason or "")


def test_prune_apply_aborts_on_missing_kept_bundle(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    bundles: list[str] = []
    for index in range(6):
        moment = MOMENT - timedelta(days=index)
        snapshot = f"demo_{compact_utc(moment)}_g000000{index}"
        head = snapshot.rsplit("_g", 1)[1]
        payload = f"data-{index}".encode()
        _write_snapshot(root, snapshot, payload)
        bundle = f"repo_{head}.bundle"
        (root / bundle).write_bytes(b"bundle")
        (root / f"{bundle}.sha256").write_text(
            f"{hashlib.sha256(b'bundle').hexdigest()}  {bundle}\n", encoding="utf-8"
        )
        bundles.append(bundle)
        entries.append(_entry(snapshot, moment, payload, files=(f"{snapshot}.7z", bundle)))
    _write_index(root, entries)
    (root / bundles[0]).unlink()

    result = prune_target(
        store,
        project="demo",
        policy=_policy(),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "abort"
    assert "divergence: missing" in (result.reason or "")


def test_prune_apply_aborts_on_substituted_kept_bundle(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    bundles: list[str] = []
    for index in range(6):
        moment = MOMENT - timedelta(days=index)
        snapshot = f"demo_{compact_utc(moment)}_g000000{index}"
        head = snapshot.rsplit("_g", 1)[1]
        payload = f"data-{index}".encode()
        _write_snapshot(root, snapshot, payload)
        bundle = f"repo_{head}.bundle"
        (root / bundle).write_bytes(b"bundle")
        (root / f"{bundle}.sha256").write_text(
            f"{hashlib.sha256(b'bundle').hexdigest()}  {bundle}\n", encoding="utf-8"
        )
        bundles.append(bundle)
        entries.append(_entry(snapshot, moment, payload, files=(f"{snapshot}.7z", bundle)))
    _write_index(root, entries)
    (root / bundles[0]).write_bytes(b"substituted bundle")

    result = prune_target(
        store,
        project="demo",
        policy=_policy(),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "abort"
    assert "deep verify failed" in (result.reason or "")


def test_prune_aborts_on_divergence(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        _write_snapshot(root, snapshot, f"data-{index}".encode())
        entries.append(_entry(snapshot, MOMENT - timedelta(days=index), f"data-{index}".encode()))
    _write_index(root, entries)
    (root / f"{_snapshot(0)}.7z").unlink()

    result = prune_target(
        store,
        project="demo",
        policy=_policy(),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "abort"
    assert "divergence" in (result.reason or "")


def test_empty_target_is_not_touched(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    (root / "INDEX.jsonl").write_text("", encoding="utf-8")

    result = prune_target(
        store,
        project="demo",
        policy=_policy(),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "skip"
    assert result.delete == ()


def test_dry_run_until_forces_dry_run(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        snapshot = _snapshot(index)
        _write_snapshot(root, snapshot, f"data-{index}".encode())
        entries.append(_entry(snapshot, MOMENT - timedelta(days=index), f"data-{index}".encode()))
    _write_index(root, entries)

    result = prune_target(
        store,
        project="demo",
        policy=_policy(daily=1, weekly=1, monthly=1),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
        dry_run_until=(MOMENT + timedelta(days=1)).date(),
    )

    assert result.dry_run is True
    assert result.delete
    assert all((root / f"{snapshot}.7z").is_file() for snapshot in result.delete)


def test_layered_snapshots_are_verified_and_pruned_with_bundles(tmp_path: Path) -> None:
    store, root = _store(tmp_path)
    entries = []
    for index in range(6):
        moment = MOMENT - timedelta(days=index)
        snapshot = f"demo_{compact_utc(moment)}_g000000{index}"
        head = snapshot.rsplit("_g", 1)[1]
        payload = f"data-{index}".encode()
        (root / f"{snapshot}_source.7z").write_bytes(payload)
        (root / f"{snapshot}_source.7z.sha256").write_text(
            f"{hashlib.sha256(payload).hexdigest()}  {snapshot}_source.7z\n", encoding="utf-8"
        )
        (root / f"{snapshot}_state.7z").write_bytes(b"state")
        (root / f"{snapshot}_state.7z.sha256").write_text(
            f"{hashlib.sha256(b'state').hexdigest()}  {snapshot}_state.7z\n",
            encoding="utf-8",
        )
        (root / f"repo_{head}.bundle").write_bytes(b"bundle")
        (root / f"repo_{head}.bundle.sha256").write_text(
            f"{hashlib.sha256(b'bundle').hexdigest()}  repo_{head}.bundle\n", encoding="utf-8"
        )
        entries.append(
            IndexEntry(
                snapshot=snapshot,
                verified_at=moment,
                sha256=hashlib.sha256(payload).hexdigest(),
                bytes=len(payload),
                target="disk",
                files=(f"{snapshot}_source.7z", f"{snapshot}_state.7z", f"repo_{head}.bundle"),
            )
        )
    _write_index(root, entries)

    result = prune_target(
        store,
        project="demo",
        policy=_policy(daily=1, weekly=1, monthly=1),
        now=MOMENT,
        apply=True,
        keep_min=3,
        max_age_hours=72,
    )

    assert result.status == "ok", (result.reason, result.failed)
    assert result.delete
    for snapshot in result.delete:
        head = snapshot.rsplit("_g", 1)[1]
        assert not (root / f"{snapshot}_source.7z").exists()
        assert (root / "_trash" / result.run_id / f"{snapshot}_source.7z").is_file()
        assert not (root / f"repo_{head}.bundle").exists()

    kept = [snapshot for snapshot in result.keep if snapshot not in result.delete]
    assert kept
    for snapshot in kept:
        head = snapshot.rsplit("_g", 1)[1]
        assert (root / f"repo_{head}.bundle").is_file()


def test_disabled_local_target_is_skipped(tmp_path: Path) -> None:
    disk = tmp_path / "disk"
    store = TargetStore(
        "disk",
        LocalTarget(type="local", path=str(disk), enabled="never"),
        "demo",
    )
    result = prune_target(
        store,
        project="demo",
        policy=_policy(),
        now=MOMENT,
        apply=True,
        keep_min=1,
        max_age_hours=72,
    )
    assert result.status == "skip"
    assert result.reason == "target is disabled"
