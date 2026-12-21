"""Encrypted 7z archive creation and local verification."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from cryo_box.redact import redact
from cryo_box.scan import ScannedFile, matches


class ArchiveError(Exception):
    """Archive creation or verification failed."""


class MissingToolError(ArchiveError):
    """7z is not installed."""


class MissingPassphraseError(ArchiveError):
    """ARCHIVE_PASSPHRASE is not set."""


@dataclass(frozen=True)
class ArchiveResult:
    """A verified local archive."""

    snapshot: str
    path: Path
    files: int
    bytes_arch: int
    verified: bool


def get_passphrase(environ: Mapping[str, str] | None = None) -> str:
    """Read the archive passphrase from the environment; never log it."""
    value = (environ if environ is not None else os.environ).get("ARCHIVE_PASSPHRASE", "")
    if not value:
        raise MissingPassphraseError("ARCHIVE_PASSPHRASE is not set")
    return value


def get_passphrase_version(environ: Mapping[str, str] | None = None) -> int:
    """Current passphrase version: ARCHIVE_PASSPHRASE_VERSION, default 1."""
    source = environ if environ is not None else os.environ
    raw = source.get("ARCHIVE_PASSPHRASE_VERSION", "1").strip() or "1"
    try:
        version = int(raw)
    except ValueError as exc:
        raise ArchiveError("ARCHIVE_PASSPHRASE_VERSION must be a positive integer") from exc
    if not 1 <= version <= 9:
        raise ArchiveError("ARCHIVE_PASSPHRASE_VERSION must be between 1 and 9")
    return version


def get_passphrase_for_version(version: int, environ: Mapping[str, str] | None = None) -> str:
    """Passphrase for a manifest pass_v: current env or ARCHIVE_PASSPHRASE_V<n>."""
    if not 1 <= version <= 9:
        raise ArchiveError(f"unsupported pass_v: {version}")
    source = environ if environ is not None else os.environ
    if version == get_passphrase_version(source):
        return get_passphrase(source)
    name = f"ARCHIVE_PASSPHRASE_V{version}"
    value = source.get(name, "")
    if not value:
        raise MissingPassphraseError(f"{name} is not set")
    return value


def find_seven_zip(which: Callable[[str], str | None] | None = None) -> str:
    """Find 7zz first, then 7z."""
    finder = which or shutil.which
    for candidate in ("7zz", "7z"):
        path = finder(candidate)
        if path:
            return str(path)
    raise MissingToolError("7z/7zz not found in PATH")


_SAFE_ZIP_ENV = frozenset(
    {"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE", "TZ"}
)


def _zip_environment() -> dict[str, str]:
    """Environment for 7z: the passphrase travels via stdin, not the env."""
    return {key: value for key, value in os.environ.items() if key in _SAFE_ZIP_ENV}


def _run(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 3600.0,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            input=input_text,
            env=_zip_environment(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ArchiveError(f"7z timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise ArchiveError(f"cannot execute 7z: {redact(str(exc))}") from exc


def _write_file_list(path: Path, files: Iterable[ScannedFile]) -> None:
    lines: list[str] = []
    for item in files:
        # A newline splits one entry into two in the 7z @list file, and a
        # carriage return may be stripped by other tools. Refuse instead of
        # archiving a different file set than scan counted.
        if "\n" in item.path or "\r" in item.path:
            raise ArchiveError(f"unsafe file name in archive list: {item.path!r}")
        lines.append(f"{item.path}\n")
    path.write_text("".join(lines), encoding="utf-8")


def _parse_listing(listing: str) -> tuple[str, ...]:
    names: list[str] = []
    for block in _slt_blocks(listing):
        # The header block describes the archive itself (``Type = 7z``).
        if "Type" in block or "Path" not in block:
            continue
        if block.get("Folder") == "+":
            continue
        names.append(block["Path"])
    return tuple(names)


def _slt_blocks(listing: str) -> list[dict[str, str]]:
    """Split ``7z l -slt`` output into key/value blocks.

    A file name containing a newline turns one entry into a continuation line
    that is indistinguishable from another key. The pipeline never creates such
    names (the scan refuses them), so an archive that produces one is either
    foreign or crafted to slip a traversal path past ``assert_safe_names`` or to
    inject ``Method = 7zAES`` into the header block. Fail closed instead of
    guessing which line is which.
    """
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for raw in listing.splitlines():
        line = raw.strip()
        if line.startswith("----------"):
            if current:
                blocks.append(current)
                current = {}
            continue
        if not line or line == "--" or line.startswith("Enter password"):
            if current:
                blocks.append(current)
                current = {}
            continue
        if " = " in raw:
            key, value = raw.split(" = ", 1)
            current[key.strip()] = value.strip()
            continue
        if current:
            if line.startswith(("Warnings:", "Errors:")):
                blocks.append(current)
                current = {}
                continue
            raise ArchiveError(f"ambiguous 7z listing line: {line[:80]!r}")
    if current:
        blocks.append(current)
    return blocks


def _assert_encrypted_listing(listing: str, archive_name: str) -> None:
    """Reject archives that are not fully encrypted with AES.

    A sidecar only proves that the archive matches its own sidecar. Both files
    live on the same (potentially untrusted) target, so an attacker can replace
    them together. Requiring encryption means a replacement without the
    passphrase cannot be extracted, even if 7z would happily ignore ``-p`` on an
    unencrypted archive.

    ``-mhe=on`` encrypts the header (the archive block carries ``7zAES``) and
    every data stream. Zero-length files have no stream, so 7z reports
    ``Encrypted = -`` for them even when the archive is fully encrypted; their
    names are still inside the AES-encrypted header. Such entries are allowed,
    non-empty entries must be AES.
    """
    blocks = _slt_blocks(listing)
    header = next((block for block in blocks if block.get("Type") == "7z"), None)
    if header is None or "7zAES" not in header.get("Method", ""):
        raise ArchiveError(f"archive is not encrypted: {archive_name}")
    for block in blocks:
        if "Path" not in block or "Type" in block:
            continue
        # Symlinks are never archived by the pipeline; a symlink entry means
        # the archive was produced by something else and its target name is
        # attacker-controlled even when the header is encrypted. 7z writes the
        # Unix mode into ``Attributes`` (``A lrwxrwxrwx``); Windows numeric
        # attributes never contain a leading ``l`` token.
        attributes = block.get("Attributes", "")
        if "Symbolic Link" in block or any(token.startswith("l") for token in attributes.split()):
            raise ArchiveError(f"archive contains a symlink entry: {block.get('Path')}")
        if block.get("Size", "0") in {"", "0"}:
            continue
        if block.get("Encrypted") != "+" or "7zAES" not in block.get("Method", ""):
            raise ArchiveError(f"archive entry is not encrypted: {block.get('Path')}")


def list_archive(seven_zip: str, archive: Path, password: str) -> tuple[str, ...]:
    """List file names inside an archive using the passphrase."""
    result = _run(
        [seven_zip, "l", "-slt", "--", str(archive)],
        input_text=password + "\n",
    )
    if result.returncode != 0:
        raise ArchiveError(f"7z listing failed: {result.stderr.strip()}")
    _assert_encrypted_listing(result.stdout, archive.name)
    return _parse_listing(result.stdout)


def verify_archive(seven_zip: str, archive: Path, password: str) -> None:
    """Run the native 7z integrity test."""
    result = _run(
        [seven_zip, "l", "-slt", "--", str(archive)],
        input_text=password + "\n",
    )
    if result.returncode != 0:
        raise ArchiveError(f"7z listing failed: {result.stderr.strip()}")
    _assert_encrypted_listing(result.stdout, archive.name)
    result = _run(
        [seven_zip, "t", "--", str(archive)],
        input_text=password + "\n",
    )
    if result.returncode != 0:
        raise ArchiveError(f"7z test failed: {result.stderr.strip()}")


def _create_one(
    *,
    seven_zip: str,
    project_root: Path,
    files: tuple[ScannedFile, ...],
    destination: Path,
    snapshot: str,
    password: str,
) -> ArchiveResult:
    if not files:
        raise ArchiveError(f"refusing to create an empty archive: {snapshot}")

    archive = destination / f"{snapshot}.7z"
    list_path = destination / f".{snapshot}.files.txt"
    archive.unlink(missing_ok=True)
    _write_file_list(list_path, files)
    try:
        result = _run(
            [
                seven_zip,
                "a",
                "-t7z",
                "-mx=5",
                "-mhe=on",
                "-p",
                str(archive),
                f"@{list_path}",
            ],
            cwd=project_root,
            input_text=password + "\n",
        )
        if result.returncode != 0:
            raise ArchiveError(f"7z create failed: {result.stderr.strip()}")

        verify_archive(seven_zip, archive, password)
        names = list_archive(seven_zip, archive, password)
        expected = {item.path for item in files}
        if len(names) != len(expected):
            raise ArchiveError(
                f"count-check failed for {snapshot}: expected {len(expected)}, got {len(names)}"
            )
        missing = sorted(expected.difference(names))
        if missing:
            raise ArchiveError(f"count-check mismatch for {snapshot}: missing {missing[:5]}")
    except Exception:
        archive.unlink(missing_ok=True)
        raise
    finally:
        list_path.unlink(missing_ok=True)

    return ArchiveResult(
        snapshot=snapshot,
        path=archive,
        files=len(files),
        bytes_arch=archive.stat().st_size,
        verified=True,
    )


def create_archive(
    *,
    project_root: Path,
    files: Iterable[ScannedFile],
    destination: Path,
    snapshot: str,
    password: str,
    seven_zip: str | None = None,
) -> ArchiveResult:
    """Create one self-contained encrypted archive."""
    destination.mkdir(parents=True, exist_ok=True)
    selected = tuple(files)
    return _create_one(
        seven_zip=seven_zip or find_seven_zip(),
        project_root=project_root,
        files=selected,
        destination=destination,
        snapshot=snapshot,
        password=password,
    )


def encrypt_file(
    source: Path,
    *,
    destination_dir: Path,
    password: str,
    seven_zip: str | None = None,
) -> Path:
    """Encrypt one existing file into ``<source.name>.7z``.

    The archive is a single-entry 7z with AES-256 data and an encrypted header
    (``-mhe=on``), created with the same passphrase as the tree archive. The
    result is verified with the native 7z test and its listing is checked for
    AES encryption before the path is returned.

    Raises:
        ArchiveError: the source is missing or 7z failed any verification.
    """
    if not source.is_file():
        raise ArchiveError(f"cannot encrypt missing file: {source}")
    destination_dir.mkdir(parents=True, exist_ok=True)
    executable = seven_zip or find_seven_zip()
    archive = destination_dir / f"{source.name}.7z"
    archive.unlink(missing_ok=True)
    try:
        result = _run(
            [
                executable,
                "a",
                "-t7z",
                "-mx=5",
                "-mhe=on",
                "-p",
                str(archive),
                source.name,
            ],
            cwd=source.parent,
            input_text=password + "\n",
        )
        if result.returncode != 0:
            raise ArchiveError(f"7z encrypt failed: {result.stderr.strip()}")
        verify_archive(executable, archive, password)
        names = list_archive(executable, archive, password)
        if names != (source.name,):
            raise ArchiveError(f"encrypted file listing mismatch: {archive.name}")
    except Exception:
        archive.unlink(missing_ok=True)
        raise
    return archive


def create_layered_archives(
    *,
    project_root: Path,
    files: Iterable[ScannedFile],
    layers: Mapping[str, list[str]],
    destination: Path,
    snapshot: str,
    password: str,
    seven_zip: str | None = None,
) -> tuple[ArchiveResult, ...]:
    """Create one archive per non-empty layer (t0/t1/t2 style)."""
    if not layers:
        raise ArchiveError("layered mode requires non-empty layers")
    destination.mkdir(parents=True, exist_ok=True)
    selected = tuple(files)
    executable = seven_zip or find_seven_zip()
    layer_files_by_name: list[tuple[str, tuple[ScannedFile, ...]]] = []
    covered: set[str] = set()
    for layer_name, patterns in layers.items():
        layer_files = tuple(
            item for item in selected if any(matches(item.path, pattern) for pattern in patterns)
        )
        covered.update(item.path for item in layer_files)
        layer_files_by_name.append((layer_name, layer_files))

    missing = sorted({item.path for item in selected} - covered)
    if missing:
        raise ArchiveError(
            f"layers do not cover {len(missing)} file(s); first: {', '.join(missing[:5])}"
        )

    results: list[ArchiveResult] = []
    for layer_name, layer_files in layer_files_by_name:
        if not layer_files:
            continue
        results.append(
            _create_one(
                seven_zip=executable,
                project_root=project_root,
                files=layer_files,
                destination=destination,
                snapshot=f"{snapshot}_{layer_name}",
                password=password,
            )
        )
    if not results:
        raise ArchiveError("layered mode selected no files")
    return tuple(results)


def assert_safe_names(names: Iterable[str]) -> None:
    """Reject archive entries that could escape the extraction directory."""
    for name in names:
        if "\n" in name or "\r" in name or "\0" in name:
            raise ArchiveError(f"unsafe archive path: {name!r}")
        portable = PurePosixPath(name.replace("\\", "/"))
        if portable.is_absolute() or portable.drive or ".." in portable.parts:
            raise ArchiveError(f"unsafe archive path: {name}")


def extract_archive(
    seven_zip: str,
    archives: Iterable[Path],
    destination: Path,
    password: str,
    *,
    timeout: float = 3600.0,
) -> None:
    """Verify entry names and extract one or more archives into a quarantine."""
    selected = tuple(archives)
    if not selected:
        raise ArchiveError("no archives to extract")
    for archive in selected:
        assert_safe_names(list_archive(seven_zip, archive, password))
    destination.mkdir(parents=True, exist_ok=True)
    # 7z accepts exactly one archive; extra paths are file filters inside it.
    # Extract each layered archive separately into the same quarantine.
    for archive in selected:
        result = _run(
            [
                seven_zip,
                "x",
                "-y",
                f"-o{destination}",
                "--",
                str(archive),
            ],
            timeout=timeout,
            input_text=password + "\n",
        )
        if result.returncode != 0:
            raise ArchiveError(f"7z extract failed: {redact(result.stderr.strip())}")
