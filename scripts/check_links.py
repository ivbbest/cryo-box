#!/usr/bin/env python3
"""Check relative links in committed Markdown files."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
SKIP = ("http://", "https://", "mailto:", "#")


def main() -> int:
    errors: list[str] = []
    for path in sorted(
        [
            ROOT / "README.md",
            ROOT / "README.ru.md",
            *ROOT.glob("docs/*.md"),
            *ROOT.glob("docs/en/*.md"),
            *ROOT.glob("tasks/*.md"),
        ]
    ):
        text = path.read_text(encoding="utf-8")
        for match in LINK.finditer(text):
            target = match.group(1).split("#", 1)[0].strip()
            if not target or target.startswith(SKIP):
                continue
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1]
            destination = (path.parent / target).resolve()
            if not destination.exists():
                errors.append(f"{path.relative_to(ROOT)}: broken link: {target}")
    if errors:
        for error in errors:
            print(f"links: {error}", file=sys.stderr)
        return 1
    print("links: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
