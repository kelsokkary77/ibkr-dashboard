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
from .providers.prices import EXCHANGE_SUFFIX, YAHOO_CHART_URL, candidate_tickers

# Yahoo's public chart endpoint -- the same one the benchmark overlay and the
# per-holding price history already use. No key, no signup, ~15 min delay.
LIVE_QUOTE_URL = YAHOO_CHART_URL
# A currency pair is quoted by the same endpoint under the "=X" suffix.
FX_QUOTE_URL = LIVE_QUOTE_URL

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
# A quote older than this is not a live price any more: after the close the
# feed simply stops, so an all-quiet book reads "closed", not "delayed".
MARKET_QUIET_MINUTES = 20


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
    exactly how a London ETF would be valued from its US namesake. A venue we
    do not know gets no candidate at all -- guessing the bare ticker is how a
    foreign line quietly picks up an American namesake whose price happens to
    sit inside the plausible band.
    """
    venue = str(position.exchange or "").strip().upper()
    suffix = EXCHANGE_SUFFIX.get(venue)
    if suffix:
        return [
            ticker
            for ticker in candidate_tickers(
                position.symbol, position.exchange or "", position.currency or "USD"
            )
            if ticker.endswith(suffix)
        ]
    if venue in US_VENUES:
        return [position.symbol.upper()]
    return []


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


@dataclass
class LiveValuation:
    """The book marked at delayed prices, anchored to the Flex statement."""

    nav: float
    securities: float
    cash: float
    positions: list[dict]
    missing: list[dict]
    market: str
    change_since_last_close: float


def market_state(quotes: dict[str, Quote], now: datetime) -> str:
    """``"open"``, ``"closed"`` or ``"failed"`` -- what the chip should say.

    Closed is a state of the world, not an error: on a weekend every quote is
    from Friday's session and the page should say so calmly. The same is true
    of the hours after tonight's close, when the quotes still carry today's
    date but stopped moving -- an all-quiet feed is closed, not live.
    """
    if not quotes:
        return "failed"
    today = now.astimezone(timezone.utc).date()
    stamps = []
    for quote in quotes.values():
        try:
            stamps.append(
                datetime.fromisoformat(quote.quote_time).astimezone(timezone.utc)
            )
        except (TypeError, ValueError):
            continue
    if not stamps:
        return "failed"
    if all(stamp.date() < today for stamp in stamps):
        return "closed"
    quiet_minutes = (now - max(stamps)).total_seconds() / 60.0
    return "closed" if quiet_minutes > MARKET_QUIET_MINUTES else "open"


def _fx_rate(currency: str, base: str, fx: dict[str, float]) -> float | None:
    if currency == base:
        return 1.0
    rate = fx.get(currency)
    return float(rate) if rate else None


def revalue(
    snapshot: PortfolioSnapshot,
    quotes: dict[str, Quote],
    fx: dict[str, float],
    last_close: NavPoint | None,
    now: datetime,
    base: str | None = None,
) -> LiveValuation:
    """Mark the synced book at live prices without inventing or losing money.

    Flex's net liquidation value is not exactly securities + cash (a small
    residual, 0.06% on the owner's account, comes from IBKR's own rounding), so
    the live NAV keeps that residual instead of restarting the total from the
    parts -- otherwise the hero would step down the first time live data lands.
    """
    base = str(base or snapshot.summary.base_currency or "USD").strip().upper()
    synced_secs = sum(float(p.market_value or 0.0) for p in snapshot.positions)
    synced_cash = sum(float(c.amount_base or 0.0) for c in snapshot.cash)
    residual = float(snapshot.summary.net_liquidation or 0.0) - synced_secs - synced_cash

    priced: list[dict] = []
    missing: list[dict] = []
    securities = 0.0
    for position in snapshot.positions:
        quote = quotes.get(position.symbol)
        reason = ""
        rate = None
        if quote is None:
            reason = "no quote"
        else:
            rate = _fx_rate(quote.currency, base, fx)
            if rate is None:
                reason = f"no {quote.currency}/{base} rate"
        if reason:
            securities += float(position.market_value or 0.0)
            priced.append({
                "symbol": position.symbol,
                "market_value": round(float(position.market_value or 0.0), 2),
                "price": round(float(position.mark_price or 0.0), 4),
                "stale": True,
            })
            missing.append({"symbol": position.symbol, "reason": reason})
            continue
        value = (
            float(position.quantity or 0.0)
            * float(position.multiplier or 1.0)
            * quote.price
            * rate
        )
        securities += value
        priced.append({
            "symbol": position.symbol,
            "market_value": round(value, 2),
            "price": round(quote.price, 4),
            "stale": bool(quote.stale),
        })

    nav = residual + securities + synced_cash
    change = nav - float(last_close.nav) if last_close is not None else 0.0
    return LiveValuation(
        nav=round(nav, 2),
        securities=round(securities, 2),
        cash=round(synced_cash, 2),
        positions=priced,
        missing=missing,
        market=market_state(
            {s: q for s, q in quotes.items() if s in {p.symbol for p in snapshot.positions}},
            now,
        ),
        change_since_last_close=round(change, 2),
    )


def fetch_fx(
    currencies: set[str], base: str, get_json: Callable[[str], dict]
) -> dict[str, float]:
    """One FX rate per non-base currency, e.g. ``{"EUR": 1.08}``.

    A pair that fails is simply absent: the revaluation then keeps those
    holdings at their synced value instead of pretending the rate is 1.0.
    """
    rates: dict[str, float] = {}
    for currency in sorted({c for c in currencies if c and c != base}):
        pair = f"{currency}{base}=X"
        try:
            quote = parse_quote(pair, get_json(FX_QUOTE_URL.format(symbol=pair)))
        except Exception:  # noqa: BLE001 - a missing rate is data, not a crash
            continue
        if quote.price > 0:
            rates[currency] = quote.price
    return rates
