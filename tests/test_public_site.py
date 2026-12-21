"""Guards for the GitHub Pages landing page.

The site is published from the generated export, so it gets the same treatment as
the rest of the public surface: no private markers, no third-party requests, and
every link is either an in-page anchor or a page of this repository. These tests
run in both trees, so they must not name the owner or any private project.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE_DIR = ROOT / "docs"
SITE = SITE_DIR / "index.html"
NOJEKYLL = SITE_DIR / ".nojekyll"
MAX_SITE_BYTES = 128_000

FORBIDDEN_MARKERS = (
    "/mnt/",
    "/home/",
    "secrets.env",
    "ARCHIVE_PASSPHRASE",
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

# A link is a click-through, never a download. Only this repository is allowed.
REPO_URL = re.compile(r"https://github\.com/[^/]+/cryo-box(?:\.git)?(/[^\s\"'#?]*)?")
REPO_LINK = re.compile(rf"^{REPO_URL.pattern}/?$")
ANY_URL = re.compile(r"https?://[^\s\"'<>)]+")
HREF = re.compile(r"<\s*(?P<tag>\w+)[^>]*?\bhref=[\"'](?P<href>[^\"']+)", re.IGNORECASE)
SVG_NAMESPACE = "http://www.w3.org/2000/svg"
RESOURCE_TAGS = ("img", "iframe", "video", "audio", "source", "embed", "object", "track")


def _html() -> str:
    return SITE.read_text(encoding="utf-8")


def _hrefs(text: str) -> list[tuple[str, str]]:
    return [(m.group("tag").lower(), m.group("href")) for m in HREF.finditer(text)]


def test_site_is_exactly_one_static_page() -> None:
    """One HTML file plus the Jekyll marker: no bundled libraries, no images."""
    assert SITE.is_file(), "docs/index.html is missing"
    assert NOJEKYLL.is_file(), "docs/.nojekyll is missing (GitHub Pages needs it)"
    static = sorted(
        path.name for path in SITE_DIR.iterdir() if path.suffix in {".html", ".css", ".js"}
    )
    assert static == ["index.html"], f"unexpected static files in docs/: {static}"
    assert SITE.stat().st_size < MAX_SITE_BYTES, "the page should stay a single readable file"


def test_site_has_no_private_markers() -> None:
    text = _html()
    assert text.strip()

    for marker in FORBIDDEN_MARKERS:
        assert marker not in text, f"docs/index.html contains {marker!r}"


def test_site_loads_nothing_from_third_parties() -> None:
    """No images, frames, stylesheets, fonts, scripts or CSS urls."""
    text = _html()

    for tag in RESOURCE_TAGS:
        assert not re.search(rf"<\s*{tag}\b", text, re.IGNORECASE), f"site uses a <{tag}> element"
    assert "@import" not in text
    assert not re.search(r"\bsrc=", text, re.IGNORECASE), "site loads a resource through src="
    assert not re.search(r"url\(\s*[\"']?[^\s)\"']*[\"']?\)", text, re.IGNORECASE), "CSS uses url()"
    assert not re.search(r"<\s*link[^>]*rel=[\"']stylesheet", text, re.IGNORECASE)


def test_site_links_stay_on_this_repository() -> None:
    text = _html()
    assert list(REPO_URL.finditer(text)), "the page should link to its own repository"

    for tag, href in _hrefs(text):
        if href.startswith("data:") or href.startswith("#"):
            continue
        if not href.startswith("http"):
            raise AssertionError(f"relative link {href!r} escapes the Pages root")
        assert tag == "a", f"{href!r} is loaded by a <{tag}> element"
        assert REPO_LINK.match(href), f"link leaves the repository: {href!r}"

    for match in ANY_URL.finditer(text):
        url = match.group(0)
        assert url == SVG_NAMESPACE or REPO_LINK.match(url), f"unexpected URL literal: {url!r}"


def test_site_links_to_files_that_are_published() -> None:
    """A blob link must point at a path that exists in this tree."""
    for tag, href in _hrefs(_html()):
        match = re.match(r"https://github\.com/[^/]+/cryo-box/blob/main/(?P<path>.+)$", href)
        if match is None:
            continue
        assert tag == "a"
        assert (ROOT / match.group("path")).is_file(), f"dead blob link: {href}"


def test_site_anchors_resolve() -> None:
    text = _html()
    declared = set(re.findall(r"id=[\"'](?P<id>[^\"']+)[\"']", text))

    for _, href in _hrefs(text):
        if href.startswith("#"):
            assert href[1:] in declared, f"anchor {href} has no target"


def test_site_and_readme_quote_the_same_test_count() -> None:
    """Two public files state the suite size; a drifted claim is a stale claim."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    text = _html()
    quoted = {
        "README.md": re.findall(r"covered by (\d+) tests", readme),
        "badge": re.findall(r"<b>tests</b> (\d+) passed", text),
        "stat": re.findall(r"<b>(\d+)</b><span>tests", text),
    }

    for name, numbers in quoted.items():
        assert len(numbers) == 1, f"{name}: expected one test count, got {numbers}"
    assert len({numbers[0] for numbers in quoted.values()}) == 1, f"counts drifted apart: {quoted}"


def test_site_states_the_promises_it_keeps() -> None:
    """The copy makes verifiable claims; keep them so the guard stays meaningful."""
    text = _html().lower()

    for claim in ("aes-256", "sha256", "dry-run", "trash", "quarantine", "two independent clouds"):
        assert claim in text, f"the page no longer explains {claim!r}"
