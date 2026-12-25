"""Content hashes, sidecars and snapshot manifests."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cryo_box import __version__
from cryo_box.archive import ArchiveResult
from cryo_box.clock import compact_utc

HASH_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class FileHashes:
    """sha256 and md5 of one file."""

    sha256: str
    md5: str
    size: int


def hash_file(path: Path) -> FileHashes:
    """Compute sha256 and md5 in one pass."""
    sha = hashlib.sha256()
    md5 = hashlib.md5()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(HASH_CHUNK):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return FileHashes(sha256=sha.hexdigest(), md5=md5.hexdigest(), size=size)


def write_private(path: Path, text: str) -> None:
    """Atomically write ``text`` with mode 0600 from the first byte.

    ``write_text`` + ``chmod`` leaves a window where a file created under
    ``umask 022`` is world-readable. A temporary file created by ``mkstemp`` is
    already 0600 and ``os.replace`` swaps it in atomically.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", text=True
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def append_private(path: Path, text: str) -> None:
    """Append to a 0600 file, creating it with owner-only mode atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        # Owner-only is the default on ext4; a filesystem without chmod support
        # must not turn a log append into a failed backup.
        with suppress(OSError):
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        with suppress(OSError):
            os.close(descriptor)
        raise


def write_sidecar(archive: Path) -> Path:
    """Write <archive>.sha256 in sha256sum-compatible format."""
    hashes = hash_file(archive)
    sidecar = archive.with_name(archive.name + ".sha256")
    write_private(sidecar, f"{hashes.sha256}  {archive.name}\n")
    return sidecar


def snapshot_name(project: str, created_at: datetime, git_head: str | None) -> str:
    """Build <project>_<UTC>_g<sha7>."""
    short_head = (git_head or "0000000")[:7]
    return f"{project}_{compact_utc(created_at)}_g{short_head}"


def build_manifest(
    *,
    project: str,
    snapshot: str,
    created_at: datetime,
    git_head: str | None,
    git_dirty: bool,
    mode: str,
    bytes_raw: int,
    archives: Iterable[ArchiveResult],
    tree_hash: str | None = None,
    extras: Iterable[Mapping[str, object]] | None = None,
    pass_version: int = 1,
) -> dict[str, object]:
    """Build the manifest document for one or more archives."""
    archive_list = list(archives)
    if not archive_list:
        raise ValueError("manifest requires at least one archive")

    entries: list[dict[str, object]] = []
    for archive in archive_list:
        hashes = hash_file(archive.path)
        entries.append(
            {
                "snapshot": archive.snapshot,
                "file": archive.path.name,
                "bytes": hashes.size,
                "sha256": hashes.sha256,
                "md5": hashes.md5,
                "files": archive.files,
            }
        )
    extra_entries = [dict(extra) for extra in (extras or ())]

    primary = entries[0]
    created = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC)
    manifest: dict[str, object] = {
        "version": 1,
        "snapshot": snapshot,
        "project": project,
        "created_at": created.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "git_head": (git_head or "")[:7] or None,
        "git_dirty": git_dirty,
        "mode": mode,
        "tree_hash": tree_hash,
        "bytes_raw": bytes_raw,
        "bytes_arch": primary["bytes"],
        "file": primary["file"],
        "sha256": primary["sha256"],
        "md5": primary["md5"],
        "format": "7z",
        "pass_v": pass_version,
        "prune": [],
        "drill_ok": False,
        "tool": f"cryo-box/{__version__}",
    }
    if len(entries) > 1:
        manifest["archives"] = entries
    if extra_entries:
        manifest["extras"] = extra_entries
        bundle = next(
            (
                str(extra["file"])
                for extra in extra_entries
                if str(extra.get("file", "")).endswith((".bundle", ".bundle.7z"))
            ),
            None,
        )
        if bundle:
            manifest["bundle"] = bundle
            base = next(
                (
                    str(extra["base_head"])
                    for extra in extra_entries
                    if extra.get("file") == bundle and extra.get("base_head")
                ),
                None,
            )
            if base:
                manifest["bundle_base"] = base
    manifest["files"] = [str(entry["file"]) for entry in entries] + [
        str(extra["file"]) for extra in extra_entries if extra.get("file")
    ]
    return manifest


def write_manifest(manifest: dict[str, object], path: Path) -> None:
    """Atomically write manifest.json with owner-only permissions."""
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    write_private(path, payload)


def verify_sidecar(archive: Path) -> bool:
    """Check that the sidecar matches the archive."""
    sidecar = archive.with_name(archive.name + ".sha256")
    if not sidecar.is_file():
        return False
    try:
        expected = sidecar.read_text(encoding="utf-8").split()[0]
    except (OSError, IndexError):
        return False
    return hash_file(archive).sha256 == expected
