"""Price snapshots for scheduled reviews with honest degradation.

Only the standard library is used: MOEX ISS over ``urllib``, no tokens. A
missing, stale or closed quote becomes ``no_data`` with a reason; the caller
must never invent a price. T-Invest and Investmint adapters are deferred until
the owner validates them from this WSL (see ``tasks/broker-review.md`` §5).
"""

from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from datetime import time as dt_time
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from cryo_box.clock import Clock, iso_utc, utc_now
from cryo_box.review import ReviewJob, TickerRef

MOEX_TZ = ZoneInfo("Europe/Moscow")
_TRADING_STATUSES = frozenset({"T", "C"})
_USER_AGENT = "cryo-box-review/0.1"
_ATTEMPTS = 3

QuoteStatus = Literal["ok", "no_data", "error"]
SnapshotFreshness = Literal["ok", "partial", "no_data"]


class QuotesError(Exception):
    """Base class for quote errors."""


class QuotesSourceError(QuotesError):
    """A price source is unreachable or returned an unusable payload."""


class JsonFetcher(Protocol):
    """Minimal HTTP JSON client so tests never touch the network."""

    def get(self, url: str) -> Mapping[str, Any]:
        """Return decoded JSON or raise :class:`QuotesSourceError`."""


class HttpJsonFetcher:
    """``urllib`` JSON client with retries, TLS options and a User-Agent."""

    def __init__(
        self,
        timeout_sec: int,
        ca_bundle: str | None = None,
        allow_insecure: bool = False,
        attempts: int = _ATTEMPTS,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.ca_bundle = ca_bundle
        self.allow_insecure = allow_insecure
        self.attempts = attempts

    def _context(self) -> ssl.SSLContext:
        if self.allow_insecure:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            return context
        return ssl.create_default_context(cafile=self.ca_bundle)

    def get(self, url: str) -> Mapping[str, Any]:
        request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        last_error = "unknown error"
        for attempt in range(1, self.attempts + 1):
            try:
                context = self._context()
                with urllib.request.urlopen(
                    request, timeout=self.timeout_sec, context=context
                ) as response:
                    payload: Any = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code}"
            except (OSError, ValueError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if not isinstance(payload, Mapping):
                    raise QuotesSourceError("unexpected JSON payload: not an object")
                return payload
            if attempt < self.attempts:
                time.sleep(0.5 * attempt)
        raise QuotesSourceError(f"request failed: {last_error}")


@dataclass(frozen=True)
class PriceQuote:
    """One ticker result. ``price`` may be present even when ``status`` is not ok."""

    ticker: str
    status: QuoteStatus
    price: float | None = None
    currency: str | None = None
    time: str | None = None
    trade_date: date | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        trade_date = self.trade_date.isoformat() if self.trade_date is not None else None
        return {
            "ticker": self.ticker,
            "status": self.status,
            "price": self.price,
            "currency": self.currency,
            "time": self.time,
            "trade_date": trade_date,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class QuoteSnapshot:
    """Aggregate result passed to the prompt and written to the ledger."""

    source: str
    fetched_at: str
    trade_date: str | None
    freshness: SnapshotFreshness
    stale_reason: str | None
    prices: dict[str, PriceQuote]

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "fetched_at": self.fetched_at,
            "trade_date": self.trade_date,
            "freshness": self.freshness,
            "stale_reason": self.stale_reason,
            "prices": {ticker: quote.to_dict() for ticker, quote in self.prices.items()},
        }


def _first_row(payload: Mapping[str, Any], block: str) -> dict[str, Any]:
    table = payload.get(block)
    if not isinstance(table, Mapping):
        return {}
    columns = table.get("columns")
    rows = table.get("data")
    if not isinstance(columns, list) or not isinstance(rows, list) or not rows:
        return {}
    row = rows[0]
    if not isinstance(row, list):
        return {}
    return {str(column): value for column, value in zip(columns, row, strict=False)}


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _currency(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return {"SUR": "RUB"}.get(value.upper(), value)


def _parse_systime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return moment.replace(tzinfo=MOEX_TZ)


def _parse_clock(value: Any) -> dt_time | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%H:%M:%S").time()
    except ValueError:
        return None


def _moex_url(ref: TickerRef) -> str:
    board = urllib.parse.quote(ref.board, safe="")
    secid = urllib.parse.quote(ref.secid, safe="")
    return (
        f"https://iss.moex.com/iss/engines/stock/markets/shares/boards/{board}"
        f"/securities/{secid}.json?iss.meta=off&iss.only=marketdata,securities"
    )


def _moex_quote(
    ticker: str,
    payload: Mapping[str, Any],
    now: datetime,
    max_age_min: int,
) -> PriceQuote:
    market = _first_row(payload, "marketdata")
    securities = _first_row(payload, "securities")
    price = _to_float(market.get("LAST"))
    currency = _currency(securities.get("CURRENCYID"))
    if price is None:
        return PriceQuote(ticker, "no_data", currency=currency, reason="no_price")

    systime = _parse_systime(market.get("SYSTIME"))
    clock = _parse_clock(market.get("UPDATETIME"))
    if systime is None or clock is None:
        return PriceQuote(ticker, "no_data", price=price, currency=currency, reason="no_time")

    price_time = datetime.combine(systime.date(), clock, tzinfo=MOEX_TZ)
    if market.get("TRADINGSTATUS") not in _TRADING_STATUSES:
        return PriceQuote(
            ticker,
            "no_data",
            price=price,
            currency=currency,
            reason="closed",
        )

    age_min = (now - price_time).total_seconds() / 60.0
    if age_min < -1:
        reason = "clock_skew"
    elif age_min > max_age_min or price_time.date() != now.astimezone(MOEX_TZ).date():
        reason = "stale"
    else:
        reason = None

    status: QuoteStatus = "ok" if reason is None else "no_data"
    return PriceQuote(
        ticker,
        status,
        price=price,
        currency=currency,
        time=price_time.isoformat(),
        trade_date=price_time.date(),
        reason=reason,
    )


def _fetch_moex(
    tickers: list[str],
    ticker_map: Mapping[str, TickerRef],
    now: datetime,
    max_age_min: int,
    fetcher: JsonFetcher,
) -> dict[str, PriceQuote]:
    results: dict[str, PriceQuote] = {}
    for ticker in tickers:
        ref = ticker_map.get(ticker)
        if ref is None:
            results[ticker] = PriceQuote(ticker, "no_data", reason="no_mapping")
            continue
        try:
            payload = fetcher.get(_moex_url(ref))
        except QuotesSourceError as exc:
            results[ticker] = PriceQuote(ticker, "no_data", reason=f"source_error: {exc}")
            continue
        results[ticker] = _moex_quote(ticker, payload, now, max_age_min)
    return results


def _fetch_none(tickers: list[str]) -> dict[str, PriceQuote]:
    return {ticker: PriceQuote(ticker, "no_data", reason="source_disabled") for ticker in tickers}


def _fetch_source(
    source: str,
    tickers: list[str],
    job: ReviewJob,
    now: datetime,
    fetcher: JsonFetcher,
) -> dict[str, PriceQuote]:
    if source == "moex_iss":
        return _fetch_moex(tickers, job.quotes.ticker_map, now, job.quotes.max_age_min, fetcher)
    if source == "none":
        return _fetch_none(tickers)
    raise QuotesSourceError(f"provider '{source}' is not available yet")


def _summarize(
    source: str,
    now: datetime,
    quotes: dict[str, PriceQuote],
) -> QuoteSnapshot:
    values = list(quotes.values())
    freshness: SnapshotFreshness
    stale_reason: str | None
    if not values:
        freshness = "no_data"
        stale_reason = "no tickers"
    else:
        ok_count = sum(1 for quote in values if quote.status == "ok")
        if ok_count == len(values):
            freshness = "ok"
            stale_reason = None
        elif ok_count:
            freshness = "partial"
            stale_reason = next(
                (quote.reason for quote in values if quote.status != "ok" and quote.reason),
                None,
            )
        else:
            freshness = "no_data"
            stale_reason = next(
                (quote.reason for quote in values if quote.reason),
                None,
            )

    dates = [quote.trade_date for quote in values if quote.trade_date is not None]
    trade_date = max(dates).isoformat() if dates else None
    return QuoteSnapshot(
        source=source,
        fetched_at=iso_utc(now),
        trade_date=trade_date,
        freshness=freshness,
        stale_reason=stale_reason,
        prices=quotes,
    )


def fetch_snapshot(
    job: ReviewJob,
    clock: Clock | None = None,
    fetcher: JsonFetcher | None = None,
) -> QuoteSnapshot:
    """Fetch every configured ticker, falling back through ``source_priority``.

    Never raises for network or provider errors: unresolved tickers become
    ``no_data`` so the caller can report "N/A" instead of guessing.
    """
    now = utc_now(clock)
    tickers = list(job.quotes.ticker_map)
    client = fetcher or HttpJsonFetcher(
        job.quotes.timeout_sec,
        job.quotes.ca_bundle,
        job.quotes.allow_insecure,
    )
    results: dict[str, PriceQuote] = {}
    pending = list(tickers)
    source_used = job.quotes.source_priority[0]
    for source in job.quotes.source_priority:
        if not pending:
            break
        try:
            fetched = _fetch_source(source, pending, job, now, client)
        except QuotesSourceError as exc:
            fetched = {
                ticker: PriceQuote(ticker, "no_data", reason=f"source_error: {exc}")
                for ticker in pending
            }
        produced_ok = False
        for ticker in pending:
            candidate = fetched.get(ticker) or PriceQuote(ticker, "no_data", reason="no_result")
            current = results.get(ticker)
            if candidate.status == "ok":
                results[ticker] = candidate
                produced_ok = True
            elif current is None:
                results[ticker] = candidate
        if produced_ok:
            source_used = source
        pending = [
            ticker
            for ticker in pending
            if results.get(ticker, PriceQuote(ticker, "no_data")).status != "ok"
        ]

    for ticker in tickers:
        results.setdefault(ticker, PriceQuote(ticker, "no_data", reason="no_result"))
    return _summarize(source_used, now, results)
