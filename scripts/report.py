#!/usr/bin/env python3
"""Monthly summary from local state, or from targets with ``--remote``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from cryo_box.paths import default_paths
from cryo_box.queue import QueueStore
from cryo_box.registry import LocalTarget, RegistryError, load_registry, storage_name
from cryo_box.retention import sanitize_latest
from cryo_box.transport import TargetStore, TransportError


def _load_local(state_dir: Path) -> dict[str, object]:
    last_path = state_dir / "last_run.json"
    if not last_path.is_file():
        return {}
    try:
        loaded = json.loads(last_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _remote(config: Path, *, skip_local: bool = False) -> dict[str, list[dict[str, object]]]:
    registry = load_registry(config)
    projects: dict[str, list[dict[str, object]]] = {}
    for name, project in registry.projects.items():
        rows: list[dict[str, object]] = []
        for target_name in project.targets:
            target = registry.targets.get(target_name)
            if target is None:
                rows.append({"target": target_name, "status": "unknown"})
                continue
            if skip_local and isinstance(target, LocalTarget):
                continue
            try:
                store = TargetStore(
                    target_name, target, storage_name(name, project), purpose="read"
                )
                if not store.enabled:
                    rows.append({"target": target_name, "status": "skip"})
                    continue
                payload = store.read_text("LATEST.json")
            except TransportError as exc:
                rows.append({"target": target_name, "status": "error", "detail": str(exc)})
                continue
            if not payload:
                rows.append({"target": target_name, "status": "missing"})
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                rows.append({"target": target_name, "status": "invalid"})
                continue
            if not isinstance(data, dict):
                rows.append({"target": target_name, "status": "invalid"})
                continue
            clean = sanitize_latest(data, known_targets=registry.targets)
            rows.append({"target": target_name, "status": "ok", **clean})
        projects[name] = rows
    return projects


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", default=None, type=Path)
    parser.add_argument("--config", default="registry.yaml", type=Path)
    parser.add_argument("--remote", action="store_true")
    parser.add_argument(
        "--skip-local",
        action="store_true",
        help="ignore local targets (CI runners do not have the owner's disk)",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.remote:
        try:
            projects = _remote(args.config, skip_local=args.skip_local)
        except RegistryError as exc:
            print(f"report: {exc}")
            return 3
        payload: dict[str, object] = {"remote": True, "projects": projects}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        print("# cryo-box report (remote)\n")
        for project, rows in projects.items():
            print(f"## {project}\n")
            for row in rows:
                print(
                    f"- {row.get('target')}: {row.get('status')} "
                    f"snapshot={row.get('snapshot') or '-'} "
                    f"at={row.get('verified_at') or '-'}"
                )
        return 0

    paths = default_paths() if args.cache is None else None
    root = args.cache if args.cache is not None else (paths.root if paths else Path.home())
    state_dir = root / "state"
    last = _load_local(state_dir)
    counts = QueueStore(state_dir).counts()
    payload = {"last_runs": last, "queue": counts}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("# cryo-box report\n")
        print(f"queue: {counts}\n")
        for project, record in sorted(last.items()):
            if isinstance(record, dict):
                print(
                    f"- **{project}**: {record.get('status')} "
                    f"snapshot={record.get('snapshot') or '-'} "
                    f"at={record.get('created_at')}"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
