"""Supply-chain guards for the GitHub workflows.

Workflows are the one place where code runs on a machine we do not control, so
they must not trust mutable tags: actions are pinned by commit SHA, container
images by digest, and every downloaded archive is verified against a checksum.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

# `[\w./-]+` after the owner: some actions live in a subdirectory of their
# repository (github/codeql-action/init), and a deeper path is still required to
# carry a full commit SHA and a version comment.
PINNED_ACTION = re.compile(r"uses:\s*[\w.-]+/[\w./-]+@[0-9a-f]{40}\s+#\s*v\S+")
ARCHIVE_DOWNLOAD = re.compile(r"curl\b[^\n]*https://\S+\.(?:tar\.gz|tgz|zip)")


def _texts() -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in WORKFLOWS}


# The five scheduled jobs that only read from the targets.
READ_ONLY_WORKFLOWS = ("watch.yml", "drill.yml", "status.yml", "report.yml", "divergence.yml")


def test_actions_are_pinned_by_sha_with_version_comment() -> None:
    for name, text in _texts().items():
        for number, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped.startswith("uses:"):
                continue
            assert PINNED_ACTION.search(stripped), f"{name}:{number}: {stripped}"
            assert " @" not in stripped, f"{name}:{number}: unversioned action {stripped}"


def test_downloaded_archives_are_verified() -> None:
    for name, text in _texts().items():
        downloads = [line for line in text.splitlines() if ARCHIVE_DOWNLOAD.search(line)]
        if downloads:
            assert "sha256sum -c" in text, f"{name}: downloads without checksum"


def test_container_images_are_pinned_by_digest() -> None:
    for name, text in _texts().items():
        if "docker run" not in text:
            continue
        assert "@sha256:" in text, f"{name}: container image is not pinned by digest"
        assert ":latest" not in text, f"{name}: mutable :latest tag"


def test_every_workflow_declares_permissions() -> None:
    for name, text in _texts().items():
        assert "\npermissions:" in text, f"{name}: missing top-level permissions"


def test_read_only_workflows_prefer_read_only_credentials() -> None:
    """Scheduled reads (watch/status/report/drill/divergence) must not carry the
    write pair when a read-only pair exists; the fallback is transitional.

    These workflows are private-only: the public export ships none of them, so
    the guard runs on whatever of the five is present in the tree.
    """
    texts = _texts()
    present = [name for name in READ_ONLY_WORKFLOWS if name in texts]
    if (ROOT / "AGENTS.md").is_file():
        assert len(present) == len(READ_ONLY_WORKFLOWS), present

    for name in present:
        text = texts[name]
        assert "secrets.S3_RO_KEY || secrets.S3_RW_KEY" in text, name
        assert "secrets.S3_RO_SECRET || secrets.S3_RW_SECRET" in text, name
        assert "secrets.MAIL_APP_PASSWORD_RO || secrets.MAIL_APP_PASSWORD" in text, name
        assert "S3_RW_KEY: ${{ secrets.S3_RW_KEY }}" not in text, name
        assert "MAIL_APP_PASSWORD: ${{ secrets.MAIL_APP_PASSWORD }}" not in text, name
        assert "S3_ADMIN" not in text, f"{name}: a read job must not see admin credentials"


def test_artifacts_have_retention() -> None:
    for name, text in _texts().items():
        if "upload-artifact" not in text:
            continue
        assert "retention-days:" in text, f"{name}: artifact without retention-days"


# `scripts/x.sh` run as a command, not `bash scripts/x.sh`.
DIRECT_CALL = re.compile(r"(?<!bash )(?<!sh )\b(scripts/[A-Za-z0-9_.-]+\.sh)\b")


def test_scripts_called_directly_are_executable() -> None:
    """A step or a README line that runs `scripts/x.sh` needs the exec bit in the
    git index. On a 9p working tree every file looks executable, so only the
    index tells the truth; a 644 mode turns the first real run into
    `Permission denied`."""
    listing = subprocess.run(
        ["git", "ls-files", "-s", "scripts"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if listing.returncode != 0:
        pytest.skip("no git index in this tree")
    modes = {
        line.split("\t", 1)[1]: line.split("\t", 1)[0].split()[0]
        for line in listing.stdout.splitlines()
    }

    called: set[str] = set()
    sources = list(_texts().values())
    for name in ("README.md", "README.ru.md", "lab/README.md", "docs/operations.md"):
        path = ROOT / name
        if path.is_file():
            sources.append(path.read_text(encoding="utf-8"))
    for text in sources:
        called.update(match.group(1) for match in DIRECT_CALL.finditer(text))

    published = {rel for rel in called if rel in modes}
    assert published, "no script is called directly: the guard lost its subject"
    for rel in sorted(published):
        assert modes[rel] == "100755", f"{rel}: index mode {modes[rel]} but called directly"
