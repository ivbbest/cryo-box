"""Snapshot pipeline: scan → archive → publish → state."""

from __future__ import annotations

import contextlib
import json
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from cryo_box.archive import (
    ArchiveError,
    ArchiveResult,
    create_archive,
    create_layered_archives,
    encrypt_file,
    find_seven_zip,
    get_passphrase_version,
    list_archive,
)
from cryo_box.clock import Clock, iso_utc, utc_now
from cryo_box.gitsnapshot import create_bundle, git_head, git_is_dirty, resolve_commit
from cryo_box.lock import ProjectBusyError, project_lock
from cryo_box.logs import log_event
from cryo_box.manifest import (
    FileHashes,
    build_manifest,
    hash_file,
    snapshot_name,
    write_manifest,
    write_sidecar,
)
from cryo_box.paths import Paths
from cryo_box.redact import redact
from cryo_box.registry import Defaults, Project, Target, storage_name
from cryo_box.scan import scan_project, write_scan
from cryo_box.secrets import check_archive_names, check_paths
from cryo_box.state import StateError, StateStore, delivered_targets
from cryo_box.transport import TargetResult, TargetStore, TransportError, restore_template
from cryo_box.treehash import tree_hash


class TreeChangedDuringArchive(ArchiveError):
    """The scanned tree changed while it was being archived (TOCTOU)."""


@dataclass(frozen=True)
class RunResult:
    """Outcome of one run."""

    project: str
    status: str
    snapshot: str | None
    tree_hash: str | None
    archives: tuple[ArchiveResult, ...]
    manifest_path: Path | None
    targets: tuple[TargetResult, ...] = ()
    message: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "project": self.project,
            "status": self.status,
            "snapshot": self.snapshot,
            "tree_hash": self.tree_hash,
            "archives": [
                {
                    "snapshot": item.snapshot,
                    "path": str(item.path),
                    "files": item.files,
                    "bytes": item.bytes_arch,
                    "verified": item.verified,
                }
                for item in self.archives
            ],
            "targets": [
                {
                    "target": item.target,
                    "status": item.status,
                    "detail": item.detail,
                    "verified_at": item.verified_at,
                    "bytes": item.bytes,
                    "etag": item.etag,
                    "remote": item.remote,
                }
                for item in self.targets
            ],
            "manifest": str(self.manifest_path) if self.manifest_path else None,
            "message": self.message,
        }


def _cleanup(archives: tuple[ArchiveResult, ...]) -> None:
    for archive in archives:
        archive.path.unlink(missing_ok=True)
        archive.path.with_name(archive.path.name + ".sha256").unlink(missing_ok=True)


def _clear_outbox(outbox: Path) -> None:
    if outbox.exists():
        shutil.rmtree(outbox)


def _record_error(
    state: StateStore,
    project: str,
    created_at: str,
    current_hash: str | None,
    exc: Exception,
) -> None:
    with contextlib.suppress(StateError):
        state.record_run(
            project=project,
            status="red",
            created_at=created_at,
            tree_hash=current_hash,
            message=redact(f"{type(exc).__name__}: {exc}")[:1000],
        )


def _status(results: tuple[TargetResult, ...]) -> str:
    if not results:
        # No target answered: a green run over zero deliveries is a false
        # success and would clear the outbox.
        return "red"
    statuses = {item.status for item in results}
    if statuses == {"ok"}:
        return "green"
    if "fail" in statuses:
        return "yellow" if "ok" in statuses else "red"
    if "skip" in statuses:
        return "yellow" if "ok" in statuses else "skip"
    return "yellow"


def _all_targets_delivered(project: Project, results: tuple[TargetResult, ...]) -> bool:
    """True only when every target assigned to the project reported ok.

    A green run over a ``--targets`` subset is not a full delivery: the outbox
    must stay so the remaining targets can receive the snapshot later.
    """
    ok = {item.target for item in results if item.status == "ok"}
    return set(project.targets).issubset(ok)


def _delivered_names(results: tuple[TargetResult, ...]) -> tuple[str, ...]:
    return tuple(sorted(item.target for item in results if item.status == "ok"))


def _manifest_archives(manifest: Mapping[str, object], outbox: Path) -> tuple[Path, ...]:
    entries = manifest.get("archives")
    names: list[str] = []
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and entry.get("file"):
                names.append(str(entry["file"]))
    elif manifest.get("file"):
        names.append(str(manifest["file"]))
    else:
        snapshot = manifest.get("snapshot")
        if snapshot:
            names.append(f"{snapshot}.7z")
    extras = manifest.get("extras")
    if isinstance(extras, list):
        for extra in extras:
            if isinstance(extra, dict) and extra.get("file"):
                names.append(str(extra["file"]))

    paths: list[Path] = []
    for name in names:
        path = outbox / name
        if not path.is_file():
            raise TransportError(f"outbox archive is missing: {path}")
        paths.append(path)
        sidecar = path.with_name(path.name + ".sha256")
        if sidecar.is_file():
            paths.append(sidecar)
    if not any(path.suffix == ".7z" for path in paths):
        raise TransportError("outbox has no archive")
    return tuple(paths)


def _publish(
    *,
    project_name: str,
    project: Project,
    manifest: Mapping[str, object],
    outbox: Path,
    paths: Paths,
    targets: Mapping[str, Target],
    selected_targets: tuple[str, ...] | None,
    clock: Clock | None,
    environ: Mapping[str, str] | None,
    verify_download_bytes: int = 0,
) -> tuple[TargetResult, ...]:
    names = selected_targets or tuple(project.targets)
    if not targets:
        return ()
    unknown = [name for name in names if name not in targets]
    results: list[TargetResult] = [
        TargetResult(name, "fail", "unknown target", remote=None) for name in unknown
    ]

    files = _manifest_archives(manifest, outbox)
    upload: dict[str, FileHashes] = {str(path): hash_file(path) for path in files}
    snapshot = str(manifest.get("snapshot", ""))
    bytes_arch = manifest.get("bytes_arch")
    sha256 = str(manifest.get("sha256", ""))
    raw_files = manifest.get("files")

    for name in [name for name in names if name in targets]:
        try:
            store = TargetStore(
                name,
                targets[name],
                storage_name(project_name, project),
                environ=environ,
                clock=clock,
            )
            result = store.publish_files(upload, verify_download_bytes=verify_download_bytes)
        except TransportError as exc:
            result = TargetResult(name, "fail", str(exc))
        results.append(result)

    ok_names = [result.target for result in results if result.status == "ok"]
    verified_at = iso_utc(utc_now(clock))
    latest = {
        "version": 1,
        "project": project_name,
        "snapshot": snapshot,
        "verified_at": verified_at,
        "checked_at": verified_at,
        "targets": ok_names,
        "files": [str(item) for item in raw_files] if isinstance(raw_files, list) else [],
        "bundle": manifest.get("bundle"),
        "bundle_base": manifest.get("bundle_base"),
        "git": {
            "head": manifest.get("git_head"),
            "dirty": manifest.get("git_dirty"),
        },
        "bytes": bytes_arch,
        "sha256": sha256,
        "pass_v": manifest.get("pass_v", 1),
    }
    final: list[TargetResult] = []
    for result in results:
        if result.status != "ok":
            final.append(result)
            continue
        store = TargetStore(
            result.target,
            targets[result.target],
            storage_name(project_name, project),
            environ=environ,
            clock=clock,
        )
        final.append(
            store.publish_metadata(
                snapshot=snapshot,
                verified_at=result.verified_at or verified_at,
                sha256=sha256,
                bytes_arch=bytes_arch if isinstance(bytes_arch, int) else 0,
                latest=latest,
                restore=restore_template(project_name),
            )
        )
    return tuple(final)


def _refresh_checked_at(
    *,
    project_name: str,
    project: Project,
    targets: Mapping[str, Target],
    environ: Mapping[str, str] | None,
    clock: Clock | None,
    checked_at: str,
    snapshot: str | None,
) -> None:
    """Best-effort freshness marker for an unchanged tree; never fails a run."""
    for name in project.targets:
        target = targets.get(name)
        if target is None:
            continue
        try:
            store = TargetStore(
                name,
                target,
                storage_name(project_name, project),
                environ=environ,
                clock=clock,
            )
            store.touch_latest(checked_at, expected_snapshot=snapshot)
        except (OSError, TransportError):
            continue


def _outbox_tree_hash(outbox: Path) -> str | None:
    manifest_path = outbox / "manifest.json"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    value = data.get("tree_hash") if isinstance(data, dict) else None
    return str(value) if value else None


def _resend(
    *,
    project_name: str,
    project: Project,
    defaults: Defaults,
    paths: Paths,
    targets: Mapping[str, Target],
    selected_targets: tuple[str, ...] | None,
    clock: Clock | None,
    environ: Mapping[str, str] | None,
    state: StateStore,
    created_at: str,
    current_hash: str | None,
) -> RunResult | None:
    outbox = paths.outbox_dir(project_name)
    manifest_path = outbox / "manifest.json"
    reported_manifest: Path | None = manifest_path
    poisoned = False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise TransportError("outbox manifest is not an object")
        results = _publish(
            project_name=project_name,
            project=project,
            manifest=manifest,
            outbox=outbox,
            paths=paths,
            targets=targets,
            selected_targets=selected_targets,
            clock=clock,
            environ=environ,
            verify_download_bytes=defaults.verify_download_bytes,
        )
    except (OSError, json.JSONDecodeError) as exc:
        poisoned = True
        results = (TargetResult("outbox", "fail", f"resend failed: {exc}"),)
    except TransportError as exc:
        # _publish turns per-target network errors into TargetResult(fail), so a
        # raised TransportError here means the outbox itself is unusable.
        poisoned = True
        results = (TargetResult("outbox", "fail", f"resend failed: {exc}"),)

    if poisoned:
        _clear_outbox(outbox)
        log_event(
            paths.logs_dir(),
            project_name,
            "run",
            level="warning",
            status="yellow",
            message="outbox was incomplete; dropped and will be rebuilt",
            clock=clock,
        )
        return None

    status = _status(results)
    snapshot = manifest.get("snapshot") if isinstance(manifest, dict) else None
    full_delivery = _all_targets_delivered(project, results)
    if status == "green" and full_delivery:
        _clear_outbox(outbox)
        reported_manifest = None
    state.record_run(
        project=project_name,
        status=status,
        created_at=created_at,
        tree_hash=current_hash,
        snapshot=str(snapshot) if snapshot else None,
        targets=_delivered_names(results),
        message="outbox resent" if status == "green" else "outbox resend incomplete",
    )
    log_event(
        paths.logs_dir(),
        project_name,
        "run",
        level="info" if status == "green" else "error",
        status=status,
        snapshot=snapshot,
        targets=[{"target": item.target, "status": item.status} for item in results],
        clock=clock,
    )
    return RunResult(
        project=project_name,
        status=status,
        snapshot=str(snapshot) if snapshot else None,
        tree_hash=current_hash,
        archives=(),
        manifest_path=reported_manifest,
        targets=results,
        message="outbox resent" if status == "green" else "outbox resend incomplete",
    )


def run_project(
    project_name: str,
    project: Project,
    defaults: Defaults,
    paths: Paths,
    *,
    passphrase: str,
    targets: Mapping[str, Target] | None = None,
    selected_targets: tuple[str, ...] | None = None,
    environ: Mapping[str, str] | None = None,
    clock: Clock | None = None,
    seven_zip: str | None = None,
    if_changed: bool = True,
    pending_uploads: bool = False,
) -> RunResult:
    """Run the snapshot pipeline under a per-project lock."""
    moment = utc_now(clock)
    created_at = iso_utc(moment)
    paths.ensure()
    state = StateStore(paths.state_dir())
    registry_targets = targets or {}

    try:
        with project_lock(project_name, paths):
            return _run_locked(
                project_name=project_name,
                project=project,
                defaults=defaults,
                paths=paths,
                passphrase=passphrase,
                targets=registry_targets,
                selected_targets=selected_targets,
                environ=environ,
                clock=clock,
                seven_zip=seven_zip,
                if_changed=if_changed,
                pending_uploads=pending_uploads,
                state=state,
                moment=moment,
                created_at=created_at,
            )
    except ProjectBusyError as exc:
        log_event(
            paths.logs_dir(),
            project_name,
            "run",
            status="skip",
            message=str(exc),
            clock=clock,
        )
        return RunResult(
            project=project_name,
            status="skip",
            snapshot=None,
            tree_hash=None,
            archives=(),
            manifest_path=None,
            message=str(exc),
        )


def _previous_base_head(
    repo: Path,
    previous: dict[str, object] | None,
    receiving_targets: tuple[str, ...],
) -> str | None:
    """Resolve the last delivered git head when the repo can chain from it."""
    if previous is None:
        return None
    if not set(receiving_targets).issubset(delivered_targets(previous)):
        return None
    snapshot = str(previous.get("snapshot") or "")
    marker = "_g"
    if marker not in snapshot:
        return None
    short = snapshot.rsplit(marker, 1)[1]
    if len(short) != 7 or any(char not in "0123456789abcdef" for char in short):
        return None
    return resolve_commit(repo, short)


def _run_locked(
    *,
    project_name: str,
    project: Project,
    defaults: Defaults,
    paths: Paths,
    passphrase: str,
    targets: Mapping[str, Target],
    selected_targets: tuple[str, ...] | None,
    environ: Mapping[str, str] | None,
    clock: Clock | None,
    seven_zip: str | None,
    if_changed: bool,
    pending_uploads: bool,
    state: StateStore,
    moment: datetime,
    created_at: str,
) -> RunResult:
    current_hash: str | None = None
    archives: tuple[ArchiveResult, ...] = ()
    outbox = paths.outbox_dir(project_name)
    # An outbox that already holds an undelivered snapshot belongs to a previous
    # run: a failure here must not destroy the only copy of that tree.
    pending_outbox = (outbox / "manifest.json").is_file()
    try:
        scan = scan_project(project_name, project, defaults, clock=clock)
        current_hash = tree_hash(scan.files)
        check_paths((item.path for item in scan.files), defaults)

        outbox_pending = bool(targets) and (pending_uploads or (outbox / "manifest.json").is_file())
        # Only a delivered snapshot may satisfy --if-changed. A failed or
        # skipped attempt must never freeze the project. A target added after
        # the last green run also forces a fresh snapshot: otherwise the new
        # target would stay empty until the tree changes.
        previous = state.last_success(project_name)
        same_tree = (
            previous is not None
            and bool(previous.get("snapshot"))
            and previous.get("tree_hash") == current_hash
        )
        already_delivered = not targets or set(project.targets).issubset(
            delivered_targets(previous)
        )

        if if_changed and same_tree and already_delivered and not outbox_pending:
            state.record_run(
                project=project_name,
                status="unchanged",
                created_at=created_at,
                tree_hash=current_hash,
                snapshot=str(previous["snapshot"])
                if previous and previous.get("snapshot")
                else None,
                message="tree hash unchanged",
            )
            log_event(
                paths.logs_dir(),
                project_name,
                "run",
                status="unchanged",
                snapshot=previous.get("snapshot") if previous else None,
                clock=clock,
            )
            if targets:
                _refresh_checked_at(
                    project_name=project_name,
                    project=project,
                    targets=targets,
                    environ=environ,
                    clock=clock,
                    checked_at=created_at,
                    snapshot=str(previous["snapshot"])
                    if previous and previous.get("snapshot")
                    else None,
                )
            return RunResult(
                project=project_name,
                status="unchanged",
                snapshot=str(previous["snapshot"])
                if previous and previous.get("snapshot")
                else None,
                tree_hash=current_hash,
                archives=(),
                manifest_path=None,
                message="tree hash unchanged",
            )

        if outbox_pending:
            outbox_tree = _outbox_tree_hash(outbox)
            resent = _resend(
                project_name=project_name,
                project=project,
                defaults=defaults,
                paths=paths,
                targets=targets,
                selected_targets=selected_targets,
                clock=clock,
                environ=environ,
                state=state,
                created_at=created_at,
                current_hash=current_hash,
            )
            if resent is not None and (resent.status != "green" or outbox_tree == current_hash):
                return resent

        outbox.mkdir(parents=True, exist_ok=True)
        write_scan(scan, outbox / "scan.json")

        bundle = None
        if scan.git_requested:
            base_head = _previous_base_head(
                Path(scan.root),
                previous,
                selected_targets or tuple(project.targets),
            )
            bundle = create_bundle(Path(scan.root), outbox, base_head=base_head)
        head = bundle.head if bundle is not None else git_head(Path(scan.root))
        dirty = (
            bundle.dirty if bundle is not None else git_is_dirty(Path(scan.root), missing_ok=True)
        )
        snapshot = snapshot_name(project_name, moment, head)

        executable = seven_zip or find_seven_zip()
        if scan.mode == "layered":
            if not project.layers:
                raise ArchiveError("layered project has no layers")
            archives = create_layered_archives(
                project_root=Path(scan.root),
                files=scan.files,
                layers=project.layers,
                destination=outbox,
                snapshot=snapshot,
                password=passphrase,
                seven_zip=executable,
            )
        else:
            archives = (
                create_archive(
                    project_root=Path(scan.root),
                    files=scan.files,
                    destination=outbox,
                    snapshot=snapshot,
                    password=passphrase,
                    seven_zip=executable,
                ),
            )

        for archive in archives:
            names = list_archive(executable, archive.path, passphrase)
            check_archive_names(names, defaults)
            write_sidecar(archive.path)

        # TOCTOU guard: the file list was captured before 7z read the files.
        # Re-scan after archiving; a changed tree is not published at all.
        try:
            post_scan = scan_project(project_name, project, defaults, clock=clock)
        except Exception as exc:
            raise TreeChangedDuringArchive(f"tree changed during archive: {exc}") from exc
        if tree_hash(post_scan.files) != current_hash:
            raise TreeChangedDuringArchive("tree changed during archive")

        extras: list[dict[str, object]] = []
        if bundle is not None:
            bundle_path = bundle.path
            kind = "git-bundle"
            if defaults.bundle_encryption == "encrypt":
                bundle_path = encrypt_file(
                    bundle.path,
                    destination_dir=outbox,
                    password=passphrase,
                    seven_zip=executable,
                )
                # The plain bundle must never reach a target or the outbox.
                bundle.path.unlink(missing_ok=True)
                kind = "git-bundle-encrypted"
            else:
                log_event(
                    paths.logs_dir(),
                    project_name,
                    "bundle",
                    level="warning",
                    status="plain",
                    snapshot=snapshot,
                    message="bundle_encryption=plain: git history is uploaded unencrypted",
                    clock=clock,
                )
            bundle_hashes = hash_file(bundle_path)
            write_sidecar(bundle_path)
            extra: dict[str, object] = {
                "file": bundle_path.name,
                "sha256": bundle_hashes.sha256,
                "md5": bundle_hashes.md5,
                "bytes": bundle_hashes.size,
                "head": bundle.head,
                "kind": kind,
            }
            if bundle.base_head is not None:
                extra["base_head"] = bundle.base_head
            extras.append(extra)

        manifest = build_manifest(
            project=project_name,
            snapshot=snapshot,
            created_at=moment,
            git_head=head,
            git_dirty=dirty,
            mode=scan.mode,
            bytes_raw=scan.total_bytes,
            archives=archives,
            tree_hash=current_hash,
            extras=extras,
            pass_version=get_passphrase_version(environ),
        )
        manifest_path = outbox / "manifest.json"
        write_manifest(manifest, manifest_path)
        reported_manifest: Path | None = manifest_path

        results = _publish(
            project_name=project_name,
            project=project,
            manifest=manifest,
            outbox=outbox,
            paths=paths,
            targets=targets,
            selected_targets=selected_targets,
            clock=clock,
            environ=environ,
            verify_download_bytes=defaults.verify_download_bytes,
        )
        status = _status(results)
        if status == "green" and _all_targets_delivered(project, results):
            _clear_outbox(outbox)
            reported_manifest = None
        bytes_arch = manifest["bytes_arch"]
        state.record_run(
            project=project_name,
            status=status,
            created_at=created_at,
            tree_hash=current_hash,
            snapshot=snapshot,
            sha256=str(manifest["sha256"]),
            bytes_arch=bytes_arch if isinstance(bytes_arch, int) else 0,
            targets=_delivered_names(results),
            message=None if status == "green" else status,
        )
        log_event(
            paths.logs_dir(),
            project_name,
            "run",
            level="info" if status in {"green", "skip"} else "error",
            status=status,
            snapshot=snapshot,
            files=scan.total_files,
            bytes_raw=scan.total_bytes,
            bytes_arch=manifest["bytes_arch"],
            targets=[{"target": item.target, "status": item.status} for item in results],
            clock=clock,
        )
        return RunResult(
            project=project_name,
            status=status,
            snapshot=snapshot,
            tree_hash=current_hash,
            archives=archives,
            manifest_path=reported_manifest,
            targets=results,
        )
    except Exception as exc:
        # A tree that changed mid-archive is a diagnostic case: keep the whole
        # outbox (scan, archives, bundle) so the operator can compare it with
        # the live tree.
        if not isinstance(exc, TreeChangedDuringArchive):
            _cleanup(archives)
            if not pending_outbox:
                with contextlib.suppress(OSError):
                    _clear_outbox(outbox)
        _record_error(state, project_name, created_at, current_hash, exc)
        log_event(
            paths.logs_dir(),
            project_name,
            "run",
            level="error",
            status="red",
            error=redact(f"{type(exc).__name__}: {exc}"),
            clock=clock,
        )
        raise
