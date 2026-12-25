"""Command-line entry point for cryo-box."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer

from cryo_box import __version__
from cryo_box.archive import (
    ArchiveError,
    MissingPassphraseError,
    MissingToolError,
    find_seven_zip,
    get_passphrase,
)
from cryo_box.clock import utc_now
from cryo_box.delivery import deliver_review
from cryo_box.doctor import collect_checks, exit_code, render_table
from cryo_box.gitsnapshot import GitError
from cryo_box.lock import ProjectBusyError, project_lock
from cryo_box.paths import default_paths
from cryo_box.queue import PRIORITY_CATCHUP, QueueError, QueueStore
from cryo_box.redact import redact
from cryo_box.reencrypt import reencrypt as run_reencrypt
from cryo_box.registry import (
    RegistryNotFoundError,
    RegistryParseError,
    load_registry,
    storage_name,
)
from cryo_box.restore import RestoreError, restore_project
from cryo_box.retention import PruneResult, prune_target, sanitize_latest
from cryo_box.review import (
    DeliveryFn,
    Mode,
    ReviewConfigError,
    ReviewJob,
    default_reviews_dir,
    load_review_configs,
    load_review_job,
    run_due_jobs,
    run_job,
)
from cryo_box.run import run_project
from cryo_box.scan import ScanError, format_explain, format_summary, scan_project, write_scan
from cryo_box.secrets import SecretFoundError, check_paths
from cryo_box.state import StateError
from cryo_box.transport import TargetStore, TransportError
from cryo_box.worker import run_one

app = typer.Typer(
    name="bh",
    help="Encrypted, verifiable snapshots for many projects.",
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"cryo-box {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        help="Show the cryo-box version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """Run a cryo-box command."""
    os.umask(0o077)


@app.command()
def validate(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Treat configuration warnings as errors."),
    ] = False,
) -> None:
    """Validate a registry file without touching any data."""
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc

    warnings = registry.warnings()
    for warning in warnings:
        typer.echo(f"warning: {warning}", err=True)
    typer.echo(f"ok: {len(registry.projects)} project(s), {len(registry.targets)} target(s)")
    if strict and warnings:
        raise typer.Exit(2)


def _review_moment(value: str | None, timezone: str) -> datetime:
    if value is None:
        return utc_now()
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid --at value: {value}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo(timezone))
    return moment


def _review_exit(results: list[object]) -> int:
    codes = [getattr(result, "exit_code", 0) for result in results]
    if 2 in codes:
        return 2
    if 4 in codes:
        return 4
    return 0


def _deliver_for(job: ReviewJob) -> DeliveryFn:
    def deliver(text: str) -> bool:
        return deliver_review(
            job.delivery.channel,
            job.delivery.title,
            text,
            environ=os.environ,
        ).delivered

    return deliver


@app.command()
def review(
    job: Annotated[
        str,
        typer.Argument(help="Review job name, or 'tick' to scan the config directory."),
    ],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Review config file (job) or directory (tick)."),
    ] = None,
    check: Annotated[
        bool,
        typer.Option("--check", help="Validate configuration without running anything."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the final text without sending it."),
    ] = False,
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="Manual mode override: full or silent."),
    ] = None,
    at: Annotated[
        str | None,
        typer.Option("--at", help="ISO timestamp for tests and manual runs."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Run even if the slot was already delivered."),
    ] = False,
) -> None:
    """Validate or run scheduled review jobs."""
    if mode is not None and mode not in {"full", "silent"}:
        typer.echo(f"review: invalid --mode {mode!r}; use full or silent", err=True)
        raise typer.Exit(3)
    selected_mode: Mode | None = "full" if mode == "full" else "silent" if mode else None

    if job == "tick":
        target = config if config is not None else default_reviews_dir()
        try:
            jobs = load_review_configs(target)
        except ReviewConfigError as exc:
            typer.echo(f"review config: {exc}", err=True)
            raise typer.Exit(3) from exc
        if not jobs:
            typer.echo(f"ok: no review configs in {target.expanduser()}")
            return
        for loaded in jobs:
            state = "enabled" if loaded.enabled else "disabled"
            typer.echo(f"ok: {loaded.name} ({state})")
        if check:
            return
        results: list[object] = []
        for loaded in jobs:
            try:
                moment = _review_moment(at, loaded.schedule.timezone)
            except ValueError as exc:
                typer.echo(f"review: {exc}", err=True)
                raise typer.Exit(3) from exc
            run_results = run_due_jobs(
                loaded,
                moment,
                force=force,
                deliver=_deliver_for(loaded),
                dry_run=dry_run,
            )
            for result in run_results:
                if dry_run and result.message:
                    typer.echo(result.message)
                else:
                    detail = result.error or result.slot or "-"
                    typer.echo(f"{loaded.name}: {result.status} {detail}", err=True)
            results.extend(run_results)
        raise typer.Exit(_review_exit(results) if not dry_run else 0)

    path = config if config is not None else default_reviews_dir() / f"{job}.yaml"
    try:
        loaded = load_review_job(path)
    except ReviewConfigError as exc:
        typer.echo(f"review config: {exc}", err=True)
        raise typer.Exit(3) from exc
    if check:
        typer.echo(f"ok: review job '{loaded.name}'")
        return
    try:
        moment = _review_moment(at, loaded.schedule.timezone)
    except ValueError as exc:
        typer.echo(f"review: {exc}", err=True)
        raise typer.Exit(3) from exc

    result = run_job(
        loaded,
        mode=selected_mode,
        now=moment,
        force=force,
        deliver=_deliver_for(loaded),
        dry_run=dry_run,
    )
    if dry_run and result.message:
        typer.echo(result.message)
        return
    detail = result.error or result.slot or "-"
    typer.echo(f"review {result.status}: {detail}", err=True)
    raise typer.Exit(result.exit_code)


@app.command()
def doctor(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Check tools, permissions and configuration without reading secrets."""
    checks = collect_checks(registry_path=config)
    if json_output:
        typer.echo(json.dumps([asdict(check) for check in checks], indent=2))
    else:
        typer.echo(render_table(checks))

    raise typer.Exit(exit_code(checks))


@app.command()
def scan(
    project: Annotated[str, typer.Argument(help="Project name from registry.yaml.")],
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Where to write scan.json."),
    ] = None,
    explain: Annotated[
        bool,
        typer.Option("--explain", help="Show excluded bytes per pattern."),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print scan.json to stdout."),
    ] = False,
) -> None:
    """Scan a project and write scan.json without reading file contents."""
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc

    if project not in registry.projects:
        typer.echo(f"unknown project: {project}", err=True)
        raise typer.Exit(2)

    try:
        result = scan_project(project, registry.projects[project], registry.defaults)
    except ScanError as exc:
        typer.echo(f"scan failed: {exc}", err=True)
        raise typer.Exit(2) from exc

    try:
        check_paths((item.path for item in result.files), registry.defaults)
    except SecretFoundError as exc:
        typer.echo(f"ABORT: {exc}", err=True)
        raise typer.Exit(2) from exc

    paths = default_paths()
    paths.ensure()
    destination = output or paths.outbox_dir(project) / "scan.json"
    try:
        write_scan(result, destination)
    except OSError as exc:
        typer.echo(f"scan failed: cannot write {destination}: {exc}", err=True)
        raise typer.Exit(2) from exc

    if json_output:
        typer.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return

    typer.echo(format_summary(result))
    typer.echo(f"scan.json: {destination}")
    if explain:
        typer.echo(format_explain(result))


@app.command()
def run(
    project: Annotated[str, typer.Argument(help="Project name from registry.yaml.")],
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    if_changed: Annotated[
        bool,
        typer.Option(
            "--if-changed/--no-if-changed",
            help="Skip work when the tree hash is unchanged.",
        ),
    ] = True,
    targets_option: Annotated[
        str | None,
        typer.Option("--targets", help="Comma-separated target names; default: all."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Create a snapshot, upload it to targets and update local state."""
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc

    if project not in registry.projects:
        typer.echo(f"unknown project: {project}", err=True)
        raise typer.Exit(2)

    try:
        passphrase = get_passphrase()
        seven_zip = find_seven_zip()
    except MissingPassphraseError as exc:
        typer.echo(f"skip: {exc}", err=True)
        raise typer.Exit(3) from exc
    except MissingToolError as exc:
        typer.echo(f"skip: {exc}", err=True)
        raise typer.Exit(3) from exc

    selected = (
        tuple(part.strip() for part in targets_option.split(",") if part.strip())
        if targets_option
        else None
    )
    if selected:
        unknown = [name for name in selected if name not in registry.projects[project].targets]
        if unknown:
            typer.echo(
                f"targets not assigned to project: {', '.join(unknown)}",
                err=True,
            )
            raise typer.Exit(2)
        missing = [name for name in selected if name not in registry.targets]
        if missing:
            typer.echo(f"unknown targets: {', '.join(missing)}", err=True)
            raise typer.Exit(2)
    try:
        result = run_project(
            project,
            registry.projects[project],
            registry.defaults,
            default_paths(),
            passphrase=passphrase,
            targets=registry.targets,
            selected_targets=selected,
            seven_zip=seven_zip,
            if_changed=if_changed,
        )
    except SecretFoundError as exc:
        typer.echo(f"ABORT: {exc}", err=True)
        raise typer.Exit(2) from exc
    except (ArchiveError, GitError, ScanError, StateError, TransportError, OSError) as exc:
        typer.echo(f"run failed: {type(exc).__name__}: {redact(str(exc))}", err=True)
        raise typer.Exit(2) from exc
    except subprocess.TimeoutExpired as exc:
        typer.echo(f"run failed: timeout: {redact(str(exc))}", err=True)
        raise typer.Exit(2) from exc

    if json_output:
        typer.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        if result.status in {"red", "yellow"}:
            raise typer.Exit(2)
        return

    line = f"{project}: {result.status}"
    if result.snapshot:
        line += f" snapshot={result.snapshot}"
    if result.manifest_path:
        line += f" manifest={result.manifest_path}"
    typer.echo(line)
    for target in result.targets:
        typer.echo(f"  {target.target}: {target.status} — {target.detail}")
    if result.message:
        typer.echo(result.message)
    if result.status in {"red", "yellow"}:
        raise typer.Exit(2)


@app.command()
def queue(
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
    limit: Annotated[int, typer.Option("--limit", min=1)] = 50,
) -> None:
    """Show queued, running and dead jobs."""
    try:
        store = QueueStore(default_paths().state_dir())
        jobs = store.list_jobs(limit=limit)
        counts = store.counts()
    except (QueueError, OSError) as exc:
        typer.echo(f"queue failed: {exc}", err=True)
        raise typer.Exit(2) from exc
    if json_output:
        typer.echo(
            json.dumps(
                {"counts": counts, "jobs": jobs},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    typer.echo("queue: " + " ".join(f"{name}={count}" for name, count in counts.items()))
    for job in jobs:
        typer.echo(
            f"{job['id']:>4}  {job['status']:<8} {job['project']:<20} "
            f"priority={job['priority']} attempts={job['attempts']} "
            f"snapshot={job.get('snapshot') or '-'}"
        )


@app.command()
def reencrypt(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    project: Annotated[
        list[str] | None,
        typer.Option("--project", "-p", help="Restrict to a project (repeatable)."),
    ] = None,
    apply: Annotated[
        bool,
        typer.Option(
            "--apply/--dry-run",
            help="Encrypt bundles and update metadata; default is dry-run.",
        ),
    ] = False,
    trash_orphans: Annotated[
        bool,
        typer.Option(
            "--trash-orphans",
            help="Also move unreferenced plain bundles to _trash (owner-gated).",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Confirm moving orphan bundles with --apply."),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Re-encrypt legacy plain git bundles on configured targets."""
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc

    if project:
        unknown = [name for name in project if name not in registry.projects]
        if unknown:
            typer.echo(f"unknown project(s): {', '.join(unknown)}", err=True)
            raise typer.Exit(2)

    if trash_orphans and apply and not yes:
        typer.confirm(
            "Move unreferenced orphan bundles to _trash on configured targets?",
            abort=True,
        )

    try:
        rows, errors = run_reencrypt(
            registry,
            project_names=project,
            apply=apply,
            environ=os.environ,
            trash_orphans=trash_orphans,
        )
    except ArchiveError as exc:
        typer.echo(f"reencrypt: {exc}", err=True)
        raise typer.Exit(3) from exc

    counts: dict[str, int] = {}
    for row in rows:
        counts[row.action] = counts.get(row.action, 0) + 1
    failed = [row for row in rows if row.action == "failed"]

    if json_output:
        typer.echo(
            json.dumps(
                {
                    "apply": apply,
                    "trash_orphans": trash_orphans,
                    "counts": counts,
                    "rows": [asdict(row) for row in rows],
                    "errors": errors,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        mode = "apply" if apply else "dry-run"
        summary = ", ".join(f"{name} {value}" for name, value in sorted(counts.items()))
        typer.echo(f"bundle re-encryption ({mode}): {summary or 'nothing to do'}")
        for row in rows:
            detail = f" — {row.detail}" if row.detail else ""
            typer.echo(
                f"  {row.project}/{row.target}: {row.name} -> {row.encrypted_name} "
                f"{row.action}{detail}"
            )
        for error in errors:
            typer.echo(
                f"  error: {error['project']}/{error['target']}: {error['error']}",
                err=True,
            )
    if errors or failed:
        raise typer.Exit(2)


@app.command()
def status(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml for --remote."),
    ] = Path("registry.yaml"),
    remote: Annotated[
        bool,
        typer.Option("--remote", help="Read LATEST.json from targets instead of local state."),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Show last runs and queue counters (or remote target state)."""
    if remote:
        try:
            registry = load_registry(config)
        except RegistryNotFoundError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(3) from exc
        except RegistryParseError as exc:
            typer.echo(f"invalid registry: {exc}", err=True)
            raise typer.Exit(2) from exc
        projects: dict[str, list[dict[str, object]]] = {}
        for name, project in registry.projects.items():
            rows: list[dict[str, object]] = []
            for target_name in project.targets:
                target = registry.targets.get(target_name)
                if target is None:
                    rows.append({"target": target_name, "status": "unknown"})
                    continue
                try:
                    store = TargetStore(
                        target_name,
                        target,
                        storage_name(name, project),
                        environ=os.environ,
                        purpose="read",
                    )
                    location = (
                        str(store.local_root) if store.local_root is not None else store.remote_root
                    )
                    if not store.enabled:
                        rows.append({"target": target_name, "status": "skip", "path": location})
                        continue
                    payload = store.read_text("LATEST.json")
                except TransportError as exc:
                    rows.append({"target": target_name, "status": "error", "detail": str(exc)})
                    continue
                if not payload:
                    rows.append({"target": target_name, "status": "missing", "path": location})
                    continue
                try:
                    data = json.loads(payload)
                except json.JSONDecodeError:
                    rows.append({"target": target_name, "status": "invalid", "path": location})
                    continue
                if not isinstance(data, dict):
                    rows.append({"target": target_name, "status": "invalid", "path": location})
                    continue
                clean = sanitize_latest(data, known_targets=registry.targets)
                rows.append({"target": target_name, "status": "ok", "path": location, **clean})
            projects[name] = rows
        payload_out = {"remote": True, "projects": projects}
        if json_output:
            typer.echo(json.dumps(payload_out, ensure_ascii=False, indent=2))
            return
        for project_name, rows in projects.items():
            typer.echo(f"{project_name}:")
            for row in rows:
                typer.echo(
                    f"  {row.get('target')}: {row.get('status')} "
                    f"snapshot={row.get('snapshot') or '-'} "
                    f"bundle={row.get('bundle') or '-'} "
                    f"at={row.get('verified_at') or '-'} "
                    f"path={row.get('path') or '-'}"
                )
        return

    paths = default_paths()
    try:
        queue_store = QueueStore(paths.state_dir())
        counts = queue_store.counts()
    except (QueueError, OSError) as exc:
        typer.echo(f"status failed: {exc}", err=True)
        raise typer.Exit(2) from exc
    last_path = paths.state_dir() / "last_run.json"
    last: dict[str, object] = {}
    if last_path.is_file():
        try:
            loaded = json.loads(last_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            last = loaded
    payload_out = {"last_runs": last, "queue": counts}
    if json_output:
        typer.echo(json.dumps(payload_out, ensure_ascii=False, indent=2))
        return
    typer.echo("queue: " + " ".join(f"{name}={count}" for name, count in counts.items()))
    for project_name, record in last.items():
        if isinstance(record, dict):
            typer.echo(
                f"{project_name}: {record.get('status')} snapshot={record.get('snapshot') or '-'} "
                f"at={record.get('created_at')}"
            )


@app.command()
def worker(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    once: Annotated[
        bool,
        typer.Option("--once/--forever", help="Run one job or keep polling."),
    ] = True,
    max_jobs: Annotated[int, typer.Option("--max-jobs", min=1)] = 1,
) -> None:
    """Claim and execute queued jobs."""
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc

    try:
        passphrase = get_passphrase()
        seven_zip = find_seven_zip()
    except MissingPassphraseError as exc:
        typer.echo(f"skip: {exc}", err=True)
        raise typer.Exit(3) from exc
    except MissingToolError as exc:
        typer.echo(f"skip: {exc}", err=True)
        raise typer.Exit(3) from exc

    store = QueueStore(default_paths().state_dir())
    failed = 0

    def _run_once() -> bool:
        nonlocal failed
        try:
            outcome = run_one(
                store,
                worker="cli",
                projects=registry.projects,
                defaults=registry.defaults,
                targets=registry.targets,
                paths=default_paths(),
                passphrase=passphrase,
                seven_zip=seven_zip,
            )
        except (QueueError, OSError) as exc:
            typer.echo(f"worker failed: {exc}", err=True)
            raise typer.Exit(2) from exc
        if outcome is None:
            return False
        typer.echo(
            f"job {outcome.job_id} {outcome.project}: "
            f"{outcome.result.status if outcome.result else outcome.error}"
        )
        if outcome.result is None or outcome.result.status in {"red", "yellow"}:
            failed += 1
        return True

    if once:
        for _ in range(max_jobs):
            if not _run_once():
                break
        if failed:
            typer.echo(f"worker: {failed} failed job attempt(s)", err=True)
            raise typer.Exit(2)
        return

    typer.echo("worker: polling for jobs (Ctrl+C to stop)")
    while True:
        if _run_once():
            continue
        time.sleep(2)


@app.command(name="catch-up")
def catch_up(
    project: Annotated[
        str | None,
        typer.Argument(help="Project to enqueue; omit with --all."),
    ] = None,
    all_projects: Annotated[
        bool,
        typer.Option("--all", help="Enqueue every project from the registry."),
    ] = False,
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    max_jobs: Annotated[
        int,
        typer.Option("--max-jobs", min=0, help="Stop after N jobs (0 = drain)."),
    ] = 0,
) -> None:
    """Enqueue projects and drain the queue once (login/6h catch-up)."""
    if project is None and not all_projects:
        typer.echo("catch-up: specify a project or --all", err=True)
        raise typer.Exit(2)
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc
    names = list(registry.projects) if all_projects else [project or ""]
    unknown = [name for name in names if name not in registry.projects]
    if unknown:
        typer.echo(f"unknown project: {', '.join(unknown)}", err=True)
        raise typer.Exit(2)
    try:
        passphrase = get_passphrase()
        seven_zip = find_seven_zip()
    except (MissingPassphraseError, MissingToolError) as exc:
        typer.echo(f"skip: {exc}", err=True)
        raise typer.Exit(3) from exc

    queue_store = QueueStore(default_paths().state_dir())
    for name in names:
        queue_store.enqueue(name, priority=PRIORITY_CATCHUP)
    processed = 0
    failed = 0
    while max_jobs <= 0 or processed < max_jobs:
        try:
            outcome = run_one(
                queue_store,
                worker="catch-up",
                projects=registry.projects,
                defaults=registry.defaults,
                targets=registry.targets,
                paths=default_paths(),
                passphrase=passphrase,
                seven_zip=seven_zip,
            )
        except (QueueError, OSError) as exc:
            typer.echo(f"catch-up failed: {exc}", err=True)
            raise typer.Exit(2) from exc
        if outcome is None:
            break
        processed += 1
        typer.echo(
            f"job {outcome.job_id} {outcome.project}: "
            f"{outcome.result.status if outcome.result else outcome.error}"
        )
        if outcome.result is None or outcome.result.status in {"red", "yellow"}:
            failed += 1
    if failed:
        typer.echo(f"catch-up: {failed} failed job attempt(s)", err=True)
        raise typer.Exit(2)


@app.command()
def prune(
    project: Annotated[str, typer.Argument(help="Project name from registry.yaml.")],
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Actually move expired snapshots to _trash."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip the interactive confirmation for --apply."),
    ] = False,
    targets_option: Annotated[
        str | None,
        typer.Option("--targets", help="Comma-separated target names; default: all."),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Prune expired snapshots; dry-run unless --apply is explicit."""
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc
    if project not in registry.projects:
        typer.echo(f"unknown project: {project}", err=True)
        raise typer.Exit(2)

    selected = (
        tuple(part.strip() for part in targets_option.split(",") if part.strip())
        if targets_option
        else tuple(registry.projects[project].targets)
    )
    unknown = [name for name in selected if name not in registry.projects[project].targets]
    if unknown:
        typer.echo(f"targets not assigned to project: {', '.join(unknown)}", err=True)
        raise typer.Exit(2)
    missing = [name for name in selected if name not in registry.targets]
    if missing:
        typer.echo(f"unknown targets: {', '.join(missing)}", err=True)
        raise typer.Exit(2)

    results: list[PruneResult] = []
    paths = default_paths()
    now = utc_now()

    # A code-level guard for invariant 3: --apply without the owner present is
    # forbidden, and a scheduled dry-run is the default everywhere.
    if apply and not yes:
        typer.confirm(
            f"Move expired snapshots of '{project}' to _trash on {len(selected)} target(s)?",
            abort=True,
        )

    def _prune_selected() -> None:
        for name in selected:
            target = registry.targets[name]
            policy = registry.defaults.retention.get(name)
            if policy is None:
                results.append(PruneResult(name, "skip", "no retention policy for target"))
                continue
            try:
                store = TargetStore(
                    name,
                    target,
                    storage_name(project, registry.projects[project]),
                    environ=os.environ,
                    purpose="prune",
                )
                result = prune_target(
                    store,
                    project=project,
                    policy=policy,
                    now=now,
                    apply=apply,
                    keep_min=registry.defaults.guard.keep_min,
                    max_age_hours=registry.defaults.guard.max_age_hours,
                    dry_run_until=registry.defaults.dry_run_until,
                )
            except (TransportError, OSError) as exc:
                typer.echo(f"{name}: prune error: {exc}", err=True)
                results.append(PruneResult(name, "fail", f"{type(exc).__name__}: {exc}"))
                continue
            results.append(result)

    try:
        with project_lock(project, paths):
            _prune_selected()
    except ProjectBusyError as exc:
        typer.echo(f"prune failed: {exc}", err=True)
        raise typer.Exit(2) from exc

    if json_output:
        typer.echo(json.dumps([asdict(item) for item in results], ensure_ascii=False, indent=2))
    else:
        for result in results:
            typer.echo(
                f"{result.target}: {result.status}"
                f" keep={len(result.keep)} delete={len(result.delete)}"
                + (f" reason={result.reason}" if result.reason else "")
            )
            for failure in result.failed:
                typer.echo(f"  failed: {failure}", err=True)
    if any(result.status in {"abort", "partial", "fail"} for result in results):
        raise typer.Exit(2)


@app.command()
def restore(
    project: Annotated[str, typer.Argument(help="Project name from registry.yaml.")],
    dest: Annotated[
        Path,
        typer.Option("--dest", "-d", help="Empty quarantine directory for the restored tree."),
    ],
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    snapshot: Annotated[
        str | None,
        typer.Option("--snapshot", help="Snapshot id; default: LATEST.json."),
    ] = None,
    target_name: Annotated[
        str | None,
        typer.Option("--target", help="Restore from this target; default: first with LATEST."),
    ] = None,
    check: Annotated[
        bool,
        typer.Option("--check/--no-check", help="Run project.check_cmd after extraction."),
    ] = False,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Restore a snapshot into an empty quarantine and verify it."""
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc
    if project not in registry.projects:
        typer.echo(f"unknown project: {project}", err=True)
        raise typer.Exit(2)
    try:
        seven_zip = find_seven_zip()
    except MissingToolError as exc:
        typer.echo(f"skip: {exc}", err=True)
        raise typer.Exit(3) from exc

    try:
        result = restore_project(
            project,
            registry.projects[project],
            registry.targets,
            destination=dest,
            snapshot=snapshot,
            target=target_name,
            environ=os.environ,
            seven_zip=seven_zip,
            check=check,
        )
    except (RestoreError, ArchiveError, TransportError, OSError) as exc:
        typer.echo(f"restore failed: {exc}", err=True)
        raise typer.Exit(2) from exc

    if json_output:
        typer.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return
    typer.echo(
        f"{project}: restored {result.snapshot} from {result.target} into {result.dest} "
        f"(bundle={result.bundle or '-'}, check={result.check})"
    )


@app.command()
def drill(
    project: Annotated[str, typer.Argument(help="Project name from registry.yaml.")],
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to registry.yaml."),
    ] = Path("registry.yaml"),
    target_name: Annotated[
        str | None,
        typer.Option("--target", help="Drill this target; default: first with LATEST."),
    ] = None,
    check: Annotated[
        bool,
        typer.Option("--check/--no-check", help="Run project.check_cmd after extraction."),
    ] = True,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Full restore drill in a temporary quarantine (light checks + extraction)."""
    try:
        registry = load_registry(config)
    except RegistryNotFoundError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(3) from exc
    except RegistryParseError as exc:
        typer.echo(f"invalid registry: {exc}", err=True)
        raise typer.Exit(2) from exc
    if project not in registry.projects:
        typer.echo(f"unknown project: {project}", err=True)
        raise typer.Exit(2)
    try:
        seven_zip = find_seven_zip()
    except MissingToolError as exc:
        typer.echo(f"skip: {exc}", err=True)
        raise typer.Exit(3) from exc

    project_spec = registry.projects[project]
    if check and project_spec.check_cmd is None:
        typer.echo(
            "drill failed: project.check_cmd is not configured; use --no-check "
            "if hash/extract proof is enough",
            err=True,
        )
        raise typer.Exit(2)
    run_check = check
    with tempfile.TemporaryDirectory(prefix="cryo-drill-") as temporary:
        destination = Path(temporary) / "restore"
        try:
            result = restore_project(
                project,
                project_spec,
                registry.targets,
                destination=destination,
                target=target_name,
                environ=os.environ,
                seven_zip=seven_zip,
                check=run_check,
            )
        except (RestoreError, ArchiveError, TransportError, OSError) as exc:
            typer.echo(f"drill failed: {exc}", err=True)
            raise typer.Exit(2) from exc
        payload = result.to_dict()
        payload["deep"] = True
        if json_output:
            typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            typer.echo(
                f"{project}: drill green snapshot={result.snapshot} "
                f"target={result.target} check={result.check}"
            )
