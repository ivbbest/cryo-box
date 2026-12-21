#!/usr/bin/env python3
"""Read-only restore drill: LATEST → download → sha256 → optional 7z test."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

from cryo_box.archive import ArchiveError, assert_safe_names, extract_archive, find_seven_zip
from cryo_box.gitsnapshot import is_bundle_name, is_encrypted_bundle_name
from cryo_box.manifest import verify_sidecar
from cryo_box.redact import redact
from cryo_box.registry import LocalTarget, Project, RegistryError, load_registry, storage_name
from cryo_box.restore import RestoreError, primary_archive_name, restore_project
from cryo_box.retention import parse_index, sanitize_latest, snapshot_bundle_name
from cryo_box.transport import TargetStore, TransportError


def _assert_local_names(names: list[str]) -> None:
    """Reject names that are not plain basenames before touching the quarantine."""
    for name in names:
        if not name or Path(name).name != name or name in {".", ".."}:
            raise ValueError(f"unsafe object name: {name}")
    assert_safe_names(names)


def _sidecar_sha256(path: Path) -> str:
    """Return the digest recorded in a sha256sum-compatible sidecar."""
    return path.read_text(encoding="utf-8").split()[0].lower()


def _bundle_name(
    latest: Mapping[str, object],
    listed: list[str],
    snapshot: str,
    store: TargetStore,
) -> str | None:
    """Find the bundle object, including one that LATEST.json no longer lists.

    A writer who can edit ``LATEST.json`` could delete the ``bundle`` key and
    the bundle entry from ``files``. Restore already falls back to the name
    derived from the snapshot id; drill must do the same to avoid a false
    green where the git history is present but never verified.
    """
    raw_bundle = latest.get("bundle")
    if isinstance(raw_bundle, str) and raw_bundle:
        return raw_bundle
    for name in listed:
        if is_bundle_name(name):
            return name
    existing: set[str] | None = None
    for encrypted in (True, False):
        candidate = snapshot_bundle_name(snapshot, encrypted=encrypted)
        if candidate is None:
            continue
        if existing is None:
            try:
                existing = set(store.list_files())
            except TransportError:
                existing = set()
        if candidate in existing:
            return candidate
    return None


def _bundle_required(
    project: Project, latest: Mapping[str, object], snapshot: str, store: TargetStore
) -> bool:
    """True when the snapshot should carry git history but no bundle was found."""
    if ".git" in project.include:
        return True
    # Older LATEST.json may omit files/bundle. INDEX is written alongside it,
    # so a missing bundle there is another signal that history was lost.
    try:
        payload = store.read_text("INDEX.jsonl") or ""
    except TransportError:
        return False
    return any(
        entry.snapshot == snapshot and any(is_bundle_name(name) for name in entry.files)
        for entry in parse_index(payload)
    )


def _verify_target(
    store: TargetStore,
    *,
    project: Project,
    destination: Path,
    light: bool,
    known_targets: Mapping[str, object],
    environ: Mapping[str, str],
) -> dict[str, object]:
    """Run the light verification for one target and return its summary."""
    payload = store.read_text("LATEST.json")
    if not payload:
        raise ValueError("LATEST.json is missing")
    raw = json.loads(payload)
    if not isinstance(raw, dict):
        raise ValueError("LATEST.json is not an object")
    clean = sanitize_latest(raw, known_targets=known_targets)
    snapshot = str(clean.get("snapshot") or "")
    if not snapshot:
        raise ValueError("LATEST.json has no valid snapshot")

    raw_files = raw.get("files")
    listed = [str(item) for item in raw_files] if isinstance(raw_files, list) else []
    archives = [name for name in listed if name.endswith(".7z") and not is_bundle_name(name)]
    if not archives:
        archives = [f"{snapshot}.7z"]
    if not any(name.endswith(".7z") for name in archives):
        raise ValueError("LATEST.json lists no archive")
    _assert_local_names(archives)
    verified: list[str] = []

    for archive in archives:
        store.download(archive, destination / archive)
        store.download(f"{archive}.sha256", destination / f"{archive}.sha256")
        if not verify_sidecar(destination / archive):
            raise ValueError(f"sha256 mismatch: {archive}")
        verified.append(archive)

    # The primary archive must also match the sha256 recorded in LATEST.json.
    # restore_project enforces this anchor; drill without it reports green for
    # a target that restore would reject.
    expected = str(clean.get("sha256") or "")
    primary = primary_archive_name(raw, snapshot)
    if expected and primary in archives:
        recorded = _sidecar_sha256(destination / f"{primary}.sha256")
        if recorded != expected:
            raise ValueError(f"sidecar {primary} does not match LATEST.json sha256")

    bundle_name = _bundle_name(clean, listed, snapshot, store)
    if bundle_name is None:
        if _bundle_required(project, raw, snapshot, store):
            raise ValueError("git bundle is missing from LATEST.json and the target")
    else:
        _assert_local_names([bundle_name])
        store.download(bundle_name, destination / bundle_name)
        bundle_sidecar = store.read_text(f"{bundle_name}.sha256")
        if bundle_sidecar is not None:
            (destination / f"{bundle_name}.sha256").write_text(bundle_sidecar, encoding="utf-8")
            if not verify_sidecar(destination / bundle_name):
                raise ValueError(f"sha256 mismatch: {bundle_name}")
        elif is_encrypted_bundle_name(bundle_name):
            raise ValueError(f"bundle sidecar is missing: {bundle_name}")
        bundle_source = destination / bundle_name
        verify_bundle = True
        if is_encrypted_bundle_name(bundle_name):
            if light:
                # The encrypted bundle is authenticated by its sidecar above;
                # decrypting it needs the passphrase and stays in the
                # deep/local path.
                verify_bundle = False
            else:
                passphrase = environ.get("ARCHIVE_PASSPHRASE", "")
                if not passphrase:
                    raise ValueError("ARCHIVE_PASSPHRASE missing for encrypted bundle")
                bundle_dir = destination / "bundle"
                extract_archive(
                    find_seven_zip(),
                    (bundle_source,),
                    bundle_dir,
                    passphrase,
                )
                bundle_source = bundle_dir / bundle_name[: -len(".7z")]
                if not bundle_source.is_file():
                    raise ValueError(f"decrypted bundle is missing: {bundle_source.name}")
        if verify_bundle:
            git = shutil.which("git")
            if git is None:
                raise ValueError("git is not installed")
            verified_bundle = subprocess.run(
                [git, "bundle", "verify", str(bundle_source)],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if verified_bundle.returncode != 0:
                raise ValueError(f"git bundle verify failed: {bundle_name}")
        verified.append(bundle_name)

    return {"snapshot": snapshot, "objects": verified}


def _red(reason: str, *, errors: list[str], results: list[dict[str, object]]) -> dict[str, object]:
    payload: dict[str, object] = {"status": "red", "reason": reason, "errors": errors}
    if results:
        payload["results"] = results
    return payload


def _emit(payload: dict[str, object], as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(payload)
    return 0 if payload.get("status") == "green" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="registry.yaml", type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--target", default=None)
    parser.add_argument("--dest", default=None, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--deep", action="store_true")
    mode.add_argument(
        "--light",
        action="store_true",
        help="verify metadata and sidecars only; skip encrypted bundle contents",
    )
    parser.add_argument(
        "--all-targets",
        action="store_true",
        help="verify every enabled target instead of the first successful one",
    )
    parser.add_argument(
        "--skip-local",
        action="store_true",
        help="ignore local targets (CI runners do not have the owner's disk)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="run project.check_cmd after a deep restore (requires --deep)",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.check and not args.deep:
        parser.error("--check requires --deep")
    if args.all_targets and args.deep:
        parser.error("--all-targets is only supported for light drill")
    if args.skip_local and args.deep:
        parser.error("--skip-local is only supported for light drill")

    try:
        registry = load_registry(args.config)
    except RegistryError as exc:
        print(f"drill: {exc}", file=sys.stderr)
        return 3
    project = registry.projects.get(args.project)
    if project is None:
        print(f"drill: unknown project: {args.project}", file=sys.stderr)
        return 2

    target_names = [args.target] if args.target else list(project.targets)
    if args.skip_local:
        target_names = [
            name for name in target_names if not isinstance(registry.targets.get(name), LocalTarget)
        ]
        if not target_names:
            return _emit(
                {"status": "red", "reason": "no non-local targets to verify"},
                args.json,
            )
    created_temp = args.dest is None
    destination = args.dest or Path(tempfile.mkdtemp(prefix="cryo-drill-"))

    try:
        if args.deep:
            passphrase = os.environ.get("ARCHIVE_PASSPHRASE", "")
            if not passphrase:
                return _emit({"status": "red", "reason": "ARCHIVE_PASSPHRASE missing"}, args.json)
            try:
                restored = restore_project(
                    args.project,
                    project,
                    registry.targets,
                    destination=destination,
                    target=args.target,
                    environ=os.environ,
                    seven_zip=find_seven_zip(),
                    passphrase=passphrase,
                    check=args.check,
                )
            except (RestoreError, ArchiveError, OSError, subprocess.SubprocessError) as exc:
                return _emit({"status": "red", "reason": redact(str(exc))}, args.json)
            payload = restored.to_dict()
            payload["deep"] = True
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(payload)
            return 0

        try:
            destination.mkdir(parents=True, exist_ok=True)
            if any(destination.iterdir()):
                return _emit(
                    {
                        "status": "red",
                        "reason": f"destination is not empty: {destination}",
                    },
                    args.json,
                )
        except OSError as exc:
            return _emit(
                {"status": "red", "reason": f"cannot use destination: {redact(str(exc))}"},
                args.json,
            )

        results: list[dict[str, object]] = []
        for name in target_names:
            target = registry.targets.get(name)
            if target is None:
                results.append({"target": name, "status": "red", "reason": "unknown target"})
                continue
            workdir = destination / name if len(target_names) > 1 else destination
            try:
                store = TargetStore(
                    name,
                    target,
                    storage_name(args.project, project),
                    environ=os.environ,
                )
                if not store.enabled:
                    results.append({"target": name, "status": "skip"})
                    continue
                workdir.mkdir(parents=True, exist_ok=True)
                verified = _verify_target(
                    store,
                    project=project,
                    destination=workdir,
                    light=args.light,
                    known_targets=registry.targets,
                    environ=os.environ,
                )
            except (
                ArchiveError,
                TransportError,
                OSError,
                json.JSONDecodeError,
                KeyError,
                TypeError,
                ValueError,
                subprocess.SubprocessError,
            ) as exc:
                results.append({"target": name, "status": "red", "reason": redact(str(exc))})
                continue
            results.append({"target": name, "status": "green", **verified})
            if not args.all_targets:
                break

        enabled = [item for item in results if item["status"] != "skip"]
        green = [item for item in enabled if item["status"] == "green"]
        checked = enabled if args.all_targets else green
        success = bool(checked) and len(green) == len(checked)
        if not success:
            errors = [
                f"{item['target']}: {item.get('reason', 'not verified')}"
                for item in results
                if item["status"] == "red"
            ]
            reason = "target verification failed" if errors else "no LATEST.json"
            return _emit(_red(reason, errors=errors, results=results), args.json)

        payload: dict[str, object] = {
            "status": "green",
            "sha256": "ok",
            "deep": "skipped",
            "dest": str(destination),
        }
        if args.all_targets:
            payload["targets"] = [item["target"] for item in green]
            payload["results"] = results
        else:
            payload.update(
                snapshot=green[0]["snapshot"],
                target=green[0]["target"],
                objects=green[0]["objects"],
            )
        return _emit(payload, args.json)
    finally:
        if created_temp:
            shutil.rmtree(destination, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
