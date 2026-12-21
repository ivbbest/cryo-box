#!/usr/bin/env python3
"""Optional Telegram notifier. Never prints tokens or message payloads."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path


def send(token: str, chat_id: str, text: str) -> bool:
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:3800]}).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status == 200
    except OSError:
        return False


def _has_red(payload: str) -> bool:
    """Whether a report deserves a notification.

    An unreadable or oddly shaped report counts as red: a notification channel
    that stays quiet because it could not parse the input is the worse failure.
    """
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return True
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return True
    return any(isinstance(item, dict) and item.get("status") == "red" for item in results)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", "--text-file", dest="file", default=None, type=Path)
    parser.add_argument("--title", default="cryo-box")
    parser.add_argument(
        "--only-red",
        action="store_true",
        help="stay quiet while every reported target is green",
    )
    args = parser.parse_args()
    token = os.environ.get("TG_BOT_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    if not token or not chat_id:
        print("notify: skipped (TG_BOT_TOKEN/TG_CHAT_ID are not set)")
        return 0
    payload = ""
    if args.file is not None:
        payload = args.file.read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        payload = sys.stdin.read()
    if args.only_red and not _has_red(payload):
        print("notify: skipped (no red result)")
        return 0
    text = f"{args.title}\n{payload[:3000]}"
    ok = send(token, chat_id, text)
    print("notify: sent" if ok else "notify: failed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
