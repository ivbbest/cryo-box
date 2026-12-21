"""Tests for the legacy plain-bundle inventory."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from cryo_box.inventory import BundleRow, classify, collect, live_bundle_references
from cryo_box.registry import LocalTarget, Project, Registry
from cryo_box.transport import S3Target, TargetStore, TransportError

INDEX_WITH_FILES = {
    "snapshot": "demo_20260101T000000Z_gaaaaaaa",
    "verified_at": "2026-01-01T00:00:00Z",
    "sha256": "0" * 64,
    "bytes": 10,
    "target": "s3",
    "files": ["demo_20260101T000000Z_gaaaaaaa.7z", "repo_aaaaaaa.bundle"],
}
INDEX_SNAPSHOT_ONLY = {
    "snapshot": "demo_20260102T000000Z_gbbbbbbb",
    "verified_at": "2026-01-02T00:00:00Z",
    "sha256": "1" * 64,
    "bytes": 10,
    "target": "s3",
}
INDEX_DELETED = {
    **INDEX_WITH_FILES,
    "snapshot": "demo_20260103T000000Z_gccccccc",
    "deleted": True,
    "files": ["repo_ccccccc.bundle"],
}


def _index(*entries: dict[str, object]) -> str:
    return "\n".join(json.dumps(entry) for entry in entries) + "\n"


def test_references_cover_files_and_snapshot_suffix() -> None:
    payload = _index(INDEX_WITH_FILES, INDEX_SNAPSHOT_ONLY, INDEX_DELETED) + "not json\n"

    assert live_bundle_references(payload) == {
        "repo_aaaaaaa.bundle",
        "repo_bbbbbbb.bundle",
    }


def test_classify_marks_orphans_and_encrypted_counterparts() -> None:
    names = (
        "repo_aaaaaaa.bundle",
        "repo_aaaaaaa.bundle.7z",
        "repo_ddddddd.bundle",
        "demo_20260101T000000Z_gaaaaaaa.7z",
    )

    rows = classify("demo", "s3", names, _index(INDEX_WITH_FILES))

    assert rows == [
        BundleRow("demo", "s3", "repo_aaaaaaa.bundle", referenced=True, encrypted=True),
        BundleRow("demo", "s3", "repo_ddddddd.bundle", referenced=False, encrypted=False),
    ]


def test_classify_ignores_non_bundle_objects() -> None:
    rows = classify("demo", "mail", ("repo_aaaaaaa.bundle.7z", "INDEX.jsonl"), "")

    assert rows == []


def test_strict_listing_surfaces_backend_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    target = S3Target(
        type="s3",
        provider="Other",
        endpoint="http://127.0.0.1:1",
        region="us-east-1",
        bucket="b",
        upload_key_env="S3_RW_KEY",
        prune_key_env="S3_ADMIN_KEY",
        root="r",
    )
    store = TargetStore(
        "s3",
        target,
        "demo",
        environ={"S3_RW_KEY": "key", "S3_RW_SECRET": "secret"},
        rclone="/bin/true",
    )

    def fake(rclone: str, args: object, *, env: object, timeout: float = 0) -> object:
        return subprocess.CompletedProcess([], 1, "", "503 transient backend error")

    monkeypatch.setattr("cryo_box.transport._run_rclone", fake)

    with pytest.raises(TransportError, match="transient"):
        store.list_files(strict=True)
    assert store.list_files() == ()


def test_collect_scans_local_targets(tmp_path: Path) -> None:
    project_dir = tmp_path / "demo"
    project_dir.mkdir()
    (project_dir / "repo_aaaaaaa.bundle").write_text("legacy")
    (project_dir / "repo_aaaaaaa.bundle.7z").write_text("encrypted")
    (project_dir / "INDEX.jsonl").write_text(_index(INDEX_WITH_FILES))
    registry = Registry(
        targets={"disk": LocalTarget(type="local", path=str(tmp_path))},
        projects={"demo": Project(path=str(tmp_path), include=["*"], targets=["disk"])},
    )

    rows, errors = collect(registry)

    assert errors == []
    assert rows == [
        BundleRow("demo", "disk", "repo_aaaaaaa.bundle", referenced=True, encrypted=True)
    ]
