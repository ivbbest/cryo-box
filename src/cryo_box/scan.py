"""Project scanning: include/exclude matching without reading file contents."""

from __future__ import annotations

import json
import os
import re
import stat as statmod
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath

from cryo_box.clock import Clock, utc_now
from cryo_box.registry import Defaults, Project

# Hard-list from the fixed decisions. These are always excluded and can only be
# returned by an explicit "!" rule in exclude_extra.
HARD_LIST_DIRS = (
    "node_modules",
    "__pycache__",
    ".cache",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".hypothesis",
    "htmlcov",
    ".ipynb_checkpoints",
    ".idea",
    ".vscode",
)
HARD_LIST_FILES = (
    "**/*.log",
    "**/*.py[cod]",
    "**/.DS_Store",
    "**/Thumbs.db",
    "**/desktop.ini",
    "**/*.tmp",
    "**/*.swp",
    "**/.coverage",
    # The registry itself may carry owner paths, logins and env names; it never
    # travels inside a snapshot unless a project re-includes it with "!" rules.
    # The pattern also covers registry.yml and copies such as registry.yaml.bak.
    "**/registry.y*ml*",
    # Editor and patch backups can contain the registry or other secrets.
    "**/*~",
    "**/*.orig",
    "**/*.rej",
)
_HARD_LIST_DIRS_FOLD = frozenset(name.casefold() for name in HARD_LIST_DIRS)


class ScanError(Exception):
    """The project cannot be scanned."""


@dataclass(frozen=True)
class ScannedFile:
    """One file selected for a snapshot."""

    path: str
    size: int
    mtime_ns: int
    ctime_ns: int = 0


@dataclass(frozen=True)
class ExcludeStat:
    """How many files/bytes one exclusion pattern removed."""

    pattern: str
    files: int
    bytes: int


@dataclass(frozen=True)
class TopDir:
    """Aggregated exclusion volume for one directory."""

    path: str
    files: int
    bytes: int


@dataclass(frozen=True)
class ScanResult:
    """Deterministic description of what a snapshot would contain."""

    project: str
    root: str
    mode: str
    generated_at: str
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    git_requested: bool
    files: tuple[ScannedFile, ...]
    excluded: tuple[ExcludeStat, ...]
    top_dirs: tuple[TopDir, ...]
    not_included_files: int
    not_included_bytes: int
    skipped_symlinks: tuple[str, ...] = ()
    skipped_special: tuple[str, ...] = ()

    @property
    def total_files(self) -> int:
        return len(self.files)

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files)

    def to_dict(self) -> dict[str, object]:
        return {
            "version": 1,
            "project": self.project,
            "root": self.root,
            "mode": self.mode,
            "generated_at": self.generated_at,
            "include": list(self.include),
            "exclude": list(self.exclude),
            "git_requested": self.git_requested,
            "totals": {"files": self.total_files, "bytes": self.total_bytes},
            "not_included": {
                "files": self.not_included_files,
                "bytes": self.not_included_bytes,
            },
            "skipped": {
                "symlinks": list(self.skipped_symlinks),
                "special": list(self.skipped_special),
            },
            "files": [
                {"path": item.path, "size": item.size, "mtime_ns": item.mtime_ns}
                for item in self.files
            ],
            "excluded": [
                {"pattern": item.pattern, "files": item.files, "bytes": item.bytes}
                for item in self.excluded
            ],
            "top_dirs": [
                {"path": item.path, "files": item.files, "bytes": item.bytes}
                for item in self.top_dirs
            ],
        }


@lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a POSIX glob into an anchored regex.

    Supports ** (any depth), * (within one segment), ? and character classes.
    """
    pattern = pattern.replace("\\", "/")
    if pattern.startswith("./"):
        pattern = pattern[2:]
    if pattern.endswith("/"):
        pattern += "**"

    out: list[str] = ["^"]
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    out.append("(?:.*/)?")
                    index += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            closing = pattern.find("]", index + 1)
            if closing == -1:
                out.append(r"\[")
            else:
                character_class = pattern[index + 1 : closing]
                if character_class.startswith("!"):
                    character_class = "^" + character_class[1:]
                out.append("[" + character_class + "]")
                index = closing
        else:
            out.append(re.escape(char))
        index += 1
    out.append("$")
    try:
        return re.compile("".join(out))
    except re.error as exc:
        raise ScanError(f"invalid glob pattern: {pattern!r}: {exc}") from exc


def matches(path: str, pattern: str, *, casefold: bool = False) -> bool:
    """Match a POSIX relative path against a glob pattern.

    ``casefold`` exists for hard-exclusions: a 9p/drvfs mount is a Windows
    filesystem where ``Registry.yaml`` is the same file as ``registry.yaml``.
    Normal include/exclude rules stay case-sensitive.
    """
    if casefold:
        path = path.casefold()
        pattern = pattern.casefold()
    return bool(_glob_regex(pattern).match(path))


def _effective_mode(project: Project, defaults: Defaults) -> str:
    return project.mode or defaults.mode


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _hard_rules() -> tuple[str, ...]:
    hard = [f"**/{name}/**" for name in HARD_LIST_DIRS]
    hard.extend(HARD_LIST_FILES)
    return tuple(_dedupe(hard))


def _is_case_insensitive(root: Path) -> bool:
    """Detect whether the filesystem collapses letter case.

    Hard directory names (``node_modules``, ``.cache``) are a performance win:
    on a case-insensitive filesystem ``Node_Modules`` is the very same
    directory and must be skipped, while on ext4 it is a different directory
    that belongs in the snapshot. Probe an existing entry by swapping its case
    and comparing inodes; no file is created.
    """
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                swapped = entry.name.swapcase()
                if swapped == entry.name:
                    continue
                candidate = root / swapped
                try:
                    if candidate.exists() and os.path.samefile(candidate, entry.path):
                        return True
                except OSError:
                    return False
                return False
    except OSError:
        return False
    return False


def _exclusion_rules(
    defaults: Defaults, project: Project, *, case_insensitive: bool
) -> tuple[list[str], frozenset[str], frozenset[str]]:
    hard = _hard_rules()
    rules = _dedupe([*hard, *defaults.exclude, *project.exclude_extra])
    # File patterns stay casefolded: a misnamed ``Registry.YAML`` may still be
    # the owner's registry, and over-excluding ``*.LOG`` costs no data. Directory
    # names only fold when the filesystem itself does.
    folded = set(HARD_LIST_FILES)
    if case_insensitive:
        folded.update(f"**/{name}/**" for name in HARD_LIST_DIRS)
        skip_dirs = _HARD_LIST_DIRS_FOLD
    else:
        skip_dirs = frozenset(HARD_LIST_DIRS)
    return rules, frozenset(folded), skip_dirs


def _apply_exclusions(
    path: str,
    rules: list[str],
    hard_rules: frozenset[str] = frozenset(),
) -> tuple[bool, str | None]:
    excluded = False
    matched_rule: str | None = None
    for rule in rules:
        negated = rule.startswith("!")
        pattern = rule[1:] if negated else rule
        if matches(path, pattern, casefold=rule in hard_rules):
            excluded = not negated
            matched_rule = rule
    return excluded, matched_rule


def _parent_dir(path: str) -> str:
    parent = str(PurePosixPath(path).parent)
    return "." if parent == "." else parent


def scan_project(
    project_name: str,
    project: Project,
    defaults: Defaults,
    *,
    root: Path | None = None,
    clock: Clock | None = None,
) -> ScanResult:
    """Scan a project according to its include/exclude rules.

    The scan reads directory metadata only; it never opens file contents.
    """
    project_root = (root or Path(project.path)).expanduser()
    try:
        project_root = project_root.resolve(strict=True)
    except OSError as exc:
        raise ScanError(f"project path is not accessible: {project_root}: {exc}") from exc
    if not project_root.is_dir():
        raise ScanError(f"project path is not a directory: {project_root}")

    include = [pattern for pattern in project.include if pattern != ".git"]
    git_requested = ".git" in project.include
    rules, hard_fold_rules, skip_dirs = _exclusion_rules(
        defaults, project, case_insensitive=_is_case_insensitive(project_root)
    )

    files: list[ScannedFile] = []
    excluded_counts: dict[str, list[int]] = {rule: [0, 0] for rule in rules}
    top_dirs: dict[str, list[int]] = {}
    not_included_files = 0
    not_included_bytes = 0
    skipped_symlinks: list[str] = []
    skipped_special: list[str] = []
    negated_rules = any(rule.startswith("!") for rule in rules)

    def on_walk_error(exc: OSError) -> None:
        raise ScanError(f"cannot read directory: {exc.filename}: {exc.strerror}") from exc

    for dirpath, dirnames, filenames in os.walk(project_root, onerror=on_walk_error):
        current = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            if name == ".git":
                continue
            # Skipping hard-list directories is a pure performance win, but a
            # negation rule may re-include files inside them.
            if not negated_rules and name in skip_dirs:
                continue
            directory = current / name
            if directory.is_symlink():
                relative = directory.relative_to(project_root).as_posix()
                probe = f"{relative}/x"
                included = any(matches(probe, pattern) for pattern in include)
                excluded_probe, _ = _apply_exclusions(probe, rules, hard_fold_rules)
                if not included or excluded_probe:
                    # Excluded or out-of-scope symlink: never descend and never
                    # report noise from caches such as .venv/lib64.
                    continue
                try:
                    resolved = directory.resolve(strict=False)
                except OSError as exc:
                    raise ScanError(f"cannot resolve symlink {directory}: {exc}") from exc
                if not resolved.is_relative_to(project_root):
                    raise ScanError(f"symlink escapes project root: {relative} -> {resolved}")
                skipped_symlinks.append(relative)
                continue
            kept.append(name)
        dirnames[:] = kept

        for filename in sorted(filenames):
            absolute = current / filename
            relative = absolute.relative_to(project_root).as_posix()

            if not any(matches(relative, pattern) for pattern in include):
                try:
                    size = absolute.lstat().st_size
                except OSError:
                    size = 0
                not_included_files += 1
                not_included_bytes += size
                continue

            excluded, rule = _apply_exclusions(relative, rules, hard_fold_rules)
            if excluded and rule is not None:
                try:
                    excluded_size = absolute.lstat().st_size
                except OSError:
                    excluded_size = 0
                counts = excluded_counts[rule]
                counts[0] += 1
                counts[1] += excluded_size
                top_counts = top_dirs.setdefault(_parent_dir(relative), [0, 0])
                top_counts[0] += 1
                top_counts[1] += excluded_size
                continue

            try:
                info = absolute.lstat()
            except OSError as exc:
                raise ScanError(f"cannot stat {absolute}: {exc}") from exc

            if statmod.S_ISLNK(info.st_mode):
                try:
                    resolved = absolute.resolve(strict=False)
                except OSError as exc:
                    raise ScanError(f"cannot resolve symlink {absolute}: {exc}") from exc
                if not resolved.is_relative_to(project_root):
                    raise ScanError(f"symlink escapes project root: {relative} -> {resolved}")
                skipped_symlinks.append(relative)
                continue

            if not statmod.S_ISREG(info.st_mode):
                skipped_special.append(relative)
                continue

            files.append(ScannedFile(relative, info.st_size, info.st_mtime_ns, info.st_ctime_ns))

    excluded_stats = tuple(
        ExcludeStat(pattern=rule, files=counts[0], bytes=counts[1])
        for rule, counts in excluded_counts.items()
        if counts[0] > 0
    )
    top_entries = tuple(
        TopDir(path=path, files=counts[0], bytes=counts[1])
        for path, counts in sorted(top_dirs.items(), key=lambda entry: (-entry[1][1], entry[0]))[
            :20
        ]
    )

    return ScanResult(
        project=project_name,
        root=str(project_root),
        mode=_effective_mode(project, defaults),
        generated_at=utc_now(clock).isoformat().replace("+00:00", "Z"),
        include=tuple(project.include),
        exclude=tuple(rules),
        git_requested=git_requested,
        files=tuple(files),
        excluded=excluded_stats,
        top_dirs=top_entries,
        not_included_files=not_included_files,
        not_included_bytes=not_included_bytes,
        skipped_symlinks=tuple(skipped_symlinks),
        skipped_special=tuple(skipped_special),
    )


def write_scan(result: ScanResult, path: Path) -> None:
    """Atomically write scan.json with owner-only permissions."""
    # Imported lazily: manifest -> archive -> scan would otherwise cycle.
    from cryo_box.manifest import write_private

    payload = json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n"
    write_private(path, payload)


def format_summary(result: ScanResult) -> str:
    """One-line scan summary for humans."""
    git_note = ", git bundle requested" if result.git_requested else ""
    skipped = len(result.skipped_symlinks) + len(result.skipped_special)
    skip_note = f", skipped {skipped} special/symlink entry(ies)" if skipped else ""
    return (
        f"{result.project}: {result.total_files} file(s), "
        f"{result.total_bytes} byte(s), mode={result.mode}{git_note}{skip_note}\n"
        f"root: {result.root}"
    )


def format_explain(result: ScanResult) -> str:
    """Per-pattern exclusion report and top excluded directories."""
    lines = [f"{result.project}: {result.total_files} file(s), {result.total_bytes} byte(s)"]
    lines.append("excluded by pattern:")
    if result.excluded:
        width = max(len(item.pattern) for item in result.excluded)
        for stat in sorted(result.excluded, key=lambda entry: (-entry.bytes, entry.pattern)):
            lines.append(
                f"  {stat.pattern.ljust(width)}  {stat.files:>6} file(s)  {stat.bytes:>12} byte(s)"
            )
    else:
        lines.append("  (none)")

    lines.append(
        f"not included: {result.not_included_files} file(s), {result.not_included_bytes} byte(s)"
    )
    if result.skipped_symlinks:
        lines.append(
            f"skipped symlinks (inside root, not archived): {len(result.skipped_symlinks)}"
        )
        for link in result.skipped_symlinks[:10]:
            lines.append(f"  {link}")
    if result.skipped_special:
        lines.append(f"skipped special files (fifo/socket/device): {len(result.skipped_special)}")
        for special in result.skipped_special[:10]:
            lines.append(f"  {special}")
    if result.top_dirs:
        lines.append("top excluded directories:")
        for top_dir in result.top_dirs:
            lines.append(f"  {top_dir.path}: {top_dir.files} file(s), {top_dir.bytes} byte(s)")
    return "\n".join(lines)
