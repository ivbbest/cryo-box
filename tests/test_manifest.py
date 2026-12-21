"""Tests for hashes, sidecars and manifests."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from cryo_box.archive import ArchiveResult
from cryo_box.manifest import (
    build_manifest,
    hash_file,
    snapshot_name,
    verify_sidecar,
    write_manifest,
    write_sidecar,
)


def test_hashes_match_coreutils(tmp_path: Path) -> None:
    payload = b"hello world\n" * 1000
    target = tmp_path / "snapshot.7z"
    target.write_bytes(payload)

    hashes = hash_file(target)

    assert hashes.sha256 == hashlib.sha256(payload).hexdigest()
    assert hashes.md5 == hashlib.md5(payload).hexdigest()
    assert hashes.size == len(payload)

    sha_output = subprocess.run(
        ["sha256sum", str(target)], capture_output=True, text=True, check=True
    ).stdout.split()[0]
    md5_output = subprocess.run(
        ["md5sum", str(target)], capture_output=True, text=True, check=True
    ).stdout.split()[0]
    assert hashes.sha256 == sha_output
    assert hashes.md5 == md5_output


def test_sidecar_roundtrip_and_tamper(tmp_path: Path) -> None:
    archive = tmp_path / "demo.7z"
    archive.write_bytes(b"archive")
    sidecar = write_sidecar(archive)

    assert sidecar.name == "demo.7z.sha256"
    assert sidecar.read_text(encoding="utf-8").startswith(hash_file(archive).sha256)
    assert verify_sidecar(archive) is True

    archive.write_bytes(b"tampered")
    assert verify_sidecar(archive) is False


def test_empty_sidecar_is_reported_as_mismatch(tmp_path: Path) -> None:
    archive = tmp_path / "demo.7z"
    archive.write_bytes(b"archive")
    (tmp_path / "demo.7z.sha256").write_text("", encoding="utf-8")

    assert verify_sidecar(archive) is False


def test_snapshot_name() -> None:
    moment = datetime(2026, 11, 2, 19, 5, 30, tzinfo=UTC)
    assert snapshot_name("demo", moment, "abcdef1234567890") == ("demo_20261102T190530Z_gabcdef1")
    assert snapshot_name("demo", moment, None) == "demo_20261102T190530Z_g0000000"


def _archive(path: Path, snapshot: str, files: int) -> ArchiveResult:
    path.write_bytes(snapshot.encode())
    return ArchiveResult(
        snapshot=snapshot,
        path=path,
        files=files,
        bytes_arch=path.stat().st_size,
        verified=True,
    )


def test_build_and_write_manifest(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "demo.7z", "demo_20261102T190530Z_gabcdef1", 2)
    moment = datetime(2026, 11, 2, 19, 5, 30, tzinfo=UTC)

    manifest = build_manifest(
        project="demo",
        snapshot=archive.snapshot,
        created_at=moment,
        git_head="abcdef1234567890",
        git_dirty=False,
        mode="single",
        bytes_raw=100,
        archives=[archive],
    )
    destination = tmp_path / "manifest.json"
    write_manifest(manifest, destination)

    data = json.loads(destination.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["snapshot"] == archive.snapshot
    assert data["project"] == "demo"
    assert data["git_head"] == "abcdef1"
    assert data["bytes_raw"] == 100
    assert data["sha256"] == hash_file(archive.path).sha256
    assert data["md5"] == hash_file(archive.path).md5
    assert data["pass_v"] == 1
    assert "archives" not in data


def test_pass_version_is_recorded(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "demo.7z", "demo_20261102T190530Z_gabcdef1", 2)

    manifest = build_manifest(
        project="demo",
        snapshot=archive.snapshot,
        created_at=datetime(2026, 11, 2, 19, 5, 30, tzinfo=UTC),
        git_head=None,
        git_dirty=False,
        mode="single",
        bytes_raw=1,
        archives=[archive],
        pass_version=2,
    )

    assert manifest["pass_v"] == 2


def test_naive_created_at_is_still_recorded_as_utc(tmp_path: Path) -> None:
    archive = _archive(tmp_path / "demo.7z", "demo_20261102T190530Z_gabcdef1", 2)

    manifest = build_manifest(
        project="demo",
        snapshot=archive.snapshot,
        created_at=datetime(2026, 11, 2, 19, 5, 30),
        git_head=None,
        git_dirty=False,
        mode="single",
        bytes_raw=1,
        archives=[archive],
    )

    assert str(manifest["created_at"]).endswith("Z")


def test_layered_manifest_lists_all_archives(tmp_path: Path) -> None:
    first = _archive(tmp_path / "demo_state.7z", "demo_state", 1)
    second = _archive(tmp_path / "demo_source.7z", "demo_source", 2)
    manifest = build_manifest(
        project="demo",
        snapshot="demo",
        created_at=datetime(2026, 11, 2, 19, 5, 30, tzinfo=UTC),
        git_head=None,
        git_dirty=False,
        mode="layered",
        bytes_raw=10,
        archives=[first, second],
    )

    entries = manifest["archives"]
    assert isinstance(entries, list)
    assert len(entries) == 2
    assert manifest["sha256"] == hash_file(first.path).sha256
