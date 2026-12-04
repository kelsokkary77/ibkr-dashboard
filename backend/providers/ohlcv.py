"""Daily OHLCV + split history for portfolio holdings.

Uses Yahoo Finance's public chart endpoint (``indicators.quote[0]`` for
split-adjusted trading OHLCV and ``events=splits`` for split history), keeping
strict venue-suffix safety so foreign listings (e.g. LSE ``SMH.L``) never
resolve to a bare US ticker (``SMH``).
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlencode

import httpx

from ..models import Position
from .base import ProviderError
from .prices import (
    EXCHANGE_SUFFIX,
    US_EXCHANGES,
    YAHOO_CHART_URL,
    _HEADERS,
    _letter_variants,
)

DEFAULT_OHLCV_DAYS = 1900


@dataclass
class OHLCVResult:
    ticker: str
    currency: str
    bars: list[dict]
    splits: list[dict]


def ohlcv_candidates(position: Position) -> list[str]:
    """Strict Yahoo ticker candidates for one holding.

    Foreign venues with a known suffix forbid falling back to the bare ticker;
    unknown venues return ``[]`` rather than guessing a US namesake.
    """
    base = str(position.symbol or "").strip().upper()
    if not base:
        return []

    venue = str(position.exchange or "").strip().upper()
    suffix = EXCHANGE_SUFFIX.get(venue)
    if suffix:
        return [f"{variant}{suffix}" for variant in _letter_variants(base)]
    if venue in US_EXCHANGES:
        return _letter_variants(base)
    return []


def parse_ohlcv_payload(symbol: str, ticker: str, payload: dict) -> OHLCVResult:
    """Parse Yahoo ``v8/finance/chart`` payload into normalized OHLCV bars + splits."""
    results = ((payload or {}).get("chart") or {}).get("result") or []
    if not results:
        chart_error = ((payload or {}).get("chart") or {}).get("error") or {}
        detail = chart_error.get("description") or chart_error.get("code") or ""
        suffix = f": {detail}" if detail else ""
        raise ProviderError(f"Price source returned no OHLCV data for {symbol}{suffix}.")

    row = results[0] or {}
    meta = row.get("meta") or {}
    raw_currency = str(meta.get("currency") or "").strip()
    upper_currency = raw_currency.upper()
    pence = raw_currency == "GBp" or upper_currency == "GBX"
    currency = "GBP" if pence else upper_currency
    divisor = 100.0 if pence else 1.0

    timestamps = row.get("timestamp") or []
    quote_blocks = (row.get("indicators") or {}).get("quote") or [{}]
    quote = quote_blocks[0] or {}
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []

    by_date: dict[str, dict] = {}
    for idx, ts in enumerate(timestamps):
        if ts is None:
            continue
        o = opens[idx] if idx < len(opens) else None
        h = highs[idx] if idx < len(highs) else None
        l = lows[idx] if idx < len(lows) else None
        c = closes[idx] if idx < len(closes) else None
        v = volumes[idx] if idx < len(volumes) else None
        if o is None or h is None or l is None or c is None:
            continue
        try:
            o_f = float(o) / divisor
            h_f = float(h) / divisor
            l_f = float(l) / divisor
            c_f = float(c) / divisor
            v_f = max(0.0, float(v)) if v is not None else 0.0
        except (TypeError, ValueError):
            continue
        if o_f <= 0 or h_f <= 0 or l_f <= 0 or c_f <= 0:
            continue
        as_of = datetime.fromtimestamp(float(ts), tz=timezone.utc).date().isoformat()
        by_date[as_of] = {
            "as_of": as_of,
            "open": o_f,
            "high": h_f,
            "low": l_f,
            "close": c_f,
            "volume": v_f,
        }

    bars = [by_date[d] for d in sorted(by_date)]
    if not bars:
        raise ProviderError(f"Price source returned no usable OHLCV bars for {symbol}.")

    raw_splits = ((row.get("events") or {}).get("splits") or {}).values()
    splits_by_date: dict[str, dict] = {}
    for item in raw_splits:
        if not isinstance(item, dict):
            continue
        ts = item.get("date")
        num = item.get("numerator")
        den = item.get("denominator")
        if ts is None or num is None or den is None:
            continue
        try:
            num_f = float(num)
            den_f = float(den)
            ts_f = float(ts)
        except (TypeError, ValueError):
            continue
        if num_f <= 0 or den_f <= 0:
            continue
        as_of = datetime.fromtimestamp(ts_f, tz=timezone.utc).date().isoformat()
        splits_by_date[as_of] = {
            "as_of": as_of,
            "numerator": num_f,
            "denominator": den_f,
            "ratio": num_f / den_f,
        }
    splits = [splits_by_date[d] for d in sorted(splits_by_date)]

    return OHLCVResult(ticker=ticker, currency=currency, bars=bars, splits=splits)


def check_ohlcv(position: Position, result: OHLCVResult, band: float = 0.50) -> str:
    """Return ``""`` if the OHLCV result matches the holding, else the reason it fails."""
    wanted = str(position.currency or "").strip().upper()
    if wanted and result.currency and result.currency != wanted:
        return (
            f"OHLCV currency {result.currency} does not match "
            f"position currency {wanted}"
        )
    if wanted and not result.currency:
        return f"OHLCV payload has no currency (expected {wanted})"

    mark = float(position.mark_price or 0.0)
    if mark > 0 and result.bars:
        latest_close = float(result.bars[-1]["close"])
        gap = abs(latest_close - mark) / mark
        if gap > band:
            return (
                f"OHLCV close {latest_close:.2f} is {gap * 100:.0f}% off "
                f"the synced mark price {mark:.2f}"
            )
    return ""


def fetch_ohlcv(
    position: Position,
    days: int = DEFAULT_OHLCV_DAYS,
    get_json: Callable[[str], dict] | None = None,
) -> OHLCVResult:
    """Fetch and validate OHLCV + split events for one holding."""
    candidates = ohlcv_candidates(position)
    if not candidates:
        raise ProviderError(
            f"No strict OHLCV ticker candidate for {position.symbol} "
            f"(exchange={position.exchange or '?'})."
        )

    period2 = int(datetime.now(timezone.utc).timestamp())
    period1 = period2 - max(days, 1) * 86400
    params = {
        "period1": period1,
        "period2": period2,
        "interval": "1d",
        "events": "splits",
    }

    reasons: list[str] = []
    for ticker in candidates:
        base_url = YAHOO_CHART_URL.format(symbol=ticker)
        try:
            if get_json is not None:
                payload = get_json(f"{base_url}?{urlencode(params)}")
            else:
                response = httpx.get(
                    base_url,
                    params=params,
                    headers=_HEADERS,
                    timeout=20,
                    follow_redirects=True,
                )
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            reasons.append(f"{ticker}: {exc}")
            continue
        except ProviderError as exc:
            reasons.append(f"{ticker}: {exc}")
            continue

        try:
            result = parse_ohlcv_payload(position.symbol, ticker, payload)
        except ProviderError as exc:
            reasons.append(str(exc))
            continue

        reason = check_ohlcv(position, result)
        if not reason:
            return result
        reasons.append(f"{ticker}: {reason}")

    raise ProviderError(reasons[-1] if reasons else f"No OHLCV data for {position.symbol}.")


def demo_ohlcv(
    position: Position,
    days: int = DEFAULT_OHLCV_DAYS,
    today: date | None = None,
) -> OHLCVResult:
    """Deterministic offline daily OHLCV bars ending at ``position.mark_price``."""
    ref_today = today or date.today()
    start_date = ref_today - timedelta(days=max(days, 30))
    trading_days: list[date] = []
    cursor = start_date
    while cursor <= ref_today:
        if cursor.weekday() < 5:
            trading_days.append(cursor)
        cursor += timedelta(days=1)

    seed_bytes = hashlib.sha256(position.symbol.upper().encode("utf-8")).digest()
    rng = random.Random(int.from_bytes(seed_bytes[:8], "big"))

    target = float(position.mark_price or position.cost_basis_price or 100.0)
    if target <= 0:
        target = 100.0

    # Walk backwards or generate normalized random walk then rescale so last close == target.
    closes = [1.0]
    for _ in range(1, len(trading_days)):
        drift = 0.00035
        shock = rng.gauss(0.0, 0.016)
        closes.append(max(0.05, closes[-1] * (1.0 + drift + shock)))

    scale = target / closes[-1]
    scaled_closes = [c * scale for c in closes]

    bars: list[dict] = []
    prev_close = scaled_closes[0]
    for day, close_val in zip(trading_days, scaled_closes):
        gap = rng.uniform(-0.006, 0.006)
        open_val = max(0.01, prev_close * (1.0 + gap))
        wick_up = rng.uniform(0.002, 0.018)
        wick_dn = rng.uniform(0.002, 0.018)
        high_val = max(open_val, close_val) * (1.0 + wick_up)
        low_val = max(0.01, min(open_val, close_val) * (1.0 - wick_dn))
        volume = float(int(rng.uniform(400_000, 4_500_000)))
        bars.append(
            {
                "as_of": day.isoformat(),
                "open": round(open_val, 4),
                "high": round(high_val, 4),
                "low": round(low_val, 4),
                "close": round(close_val, 4),
                "volume": volume,
            }
        )
        prev_close = close_val

    bars[-1]["close"] = round(target, 4)
    bars[-1]["high"] = round(max(bars[-1]["high"], target), 4)
    bars[-1]["low"] = round(min(bars[-1]["low"], target), 4)

    ticker = (ohlcv_candidates(position) or [position.symbol.upper()])[0]
    currency = str(position.currency or "USD").upper()
    return OHLCVResult(ticker=ticker, currency=currency, bars=bars, splits=[])
