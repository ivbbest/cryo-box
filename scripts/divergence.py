#!/usr/bin/env python3
"""Read-only divergence check: INDEX.jsonl versus objects on a target."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from cryo_box.registry import LocalTarget, RegistryError, load_registry, storage_name
from cryo_box.retention import (
    is_safe_object_name,
    parse_index,
    parse_index_all,
    snapshot_archive_names,
)
from cryo_box.transport import TargetStore, TransportError


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="registry.yaml", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--skip-local",
        action="store_true",
        help="ignore local targets (CI runners do not have the owner's disk)",
    )
    args = parser.parse_args()
    try:
        registry = load_registry(args.config)
    except RegistryError as exc:
        print(f"divergence: {exc}", file=sys.stderr)
        return 3

    results: list[dict[str, object]] = []
    for project_name, project in registry.projects.items():
        for target_name in project.targets:
            target = registry.targets.get(target_name)
            if target is None:
                continue
            if args.skip_local and isinstance(target, LocalTarget):
                continue
            try:
                store = TargetStore(
                    target_name, target, storage_name(project_name, project), environ=os.environ
                )
                if not store.enabled:
                    results.append(
                        {
                            "project": project_name,
                            "target": target_name,
                            "status": "skip",
                            "missing": [],
                        }
                    )
                    continue
                payload = store.read_text("INDEX.jsonl")
                if payload is None or not payload.strip():
                    results.append(
                        {
                            "project": project_name,
                            "target": target_name,
                            "status": "red",
                            "reason": "INDEX.jsonl is missing or empty",
                            "missing": [],
                        }
                    )
                    continue
                all_entries = parse_index_all(payload)
                tombstones = {entry.snapshot for entry in all_entries if entry.deleted}
                entries = tuple(
                    entry for entry in parse_index(payload) if entry.snapshot not in tombstones
                )
                files = set(store.list_files(strict=True))
                if not entries:
                    results.append(
                        {
                            "project": project_name,
                            "target": target_name,
                            "status": "red",
                            "reason": "INDEX.jsonl has no live entries",
                            "missing": [],
                        }
                    )
                    continue
            except TransportError as exc:
                results.append(
                    {
                        "project": project_name,
                        "target": target_name,
                        "status": "red",
                        "reason": str(exc),
                    }
                )
                continue
            missing: list[str] = []
            unsafe = False
            for entry in entries:
                names = snapshot_archive_names(entry, files)
                absent = [name for name in names if name not in files]
                if not absent:
                    continue
                if all(is_safe_object_name(name) for name in absent):
                    missing.append(absent[0])
                else:
                    # A foreign name is never echoed into an issue body.
                    unsafe = True
            results.append(
                {
                    "project": project_name,
                    "target": target_name,
                    "status": "red" if missing or unsafe else "green",
                    "missing": missing,
                    **({"unsafe": True} if unsafe else {}),
                }
            )

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for item in results:
            print(
                f"{item['project']}/{item['target']}: {item['status']} "
                f"missing={len(item.get('missing', []))}"
            )
    return 1 if any(item["status"] == "red" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
