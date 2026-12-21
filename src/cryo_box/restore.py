"""Restore a snapshot into an empty quarantine.

The path is deliberately explicit: LATEST.json → download → sha256 → safe 7z
extraction → optional git bundle clone → optional ``check_cmd``. Nothing is
ever extracted over a working tree.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from cryo_box.archive import (
    ArchiveError,
    extract_archive,
    find_seven_zip,
    get_passphrase_for_version,
)
from cryo_box.clock import Clock
from cryo_box.gitsnapshot import is_bundle_name, is_encrypted_bundle_name
from cryo_box.manifest import verify_sidecar, write_private
from cryo_box.registry import LocalTarget, Project, Target, storage_name
from cryo_box.retention import parse_index, snapshot_bundle_name
from cryo_box.transport import TargetStore, TransportError


class RestoreError(Exception):
    """The snapshot cannot be restored safely."""


@dataclass(frozen=True)
class RestoreResult:
    """Outcome of one restore/drill."""

    project: str
    snapshot: str
    target: str
    dest: Path
    files: tuple[str, ...]
    extracted: bool
    bundle: str | None = None
    check: str = "skipped"
    tree: Path | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "green" if self.extracted else "yellow",
            "project": self.project,
            "snapshot": self.snapshot,
            "target": self.target,
            "dest": str(self.dest),
            "files": list(self.files),
            "extracted": self.extracted,
            "bundle": self.bundle,
            "check": self.check,
            "tree": str(self.tree) if self.tree else None,
        }


def _sidecar_sha256(sidecar: Path) -> str:
    """First token of a sidecar file: the recorded sha256."""
    try:
        return sidecar.read_text(encoding="utf-8").split()[0]
    except (OSError, IndexError):
        return ""


def _safe_filename(name: str) -> str:
    if not name or Path(name).name != name or name in {".", ".."}:
        raise RestoreError(f"unsafe snapshot file name: {name}")
    return name


def _latest_candidates(
    project_name: str,
    project: Project,
    targets: Mapping[str, Target],
    *,
    target: str | None,
    environ: Mapping[str, str] | None,
    clock: Clock | None,
) -> list[tuple[TargetStore, dict[str, object]]]:
    """All targets with a readable LATEST.json, in project order.

    The caller tries them one by one: spec promises Mail → S3 fallback when a
    target is stale or an object is missing.
    """
    names = (target,) if target else tuple(project.targets)
    errors: list[str] = []
    candidates: list[tuple[TargetStore, dict[str, object]]] = []
    for name in names:
        spec = targets.get(name)
        if spec is None:
            errors.append(f"{name}: unknown target")
            continue
        try:
            store = TargetStore(
                name,
                spec,
                storage_name(project_name, project),
                environ=environ,
                clock=clock,
                purpose="read",
            )
            if isinstance(spec, LocalTarget) and not store.enabled:
                errors.append(f"{name}: target is not available")
                continue
            payload = store.read_text("LATEST.json")
        except TransportError as exc:
            errors.append(f"{name}: {exc}")
            continue
        if not payload:
            errors.append(f"{name}: LATEST.json is missing")
            continue
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            errors.append(f"{name}: invalid LATEST.json: {exc}")
            continue
        if not isinstance(data, dict) or not data.get("snapshot"):
            errors.append(f"{name}: LATEST.json has no snapshot")
            continue
        candidates.append((store, data))
    if not candidates:
        joined = "; ".join(errors) if errors else "no targets"
        raise RestoreError(f"no restorable snapshot: {joined}")
    return candidates


def _prepare_destination(destination: Path) -> None:
    if destination.exists():
        if not destination.is_dir():
            raise RestoreError(f"destination is not a directory: {destination}")
        if any(destination.iterdir()):
            raise RestoreError(f"destination is not empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)


def _snapshot_files(
    store: TargetStore, latest: Mapping[str, object], selected: str
) -> tuple[str, ...]:
    """Objects of one snapshot: LATEST.files, INDEX.files, or target listing.

    Layered snapshots consist of several archives, so guessing
    ``<snapshot>.7z`` is only the last resort for legacy single-mode targets.
    """
    with_files: list[str] = []
    raw = latest.get("files")
    if selected == str(latest.get("snapshot", "")) and isinstance(raw, list):
        with_files = [str(item) for item in raw]
    if not with_files:
        try:
            payload = store.read_text("INDEX.jsonl") or ""
        except TransportError:
            payload = ""
        for entry in parse_index(payload):
            if entry.snapshot == selected and entry.files:
                with_files = list(entry.files)
                break
    if not with_files:
        try:
            existing = set(store.list_files())
        except TransportError:
            existing = set()
        exact = f"{selected}.7z"
        if exact in existing:
            with_files = [exact]
        else:
            with_files = sorted(
                name
                for name in existing
                if name.startswith(f"{selected}_") and name.endswith(".7z")
            )
    if not with_files:
        with_files = [f"{selected}.7z"]
    return tuple(_safe_filename(name) for name in with_files)


def _candidate_bundle(
    store: TargetStore, latest: Mapping[str, object], selected: str, files: tuple[str, ...]
) -> str | None:
    raw_bundle = latest.get("bundle")
    bundle_name = str(raw_bundle) if raw_bundle else None
    if selected == str(latest.get("snapshot", "")) and bundle_name:
        return bundle_name
    for suffix in (".bundle.7z", ".bundle"):
        found = next((name for name in files if name.endswith(suffix)), None)
        if found is not None:
            return found
    try:
        existing = set(store.list_files())
    except TransportError:
        return None
    for encrypted in (True, False):
        candidate = snapshot_bundle_name(selected, encrypted=encrypted)
        if candidate is not None and candidate in existing:
            return candidate
    return None


_CHECK_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)


def _check_environment() -> dict[str, str]:
    """Environment for ``check_cmd``: never provider keys or the passphrase."""
    env = {key: value for key, value in os.environ.items() if key in _CHECK_ENV_KEYS}
    env.setdefault("PATH", os.defpath)
    return env


def _run_check(command: str, cwd: Path) -> str:
    try:
        completed = subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
            env=_check_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RestoreError(f"check_cmd could not run: {type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise RestoreError(f"check_cmd failed with exit {completed.returncode}")
    return "ok"


def primary_archive_name(latest: Mapping[str, object], snapshot: str) -> str:
    """Name of the archive whose sha256 is the ``LATEST.json`` anchor.

    Single-mode snapshots use ``<snapshot>.7z``. Layered snapshots record the
    primary layer in ``archives[0].file``, so hard-coding ``<snapshot>.7z``
    would silently skip the anchor check there.
    """
    archives = latest.get("archives")
    if isinstance(archives, list) and archives:
        first = archives[0]
        if isinstance(first, dict):
            name = first.get("file")
            if isinstance(name, str) and name.endswith(".7z") and not is_bundle_name(name):
                return name
    return f"{snapshot}.7z"


def _anchor_sha256(store: TargetStore, latest: Mapping[str, object], selected: str) -> str | None:
    """sha256 recorded outside the archive's own sidecar.

    A sidecar only proves that an object matches itself; both files live on the
    same target and can be replaced together. ``LATEST.json`` is the anchor for
    the current snapshot, ``INDEX.jsonl`` for older ones. Missing anchors are
    returned as ``None`` so the caller can decide how strict to be.
    """
    if selected == str(latest.get("snapshot", "")):
        value = latest.get("sha256")
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
        return None
    try:
        payload = store.read_text("INDEX.jsonl") or ""
    except TransportError:
        return None
    entries = [
        entry for entry in parse_index(payload) if entry.snapshot == selected and entry.sha256
    ]
    if not entries:
        return None
    return max(entries, key=lambda entry: entry.verified_at).sha256.lower()


def restore_project(
    project_name: str,
    project: Project,
    targets: Mapping[str, Target],
    *,
    destination: Path,
    snapshot: str | None = None,
    target: str | None = None,
    environ: Mapping[str, str] | None = None,
    seven_zip: str | None = None,
    passphrase: str = "",
    check: bool = False,
    clock: Clock | None = None,
) -> RestoreResult:
    """Restore the latest (or requested) snapshot into an empty directory."""
    if target is not None and target not in project.targets:
        raise RestoreError(f"target '{target}' is not assigned to project '{project_name}'")

    candidates = _latest_candidates(
        project_name,
        project,
        targets,
        target=target,
        environ=environ,
        clock=clock,
    )
    _prepare_destination(destination)

    store: TargetStore | None = None
    selected = ""
    selected_pass_v = 1
    files: tuple[str, ...] = ()
    bundle_name: str | None = None
    errors: list[str] = []

    for candidate_store, candidate_latest in candidates:
        candidate_selected = snapshot or str(candidate_latest["snapshot"])
        is_latest = candidate_selected == str(candidate_latest.get("snapshot", ""))
        primary = primary_archive_name(candidate_latest, candidate_selected)
        anchor = _anchor_sha256(candidate_store, candidate_latest, candidate_selected)
        downloaded: list[str] = []
        candidate_bundle: str | None = None
        try:
            _safe_filename(f"{candidate_selected}.7z")
            candidate_files = _snapshot_files(candidate_store, candidate_latest, candidate_selected)
            if not any(
                name.endswith(".7z") and not is_bundle_name(name) for name in candidate_files
            ):
                raise RestoreError("LATEST.json lists no archive")
            candidate_bundle = _candidate_bundle(
                candidate_store, candidate_latest, candidate_selected, candidate_files
            )
            for name in candidate_files:
                candidate_store.download(name, destination / name)
                downloaded.append(name)
                if name.endswith(".7z"):
                    sidecar = f"{name}.sha256"
                    candidate_store.download(sidecar, destination / sidecar)
                    downloaded.append(sidecar)
                    if not verify_sidecar(destination / name):
                        raise RestoreError(f"sha256 mismatch: {name}")
                    if name == primary:
                        # The current snapshot must be anchored by LATEST.json:
                        # a missing/blank sha256 there would silently downgrade
                        # verification to the sidecar pair on the same target.
                        if anchor is None:
                            if is_latest:
                                raise RestoreError(
                                    "LATEST.json has no sha256 anchor for the current snapshot"
                                )
                        else:
                            recorded = _sidecar_sha256(destination / sidecar)
                            if recorded.lower() != anchor:
                                raise RestoreError(
                                    f"sidecar {name} does not match the recorded sha256"
                                )
            if candidate_bundle is not None:
                _safe_filename(candidate_bundle)
                if candidate_bundle not in candidate_files:
                    candidate_store.download(candidate_bundle, destination / candidate_bundle)
                    downloaded.append(candidate_bundle)
                bundle_sidecar_name = f"{candidate_bundle}.sha256"
                sidecar_payload = candidate_store.read_text(bundle_sidecar_name)
                if sidecar_payload is None:
                    if is_encrypted_bundle_name(candidate_bundle):
                        raise RestoreError(f"bundle sidecar is missing: {candidate_bundle}")
                    # Snapshots taken before bundle sidecars existed: git's own
                    # bundle verification (clone step) still guards integrity.
                    pass
                else:
                    sidecar_path = destination / bundle_sidecar_name
                    write_private(sidecar_path, sidecar_payload)
                    if bundle_sidecar_name not in candidate_files:
                        downloaded.append(bundle_sidecar_name)
                    if not verify_sidecar(destination / candidate_bundle):
                        raise RestoreError(f"sha256 mismatch: {candidate_bundle}")
        except (OSError, TransportError, RestoreError) as exc:
            for name in downloaded:
                (destination / name).unlink(missing_ok=True)
            errors.append(f"{candidate_store.name}: {exc}")
            continue
        store = candidate_store
        selected = candidate_selected
        raw_pass_v = candidate_latest.get("pass_v", 1)
        if (
            isinstance(raw_pass_v, int)
            and not isinstance(raw_pass_v, bool)
            and 1 <= raw_pass_v <= 9
        ):
            selected_pass_v = raw_pass_v
        files = candidate_files
        bundle_name = candidate_bundle
        break

    if store is None:
        raise RestoreError("cannot restore from any target: " + "; ".join(errors))

    resolved_passphrase = passphrase
    if not resolved_passphrase:
        try:
            resolved_passphrase = get_passphrase_for_version(selected_pass_v, environ)
        except ArchiveError as exc:
            raise RestoreError(str(exc)) from exc

    executable = seven_zip or find_seven_zip()
    tree = destination / "tree"
    tree_archives = tuple(
        destination / name for name in files if name.endswith(".7z") and not is_bundle_name(name)
    )
    if not tree_archives:
        raise RestoreError("snapshot has no tree archive")
    try:
        extract_archive(executable, tree_archives, tree, resolved_passphrase)
    except ArchiveError as exc:
        raise RestoreError(f"extraction failed: {exc}") from exc

    bundle_state = None
    if bundle_name is not None:
        git = shutil.which("git")
        if not git:
            raise RestoreError("git is required to clone the bundle")
        bundle_source = destination / bundle_name
        if is_encrypted_bundle_name(bundle_name):
            bundle_dir = destination / "_bundle"
            try:
                extract_archive(executable, (bundle_source,), bundle_dir, resolved_passphrase)
            except ArchiveError as exc:
                raise RestoreError(f"bundle decryption failed: {exc}") from exc
            bundle_source = bundle_dir / bundle_name[: -len(".7z")]
            if not bundle_source.is_file():
                raise RestoreError(f"decrypted bundle is missing: {bundle_source.name}")
        repo = destination / "repo"
        try:
            completed = subprocess.run(
                [git, "clone", str(bundle_source), str(repo)],
                capture_output=True,
                text=True,
                timeout=900,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RestoreError(f"git clone failed: {type(exc).__name__}") from exc
        if completed.returncode != 0:
            raise RestoreError(f"git clone failed: {completed.stderr.strip()}")
        bundle_state = "cloned"

    check_state = "skipped"
    if check:
        if not project.check_cmd:
            raise RestoreError("check requested but project.check_cmd is not configured")
        check_state = _run_check(project.check_cmd, tree)

    return RestoreResult(
        project=project_name,
        snapshot=selected,
        target=store.name,
        dest=destination,
        files=files,
        extracted=True,
        bundle=bundle_state,
        check=check_state,
        tree=tree,
    )
