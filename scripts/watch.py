#!/usr/bin/env python3
"""Read-only freshness watch for cryo-box targets."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from cryo_box.registry import RegistryError, load_registry, storage_name
from cryo_box.retention import sanitize_latest
from cryo_box.transport import TargetStore, TransportError


def _age_hours(value: str) -> float:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return (datetime.now(UTC) - moment.astimezone(UTC)).total_seconds() / 3600


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="registry.yaml", type=Path)
    parser.add_argument("--max-age-hours", type=float, default=72.0)
    parser.add_argument("--critical-hours", type=float, default=96.0)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--heartbeat-target", default=None)
    parser.add_argument(
        "--skip-local",
        action="store_true",
        help="skip local disk targets (a remote runner cannot see them)",
    )
    args = parser.parse_args()

    try:
        registry = load_registry(args.config)
    except RegistryError as exc:
        print(f"watch: {exc}", file=sys.stderr)
        return 3

    results: list[dict[str, object]] = []
    for project_name, project in registry.projects.items():
        for target_name in project.targets:
            target = registry.targets.get(target_name)
            if target is None:
                results.append(
                    {
                        "project": project_name,
                        "target": target_name,
                        "status": "red",
                        "reason": "unknown target",
                    }
                )
                continue
            if args.skip_local and target.type == "local":
                results.append(
                    {
                        "project": project_name,
                        "target": target_name,
                        "status": "skip",
                        "reason": "local target skipped",
                    }
                )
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
                            "reason": "target is not available",
                        }
                    )
                    continue
                payload = store.read_text("LATEST.json")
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
            if not payload:
                results.append(
                    {
                        "project": project_name,
                        "target": target_name,
                        "status": "red",
                        "reason": "LATEST.json is missing",
                    }
                )
                continue
            try:
                raw = json.loads(payload)
                if not isinstance(raw, dict):
                    raise TypeError("LATEST.json is not an object")
                latest = sanitize_latest(raw, known_targets=registry.targets)
                moment = latest.get("checked_at") or latest["verified_at"]
                age = _age_hours(str(moment))
                verified_age = _age_hours(str(latest["verified_at"]))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                results.append(
                    {
                        "project": project_name,
                        "target": target_name,
                        "status": "red",
                        "reason": f"cannot read LATEST.json: {exc}",
                    }
                )
                continue
            if age > args.critical_hours or age < -1:
                status = "red"
            elif age > args.max_age_hours:
                status = "yellow"
            else:
                status = "green"
            results.append(
                {
                    "project": project_name,
                    "target": target_name,
                    "status": status,
                    "age_hours": round(age, 2),
                    "verified_age_hours": round(verified_age, 2),
                    "checked_at": latest.get("checked_at"),
                    "verified_at": latest.get("verified_at"),
                    "snapshot": latest.get("snapshot"),
                    **({"reason": "clock skew: verified_at is in the future"} if age < -1 else {}),
                }
            )

    heartbeat = None
    if args.heartbeat_target:
        target = registry.targets.get(args.heartbeat_target)
        if target is not None and args.heartbeat_target in registry.targets:
            try:
                store = TargetStore(args.heartbeat_target, target, "_heartbeat", environ=os.environ)
                store.write_text(
                    "heartbeat.json",
                    json.dumps(
                        {"checked_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")},
                        ensure_ascii=False,
                    )
                    + "\n",
                )
                heartbeat = "ok"
            except TransportError:
                heartbeat = "failed"

    payload_out = {"results": results, "heartbeat": heartbeat}
    if args.json:
        print(json.dumps(payload_out, ensure_ascii=False, indent=2))
    else:
        for item in results:
            print(
                f"{item['project']}/{item['target']}: {item['status']} "
                f"{item.get('age_hours', '-')}h {item.get('reason', '')}"
            )
    return 1 if any(item["status"] == "red" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
