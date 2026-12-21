"""Metadata publishing must not be skipped by same-size transfers."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from cryo_box.manifest import FileHashes, hash_file
from cryo_box.registry import LocalTarget, S3Target, WebdavTarget
from cryo_box.transport import TargetStore, TransportError

PLACEHOLDER = "not-a-real-secret"


def _s3_store() -> TargetStore:
    target = S3Target(
        type="s3",
        provider="Other",
        endpoint="https://example.invalid",
        region="us-east-1",
        bucket="cryo-box",
        upload_key_env="S3_RW_KEY",
        prune_key_env="S3_ADMIN_KEY",
        root="root",
    )
    return TargetStore(
        "s3",
        target,
        "demo",
        environ={"S3_RW_KEY": "ACCESS", "S3_RW_SECRET": PLACEHOLDER},
        rclone="/bin/true",
    )


LATEST = {"snapshot": "demo_20260101T000000Z_g1234567", "targets": ["disk"]}


def test_write_text_forces_transfer_with_ignore_times(
    monkeypatch,
) -> None:
    captured: list[list[str]] = []

    def fake_run(rclone, args, *, env, timeout=1200.0):  # type: ignore[no-untyped-def]
        captured.append(list(args))
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("cryo_box.transport._run_rclone", fake_run)
    target = WebdavTarget(
        type="webdav",
        url="https://example.invalid/",
        user="user@example.invalid",
        password_env="TEST_PASSWORD",
        root="/My-AI-Projects",
    )
    store = TargetStore(
        "mail",
        target,
        "demo",
        environ={"TEST_PASSWORD": "not-a-real-secret"},
        rclone="/bin/true",
    )

    store.write_text("LATEST.json", "{}\n")

    assert captured
    assert captured[0][0] == "copyto"
    assert "--ignore-times" in captured[0]


def test_publish_files_forces_transfer_with_ignore_times(tmp_path: Path, monkeypatch) -> None:
    """Re-encrypting the same snapshot name must overwrite, not skip by size."""
    captured: list[list[str]] = []

    def fake_run(rclone, args, *, env, timeout=1200.0):  # type: ignore[no-untyped-def]
        captured.append(list(args))
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("cryo_box.transport._run_rclone", fake_run)
    target = WebdavTarget(
        type="webdav",
        url="https://example.invalid/",
        user="user@example.invalid",
        password_env="TEST_PASSWORD",
        root="/My-AI-Projects",
    )
    store = TargetStore(
        "mail",
        target,
        "demo",
        environ={"TEST_PASSWORD": "not-a-real-secret"},
        rclone="/bin/true",
    )
    monkeypatch.setattr(store, "_verify_file", lambda *args, **kwargs: None)
    source = tmp_path / "demo_20260101T000000Z_g1234567.7z"
    source.write_bytes(b"payload")

    result = store.publish_files({str(source): hash_file(source)})

    assert result.status == "ok"
    assert captured
    assert captured[0][0] == "copyto"
    assert "--ignore-times" in captured[0]


def test_append_index_detects_dropped_event(tmp_path: Path, monkeypatch) -> None:
    """A tombstone lost by the backend must fail instead of passing as written."""
    store = TargetStore(
        "disk",
        LocalTarget(type="local", path=str(tmp_path / "disk"), enabled="always"),
        "demo",
    )
    root = tmp_path / "disk" / "demo"
    root.mkdir(parents=True)
    (root / "INDEX.jsonl").write_text('{"snapshot": "old", "status": "ok"}\n', encoding="utf-8")

    real_write = store.write_text

    def drop_append(filename: str, payload: str) -> None:
        # Keep only the pre-existing line: the appended tombstone disappears.
        real_write(filename, payload[: payload.index("\n") + 1])

    monkeypatch.setattr(store, "write_text", drop_append)

    with pytest.raises(TransportError, match="read-back"):
        store.append_index({"snapshot": "demo_20260101T000000Z_g1234567", "deleted": True})


def test_multipart_etag_is_not_compared_as_the_object_md5(monkeypatch) -> None:
    payload = json.dumps({"Hashes": {"md5": "a" * 32 + "-11"}, "Size": 4})

    def fake_run(rclone, args, *, env, timeout=1200.0):  # type: ignore[no-untyped-def]
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr("cryo_box.transport._run_rclone", fake_run)
    store = _s3_store()
    expected = FileHashes(sha256="0" * 64, md5="b" * 32, size=4)

    assert store._verify_file("big.7z", expected, source_dir=Path(".")) is None

    wrong = FileHashes(sha256="0" * 64, md5="b" * 32, size=5)
    result = store._verify_file("big.7z", wrong, source_dir=Path("."))

    assert result is not None
    assert result.status == "fail"
    assert "multipart" in result.detail


def test_publish_metadata_detects_stale_latest(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "disk"
    root.mkdir()
    target = LocalTarget(type="local", path=str(root), enabled="always")
    store = TargetStore("disk", target, "demo", environ={})

    monkeypatch.setattr(
        store,
        "read_text",
        lambda name: "stale\n" if name == "LATEST.json" else None,
    )
    result = store.publish_metadata(
        snapshot=LATEST["snapshot"],
        verified_at="2026-01-01T00:00:00Z",
        sha256="0" * 64,
        bytes_arch=1,
        latest=LATEST,
        restore="# restore\n",
    )

    assert result.status == "fail"
    assert "read-back mismatch" in result.detail


def test_publish_metadata_writes_latest_readable(tmp_path: Path) -> None:
    root = tmp_path / "disk"
    root.mkdir()
    target = LocalTarget(type="local", path=str(root), enabled="always")
    store = TargetStore("disk", target, "demo", environ={})

    result = store.publish_metadata(
        snapshot=LATEST["snapshot"],
        verified_at="2026-01-01T00:00:00Z",
        sha256="0" * 64,
        bytes_arch=1,
        latest=LATEST,
        restore="# restore\n",
    )

    assert result.status == "ok", result.detail
    assert store.read_text("LATEST.json") is not None
    assert LATEST["snapshot"] in (store.read_text("LATEST.json") or "")
