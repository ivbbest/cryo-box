"""Delivery of review recommendations.

Telegram is the default and only implemented channel. Missing credentials are a
delivery failure, never a silent success: ``full`` runs must not look delivered
when the owner received nothing.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TELEGRAM_LIMIT = 3800
DEDUP_WINDOW_MIN = 10
_MSK = ZoneInfo("Europe/Moscow")
_SENTINEL_LINE = re.compile(r"(?im)^\s*(?:ACTIONABLE|DATA_STATUS):.*$")


@dataclass(frozen=True)
class DeliveryResult:
    """Outcome of one channel attempt."""

    delivered: bool
    channel: str
    detail: str | None = None


def clean_body(text: str) -> str:
    """Strip sentinel lines, an outer code fence and surrounding whitespace."""
    lines = [line for line in text.splitlines() if not _SENTINEL_LINE.match(line)]
    body = "\n".join(lines).strip()
    if body.startswith("```") and body.endswith("```"):
        fenced = body.splitlines()
        if len(fenced) >= 2:
            body = "\n".join(fenced[1:-1]).strip()
    return body


def failure_text(title: str, category: str, now: datetime) -> str:
    """Build a secret-free failure notice for the owner."""
    moment = now.astimezone(_MSK).strftime("%Y-%m-%d %H:%M")
    return f"{title} — ревью не выполнено: {category}, {moment}"


def _open(request: urllib.request.Request, timeout: int) -> bool:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.getcode()
            return isinstance(status, int) and status == 200
    except OSError:
        return False


Opener = Callable[[urllib.request.Request, int], bool]


def send_telegram(
    title: str,
    text: str,
    *,
    token: str,
    chat_id: str,
    timeout: int = 30,
    opener: Opener | None = None,
) -> bool:
    """Send ``title`` and cleaned ``text``; returns False on any failure."""
    if not token or not chat_id:
        return False
    body = clean_body(text)
    message = f"{title}\n{body}" if title else body
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": message[:TELEGRAM_LIMIT]})
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload.encode("utf-8"),
        method="POST",
    )
    selected: Opener = opener if opener is not None else _open
    return selected(request, timeout)


def deliver_review(
    channel: str,
    title: str,
    text: str,
    *,
    environ: Mapping[str, str],
    opener: Opener | None = None,
) -> DeliveryResult:
    """Deliver one review text through the configured channel."""
    if channel != "telegram":
        return DeliveryResult(False, channel, "channel is not implemented")
    token = environ.get("TG_BOT_TOKEN", "")
    chat_id = environ.get("TG_CHAT_ID", "")
    if not token or not chat_id:
        return DeliveryResult(False, channel, "TG_BOT_TOKEN/TG_CHAT_ID are not set")
    delivered = send_telegram(
        title,
        text,
        token=token,
        chat_id=chat_id,
        opener=opener,
    )
    return DeliveryResult(delivered, channel, None if delivered else "telegram send failed")


def recent_duplicate(
    state_dir: Path,
    message_sha256: str,
    now: datetime,
    window_min: int = DEDUP_WINDOW_MIN,
) -> bool:
    """Whether another delivered ledger has the same message inside the window."""
    if not state_dir.is_dir():
        return False
    cutoff = now - timedelta(minutes=window_min)
    for path in state_dir.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("message_sha256") != message_sha256:
            continue
        if payload.get("delivered") is not True:
            continue
        finished = payload.get("finished_at")
        if not isinstance(finished, str):
            continue
        try:
            moment = datetime.fromisoformat(finished.replace("Z", "+00:00"))
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        if moment >= cutoff:
            return True
    return False
