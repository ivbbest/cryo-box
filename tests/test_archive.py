"""Integration tests for encrypted 7z archive creation."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from cryo_box import archive as archive_module
from cryo_box.archive import (
    ArchiveError,
    MissingPassphraseError,
    _assert_encrypted_listing,
    _parse_listing,
    create_archive,
    create_layered_archives,
    extract_archive,
    find_seven_zip,
    get_passphrase,
    get_passphrase_for_version,
    get_passphrase_version,
    list_archive,
    verify_archive,
)
from cryo_box.scan import ScannedFile

SEVEN_ZIP = find_seven_zip() if (shutil.which("7zz") or shutil.which("7z")) else None
pytestmark = pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")

PASSWORD = "test-passphrase-not-real"


def _file(root: Path, relative: str, payload: bytes) -> ScannedFile:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    stat = target.stat()
    return ScannedFile(relative, stat.st_size, stat.st_mtime_ns)


def test_zip_environment_does_not_leak_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ARCHIVE_PASSPHRASE", "must-not-leak")
    monkeypatch.setenv("S3_RW_KEY", "must-not-leak-either")

    env = archive_module._zip_environment()

    assert "ARCHIVE_PASSPHRASE" not in env
    assert "S3_RW_KEY" not in env


def test_passphrase_comes_from_environment() -> None:
    assert get_passphrase({"ARCHIVE_PASSPHRASE": "x"}) == "x"
    with pytest.raises(MissingPassphraseError):
        get_passphrase({})


def test_passphrase_version_selection() -> None:
    assert get_passphrase_version({}) == 1
    assert get_passphrase_version({"ARCHIVE_PASSPHRASE_VERSION": "2"}) == 2
    with pytest.raises(ArchiveError):
        get_passphrase_version({"ARCHIVE_PASSPHRASE_VERSION": "0"})
    with pytest.raises(ArchiveError):
        get_passphrase_version({"ARCHIVE_PASSPHRASE_VERSION": "x"})

    rotated = {
        "ARCHIVE_PASSPHRASE": "new-not-real",
        "ARCHIVE_PASSPHRASE_VERSION": "2",
        "ARCHIVE_PASSPHRASE_V1": "old-not-real",
    }
    assert get_passphrase_for_version(2, rotated) == "new-not-real"
    assert get_passphrase_for_version(1, rotated) == "old-not-real"
    assert get_passphrase_for_version(1, {"ARCHIVE_PASSPHRASE": "x"}) == "x"
    with pytest.raises(MissingPassphraseError):
        get_passphrase_for_version(
            1, {"ARCHIVE_PASSPHRASE": "new-not-real", "ARCHIVE_PASSPHRASE_VERSION": "2"}
        )
    with pytest.raises(ArchiveError):
        get_passphrase_for_version(0, rotated)


def test_create_verify_and_count_single_archive(tmp_path: Path) -> None:
    root = tmp_path / "project"
    files = (
        _file(root, "src/main.py", b"print('hi')\n"),
        _file(root, "docs/guide.md", b"# guide\n"),
    )
    destination = tmp_path / "outbox"
    assert SEVEN_ZIP is not None

    result = create_archive(
        project_root=root,
        files=files,
        destination=destination,
        snapshot="demo_20260101T000000Z_g1234567",
        password=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert result.verified is True
    assert result.files == 2
    assert result.path.is_file()
    assert result.bytes_arch > 0
    assert set(list_archive(SEVEN_ZIP, result.path, PASSWORD)) == {
        "src/main.py",
        "docs/guide.md",
    }
    verify_archive(SEVEN_ZIP, result.path, PASSWORD)

    # Header encryption: the listing must fail without the passphrase.
    without_password = subprocess.run(
        [SEVEN_ZIP, "l", str(result.path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert without_password.returncode != 0
    assert not (destination / f".{result.snapshot}.files.txt").exists()


def test_password_never_appears_in_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "project"
    files = (_file(root, "src/main.py", b"print('x')\n"),)
    destination = tmp_path / "outbox"
    password = "argv-must-not-contain-this"
    seen: list[list[str]] = []
    real_run = subprocess.run

    def spy(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append([str(part) for part in args])
        return real_run(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("cryo_box.archive.subprocess.run", spy)
    assert SEVEN_ZIP is not None
    result = create_archive(
        project_root=root,
        files=files,
        destination=destination,
        snapshot="demo_20260101T000000Z_g1234567",
        password=password,
        seven_zip=SEVEN_ZIP,
    )
    extract_archive(SEVEN_ZIP, [result.path], tmp_path / "restore", password)

    assert seen
    assert all(password not in part for command in seen for part in command)


def test_unencrypted_archive_is_rejected_before_extraction(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "payload.txt").write_text("injected\n", encoding="utf-8")
    archive = tmp_path / "plain.7z"
    assert SEVEN_ZIP is not None
    created = subprocess.run(
        [SEVEN_ZIP, "a", "-t7z", str(archive), "payload.txt"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert created.returncode == 0, created.stderr

    with pytest.raises(ArchiveError, match="not encrypted"):
        extract_archive(SEVEN_ZIP, [archive], tmp_path / "out", PASSWORD)


def test_archive_with_empty_files_is_accepted(tmp_path: Path) -> None:
    root = tmp_path / "project"
    files = (
        _file(root, "full.txt", b"payload\n"),
        _file(root, "empty.txt", b""),
    )
    assert SEVEN_ZIP is not None

    result = create_archive(
        project_root=root,
        files=files,
        destination=tmp_path / "outbox",
        snapshot="demo_20260101T000000Z_g1234567",
        password=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )
    restored = tmp_path / "restore"
    extract_archive(SEVEN_ZIP, [result.path], restored, PASSWORD)

    assert (restored / "full.txt").read_text(encoding="utf-8") == "payload\n"
    assert (restored / "empty.txt").read_bytes() == b""


def test_empty_entry_listing_is_allowed_but_unencrypted_data_is_not() -> None:
    header = "Path = demo.7z\nType = 7z\nMethod = LZMA2:25 7zAES\n"
    empty = "Path = empty.txt\nSize = 0\nEncrypted = -\nMethod = \n"
    full = "Path = data.bin\nSize = 10\nEncrypted = +\nMethod = LZMA2:25 7zAES:19\n"
    clear = "Path = clear.bin\nSize = 10\nEncrypted = -\nMethod = LZMA2:25\n"

    _assert_encrypted_listing(f"{header}\n{empty}\n{full}", "demo.7z")
    with pytest.raises(ArchiveError, match="not encrypted"):
        _assert_encrypted_listing(f"{header}\n{empty}\n{clear}", "demo.7z")
    with pytest.raises(ArchiveError, match="not encrypted"):
        _assert_encrypted_listing(f"{empty}\n{full}", "demo.7z")


def test_listing_with_continuation_line_is_rejected() -> None:
    header = "Path = demo.7z\nType = 7z\nMethod = LZMA2:25 7zAES\n"
    crafted = (
        f"{header}\nPath = evil\nx/../../etc\nSize = 3\nEncrypted = +\nMethod = LZMA2:25 7zAES:19\n"
    )

    with pytest.raises(ArchiveError, match="ambiguous"):
        _assert_encrypted_listing(crafted, "demo.7z")


def test_file_block_cannot_override_the_encryption_header() -> None:
    crafted = (
        "Path = demo.7z\nType = 7z\nMethod = LZMA2:25\n"
        "----------\n"
        "Path = data.bin\nSize = 10\nEncrypted = +\nMethod = LZMA2:25 7zAES:19\n"
    )

    with pytest.raises(ArchiveError, match="not encrypted"):
        _assert_encrypted_listing(crafted, "demo.7z")


def test_inner_file_named_like_the_archive_is_kept() -> None:
    listing = (
        "Path = /tmp/out/demo.7z\nType = 7z\nMethod = LZMA2:25 7zAES\n"
        "\n"
        "Path = sub/demo.7z\nSize = 1\nEncrypted = +\nMethod = LZMA2:25 7zAES:19\n"
    )

    assert _parse_listing(listing) == ("sub/demo.7z",)


def test_archive_with_newline_in_a_name_is_rejected_on_restore() -> None:
    # 7z itself stores a newline in a name as "_", so the condition only comes
    # from a foreign/crafted archive; prove the parser fails closed on it.
    listing = (
        "Path = demo.7z\nType = 7z\nMethod = LZMA2:12 7zAES\n"
        "\n----------\n"
        "Path = evil\n"
        "x/../../etc\nSize = 8\nEncrypted = +\nMethod = LZMA2:12 7zAES:19\n"
    )

    with pytest.raises(ArchiveError, match="ambiguous"):
        _assert_encrypted_listing(listing, "demo.7z")
    with pytest.raises(ArchiveError, match="ambiguous"):
        _parse_listing(listing)


def test_newline_in_file_name_is_refused_before_7z(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    files = (ScannedFile("evil\nname.txt", 1, 0),)
    assert SEVEN_ZIP is not None

    with pytest.raises(ArchiveError, match="unsafe file name"):
        create_archive(
            project_root=root,
            files=files,
            destination=tmp_path / "outbox",
            snapshot="demo_20260101T000000Z_g1234567",
            password=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_missing_file_fails_count_check(tmp_path: Path) -> None:
    root = tmp_path / "project"
    files = (_file(root, "present.txt", b"ok"), ScannedFile("missing.txt", 1, 0))
    assert SEVEN_ZIP is not None

    with pytest.raises(ArchiveError, match=r"count-check|7z create"):
        create_archive(
            project_root=root,
            files=files,
            destination=tmp_path / "outbox",
            snapshot="demo_20260101T000000Z_g1234567",
            password=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_layered_archives_are_split_by_pattern(tmp_path: Path) -> None:
    root = tmp_path / "project"
    files = (
        _file(root, "notes/state.md", b"state"),
        _file(root, "src/main.py", b"source"),
    )
    assert SEVEN_ZIP is not None

    results = create_layered_archives(
        project_root=root,
        files=files,
        layers={"state": ["notes/**"], "source": ["src/**"], "empty": ["nothing/**"]},
        destination=tmp_path / "outbox",
        snapshot="demo_20260101T000000Z_g1234567",
        password=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert [item.snapshot for item in results] == [
        "demo_20260101T000000Z_g1234567_state",
        "demo_20260101T000000Z_g1234567_source",
    ]
    assert results[0].files == 1
    assert results[1].files == 1


def test_empty_archive_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    assert SEVEN_ZIP is not None

    with pytest.raises(ArchiveError, match="empty archive"):
        create_archive(
            project_root=root,
            files=(),
            destination=tmp_path / "outbox",
            snapshot="demo_20260101T000000Z_g1234567",
            password=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_list_archive_rejects_symlink_entries(tmp_path: Path) -> None:
    """7z can store a symlink; the listing must reject it before extraction."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "real.txt").write_text("target\n", encoding="utf-8")
    (root / "link.txt").symlink_to("real.txt")
    archive = tmp_path / "symlink.7z"
    created = subprocess.run(
        [
            str(SEVEN_ZIP),
            "a",
            "-snl",
            "-t7z",
            "-mhe=on",
            "-p",
            str(archive),
            "link.txt",
        ],
        cwd=root,
        input=PASSWORD + "\n",
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if created.returncode != 0:
        pytest.skip("7z does not support symlink archives here")

    with pytest.raises(ArchiveError, match="symlink"):
        list_archive(SEVEN_ZIP, archive, PASSWORD)
