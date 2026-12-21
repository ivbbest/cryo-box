#!/usr/bin/env python3
"""Print a price snapshot for one review job (debug/manual runs only)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from cryo_box.quotes import fetch_snapshot
from cryo_box.review import ReviewConfigError, load_review_job


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="Review job YAML.")
    args = parser.parse_args()

    try:
        job = load_review_job(args.config)
    except ReviewConfigError as exc:
        print(f"market_prices: {exc}", file=sys.stderr)
        return 3

    snapshot = fetch_snapshot(job)
    print(json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
