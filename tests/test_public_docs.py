"""Guards for public-facing documentation."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OVERVIEW = ROOT / "docs" / "overview.md"
PUBLIC_FILES = (
    ROOT / "README.md",
    ROOT / "README.ru.md",
    ROOT / "SECURITY.md",
    ROOT / "CONTRIBUTING.md",
    OVERVIEW,
    ROOT / "site" / "index.html",
    ROOT / ".github" / "CODEOWNERS",
    ROOT / ".github" / "pull_request_template.md",
    *sorted((ROOT / ".github" / "ISSUE_TEMPLATE").glob("*.yml")),
    *sorted((ROOT / ".github" / "ISSUE_TEMPLATE").glob("*.yaml")),
)

FORBIDDEN_MARKERS = (
    "/mnt/",
    "/home/",
    "secrets.env",
    "ARCHIVE_PASSPHRASE",
    "S3_RW_",
    "S3_RO_",
    "S3_ADMIN_",
    "MAIL_APP_PASSWORD",
    "TG_BOT_TOKEN",
    "ghp_",
    "github_pat_",
    "AKIA",
    "BEGIN OPENSSH",
    "webdav.cloud.mail.ru",
    "@mail.ru",
    "@reg.ru",
    "C:\\Users",
)


def test_public_documents_exist() -> None:
    missing = [str(path.relative_to(ROOT)) for path in PUBLIC_FILES if not path.is_file()]

    assert not missing, f"missing public files: {missing}"


def test_public_documents_have_no_internal_markers() -> None:
    for path in PUBLIC_FILES:
        text = path.read_text(encoding="utf-8")
        assert text.strip(), path
        for marker in FORBIDDEN_MARKERS:
            assert marker not in text, f"{path.relative_to(ROOT)} contains {marker!r}"


def test_public_overview_documents_architecture_and_roadmap() -> None:
    text = OVERVIEW.read_text(encoding="utf-8").lower()

    for section in ("архитектур", "дорожная карта", "технологи", "безопасност"):
        assert section in text


EN_DOCS_DIR = ROOT / "docs" / "en"
TRANSLATIONS = ("overview", "security", "operations")


def test_english_documents_exist_and_mark_their_source() -> None:
    """Every English doc is present, and a translation states which original
    is canonical — otherwise the two trees of text drift apart silently."""
    for name in (*TRANSLATIONS, "owner-guide"):
        path = EN_DOCS_DIR / f"{name}.md"
        assert path.is_file(), path
        assert path.read_text(encoding="utf-8").strip(), path

    for name in TRANSLATIONS:
        text = (EN_DOCS_DIR / f"{name}.md").read_text(encoding="utf-8")
        assert f"../{name}.md" in text, f"docs/en/{name}.md lost the link to its original"
        assert "canonical" in text, f"docs/en/{name}.md no longer names its canonical source"


def test_english_overview_carries_the_canonical_sections() -> None:
    text = (EN_DOCS_DIR / "overview.md").read_text(encoding="utf-8").lower()

    for section in ("architecture", "roadmap", "technolog", "security boundar"):
        assert section in text, f"the English overview no longer covers {section!r}"


def test_owner_guide_walks_from_zero_to_a_verified_snapshot() -> None:
    text = (EN_DOCS_DIR / "owner-guide.md").read_text(encoding="utf-8").lower()

    for step in ("prerequisites", "secrets", "registry", "first snapshot", "drill", "rotation"):
        assert step in text, f"the owner guide no longer covers {step!r}"
