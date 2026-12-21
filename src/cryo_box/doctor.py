"""Environment diagnostics for `bh doctor`.

The doctor never reads secret values. It only checks that the secrets file
exists and has restrictive permissions.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cryo_box.registry import LocalTarget, Registry, RegistryError, load_registry
from cryo_box.transport import TransportError, target_environment

Status = Literal["ok", "missing", "warn", "skip"]
MOUNTS_PATH = Path("/proc/mounts")
_REMOVABLE_FSTYPES = frozenset({"vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "iso9660", "udf"})
_NETWORK_FSTYPES = frozenset(
    {"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs", "davfs", "9p", "ceph", "glusterfs"}
)


@dataclass(frozen=True)
class Check:
    """One row of the doctor table."""

    name: str
    status: Status
    detail: str
    critical: bool = False


@dataclass(frozen=True)
class CommandResult:
    """Result of running an external command."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


Which = Callable[[str], str | None]
Runner = Callable[..., CommandResult]


def _run(
    args: Sequence[str],
    timeout: float = 10.0,
    *,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=dict(env) if env is not None else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CommandResult(returncode=127, stderr=str(exc))
    return CommandResult(completed.returncode, completed.stdout, completed.stderr)


def _first_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _version_of(text: str, pattern: str) -> str | None:
    match = re.search(pattern, text)
    return match.group(1) if match else None


def _tool_check(
    name: str,
    candidates: Sequence[str],
    version_args: Sequence[str],
    version_pattern: str,
    *,
    which: Which,
    runner: Runner,
    critical: bool,
) -> Check:
    executable = next((path for candidate in candidates if (path := which(candidate))), None)
    if executable is None:
        return Check(name, "missing", f"not found: {', '.join(candidates)}", critical)

    result = runner([executable, *version_args])
    if result.returncode != 0:
        detail = _first_line(result.stderr) or f"exit {result.returncode}"
        return Check(name, "warn", f"{executable}: {detail}", critical)

    output = result.stdout or result.stderr
    version = _version_of(output, version_pattern)
    detail = f"{version} ({executable})" if version else f"{executable}: {_first_line(output)}"
    return Check(name, "ok", detail, critical)


def _python_check() -> Check:
    version = ".".join(str(part) for part in sys.version_info[:3])
    return Check("python", "ok", version, critical=True)


def _sqlite_check() -> Check:
    version = sqlite3.sqlite_version
    status: Status = "ok" if sqlite3.sqlite_version_info >= (3, 40, 0) else "warn"
    return Check("sqlite", status, version)


def _secrets_check(path: Path) -> Check:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return Check("secrets", "missing", f"{path} (expected outside git)")
    except OSError as exc:
        return Check("secrets", "warn", f"{path}: {exc}")

    mode = stat.st_mode & 0o777
    if mode & 0o077:
        return Check("secrets", "warn", f"{path}: mode {mode:04o}, expected 0600")
    return Check("secrets", "ok", f"{path} (mode {mode:04o})")


def _staging_check(path: Path) -> Check:
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".doctor-", delete=True):
            pass
    except OSError as exc:
        return Check("staging", "warn", f"{path}: {exc}")
    return Check("staging", "ok", f"writable: {path}")


def _registry_check(path: Path) -> tuple[Check, Registry | None]:
    try:
        registry = load_registry(path)
    except RegistryError as exc:
        status: Status = "missing" if "not found" in str(exc) else "warn"
        return Check("registry", status, f"{path}: {exc}", critical=True), None
    detail = f"{len(registry.projects)} project(s), {len(registry.targets)} target(s)"
    return Check("registry", "ok", detail, critical=True), registry


def _quota_check(
    registry: Registry | None,
    *,
    which: Which,
    runner: Runner,
    environ: dict[str, str],
) -> Check:
    if registry is None:
        return Check("quotas", "skip", "no valid registry")
    executable = which("rclone")
    if executable is None:
        return Check("quotas", "skip", "rclone is missing")

    remotes = [
        (name, target)
        for name, target in registry.targets.items()
        if not isinstance(target, LocalTarget)
    ]
    if not remotes:
        return Check("quotas", "skip", "no remote targets")

    details: list[str] = []
    ok_count = 0
    failed_count = 0
    skipped_count = 0
    for remote, target in remotes:
        try:
            env = target_environment(remote, target, environ, rclone=executable)
        except TransportError as exc:
            skipped_count += 1
            details.append(f"{remote}: skip ({exc})")
            continue
        result = runner([executable, "--config", "/dev/null", "about", f"{remote}:"], env=env)
        if result.returncode != 0:
            failed_count += 1
            details.append(f"{remote}: {_first_line(result.stderr) or result.returncode}")
        else:
            ok_count += 1
            details.append(f"{remote}: ok")

    detail = "; ".join(details)
    if failed_count:
        return Check("quotas", "warn", detail)
    if ok_count:
        return Check("quotas", "ok", detail)
    if skipped_count:
        return Check("quotas", "skip", detail)
    return Check("quotas", "skip", "no remote targets")


def default_secrets_path() -> Path:
    """Location of the secrets file; it is never committed or read."""
    return Path.home() / ".config" / "cryo-box" / "secrets.env"


def default_staging_path() -> Path:
    """Staging lives on ext4, not on the Windows mount."""
    return Path.home() / ".cache" / "cryo-box"


def _mount_fstype(path: Path, mounts_path: Path) -> str | None:
    """Filesystem type of the longest mount point containing ``path``."""
    try:
        resolved = path.resolve()
        lines = mounts_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    best: tuple[int, str] | None = None
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mount = Path(parts[1].replace("\\040", " "))
        try:
            inside = resolved == mount or resolved.is_relative_to(mount)
        except (OSError, ValueError):
            continue
        if inside and (best is None or len(mount.parts) > best[0]):
            best = (len(mount.parts), parts[2])
    return best[1] if best is not None else None


def _on_root_device(path: Path) -> bool:
    """True when the path lives on the same filesystem as ``/``.

    A directory under ``/mnt`` is not proof of anything: a WSL 9p/drvfs mount
    is a real mount, and on a Linux host ``/mnt`` may simply contain the root
    filesystem. Only a different device (or a known removable fstype) counts.
    """
    try:
        return path.stat().st_dev == Path("/").stat().st_dev
    except OSError:
        return False


def _disk_target_check(
    registry: Registry | None,
    *,
    mounts_path: Path | None = None,
    statvfs_fn: Callable[[Path], os.statvfs_result] = os.statvfs,
) -> Check:
    """Warn when a ``local`` target is not on a removable mount.

    A ``disk`` target is a convenient local snapshot, not proof that the
    external D: copy exists. The check never reads data, only mount metadata.
    """
    if registry is None:
        return Check("disk-target", "skip", "no valid registry")
    local_targets = [
        (name, target)
        for name, target in registry.targets.items()
        if isinstance(target, LocalTarget)
    ]
    if not local_targets:
        return Check("disk-target", "skip", "no local targets")

    mounts = mounts_path or MOUNTS_PATH
    details: list[str] = []
    broken = ok = unavailable = 0
    for name, target in local_targets:
        path = Path(target.path).expanduser()
        try:
            exists = path.exists()
        except OSError as exc:
            unavailable += 1
            details.append(f"{name}: {path}: {exc}")
            continue
        if not exists:
            unavailable += 1
            details.append(f"{name}: missing {path}")
            continue
        try:
            stats = statvfs_fn(path)
        except OSError as exc:
            unavailable += 1
            details.append(f"{name}: {path}: {exc}")
            continue
        fstype = _mount_fstype(path, mounts)
        if fstype is None:
            unavailable += 1
            details.append(f"{name}: {path} (mount type unknown)")
            continue
        try:
            resolved = path.resolve()
        except OSError as exc:
            unavailable += 1
            details.append(f"{name}: {path}: {exc}")
            continue
        if fstype in _REMOVABLE_FSTYPES:
            kind = "removable"
        elif fstype in _NETWORK_FSTYPES:
            kind = "network"
        elif not _on_root_device(resolved):
            kind = "removable"
        else:
            kind = "fixed"
        size_gib = stats.f_blocks * stats.f_frsize / (1024**3)
        details.append(f"{name}: {path} ({kind}, {fstype}, {size_gib:.1f} GiB)")
        if kind == "removable":
            ok += 1
        else:
            broken += 1

    detail = "; ".join(details)
    if broken:
        return Check(
            "disk-target",
            "warn",
            detail + "; disk target is not removable and is not the external D: copy "
            "(use scripts/backup_disk.sh)",
        )
    if ok:
        return Check("disk-target", "ok", detail)
    return Check("disk-target", "skip", detail if unavailable else "no local targets")


def collect_checks(
    registry_path: Path | None = None,
    secrets_path: Path | None = None,
    staging_path: Path | None = None,
    *,
    which: Which | None = None,
    runner: Runner | None = None,
    environ: dict[str, str] | None = None,
) -> list[Check]:
    """Collect all doctor rows without reading secret values."""
    which = which or shutil.which
    runner = runner or _run
    environ = environ if environ is not None else dict(os.environ)
    registry_path = registry_path or Path("registry.yaml")
    secrets_path = secrets_path or default_secrets_path()
    staging_path = staging_path or default_staging_path()

    registry_check, registry = _registry_check(registry_path)
    checks = [
        _python_check(),
        _tool_check(
            "7z",
            ("7zz", "7z"),
            ("i",),
            r"7-Zip[^0-9]*(\d+\.\d+)",
            which=which,
            runner=runner,
            critical=True,
        ),
        _tool_check(
            "rclone",
            ("rclone",),
            ("version",),
            r"rclone\s+v?(\d+\.\d+\.\d+)",
            which=which,
            runner=runner,
            critical=True,
        ),
        _tool_check(
            "git",
            ("git",),
            ("--version",),
            r"git version\s+(\d+\.\d+\.\d+)",
            which=which,
            runner=runner,
            critical=True,
        ),
        _sqlite_check(),
        _secrets_check(secrets_path),
        _staging_check(staging_path),
        registry_check,
        _disk_target_check(registry),
        _quota_check(registry, which=which, runner=runner, environ=environ),
    ]
    return checks


def exit_code(checks: Sequence[Check]) -> int:
    """Return 3 when a critical check failed (a tool or the registry)."""
    critical_failed = any(check.critical and check.status not in {"ok", "skip"} for check in checks)
    return 3 if critical_failed else 0


def render_table(checks: Sequence[Check]) -> str:
    """Render a plain aligned table (no rich dependency)."""
    headers = ("CHECK", "STATUS", "DETAIL")
    rows = [(check.name, check.status, check.detail) for check in checks]
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        for index in range(len(headers))
    ]
    lines = ["  ".join(header.ljust(widths[index]) for index, header in enumerate(headers))]
    lines.append("  ".join("-" * width for width in widths))
    for row in rows:
        lines.append("  ".join(row[index].ljust(widths[index]) for index in range(len(headers))))
    return "\n".join(lines)
