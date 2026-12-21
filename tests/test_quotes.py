"""Tests for price snapshots and honest degradation (F2)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryo_box.quotes import (
    QuoteSnapshot,
    QuotesSourceError,
    fetch_snapshot,
)
from cryo_box.review import ReviewJob

NOW = datetime(2026, 12, 4, 11, 10, tzinfo=UTC)


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


class FakeFetcher:
    def __init__(self, payloads: dict[str, Mapping[str, Any]] | Exception) -> None:
        self.payloads = payloads

    def get(self, url: str) -> Mapping[str, Any]:
        if isinstance(self.payloads, Exception):
            raise self.payloads
        for secid, payload in self.payloads.items():
            if f"/securities/{secid}.json" in url:
                return payload
        raise QuotesSourceError(f"no fixture for {url}")


def _job(
    tmp_path: Path,
    tickers: list[str],
    source_priority: list[str] | None = None,
    max_age_min: int = 30,
) -> ReviewJob:
    return ReviewJob.model_validate(
        {
            "name": "example-project",
            "project_dir": str(tmp_path / "project"),
            "prompt_file": str(tmp_path / "prompt.md"),
            "context_command": "true",
            "agent": {
                "command": "run",
                "model": "provider/model-name",
                "timeout_min": 20,
                "opencode_bin": str(tmp_path / "opencode"),
            },
            "quotes": {
                "source_priority": source_priority or ["moex_iss"],
                "ticker_map": {ticker: {"board": "TQBR", "secid": ticker} for ticker in tickers},
                "timeout_sec": 5,
                "max_age_min": max_age_min,
            },
            "delivery": {"channel": "telegram", "title": "Example review"},
            "schedule": {
                "timezone": "Europe/Moscow",
                "catchup_window_h": 1,
                "slots": [{"at": "19:00"}],
            },
            "state_dir": str(tmp_path / "state"),
        }
    )


def _payload(
    secid: str = "SBER",
    last: float | None = 283.37,
    status: str = "T",
    trade_date: str = "2026-12-04",
    update_time: str = "13:52:43",
    currency: str = "SUR",
) -> dict[str, Any]:
    return {
        "marketdata": {
            "columns": [
                "SECID",
                "BOARDID",
                "LAST",
                "TRADINGSTATUS",
                "UPDATETIME",
                "SYSTIME",
            ],
            "data": [[secid, "TQBR", last, status, update_time, f"{trade_date} {update_time}"]],
        },
        "securities": {
            "columns": ["SECID", "BOARDID", "CURRENCYID"],
            "data": [[secid, "TQBR", currency]],
        },
    }


def test_fresh_quote_is_ok(tmp_path: Path) -> None:
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"]),
        clock=FixedClock(NOW),
        fetcher=FakeFetcher({"SBER": _payload()}),
    )

    assert isinstance(snapshot, QuoteSnapshot)
    assert snapshot.source == "moex_iss"
    assert snapshot.freshness == "ok"
    assert snapshot.trade_date == "2026-12-04"
    quote = snapshot.prices["SBER"]
    assert quote.status == "ok"
    assert quote.price == 283.37
    assert quote.currency == "RUB"
    assert quote.trade_date.isoformat() == "2026-12-04"


def test_last_null_is_no_data(tmp_path: Path) -> None:
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"]),
        clock=FixedClock(NOW),
        fetcher=FakeFetcher({"SBER": _payload(last=None)}),
    )

    assert snapshot.freshness == "no_data"
    assert snapshot.stale_reason == "no_price"
    assert snapshot.prices["SBER"].status == "no_data"


def test_closed_status_is_no_data(tmp_path: Path) -> None:
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"]),
        clock=FixedClock(NOW),
        fetcher=FakeFetcher({"SBER": _payload(status="N")}),
    )

    assert snapshot.prices["SBER"].status == "no_data"
    assert snapshot.prices["SBER"].reason == "closed"
    assert snapshot.trade_date is None


def test_stale_quote_is_no_data(tmp_path: Path) -> None:
    payload = _payload(update_time="13:00:00")
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"]),
        clock=FixedClock(NOW),
        fetcher=FakeFetcher({"SBER": payload}),
    )

    quote = snapshot.prices["SBER"]
    assert quote.status == "no_data"
    assert quote.reason == "stale"
    assert quote.price == 283.37
    assert snapshot.freshness == "no_data"
    assert snapshot.stale_reason == "stale"


def test_previous_trade_date_is_stale(tmp_path: Path) -> None:
    payload = _payload(trade_date="2026-12-03", update_time="23:59:00")
    clock = FixedClock(datetime(2026, 12, 4, 21, 10, tzinfo=UTC))

    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"]),
        clock=clock,
        fetcher=FakeFetcher({"SBER": payload}),
    )

    assert snapshot.prices["SBER"].status == "no_data"
    assert snapshot.prices["SBER"].reason == "stale"


def test_network_failure_degrades_to_no_data(tmp_path: Path) -> None:
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"]),
        clock=FixedClock(NOW),
        fetcher=FakeFetcher(QuotesSourceError("tls fail")),
    )

    quote = snapshot.prices["SBER"]
    assert quote.status == "no_data"
    assert quote.reason is not None
    assert quote.reason.startswith("source_error:")
    assert snapshot.freshness == "no_data"


def test_none_source_is_disabled(tmp_path: Path) -> None:
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"], source_priority=["none"]),
        clock=FixedClock(NOW),
        fetcher=FakeFetcher({}),
    )

    assert snapshot.source == "none"
    assert snapshot.prices["SBER"].reason == "source_disabled"


def test_fallback_keeps_first_reason(tmp_path: Path) -> None:
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"], source_priority=["moex_iss", "none"]),
        clock=FixedClock(NOW),
        fetcher=FakeFetcher({"SBER": _payload(status="N")}),
    )

    assert snapshot.source == "moex_iss"
    assert snapshot.prices["SBER"].reason == "closed"


def test_partial_snapshot(tmp_path: Path) -> None:
    fetcher = FakeFetcher(
        {
            "SBER": _payload("SBER"),
            "GAZP": _payload("GAZP", update_time="13:00:00"),
        }
    )
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER", "GAZP"]),
        clock=FixedClock(NOW),
        fetcher=fetcher,
    )

    assert snapshot.freshness == "partial"
    assert snapshot.stale_reason == "stale"
    assert snapshot.prices["SBER"].status == "ok"
    assert snapshot.prices["GAZP"].status == "no_data"


def test_snapshot_is_json_serializable(tmp_path: Path) -> None:
    snapshot = fetch_snapshot(
        _job(tmp_path, ["SBER"]),
        clock=FixedClock(NOW),
        fetcher=FakeFetcher({"SBER": _payload()}),
    )

    payload = json.loads(json.dumps(snapshot.to_dict()))

    assert payload["source"] == "moex_iss"
    assert payload["prices"]["SBER"]["price"] == 283.37
    assert payload["prices"]["SBER"]["trade_date"] == "2026-12-04"
