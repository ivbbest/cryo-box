"""Re-encrypt legacy plain git bundles already published on the targets.

T-BUNDLE-1 stopped publishing ``repo_<sha7>.bundle`` in the clear, but snapshots
taken before it still reference the plain object. This module replaces each
such object with an encrypted ``repo_<sha7>.bundle.7z`` (AES-256 + ``-mhe``),
verifies the result, rewrites the metadata references, and only then moves the
plain object (and its sidecar) into ``_trash/<run_id>/`` so it stays
recoverable for the retention window.

Dry-run by default: ``apply=False`` only classifies the objects and changes
nothing. Nothing is ever purged here; ``purge_trash`` remains a separate step.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from cryo_box.archive import (
    ArchiveError,
    MissingPassphraseError,
    encrypt_file,
    extract_archive,
    find_seven_zip,
    get_passphrase_for_version,
)
from cryo_box.clock import Clock, compact_utc, iso_utc, utc_now
from cryo_box.inventory import BundleRow, classify
from cryo_box.manifest import hash_file, verify_sidecar, write_sidecar
from cryo_box.redact import redact
from cryo_box.registry import Registry, storage_name
from cryo_box.retention import IndexEntry, live_by_snapshot, parse_index
from cryo_box.transport import TargetStore, TransportError


@dataclass(frozen=True)
class ReencryptRow:
    """Outcome for one legacy plain bundle on one target."""

    project: str
    target: str
    name: str
    encrypted_name: str
    action: str
    detail: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "project": self.project,
            "target": self.target,
            "name": self.name,
            "encrypted_name": self.encrypted_name,
            "action": self.action,
            "detail": self.detail,
        }


def _row(row: BundleRow, action: str, detail: str | None = None) -> ReencryptRow:
    return ReencryptRow(
        project=row.project,
        target=row.target,
        name=row.name,
        encrypted_name=f"{row.name}.7z",
        action=action,
        detail=detail,
    )


def _index_event(entry: IndexEntry, plain: str, encrypted: str) -> dict[str, object] | None:
    if plain not in entry.files:
        return None
    files: list[str] = []
    for name in entry.files:
        replaced = encrypted if name == plain else name
        if replaced not in files:
            files.append(replaced)
    event: dict[str, object] = {
        "version": 1,
        "snapshot": entry.snapshot,
        "target": entry.target,
        "status": "ok",
        "verified_at": iso_utc(entry.verified_at),
        "sha256": entry.sha256,
        "bytes": entry.bytes,
        "deleted": False,
        "files": files,
        "pass_v": entry.pass_v,
    }
    if entry.bundle_base is not None:
        event["bundle_base"] = entry.bundle_base
    return event


def rewrite_metadata(store: TargetStore, plain: str, encrypted: str) -> int:
    """Point INDEX/LATEST references at the encrypted bundle; return appended count.

    INDEX is append-only: the new event for a snapshot carries the same
    verification facts with the encrypted bundle in ``files``. Readers that
    collapse duplicates (live_by_snapshot) pick the newer event; legacy entries
    stay untouched for audit.
    """
    payload = store.read_text("INDEX.jsonl") or ""
    entries = live_by_snapshot(parse_index(payload))
    appended = 0
    for entry in sorted(entries.values(), key=lambda item: item.snapshot):
        event = _index_event(entry, plain, encrypted)
        if event is None:
            continue
        store.append_index(event)
        appended += 1

    latest_payload = store.read_text("LATEST.json")
    if latest_payload:
        data = json.loads(latest_payload)
        if not isinstance(data, dict):
            raise TransportError("LATEST.json is not an object")
        changed = False
        if data.get("bundle") == plain:
            data["bundle"] = encrypted
            changed = True
        raw_files = data.get("files")
        if isinstance(raw_files, list):
            files: list[object] = []
            for item in raw_files:
                replacement = encrypted if item == plain else item
                if replacement not in files:
                    files.append(replacement)
            if files != raw_files:
                data["files"] = files
                changed = True
        if changed:
            updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            if store.read_text("LATEST.json") != latest_payload:
                raise TransportError("LATEST.json changed during re-encryption")
            store.write_text("LATEST.json", updated)
            if store.read_text("LATEST.json") != updated:
                raise TransportError("LATEST.json read-back mismatch")
    return appended


def _verify_existing(store: TargetStore, encrypted: str, work: Path) -> None:
    local_encrypted = work / encrypted
    store.download(encrypted, local_encrypted)
    sidecar_payload = store.read_text(f"{encrypted}.sha256")
    if sidecar_payload is None:
        raise TransportError(f"bundle sidecar is missing: {encrypted}.sha256")
    (work / f"{encrypted}.sha256").write_text(sidecar_payload, encoding="utf-8")
    if not verify_sidecar(local_encrypted):
        raise TransportError(f"encrypted bundle sidecar mismatch: {encrypted}")


def _assert_uploaded(store: TargetStore, encrypted: str, sidecar_payload: str) -> None:
    names = set(store.list_files(strict=True))
    if encrypted not in names or f"{encrypted}.sha256" not in names:
        raise TransportError(f"uploaded bundle is missing from target: {encrypted}")
    if store.read_text(f"{encrypted}.sha256") != sidecar_payload:
        raise TransportError(f"bundle sidecar read-back mismatch: {encrypted}")


def _trash_plain(
    store: TargetStore,
    plain: str,
    names: set[str],
    run_id: str,
) -> list[str]:
    moved = [plain]
    store.move_to_trash(plain, run_id)
    sidecar = f"{plain}.sha256"
    if sidecar in names:
        store.move_to_trash(sidecar, run_id)
        moved.append(sidecar)
    return moved


def _fresh_encrypt(
    store: TargetStore,
    *,
    plain: str,
    encrypted: str,
    names: set[str],
    passphrase: str,
    seven_zip: str,
    run_id: str,
    work: Path,
) -> None:
    local_plain = work / plain
    store.download(plain, local_plain)
    sidecar_name = f"{plain}.sha256"
    remote_sidecar = store.read_text(sidecar_name)
    if remote_sidecar is not None:
        (work / sidecar_name).write_text(remote_sidecar, encoding="utf-8")
        if not verify_sidecar(local_plain):
            raise TransportError(f"legacy bundle sidecar mismatch: {plain}")

    encrypted_dir = work / "encrypted"
    encrypted_path = encrypt_file(
        local_plain,
        destination_dir=encrypted_dir,
        password=passphrase,
        seven_zip=seven_zip,
    )
    extract_archive(seven_zip, (encrypted_path,), work / "roundtrip", passphrase)
    roundtrip = work / "roundtrip" / plain
    if not roundtrip.is_file():
        raise ArchiveError(f"encrypted bundle does not contain {plain}")
    if hash_file(roundtrip).sha256 != hash_file(local_plain).sha256:
        raise ArchiveError(f"encrypted bundle does not round-trip: {plain}")

    sidecar = write_sidecar(encrypted_path)
    sidecar_payload = sidecar.read_text(encoding="utf-8")
    uploaded = {
        str(encrypted_path): hash_file(encrypted_path),
        str(sidecar): hash_file(sidecar),
    }
    result = store.publish_files(uploaded)
    if result.status != "ok":
        raise TransportError(result.detail)
    _assert_uploaded(store, encrypted, sidecar_payload)
    rewrite_metadata(store, plain, encrypted)
    _trash_plain(store, plain, names, run_id)


def reencrypt_target(
    store: TargetStore,
    *,
    project: str,
    passphrase: str | None = None,
    apply: bool = False,
    seven_zip: str | None = None,
    clock: Clock | None = None,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
    trash_orphans: bool = False,
) -> list[ReencryptRow]:
    """Report or apply re-encryption for one target."""
    if not store.enabled:
        return []
    moment = now if now is not None else utc_now(clock)
    run_id = compact_utc(moment)
    names = set(store.list_files(strict=True))
    index_payload = store.read_text("INDEX.jsonl") or ""
    rows = classify(project, store.name, tuple(names), index_payload)
    executable = seven_zip or (find_seven_zip() if apply else None)

    results: list[ReencryptRow] = []
    for row in rows:
        encrypted = f"{row.name}.7z"
        if not row.referenced:
            if not trash_orphans:
                results.append(_row(row, "skip", "orphan (not referenced by live INDEX)"))
                continue
            if not apply:
                results.append(
                    _row(
                        row,
                        "would-trash-orphan",
                        "unreferenced plain bundle; requires owner-approved --apply",
                    )
                )
                continue
            try:
                _trash_plain(store, row.name, names, run_id)
            except (OSError, TransportError, ArchiveError, ValueError) as exc:
                results.append(_row(row, "failed", redact(str(exc))))
                continue
            results.append(_row(row, "trashed-orphan"))
            continue
        if row.encrypted:
            if not apply:
                results.append(
                    _row(
                        row,
                        "would-finalize",
                        "encrypted counterpart exists; plain object still published",
                    )
                )
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="cryo-reencrypt-existing-") as temp:
                    _verify_existing(store, encrypted, Path(temp))
                    rewrite_metadata(store, row.name, encrypted)
                    _trash_plain(store, row.name, names, run_id)
            except (OSError, TransportError, ArchiveError, ValueError) as exc:
                results.append(_row(row, "failed", redact(str(exc))))
                continue
            results.append(_row(row, "finalized"))
            continue
        if not apply:
            results.append(_row(row, "would-encrypt"))
            continue
        assert executable is not None
        try:
            resolved_passphrase = (
                passphrase
                if passphrase is not None
                else get_passphrase_for_version(row.pass_v, environ)
            )
            with tempfile.TemporaryDirectory(prefix="cryo-reencrypt-") as temp:
                _fresh_encrypt(
                    store,
                    plain=row.name,
                    encrypted=encrypted,
                    names=names,
                    passphrase=resolved_passphrase,
                    seven_zip=executable,
                    run_id=run_id,
                    work=Path(temp),
                )
        except MissingPassphraseError:
            raise
        except (OSError, TransportError, ArchiveError, ValueError) as exc:
            results.append(_row(row, "failed", redact(str(exc))))
            continue
        results.append(_row(row, "encrypted"))
    return results


def reencrypt(
    registry: Registry,
    *,
    project_names: Iterable[str] | None = None,
    apply: bool = False,
    passphrase: str | None = None,
    seven_zip: str | None = None,
    clock: Clock | None = None,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
    trash_orphans: bool = False,
) -> tuple[list[ReencryptRow], list[dict[str, str]]]:
    """Walk enabled targets; return rows and per-target errors.

    Dry-run needs no passphrase. ``apply=True`` encrypts each legacy bundle
    with the passphrase version recorded for its snapshot (``pass_v``), unless
    an explicit passphrase override is supplied. Unreferenced plain bundles
    are skipped unless ``trash_orphans=True`` (owner-gated at the CLI).
    """
    selected = set(project_names) if project_names is not None else None
    moment = now if now is not None else utc_now(clock)
    executable = seven_zip
    if apply and executable is None:
        executable = find_seven_zip()

    rows: list[ReencryptRow] = []
    errors: list[dict[str, str]] = []
    for project_name, project in registry.projects.items():
        if selected is not None and project_name not in selected:
            continue
        for target_name in project.targets:
            target = registry.targets.get(target_name)
            if target is None:
                errors.append(
                    {"project": project_name, "target": target_name, "error": "unknown target"}
                )
                continue
            try:
                store = TargetStore(
                    target_name,
                    target,
                    storage_name(project_name, project),
                    environ=environ,
                    clock=clock,
                    purpose="prune" if apply else "read",
                )
                rows.extend(
                    reencrypt_target(
                        store,
                        project=project_name,
                        passphrase=passphrase,
                        apply=apply,
                        seven_zip=executable,
                        now=moment,
                        environ=environ,
                        trash_orphans=trash_orphans,
                    )
                )
            except TransportError as exc:
                errors.append(
                    {"project": project_name, "target": target_name, "error": redact(str(exc))}
                )
    return rows, errors
