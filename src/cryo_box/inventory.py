"""Read-only inventory of legacy plain git bundles on the targets.

Snapshots made after T-BUNDLE-1 carry ``repo_<sha7>.bundle.7z``; older ones may
still have a plain ``repo_<sha7>.bundle`` next to them. A plain bundle is the
whole git history in the clear, so finding them is the first step of the
cleanup. This module never deletes anything: it lists, classifies and reports.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from .registry import Registry, storage_name
from .retention import parse_index_all, snapshot_bundle_name
from .transport import TargetStore, TransportError


@dataclass(frozen=True)
class BundleRow:
    project: str
    target: str
    name: str
    referenced: bool
    encrypted: bool


def live_bundle_references(index_payload: str) -> set[str]:
    """Plain bundle names that live INDEX entries still point at.

    Newer entries list every file, older ones only carry the snapshot name, so
    the name is also derived from the snapshot suffix.
    """
    references: set[str] = set()
    for entry in parse_index_all(index_payload):
        if entry.deleted:
            continue
        references.update(name for name in entry.files if name.endswith(".bundle"))
        derived = snapshot_bundle_name(entry.snapshot, encrypted=False)
        if derived is not None:
            references.add(derived)
    return references


def classify(
    project: str,
    target: str,
    names: tuple[str, ...],
    index_payload: str,
) -> list[BundleRow]:
    """Plain bundles in one target listing, marked referenced/orphan."""
    references = live_bundle_references(index_payload)
    present = set(names)
    rows: list[BundleRow] = []
    for name in sorted(names):
        if not name.endswith(".bundle"):
            continue
        stem = name[: -len(".bundle")]
        rows.append(
            BundleRow(
                project=project,
                target=target,
                name=name,
                referenced=name in references,
                encrypted=f"{stem}.bundle.7z" in present,
            )
        )
    return rows


def collect(
    registry: Registry,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[list[BundleRow], list[dict[str, str]]]:
    """Scan every enabled project target; return rows and per-target errors."""
    rows: list[BundleRow] = []
    errors: list[dict[str, str]] = []
    for project_name, project in registry.projects.items():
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
                    purpose="read",
                )
                if not store.enabled:
                    continue
                names = store.list_files(strict=True)
                index_payload = store.read_text("INDEX.jsonl") or ""
            except TransportError as exc:
                errors.append({"project": project_name, "target": target_name, "error": str(exc)})
                continue
            rows.extend(classify(project_name, target_name, names, index_payload))
    return rows, errors
