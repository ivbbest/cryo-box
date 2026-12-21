#!/usr/bin/env python3
"""Canary full path on one target: upload → verify → prune-dry → delete."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from cryo_box.archive import (
    MissingPassphraseError,
    MissingToolError,
    find_seven_zip,
    get_passphrase,
)
from cryo_box.clock import utc_now
from cryo_box.paths import Paths
from cryo_box.registry import Defaults, Project, RegistryError, Retention, load_registry
from cryo_box.retention import prune_target
from cryo_box.run import run_project
from cryo_box.transport import TargetStore, TransportError

PROJECT = "canary"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="registry.yaml", type=Path)
    parser.add_argument("--target", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        registry = load_registry(args.config)
    except RegistryError as exc:
        print(f"canary: {exc}", file=sys.stderr)
        return 3
    target = registry.targets.get(args.target)
    if target is None:
        print(f"canary: unknown target: {args.target}", file=sys.stderr)
        return 2
    try:
        passphrase = get_passphrase()
        seven = find_seven_zip()
    except (MissingPassphraseError, MissingToolError) as exc:
        print(f"canary: skip: {exc}", file=sys.stderr)
        return 3

    with tempfile.TemporaryDirectory(prefix="cryo-canary-") as temporary:
        root = Path(temporary)
        project_root = root / "project"
        project_root.mkdir()
        (project_root / "payload.txt").write_text(
            f"cryo-box canary {utc_now().isoformat()}\n", encoding="utf-8"
        )
        project = Project(path=str(project_root), include=["payload.txt"], targets=[args.target])
        result = run_project(
            PROJECT,
            project,
            Defaults(),
            Paths(root / "cache"),
            passphrase=passphrase,
            targets={args.target: target},
            seven_zip=seven,
        )
        if result.status != "green":
            print(
                json.dumps(
                    {"status": result.status, "targets": [t.__dict__ for t in result.targets]}
                )
                if args.json
                else f"canary: {result.status}: {result.targets}",
                file=sys.stderr,
            )
            return 1

        store = TargetStore(args.target, target, PROJECT, environ=os.environ)
        policy = Retention(daily=1, weekly=1, monthly=1, prune=True)
        dry = prune_target(
            store,
            project=PROJECT,
            policy=policy,
            now=utc_now(),
            apply=False,
            keep_min=1,
            max_age_hours=24,
        )
        snapshot = result.snapshot or ""
        if dry.status not in {"dry-run", "ok", "skip"}:
            print(
                f"canary: prune {dry.status}: {dry.reason or dry.failed}",
                file=sys.stderr,
            )
            return 1

        # Cleanup needs delete permission. The upload key intentionally has no
        # DeleteObject on S3, so cleanup must use the prune/admin credentials.
        try:
            cleanup = TargetStore(
                args.target,
                target,
                PROJECT,
                environ=os.environ,
                purpose="prune",
            )
            cleanup.purge_trash(7)
        except (OSError, TransportError) as exc:
            print(f"canary: cleanup store failed: {exc}", file=sys.stderr)
            return 1

        run_id = utc_now().strftime("%Y%m%dT%H%M%SZ")
        errors: list[str] = []
        for filename in (
            f"{snapshot}.7z",
            f"{snapshot}.7z.sha256",
            "INDEX.jsonl",
            "LATEST.json",
            "RESTORE.md",
            "RETENTION.json",
        ):
            try:
                cleanup.move_to_trash(filename, run_id)
            except (OSError, TransportError) as exc:
                errors.append(f"{filename}: {exc}")
        removed = cleanup.remove_trash(run_id)
        deleted = not errors and removed
        if not deleted:
            errors.append("cleanup did not remove the canary trash directory")
        payload = {
            "status": "green" if deleted else "red",
            "target": args.target,
            "snapshot": snapshot,
            "prune": dry.status,
            "deleted": deleted,
            "cleanup_errors": errors,
        }
        print(json.dumps(payload, ensure_ascii=False) if args.json else payload)
        if not deleted:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
