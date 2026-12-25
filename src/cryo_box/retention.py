"""GFS retention, guardrails and reversible trash for one target."""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from cryo_box.clock import Clock, compact_utc, iso_utc, utc_now
from cryo_box.gitsnapshot import is_bundle_name
from cryo_box.manifest import hash_file, verify_sidecar
from cryo_box.registry import Retention
from cryo_box.transport import TargetStore, TransportError

SNAPSHOT_MASK = re.compile(r"^[a-z0-9][a-z0-9-]*_\d{8}T\d{6}Z_g[0-9a-f]{7}$")
PROJECT_MASK = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_BUNDLE_MASK = re.compile(r"^repo_[0-9a-f]{7}\.bundle(?:\.7z)?$")
_SHA256_MASK = re.compile(r"^[0-9a-f]{64}$")
_OBJECT_MASK = re.compile(
    r"^(?:"
    r"[a-z0-9][a-z0-9-]*_\d{8}T\d{6}Z_g[0-9a-f]{7}(?:_[a-z0-9][a-z0-9-]*)?\.7z"
    r"|repo_[0-9a-f]{7}\.bundle(?:\.7z)?"
    r")$"
)


def _iso_field(value: object) -> str | None:
    """Return a normalized UTC timestamp or None for a non-ISO value."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return iso_utc(moment)


def sanitize_latest(
    data: Mapping[str, object], *, known_targets: Iterable[str]
) -> dict[str, object]:
    """Keep only whitelisted LATEST.json fields with validated shapes.

    LATEST.json lives on a target that an attacker with write access can
    modify. Anything from it may end up in an issue or a Telegram message, so
    unknown fields and malformed values are dropped silently: they are never
    echoed back, not even in an error.
    """
    allowed_targets = set(known_targets)
    clean: dict[str, object] = {}
    project = data.get("project")
    if isinstance(project, str) and PROJECT_MASK.match(project):
        clean["project"] = project
    snapshot = data.get("snapshot")
    if isinstance(snapshot, str) and SNAPSHOT_MASK.match(snapshot):
        clean["snapshot"] = snapshot
    for key in ("verified_at", "checked_at"):
        value = _iso_field(data.get(key))
        if value is not None:
            clean[key] = value
    targets = data.get("targets")
    if isinstance(targets, list):
        clean["targets"] = [
            name for name in targets if isinstance(name, str) and name in allowed_targets
        ]
    raw_bytes = data.get("bytes")
    if isinstance(raw_bytes, int) and not isinstance(raw_bytes, bool) and raw_bytes >= 0:
        clean["bytes"] = raw_bytes
    sha256 = data.get("sha256")
    if isinstance(sha256, str) and _SHA256_MASK.match(sha256.lower()):
        clean["sha256"] = sha256.lower()
    bundle = data.get("bundle")
    if isinstance(bundle, str) and _BUNDLE_MASK.match(bundle):
        clean["bundle"] = bundle
    pass_v = data.get("pass_v")
    if isinstance(pass_v, int) and not isinstance(pass_v, bool) and 1 <= pass_v <= 9:
        clean["pass_v"] = pass_v
    base = data.get("bundle_base")
    if isinstance(base, str) and _commit_hash(base):
        clean["bundle_base"] = base.lower()
    return clean


def _commit_hash(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) in {40, 64}
        and all(char in "0123456789abcdef" for char in value.lower())
    )


def is_safe_object_name(name: object) -> bool:
    """True for snapshot archives and bundles produced by this engine."""
    return isinstance(name, str) and bool(_OBJECT_MASK.match(name))


@dataclass(frozen=True)
class IndexEntry:
    snapshot: str
    verified_at: datetime
    sha256: str
    bytes: int
    target: str
    deleted: bool = False
    files: tuple[str, ...] = ()
    pass_v: int = 1
    bundle_base: str | None = None


def _entry_files(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw if isinstance(item, str) and item)


def snapshot_archive_names(entry: IndexEntry, existing: Iterable[str]) -> tuple[str, ...]:
    """Archive names for one snapshot, tolerating pre-v2 index entries.

    New entries list their archives in ``files``. Legacy single-mode entries
    have one ``<snapshot>.7z``; legacy layered entries are found by the
    ``<snapshot>_<layer>.7z`` prefix. The result may contain names that are
    missing on the target: callers decide whether that is divergence.
    """
    named = tuple(name for name in entry.files if name.endswith(".7z") and not is_bundle_name(name))
    if named:
        return named
    available = set(existing)
    exact = f"{entry.snapshot}.7z"
    if exact in available:
        return (exact,)
    prefix = f"{entry.snapshot}_"
    layered = tuple(
        sorted(name for name in available if name.startswith(prefix) and name.endswith(".7z"))
    )
    if layered:
        return layered
    return (exact,)


def snapshot_bundle_name(snapshot: str, *, encrypted: bool = True) -> str | None:
    """Derive the bundle object name from the snapshot suffix.

    New snapshots use ``repo_<sha7>.bundle.7z``. Pass ``encrypted=False`` to
    get the legacy plain name; readers always check the target listing before
    acting on a derived name.
    """
    marker = "_g"
    if marker not in snapshot:
        return None
    head = snapshot.rsplit(marker, 1)[1]
    if len(head) != 7 or any(char not in "0123456789abcdef" for char in head):
        return None
    suffix = ".bundle.7z" if encrypted else ".bundle"
    return f"repo_{head}{suffix}"


@dataclass(frozen=True)
class PruneResult:
    target: str
    status: str
    reason: str | None
    keep: tuple[str, ...] = ()
    delete: tuple[str, ...] = ()
    run_id: str | None = None
    dry_run: bool = True
    failed: tuple[str, ...] = ()


def _parse_verified(value: object) -> datetime:
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def parse_index_all(payload: str) -> tuple[IndexEntry, ...]:
    """Parse every well-formed INDEX.jsonl event, including tombstones."""
    entries: list[IndexEntry] = []
    for line in payload.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            if not isinstance(raw, dict):
                continue
            if str(raw.get("status", "ok")) not in {"ok", "pruned"}:
                continue
            raw_pass_v = raw.get("pass_v", 1)
            pass_v = (
                raw_pass_v
                if isinstance(raw_pass_v, int)
                and not isinstance(raw_pass_v, bool)
                and 1 <= raw_pass_v <= 9
                else 1
            )
            raw_base = raw.get("bundle_base")
            base = (
                raw_base.lower() if isinstance(raw_base, str) and _commit_hash(raw_base) else None
            )
            entries.append(
                IndexEntry(
                    snapshot=str(raw["snapshot"]),
                    verified_at=_parse_verified(raw.get("verified_at", "")),
                    sha256=str(raw.get("sha256", "")),
                    bytes=int(raw.get("bytes", 0)),
                    target=str(raw.get("target", "")),
                    deleted=bool(raw.get("deleted")),
                    files=_entry_files(raw.get("files")),
                    pass_v=pass_v,
                    bundle_base=base,
                )
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
    return tuple(entries)


def parse_index(payload: str) -> tuple[IndexEntry, ...]:
    """Parse verified INDEX.jsonl entries; ignore tombstones/foreign lines."""
    all_entries = parse_index_all(payload)
    deleted = {entry.snapshot for entry in all_entries if entry.deleted}
    return tuple(
        entry
        for entry in all_entries
        if not entry.deleted and entry.sha256 != "" and entry.snapshot not in deleted
    )


def live_by_snapshot(entries: tuple[IndexEntry, ...]) -> dict[str, IndexEntry]:
    """Latest verified entry per snapshot (duplicates from resends collapse)."""
    latest: dict[str, IndexEntry] = {}
    for entry in entries:
        current = latest.get(entry.snapshot)
        if current is None or entry.verified_at >= current.verified_at:
            latest[entry.snapshot] = entry
    return latest


def snapshot_name_matches(snapshot: str, project: str) -> bool:
    """Only our naming mask may be deleted; foreign files are untouched."""
    return bool(SNAPSHOT_MASK.match(snapshot)) and snapshot.startswith(f"{project}_")


def _month_key(moment: datetime, offset: int) -> tuple[int, int]:
    total = moment.year * 12 + (moment.month - 1) - offset
    return total // 12, total % 12 + 1


def gfs_select(
    entries: tuple[IndexEntry, ...],
    policy: Retention,
    *,
    now: datetime,
    keep_min: int,
) -> set[str]:
    """Select snapshots to keep using daily/weekly/monthly buckets."""
    unique: dict[str, IndexEntry] = {}
    for entry in entries:
        current = unique.get(entry.snapshot)
        if current is None or entry.verified_at > current.verified_at:
            unique[entry.snapshot] = entry
    ordered = sorted(unique.values(), key=lambda item: item.verified_at, reverse=True)
    keep: set[str] = {entry.snapshot for entry in ordered[:keep_min]}

    for offset in range(policy.daily):
        day = (now - timedelta(days=offset)).date()
        for entry in ordered:
            if entry.verified_at.date() == day:
                keep.add(entry.snapshot)
                break

    for offset in range(policy.weekly):
        key = (now - timedelta(weeks=offset)).isocalendar()[:2]
        for entry in ordered:
            if entry.verified_at.isocalendar()[:2] == key:
                keep.add(entry.snapshot)
                break

    for offset in range(policy.monthly):
        key = _month_key(now, offset)
        for entry in ordered:
            if (entry.verified_at.year, entry.verified_at.month) == key:
                keep.add(entry.snapshot)
                break
    return keep


def prune_guard(
    entries: tuple[IndexEntry, ...],
    *,
    now: datetime,
    keep_min: int,
    max_age_hours: int,
) -> str | None:
    """Return a block reason or None when prune may proceed."""
    live = live_by_snapshot(entries)
    if not live:
        return "empty index"
    newest = max(entry.verified_at for entry in live.values())
    if now - newest > timedelta(hours=max_age_hours):
        return f"latest verified copy is older than {max_age_hours}h"
    if len(live) < keep_min:
        return f"only {len(live)} verified copy/copies, need {keep_min}"
    return None


def _entry_bundles(entry: IndexEntry, available: set[str]) -> tuple[str, ...]:
    """Bundle objects that belong to one snapshot and must be verified.

    ``entry.files`` names the actual bundle (both ``.bundle.7z`` and the legacy
    plain ``.bundle``). Snapshot-suffixed names are derived as a fallback for
    old index entries that did not list extras, but only when the object is
    really present on the target.
    """
    named = tuple(name for name in entry.files if is_bundle_name(name))
    derived: list[str] = []
    for encrypted in (True, False):
        candidate = snapshot_bundle_name(entry.snapshot, encrypted=encrypted)
        if candidate is not None and candidate in available and candidate not in named:
            derived.append(candidate)
    return named + tuple(derived)


def _deep_verify(
    store: TargetStore,
    entries: tuple[IndexEntry, ...],
    *,
    count: int = 3,
    files: set[str] | None = None,
    download: bool = False,
) -> str | None:
    """Verify kept snapshots before irreversible retention decisions.

    Dry-run verifies every local layer and only object presence remotely.
    ``--apply`` also downloads each kept archive and checks its sidecar; the
    primary archive is compared with the sha256 recorded in INDEX. Bundles
    (``.bundle.7z`` and legacy ``.bundle``) are part of the same proof: their
    object and sidecar must both be present and match. This turns a "file with
    the right name exists" check into proof that the kept copy can be
    opened/restored before older copies move to ``_trash``.
    """
    available = set(store.list_files()) if files is None else files
    live = live_by_snapshot(entries)
    selected = sorted(live.values(), key=lambda item: item.verified_at, reverse=True)[:count]
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if download and store.local_root is None:
            temp_dir = tempfile.TemporaryDirectory(prefix="cryo-prune-verify-")
        root = Path(temp_dir.name) if temp_dir is not None else None
        for entry in selected:
            names = snapshot_archive_names(entry, available)
            bundles = _entry_bundles(entry, available)
            expected = (*names, *bundles)
            missing = [name for name in expected if name not in available]
            if missing:
                return f"divergence: missing {missing[0]}"
            for index, name in enumerate(expected):
                if store.local_root is not None:
                    path = store.local_root / name
                    if not path.is_file() or not verify_sidecar(path):
                        return f"deep verify failed: {name}"
                    if index == 0 and hash_file(path).sha256 != entry.sha256:
                        return f"deep verify failed: {name}"
                    continue
                if not download:
                    continue
                assert root is not None
                local = root / name
                sidecar = root / f"{name}.sha256"
                try:
                    store.download(name, local)
                    store.download(f"{name}.sha256", sidecar)
                except (OSError, TransportError) as exc:
                    return f"deep verify failed: {name}: {exc}"
                if not verify_sidecar(local):
                    return f"deep verify failed: {name}"
                if index == 0 and hash_file(local).sha256 != entry.sha256:
                    return f"deep verify failed: {name}"
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
    return None


def prune_target(
    store: TargetStore,
    *,
    project: str,
    policy: Retention,
    now: datetime,
    apply: bool = False,
    keep_min: int = 3,
    max_age_hours: int = 72,
    dry_run_until: date | None = None,
    verified: bool = True,
    clock: Clock | None = None,
) -> PruneResult:
    """Plan or apply retention for one target; never deletes foreign files."""
    if not policy.prune:
        return PruneResult(store.name, "skip", "prune disabled for target")
    if not store.enabled:
        return PruneResult(store.name, "skip", "target is disabled")
    if not verified:
        return PruneResult(store.name, "abort", "target is not verified")

    try:
        payload = store.read_text("INDEX.jsonl") or ""
    except (OSError, TransportError) as exc:
        return PruneResult(store.name, "fail", f"cannot read INDEX.jsonl: {exc}", dry_run=True)
    entries = tuple(
        entry for entry in parse_index(payload) if snapshot_name_matches(entry.snapshot, project)
    )
    reason = prune_guard(
        entries,
        now=now,
        keep_min=keep_min,
        max_age_hours=max_age_hours,
    )
    if reason is not None:
        status = "skip" if reason == "empty index" else "abort"
        return PruneResult(store.name, status, reason, dry_run=True)

    force_dry_run = dry_run_until is not None and now.date() < dry_run_until
    dry_run = not apply or force_dry_run

    existing = set(store.list_files())
    divergence = _deep_verify(store, entries, files=existing, download=not dry_run)
    if divergence is not None:
        return PruneResult(store.name, "abort", divergence, dry_run=True)

    keep = gfs_select(entries, policy, now=now, keep_min=keep_min)
    live = live_by_snapshot(entries)
    delete = tuple(sorted(entry.snapshot for entry in live.values() if entry.snapshot not in keep))
    run_id = compact_utc(now)
    result = PruneResult(
        target=store.name,
        status="dry-run" if dry_run else "ok",
        reason="dry_run_until" if force_dry_run else None,
        keep=tuple(sorted(keep)),
        delete=delete,
        run_id=run_id,
        dry_run=dry_run,
    )

    kept_bundles: set[str] = set()
    protected_bases: set[str] = set()
    if not dry_run:
        for name in keep:
            entry = live.get(name)
            if entry is not None:
                kept_bundles.update(item for item in entry.files if is_bundle_name(item))
            for encrypted in (True, False):
                candidate = snapshot_bundle_name(name, encrypted=encrypted)
                if candidate is not None:
                    kept_bundles.add(candidate)
        base_map: dict[str, set[str]] = {}
        for entry in parse_index_all(payload):
            if entry.bundle_base is None:
                continue
            bundle_names = {item for item in entry.files if is_bundle_name(item)}
            for encrypted in (True, False):
                derived = snapshot_bundle_name(entry.snapshot, encrypted=encrypted)
                if derived is not None:
                    bundle_names.add(derived)
            for item in bundle_names:
                base_map.setdefault(item, set()).add(entry.bundle_base)
        queue = list(kept_bundles)
        while queue:
            name = queue.pop()
            for base in base_map.get(name, ()):
                protected_bases.add(base)
                for encrypted in (True, False):
                    candidate = (
                        f"repo_{base[:7]}.bundle.7z" if encrypted else (f"repo_{base[:7]}.bundle")
                    )
                    if candidate not in kept_bundles:
                        kept_bundles.add(candidate)
                        queue.append(candidate)
        missing_bases = sorted(
            base
            for base in protected_bases
            if not ({f"repo_{base[:7]}.bundle.7z", f"repo_{base[:7]}.bundle"} & existing)
        )
        if missing_bases:
            return PruneResult(
                target=store.name,
                status="abort",
                reason=f"bundle chain missing: repo_{missing_bases[0][:7]}",
                keep=result.keep,
                delete=result.delete,
                run_id=run_id,
                dry_run=False,
            )

    payload_out = {
        "version": 1,
        "project": project,
        "target": store.name,
        "run_id": run_id,
        "created_at": utc_now(clock).isoformat().replace("+00:00", "Z"),
        "dry_run": dry_run,
        "keep": list(result.keep),
        "delete": list(result.delete),
        "reason": result.reason,
    }
    try:
        store.write_text(
            "RETENTION.json",
            json.dumps(payload_out, ensure_ascii=False, indent=2) + "\n",
        )
    except (OSError, TransportError) as exc:
        return PruneResult(
            target=store.name,
            status="fail",
            reason=f"cannot write RETENTION.json: {exc}",
            keep=result.keep,
            delete=result.delete,
            run_id=run_id,
            dry_run=dry_run,
        )

    if dry_run:
        return result

    failed: list[str] = []
    # Bundles are named by git head, not by snapshot: a bundle may be shared
    # by several snapshots (same head) and must survive while any of them is
    # kept. Incremental bundles additionally protect their whole base chain.
    moved_bundles: set[str] = set()
    deleted_at = iso_utc(now)
    for snapshot in delete:
        entry = live.get(snapshot)
        archive_names = snapshot_archive_names(entry, existing) if entry is not None else ()
        archives = [name for name in archive_names if name.endswith(".7z") and name in existing]
        if not archives:
            failed.append(f"{snapshot}.7z: archive not found")
            continue

        to_move: list[str] = []
        for archive in archives:
            to_move.append(archive)
            sidecar = f"{archive}.sha256"
            if sidecar in existing:
                to_move.append(sidecar)
        for encrypted in (True, False):
            bundle = snapshot_bundle_name(snapshot, encrypted=encrypted)
            if (
                bundle is None
                or bundle not in existing
                or bundle in kept_bundles
                or bundle in moved_bundles
            ):
                continue
            to_move.append(bundle)
            bundle_sidecar = f"{bundle}.sha256"
            if bundle_sidecar in existing:
                to_move.append(bundle_sidecar)
            moved_bundles.add(bundle)

        archive_moved = False
        for filename in to_move:
            try:
                store.move_to_trash(filename, run_id)
            except (OSError, TransportError) as exc:
                failed.append(f"{filename}: {exc}")
                continue
            if filename.endswith(".7z"):
                archive_moved = True
        if not archive_moved:
            continue
        try:
            store.append_index(
                {
                    "version": 1,
                    "snapshot": snapshot,
                    "target": store.name,
                    "status": "pruned",
                    "verified_at": deleted_at,
                    "deleted": True,
                    "deleted_at": deleted_at,
                    "run_id": run_id,
                }
            )
        except (OSError, TransportError) as exc:
            failed.append(f"INDEX.jsonl tombstone for {snapshot}: {exc}")
    if failed:
        # A partial move is not a reason to shorten the recovery window: the
        # restore path may still need the trash until the next successful run.
        return PruneResult(
            target=result.target,
            status="partial",
            reason=result.reason,
            keep=result.keep,
            delete=result.delete,
            run_id=result.run_id,
            dry_run=False,
            failed=tuple(failed),
        )
    store.purge_trash(7, now=now)
    return result
