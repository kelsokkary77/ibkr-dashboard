"""Delayed quotes for the securities actually held, and the checks that stop
the obvious mistakes.

The dashboard's settled numbers come from Flex statements, prepared after the
fact, so between syncs the page stands still. This module is the other half:
it asks Yahoo Finance for the last trade of each holding, which arrives about
fifteen minutes late -- precisely the tolerance the owner asked for -- and
leaves the official record alone.

Two hazards come with that. The first is the ticker: IBKR calls a London-listed
ETF ``SMH`` and reports its currency as USD, but ``SMH`` on Yahoo is a
*different fund* trading in New York at five times the price. So a venue that
maps to a Yahoo suffix is never allowed to fall back to the bare ticker here,
even though the daily-price path does allow it. The second is a stale or
nonsense price: a quote that disagrees with the position's currency, or that
lands far outside the last synced mark, is not used at all -- the holding keeps
its synced value and the reason travels to the page instead of a wrong number.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from .models import Position
from .providers.prices import EXCHANGE_SUFFIX, candidate_tickers

# Yahoo's public chart endpoint -- the same one the benchmark overlay and the
# per-holding price history already use. No key, no signup, ~15 min delay.
LIVE_QUOTE_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

# Venues whose listings are quoted in the US without an exchange suffix.
US_VENUES: set[str] = {
    "NASDAQ",
    "NYSE",
    "AMEX",
    "ARCA",
    "BATS",
    "PINK",
    "OTC",
    "SMART",
}

# A quote may disagree with the last synced mark by this much before it is
# treated as the wrong instrument rather than a price move. 40% is wide enough
# for a genuine gap on a volatile small cap and narrow enough to catch a
# five-fold ticker mix-up.
PLAUSIBLE_BAND = 0.40

# Beyond this age a quote is reported as delayed-but-not-current; the page says
# "market closed" rather than pretending the number is live.
MAX_QUOTE_AGE_MINUTES = 45


class QuoteError(Exception):
    """No usable quote for one position; the caller keeps the synced value."""


@dataclass
class Quote:
    symbol: str
    ticker: str
    price: float
    currency: str
    quote_time: str
    stale: bool


def quote_candidates(position: Position) -> list[str]:
    """Yahoo tickers worth trying for one position, best guess first.

    A venue with a known Yahoo suffix forbids the bare ticker: that fallback is
    exactly how a London ETF would be valued from its US namesake.
    """
    venue = str(position.exchange or "").strip().upper()
    every = candidate_tickers(
        position.symbol, position.exchange or "", position.currency or "USD"
    )
    suffix = EXCHANGE_SUFFIX.get(venue)
    if suffix:
        return [ticker for ticker in every if ticker.endswith(suffix)]
    return every


def _quote_meta(payload: dict) -> dict:
    try:
        meta = payload["chart"]["result"][0]["meta"]
    except (KeyError, IndexError, TypeError) as exc:
        raise QuoteError("quote payload has no price") from exc
    if not isinstance(meta, dict):
        raise QuoteError("quote payload has no price")
    return meta


def parse_quote(symbol: str, payload: dict) -> Quote:
    """Turn one Yahoo chart payload into a :class:`Quote`.

    Pence are normalised to pounds here, so every downstream total is in whole
    currency units and the FX lookup only ever sees an ISO code.
    """
    meta = _quote_meta(payload)
    raw_currency = str(meta.get("currency") or "").strip()
    price = meta.get("regularMarketPrice")
    if price is None:
        closes = (
            payload["chart"]["result"][0]
            .get("indicators", {})
            .get("quote", [{}])[0]
            .get("close", [])
        )
        price = next((value for value in reversed(closes) if value), None)
    try:
        price = float(price)
    except (TypeError, ValueError) as exc:
        raise QuoteError(f"{symbol}: quote has no price") from exc
    if price <= 0:
        raise QuoteError(f"{symbol}: quote price must be positive")

    # Yahoo spells pence "GBp" and occasionally "GBX"; both are 1/100 pound.
    currency = raw_currency.upper()
    if raw_currency == "GBp" or currency == "GBX":
        price = price / 100.0
        currency = "GBP"
    if not currency:
        raise QuoteError(f"{symbol}: quote has no currency")

    stamp = meta.get("regularMarketTime")
    moment = (
        datetime.fromtimestamp(float(stamp), tz=timezone.utc)
        if stamp
        else datetime.now(tz=timezone.utc)
    )
    age_minutes = (datetime.now(tz=timezone.utc) - moment).total_seconds() / 60.0
    return Quote(
        symbol=symbol,
        ticker=str(meta.get("symbol") or symbol),
        price=price,
        currency=currency,
        quote_time=moment.isoformat(timespec="seconds"),
        stale=age_minutes > MAX_QUOTE_AGE_MINUTES,
    )


def check_quote(position: Position, quote: Quote) -> str:
    """``""`` when the quote may be used, otherwise the reason it may not."""
    wanted = str(position.currency or "").strip().upper()
    if wanted and wanted != quote.currency:
        return (
            f"quote currency {quote.currency} does not match "
            f"position currency {wanted}"
        )
    mark = float(position.mark_price or 0.0)
    if mark > 0:
        gap = abs(quote.price - mark) / mark
        if gap > PLAUSIBLE_BAND:
            return (
                f"quote {quote.price:.2f} is {gap * 100:.0f}% off the last "
                f"synced price {mark:.2f}"
            )
    return ""


def fetch_quote(
    position: Position, get_json: Callable[[str], dict]
) -> Quote:
    """The first candidate ticker whose quote survives :func:`check_quote`."""
    reasons: list[str] = []
    for ticker in quote_candidates(position):
        try:
            payload = get_json(LIVE_QUOTE_URL.format(symbol=ticker))
        except Exception as exc:  # network, HTTP, JSON -- all mean "no quote"
            reasons.append(f"{ticker}: {exc}")
            continue
        try:
            quote = parse_quote(position.symbol, payload)
        except QuoteError as exc:
            reasons.append(str(exc))
            continue
        quote.ticker = ticker
        reason = check_quote(position, quote)
        if not reason:
            return quote
        reasons.append(f"{ticker}: {reason}")
    raise QuoteError(reasons[-1] if reasons else "no candidate ticker")
