"""Tests for the external-disk delivery script."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "backup_disk.sh"

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync is not installed")


@pytest.fixture
def workdir() -> Iterator[Path]:
    # The script only accepts a test override under /tmp/opencode; the CI
    # runner has no such directory, so create it instead of widening the
    # script's safety boundary.
    base = Path("/tmp/opencode")
    base.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix="cryo-backup-", dir=base))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _run(source: Path, external_root: Path, project: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["CRYO_BOX_SOURCE"] = str(source)
    env["CRYO_BOX_EXTERNAL_ROOT"] = str(external_root)
    env["CRYO_BOX_PROJECT_NAME"] = project
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _source(workdir: Path) -> Path:
    source = workdir / "source"
    for path in (
        source / "docs",
        source / ".venv",
        source / "state",
        source / "review",
        source / "archive",
        source / ".git",
    ):
        path.mkdir(parents=True)
    (source / "README.md").write_text("readme\n", encoding="utf-8")
    (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (source / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
    (source / ".env.example").write_text("ARCHIVE_PASSPHRASE=\n", encoding="utf-8")
    (source / ".env").write_text("SECRET=not-real\n", encoding="utf-8")
    (source / "prod.env").write_text("SECRET=not-real\n", encoding="utf-8")
    (source / "secrets.env").write_text("SECRET=not-real\n", encoding="utf-8")
    (source / "registry.yaml").write_text("version: 1\n", encoding="utf-8")
    (source / "registry.example.yaml").write_text("version: 1\n", encoding="utf-8")
    (source / "Registry.yaml").write_text("version: 1\n", encoding="utf-8")
    (source / "deploy.pem").write_text("not-a-real-key\n", encoding="utf-8")
    (source / "id_rsa").write_text("not-a-real-key\n", encoding="utf-8")
    (source / ".git" / "config").write_text("[remote]\nurl = fake\n", encoding="utf-8")
    (source / ".venv" / "x").write_text("venv\n", encoding="utf-8")
    (source / "state" / "x").write_text("state\n", encoding="utf-8")
    (source / "review" / "x.md").write_text("private notes\n", encoding="utf-8")
    (source / "archive" / "private.md").write_text("private history\n", encoding="utf-8")
    return source


def test_backup_copies_only_safe_project_files(workdir: Path) -> None:
    source = _source(workdir)
    external = workdir / "disk" / "My-AI-Projects"
    destination = external / "demo"
    destination.mkdir(parents=True)

    result = _run(source, external, "demo")

    assert result.returncode == 0, result.stderr
    assert "OK: external backup verified" in result.stdout
    files = sorted(
        str(path.relative_to(destination)) for path in destination.rglob("*") if path.is_file()
    )
    assert files == [
        ".cryo-box-mirror",
        ".env.example",
        "README.md",
        "docs/guide.md",
        "pyproject.toml",
        "registry.example.yaml",
    ]

    second = _run(source, external, "demo")
    assert second.returncode == 0, second.stderr
    assert "OK: external backup verified" in second.stdout


def test_backup_removes_stale_excluded_files(workdir: Path) -> None:
    source = _source(workdir)
    external = workdir / "disk" / "My-AI-Projects"
    destination = external / "demo"
    destination.mkdir(parents=True)
    (destination / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (destination / "old.log").write_text("stale log\n", encoding="utf-8")
    (destination / "registry.yaml").write_text("version: 1\n", encoding="utf-8")
    (destination / "secrets.env").write_text("SECRET=not-real\n", encoding="utf-8")

    result = _run(source, external, "demo")

    assert result.returncode == 0, result.stderr
    assert "OK: external backup verified" in result.stdout
    assert not (destination / "old.log").exists()
    assert not (destination / "registry.yaml").exists()
    assert not (destination / "secrets.env").exists()


def test_backup_rejects_case_variants_of_forbidden_names(workdir: Path) -> None:
    """rsync globs are case-sensitive; the destination guard is not."""
    source = _source(workdir)
    (source / "SeCrEtS.Env").write_text("SECRET=not-real\n", encoding="utf-8")
    external = workdir / "disk" / "My-AI-Projects"
    destination = external / "demo"
    destination.mkdir(parents=True)

    result = _run(source, external, "demo")

    assert result.returncode == 2
    assert "forbidden file name" in result.stderr
    assert "SeCrEtS.Env" in result.stderr


def test_backup_creates_project_folder_but_never_the_root(workdir: Path) -> None:
    source = _source(workdir)
    external = workdir / "disk" / "My-AI-Projects"
    external.mkdir(parents=True)

    created = _run(source, external, "cryo-box")
    assert created.returncode == 0, created.stderr
    assert "OK: external backup verified" in created.stdout
    assert (external / "cryo-box" / "README.md").is_file()

    missing_disk = _run(source, workdir / "absent-disk", "cryo-box")
    assert missing_disk.returncode == 0
    assert "SKIP" in missing_disk.stdout
    assert not (workdir / "absent-disk").exists()


def test_backup_rejects_project_name_with_path(workdir: Path) -> None:
    source = _source(workdir)
    external = workdir / "disk" / "My-AI-Projects"
    external.mkdir(parents=True)

    result = _run(source, external, "nested/escape")

    assert result.returncode == 2
    assert "plain name" in result.stderr
    assert not (external / "nested").exists()


def test_backup_repeat_run_without_pyproject_uses_own_marker(workdir: Path) -> None:
    """Projects without pyproject.toml stay mirrorable on later runs."""
    source = _source(workdir)
    (source / "pyproject.toml").unlink()
    external = workdir / "disk" / "My-AI-Projects"
    external.mkdir(parents=True)

    first = _run(source, external, "example-app")
    assert first.returncode == 0, first.stderr
    marker = external / "example-app" / ".cryo-box-mirror"
    assert marker.is_file()
    assert not (external / "example-app" / "pyproject.toml").exists()

    (source / "README.md").write_text("updated\n", encoding="utf-8")
    second = _run(source, external, "example-app")
    assert second.returncode == 0, second.stderr
    assert (external / "example-app" / "README.md").read_text(encoding="utf-8") == "updated\n"


def test_backup_refuses_foreign_non_empty_folder(workdir: Path) -> None:
    source = _source(workdir)
    external = workdir / "disk" / "My-AI-Projects"
    foreign = external / "demo"
    foreign.mkdir(parents=True)
    (foreign / "keep.txt").write_text("keep\n", encoding="utf-8")

    result = _run(source, external, "demo")

    assert result.returncode == 2
    assert "does not look like a cryo-box copy" in result.stderr
    assert (foreign / "keep.txt").read_text(encoding="utf-8") == "keep\n"


def test_backup_rejects_external_root_outside_allowed_boundary(workdir: Path) -> None:
    source = _source(workdir)
    external = workdir / "disk" / "My-AI-Projects"
    external.mkdir(parents=True)

    result = _run(source, Path("/tmp/cryo-not-allowed"), "cryo-box")

    assert result.returncode == 2
    assert "external root override is not allowed" in result.stderr
