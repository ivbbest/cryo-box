"""Git bundle creation and verification."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitError(Exception):
    """A git command needed for the snapshot failed."""


def is_bundle_name(name: str) -> bool:
    """True for both the legacy and the encrypted bundle object name."""
    return name.endswith(".bundle") or name.endswith(".bundle.7z")


def is_encrypted_bundle_name(name: str) -> bool:
    """True only for ``repo_<sha7>.bundle.7z``."""
    return name.endswith(".bundle.7z")


@dataclass(frozen=True)
class BundleResult:
    """A verified bundle plus the head commit it represents."""

    head: str
    short_head: str
    path: Path
    verified: bool
    dirty: bool
    base_head: str | None = None


def _git_executable(git: str | None) -> str:
    executable = git or shutil.which("git")
    if not executable:
        raise GitError("git executable not found")
    return executable


def _run(
    repo: Path, args: list[str], *, git: str | None = None, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    executable = _git_executable(git)
    try:
        return subprocess.run(
            [executable, "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        detail = exc.stderr or ""
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        suffix = f": {detail.strip()[:500]}" if detail.strip() else ""
        raise GitError(
            f"git {args[0] if args else 'command'} timed out after {timeout:g}s{suffix}"
        ) from exc
    except OSError as exc:
        raise GitError(f"cannot execute git: {exc.strerror or exc}") from exc


def is_git_repo(repo: Path) -> bool:
    """Return True when the directory is the root of a git work tree."""
    result = _run(repo, ["rev-parse", "--show-toplevel"])
    if result.returncode != 0:
        return False
    try:
        return Path(result.stdout.strip()).resolve() == repo.resolve()
    except OSError:
        return False


def git_head(repo: Path) -> str | None:
    """Return the full HEAD sha, or None for an empty/non-git repository."""
    result = _run(repo, ["rev-parse", "--verify", "HEAD"])
    if result.returncode != 0:
        return None
    head = result.stdout.strip()
    return head or None


def git_is_dirty(repo: Path, *, missing_ok: bool = False) -> bool:
    """Return True when the working tree has tracked or untracked changes.

    ``core.fsmonitor`` is disabled: a broken fsmonitor hook may make
    ``git status`` exit 0 with empty output, which would report a dirty tree as
    clean. The snapshot must not trust an external hook for this bit.

    ``missing_ok`` is for project roots that are not a git work tree at all:
    their metadata is recorded as clean/absent, while a repository whose
    ``status`` fails is a hard error instead of a silent clean tree.
    """
    result = _run(repo, ["-c", "core.fsmonitor=false", "status", "--porcelain"])
    if result.returncode != 0:
        if missing_ok:
            return False
        detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        raise GitError(f"git status failed: {detail}")
    return bool(result.stdout.strip())


def resolve_commit(repo: Path, revision: str, *, git: str | None = None) -> str | None:
    """Resolve a revision to a full commit hash, or return None."""
    result = _run(repo, ["rev-parse", "--verify", f"{revision}^{{commit}}"], git=git)
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _is_ancestor(repo: Path, base: str, head: str, *, git: str | None = None) -> bool:
    result = _run(repo, ["merge-base", "--is-ancestor", base, head], git=git)
    return result.returncode == 0


def create_bundle(
    repo: Path,
    destination_dir: Path,
    *,
    git: str | None = None,
    base_head: str | None = None,
) -> BundleResult | None:
    """Create and verify repo_<sha7>.bundle.

    With an ancestor ``base_head`` only ``base_head..HEAD`` is packed, giving
    a chain of incremental bundles; otherwise (first snapshot, same head,
    unknown base or failed incremental command) a full ``--all`` bundle is
    written so legacy readers keep working. Returns None when the project is
    not a git repository or has no commits.
    """
    repo = repo.resolve()
    if not is_git_repo(repo):
        return None

    head = git_head(repo)
    if head is None:
        return None
    short_head = head[:7]

    destination_dir.mkdir(parents=True, exist_ok=True)
    bundle = destination_dir / f"repo_{short_head}.bundle"

    resolved_base = resolve_commit(repo, base_head, git=git) if base_head else None
    use_base = (
        resolved_base is not None
        and resolved_base != head
        and _is_ancestor(repo, resolved_base, head, git=git)
    )
    if use_base:
        bundle.unlink(missing_ok=True)
        assert resolved_base is not None
        created = _run(
            repo,
            ["bundle", "create", str(bundle), f"{resolved_base}..HEAD"],
            git=git,
            timeout=3600.0,
        )
        if created.returncode != 0:
            use_base = False
            bundle.unlink(missing_ok=True)
    if not use_base:
        created = _run(
            repo,
            ["bundle", "create", str(bundle), "--all"],
            git=git,
            timeout=3600.0,
        )
    if created.returncode != 0:
        raise GitError(f"git bundle create failed: {created.stderr.strip()}")

    verified = _run(repo, ["bundle", "verify", str(bundle)], git=git, timeout=900.0)
    if verified.returncode != 0:
        raise GitError(f"git bundle verify failed: {verified.stderr.strip()}")

    return BundleResult(
        head=head,
        short_head=short_head,
        path=bundle,
        verified=True,
        dirty=git_is_dirty(repo),
        base_head=resolved_base if use_base else None,
    )
