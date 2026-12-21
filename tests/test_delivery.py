"""Tests for Telegram delivery, body cleanup and de-duplication (F4)."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryo_box.delivery import (
    clean_body,
    deliver_review,
    failure_text,
    recent_duplicate,
    send_telegram,
)

NOW = datetime(2026, 12, 4, 16, 0, tzinfo=UTC)
TEXT = """Экраны
SBER 283.37

Итог
Действий нет.
ACTIONABLE: no
DATA_STATUS: ok
"""


def test_clean_body_removes_sentinels_and_fence() -> None:
    fenced = "```\n" + TEXT + "```\n"

    body = clean_body(fenced)

    assert "ACTIONABLE" not in body
    assert "DATA_STATUS" not in body
    assert body.startswith("Экраны")
    assert "SBER 283.37" in body


def test_failure_text_has_no_secrets() -> None:
    text = failure_text("Example review", "timeout", NOW)

    assert "Example review" in text
    assert "timeout" in text
    assert "2026-12-04 19:00" in text
    assert "token" not in text.lower()


def test_send_telegram_posts_clean_message() -> None:
    captured: list[urllib.request.Request] = []

    def opener(request: urllib.request.Request, timeout: int) -> bool:
        captured.append(request)
        return True

    ok = send_telegram(
        "Example review",
        TEXT,
        token="secret-token",
        chat_id="42",
        opener=opener,
    )

    assert ok is True
    assert len(captured) == 1
    body = urllib.parse.parse_qs((captured[0].data or b"").decode("utf-8"))
    assert body["chat_id"] == ["42"]
    assert "Example review" in body["text"][0]
    assert "SBER 283.37" in body["text"][0]
    assert "ACTIONABLE" not in body["text"][0]


def test_send_telegram_without_credentials_is_false() -> None:
    assert send_telegram("title", TEXT, token="", chat_id="42") is False
    assert send_telegram("title", TEXT, token="secret", chat_id="") is False


def test_deliver_review_requires_telegram_env() -> None:
    result = deliver_review("telegram", "title", TEXT, environ={})

    assert result.delivered is False
    assert result.channel == "telegram"
    assert result.detail is not None


def test_deliver_review_rejects_unknown_channel() -> None:
    result = deliver_review("smtp", "title", TEXT, environ={})

    assert result.delivered is False
    assert "not implemented" in (result.detail or "")


def test_deliver_review_sends_with_env() -> None:
    def opener(request: urllib.request.Request, timeout: int) -> bool:
        return True

    result = deliver_review(
        "telegram",
        "title",
        TEXT,
        environ={"TG_BOT_TOKEN": "secret", "TG_CHAT_ID": "42"},
        opener=opener,
    )

    assert result.delivered is True


def _ledger(state_dir: Path, name: str, **fields: object) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / name).write_text(json.dumps(fields), encoding="utf-8")


def test_recent_duplicate_within_window(tmp_path: Path) -> None:
    _ledger(
        tmp_path,
        "20261204T1900.json",
        message_sha256="abc",
        delivered=True,
        finished_at=NOW.isoformat(),
    )

    assert recent_duplicate(tmp_path, "abc", NOW + timedelta(minutes=5)) is True


def test_recent_duplicate_outside_window(tmp_path: Path) -> None:
    _ledger(
        tmp_path,
        "20261204T1900.json",
        message_sha256="abc",
        delivered=True,
        finished_at=NOW.isoformat(),
    )

    assert recent_duplicate(tmp_path, "abc", NOW + timedelta(minutes=11)) is False


def test_recent_duplicate_ignores_undelivered(tmp_path: Path) -> None:
    _ledger(
        tmp_path,
        "20261204T1900.json",
        message_sha256="abc",
        delivered=False,
        finished_at=NOW.isoformat(),
    )

    assert recent_duplicate(tmp_path, "abc", NOW) is False
