"""Keyless corporate balance-sheet and Nisab spot fetcher via Yahoo Finance.

The Zakat tab's look-through methodologies (AAOIFI Standard 35 Net Zakatable
Assets and CRI Gross) need each company's latest Cash & Short-Term Investments,
Receivables, Inventory, Current Liabilities, and Shares Outstanding (plus
Market Cap for ADRs). Like ``prices.py`` and ``live_prices.py``, this module
uses Yahoo Finance's public, keyless endpoints via ``httpx`` so there is no
API key, no signup, and no new dependency.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

import httpx

from .. import live_prices
from ..models import Position
from .base import ProviderError
from .prices import _HEADERS, candidate_tickers

YAHOO_TIMESERIES_URL = (
    "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{symbol}"
)
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

GRAMS_PER_TROY_OZ = 31.1034768
GOLD_NISAB_GRAMS = 85.0
SILVER_NISAB_GRAMS = 595.0

# Request both quarterly and annual series in a single call so US filers get
# the latest 10-Q/10-K while European/foreign filers (often semi-annual or
# annual on Yahoo) still return complete balance sheets.
_BASE_METRICS = (
    "CashCashEquivalentsAndShortTermInvestments",
    "CashAndCashEquivalents",
    "OtherShortTermInvestments",
    "AccountsReceivable",
    "Receivables",
    "Inventory",
    "CurrentAssets",
    "CurrentLiabilities",
    "TotalAssets",
    "OrdinarySharesNumber",
    "ShareIssued",
    "MarketCap",
)

TIMESERIES_TYPES: list[str] = (
    [f"quarterly{m}" for m in _BASE_METRICS]
    + [f"annual{m}" for m in _BASE_METRICS]
    + ["trailingMarketCap"]
)


def default_get_json(url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Perform a single keyless GET request against Yahoo Finance."""
    try:
        response = httpx.get(
            url,
            params=params,
            headers=_HEADERS,
            timeout=httpx.Timeout(12.0, connect=5.0),
            follow_redirects=True,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise ProviderError(f"Yahoo request failed: {exc}") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise ProviderError("Yahoo returned unreadable JSON.") from exc
    if not isinstance(payload, dict):
        raise ProviderError("Yahoo returned an unexpected payload.")
    return payload


def _extract_series_points(
    payload: dict[str, Any],
) -> dict[str, dict[str, list[tuple[str, float, str]]]]:
    """Group timeseries entries by frequency ('quarterly'|'annual') -> metric -> [(date, val, ccy)]."""
    result = ((payload or {}).get("timeseries") or {}).get("result") or []
    grouped: dict[str, dict[str, list[tuple[str, float, str]]]] = {
        "quarterly": {},
        "annual": {},
        "trailing": {},
    }
    if not isinstance(result, list):
        return grouped

    for block in result:
        if not isinstance(block, dict):
            continue
        meta = block.get("meta") or {}
        raw_types = meta.get("type") or []
        if not raw_types or not isinstance(raw_types[0], str):
            continue
        full_type = raw_types[0]

        freq = ""
        metric = full_type
        for prefix in ("quarterly", "annual", "trailing"):
            if full_type.startswith(prefix):
                freq = prefix
                metric = full_type[len(prefix) :]
                break
        if not freq:
            continue

        entries = block.get(full_type)
        if not isinstance(entries, list):
            continue

        points: list[tuple[str, float, str]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            as_of = str(entry.get("asOfDate") or "").strip()
            reported = entry.get("reportedValue")
            if not as_of or not isinstance(reported, dict):
                continue
            raw_val = reported.get("raw")
            if raw_val is None or isinstance(raw_val, bool):
                continue
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if val != val:  # NaN guard
                continue
            ccy = str(entry.get("currencyCode") or "").strip().upper()
            points.append((as_of, val, ccy))

        if points:
            points.sort(key=lambda p: p[0])
            grouped[freq][metric] = points

    return grouped


def _latest_for_date(
    metrics: dict[str, list[tuple[str, float, str]]],
    target_date: str,
) -> tuple[dict[str, float], str]:
    """Extract metric values at ``target_date`` (or latest on/before it)."""
    values: dict[str, float] = {}
    currencies: dict[str, int] = {}
    for metric, points in metrics.items():
        chosen = None
        for as_of, val, ccy in points:
            if as_of == target_date:
                chosen = (val, ccy)
                break
        if chosen is None and metric in {"OrdinarySharesNumber", "ShareIssued", "MarketCap"}:
            # Share count or market cap may lag/lead by a day; accept latest <= target_date,
            # or latest available if none precede target_date.
            preceding = [(as_of, val, ccy) for as_of, val, ccy in points if as_of <= target_date]
            pick = preceding[-1] if preceding else points[-1]
            chosen = (pick[1], pick[2])
        if chosen is not None:
            values[metric] = chosen[0]
            if chosen[1]:
                currencies[chosen[1]] = currencies.get(chosen[1], 0) + 1

    primary_ccy = max(currencies, key=lambda k: currencies[k]) if currencies else ""
    return values, primary_ccy


def _is_usable_balance_sheet(values: dict[str, float]) -> bool:
    has_liquid = any(
        k in values
        for k in (
            "CashCashEquivalentsAndShortTermInvestments",
            "CashAndCashEquivalents",
            "CurrentAssets",
        )
    )
    has_shares = ("OrdinarySharesNumber" in values) or ("ShareIssued" in values)
    has_mcap = "MarketCap" in values
    return has_liquid and (has_shares or has_mcap)


def parse_timeseries_balance_sheet(
    ticker: str,
    payload: dict[str, Any],
    *,
    fallback_currency: str = "USD",
) -> dict[str, Any]:
    """Parse Yahoo's timeseries payload into a normalized balance-sheet dict."""
    grouped = _extract_series_points(payload)

    # Candidate periods from newest to oldest across quarterly and annual.
    candidates: list[tuple[str, str]] = []
    for freq in ("quarterly", "annual"):
        dates: set[str] = set()
        for metric, points in grouped[freq].items():
            if metric in {
                "CashCashEquivalentsAndShortTermInvestments",
                "CashAndCashEquivalents",
                "CurrentAssets",
                "CurrentLiabilities",
            }:
                for as_of, _, _ in points:
                    dates.add(as_of)
        for d in sorted(dates, reverse=True):
            candidates.append((d, freq))

    # Prefer the freshest period overall; if quarterly and annual share a date,
    # quarterly comes first.
    candidates.sort(key=lambda item: (item[0], 1 if item[1] == "quarterly" else 0), reverse=True)

    chosen_values: dict[str, float] = {}
    chosen_date = ""
    chosen_freq = ""
    chosen_ccy = ""
    for period_date, freq in candidates:
        vals, ccy = _latest_for_date(grouped[freq], period_date)
        if _is_usable_balance_sheet(vals):
            chosen_values = vals
            chosen_date = period_date
            chosen_freq = freq
            chosen_ccy = ccy
            break

    if not chosen_values:
        raise ProviderError(f"No usable balance sheet returned for {ticker}.")

    # Compose cash + short-term investments cleanly without double counting.
    cash_st = chosen_values.get("CashCashEquivalentsAndShortTermInvestments")
    if cash_st is None:
        cash_only = chosen_values.get("CashAndCashEquivalents", 0.0)
        st_inv = chosen_values.get("OtherShortTermInvestments", 0.0)
        if "CashAndCashEquivalents" in chosen_values or "OtherShortTermInvestments" in chosen_values:
            cash_st = cash_only + st_inv
        else:
            cash_st = 0.0

    receivables = chosen_values.get(
        "AccountsReceivable", chosen_values.get("Receivables", 0.0)
    )
    inventory = chosen_values.get("Inventory", 0.0)
    current_assets = chosen_values.get("CurrentAssets")
    current_liabilities = chosen_values.get("CurrentLiabilities", 0.0)
    total_assets = chosen_values.get("TotalAssets")
    shares = chosen_values.get(
        "OrdinarySharesNumber", chosen_values.get("ShareIssued")
    )

    # MarketCap: prefer trailingMarketCap (most current), else period MarketCap.
    market_cap = None
    market_cap_ccy = chosen_ccy or fallback_currency
    trailing_mcap = grouped.get("trailing", {}).get("MarketCap")
    if trailing_mcap:
        _, market_cap, m_ccy = trailing_mcap[-1]
        if m_ccy:
            market_cap_ccy = m_ccy
    elif "MarketCap" in chosen_values:
        market_cap = chosen_values["MarketCap"]

    used_current_assets_fallback = False
    if (
        cash_st == 0.0
        and receivables == 0.0
        and inventory == 0.0
        and current_assets is not None
        and current_assets > 0
    ):
        used_current_assets_fallback = True

    return {
        "ticker": ticker,
        "period_end": chosen_date,
        "frequency": chosen_freq,
        "currency": chosen_ccy or fallback_currency,
        "cash_and_st_investments": round(float(cash_st), 2),
        "receivables": round(float(receivables), 2),
        "inventory": round(float(inventory), 2),
        "current_assets": round(float(current_assets), 2) if current_assets is not None else None,
        "current_liabilities": round(float(current_liabilities), 2),
        "total_assets": round(float(total_assets), 2) if total_assets is not None else None,
        "shares_outstanding": float(shares) if shares is not None else None,
        "market_cap": round(float(market_cap), 2) if market_cap is not None else None,
        "market_cap_currency": market_cap_ccy,
        "used_current_assets_fallback": used_current_assets_fallback,
    }


def fetch_balance_sheet_for_position(
    position: Position,
    *,
    base_currency: str = "USD",
    get_json: Callable[[str, dict[str, Any] | None], dict[str, Any]] = default_get_json,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Try candidate Yahoo tickers for ``position`` and return parsed balance sheet + FX."""
    candidates = candidate_tickers(
        position.symbol, position.exchange or "", position.currency or "USD"
    )
    if not candidates:
        raise ProviderError(f"No Yahoo ticker candidates for {position.symbol}.")

    end_ts = int(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    start_ts = end_ts - 730 * 86400  # ~2 years covers at least 4 quarters + 2 annuals
    params_base = {
        "type": ",".join(TIMESERIES_TYPES),
        "period1": start_ts,
        "period2": end_ts,
        "merge": "false",
        "padTimeSeries": "true",
    }

    last_error = f"No balance sheet data found for {position.symbol}."
    parsed: dict[str, Any] | None = None
    for ticker in candidates:
        url = YAHOO_TIMESERIES_URL.format(symbol=ticker)
        params = {**params_base, "symbol": ticker}
        try:
            payload = get_json(url, params)
            parsed = parse_timeseries_balance_sheet(
                ticker, payload, fallback_currency=position.currency or "USD"
            )
            break
        except ProviderError as exc:
            last_error = str(exc)
            continue

    if parsed is None:
        raise ProviderError(last_error)

    # Fetch FX conversion from the company's reporting currency (and market cap
    # currency, if different) into the account's base currency.
    base = str(base_currency or "USD").strip().upper()
    needed_ccys = {
        c
        for c in (parsed.get("currency"), parsed.get("market_cap_currency"))
        if c and c != base
    }
    fx_rates: dict[str, float] = {}
    if needed_ccys:
        fx_rates = live_prices.fetch_fx(
            needed_ccys, base, lambda u: get_json(u, None)
        )

    rep_ccy = parsed["currency"]
    fx_to_base = 1.0 if rep_ccy == base else fx_rates.get(rep_ccy)
    mcap_ccy = parsed["market_cap_currency"]
    mcap_fx_to_base = 1.0 if mcap_ccy == base else fx_rates.get(mcap_ccy)

    parsed["base_currency"] = base
    parsed["fx_to_base"] = fx_to_base
    parsed["market_cap_fx_to_base"] = mcap_fx_to_base
    return parsed


def fetch_nisab_prices(
    base_currency: str = "USD",
    *,
    get_json: Callable[[str, dict[str, Any] | None], dict[str, Any]] = default_get_json,
) -> dict[str, Any]:
    """Fetch live Gold (GC=F) and Silver (SI=F) prices and compute Nisab in ``base_currency``."""
    base = str(base_currency or "USD").strip().upper() or "USD"
    gold_quote = live_prices.parse_quote(
        "GC=F", get_json(YAHOO_CHART_URL.format(symbol="GC=F"), None)
    )
    silver_quote = live_prices.parse_quote(
        "SI=F", get_json(YAHOO_CHART_URL.format(symbol="SI=F"), None)
    )

    usd_to_base = 1.0
    if base != "USD":
        fx = live_prices.fetch_fx({"USD"}, base, lambda u: get_json(u, None))
        if "USD" not in fx:
            raise ProviderError(f"Could not fetch USD/{base} FX rate for Nisab.")
        usd_to_base = float(fx["USD"])

    gold_oz_usd = float(gold_quote.price)
    silver_oz_usd = float(silver_quote.price)
    gold_nisab = GOLD_NISAB_GRAMS * ((gold_oz_usd * usd_to_base) / GRAMS_PER_TROY_OZ)
    silver_nisab = SILVER_NISAB_GRAMS * ((silver_oz_usd * usd_to_base) / GRAMS_PER_TROY_OZ)

    return {
        "base_currency": base,
        "gold_oz_usd": round(gold_oz_usd, 2),
        "silver_oz_usd": round(silver_oz_usd, 2),
        "usd_to_base": round(usd_to_base, 6),
        "gold_nisab": round(gold_nisab, 2),
        "silver_nisab": round(silver_nisab, 2),
    }


# ----------------------------------------------------------------- demo data

# Offline deterministic balance sheets (in millions/billions, matching real-world
# orders of magnitude) for DemoProvider holdings so demo mode and tests never
# require network access.
DEMO_NISAB: dict[str, Any] = {
    "base_currency": "USD",
    "gold_oz_usd": 2650.0,
    "silver_oz_usd": 31.20,
    "usd_to_base": 1.0,
    "gold_nisab": round(GOLD_NISAB_GRAMS * (2650.0 / GRAMS_PER_TROY_OZ), 2),
    "silver_nisab": round(SILVER_NISAB_GRAMS * (31.20 / GRAMS_PER_TROY_OZ), 2),
}

DEMO_FUNDAMENTALS: dict[str, dict[str, Any]] = {
    "AAPL": {
        "ticker": "AAPL",
        "period_end": "2026-09-26",
        "frequency": "quarterly",
        "currency": "USD",
        "base_currency": "USD",
        "fx_to_base": 1.0,
        "cash_and_st_investments": 65_171_000_000.0,
        "receivables": 33_410_000_000.0,
        "inventory": 7_286_000_000.0,
        "current_assets": 152_987_000_000.0,
        "current_liabilities": 176_392_000_000.0,
        "total_assets": 364_980_000_000.0,
        "shares_outstanding": 15_116_786_000.0,
        "market_cap": 3_723_264_000_000.0,
        "market_cap_currency": "USD",
        "market_cap_fx_to_base": 1.0,
        "used_current_assets_fallback": False,
    },
    "MSFT": {
        "ticker": "MSFT",
        "period_end": "2026-09-30",
        "frequency": "quarterly",
        "currency": "USD",
        "base_currency": "USD",
        "fx_to_base": 1.0,
        "cash_and_st_investments": 78_428_000_000.0,
        "receivables": 44_148_000_000.0,
        "inventory": 1_246_000_000.0,
        "current_assets": 149_928_000_000.0,
        "current_liabilities": 115_200_000_000.0,
        "total_assets": 523_013_000_000.0,
        "shares_outstanding": 7_433_000_000.0,
        "market_cap": 3_811_270_000_000.0,
        "market_cap_currency": "USD",
        "market_cap_fx_to_base": 1.0,
        "used_current_assets_fallback": False,
    },
    "NVDA": {
        "ticker": "NVDA",
        "period_end": "2026-07-26",
        "frequency": "quarterly",
        "currency": "USD",
        "base_currency": "USD",
        "fx_to_base": 1.0,
        "cash_and_st_investments": 38_508_000_000.0,
        "receivables": 17_693_000_000.0,
        "inventory": 7_654_000_000.0,
        "current_assets": 67_640_000_000.0,
        "current_liabilities": 16_479_000_000.0,
        "total_assets": 96_013_000_000.0,
        "shares_outstanding": 24_500_000_000.0,
        "market_cap": 4_512_900_000_000.0,
        "market_cap_currency": "USD",
        "market_cap_fx_to_base": 1.0,
        "used_current_assets_fallback": False,
    },
    "UNH": {
        "ticker": "UNH",
        "period_end": "2026-09-30",
        "frequency": "quarterly",
        "currency": "USD",
        "base_currency": "USD",
        "fx_to_base": 1.0,
        "cash_and_st_investments": 34_200_000_000.0,
        "receivables": 21_400_000_000.0,
        "inventory": 0.0,
        "current_assets": 78_900_000_000.0,
        "current_liabilities": 91_500_000_000.0,
        "total_assets": 298_000_000_000.0,
        "shares_outstanding": 920_000_000.0,
        "market_cap": 309_212_000_000.0,
        "market_cap_currency": "USD",
        "market_cap_fx_to_base": 1.0,
        "used_current_assets_fallback": False,
    },
    "LLY": {
        "ticker": "LLY",
        "period_end": "2026-09-30",
        "frequency": "quarterly",
        "currency": "USD",
        "base_currency": "USD",
        "fx_to_base": 1.0,
        "cash_and_st_investments": 4_850_000_000.0,
        "receivables": 12_900_000_000.0,
        "inventory": 7_400_000_000.0,
        "current_assets": 31_200_000_000.0,
        "current_liabilities": 24_600_000_000.0,
        "total_assets": 78_500_000_000.0,
        "shares_outstanding": 900_500_000.0,
        "market_cap": 731_566_000_000.0,
        "market_cap_currency": "USD",
        "market_cap_fx_to_base": 1.0,
        "used_current_assets_fallback": False,
    },
    "ASML": {
        "ticker": "ASML.AS",
        "period_end": "2026-09-27",
        "frequency": "quarterly",
        "currency": "EUR",
        "base_currency": "USD",
        "fx_to_base": 1.0842,
        "cash_and_st_investments": 5_980_000_000.0,
        "receivables": 4_920_000_000.0,
        "inventory": 10_850_000_000.0,
        "current_assets": 23_100_000_000.0,
        "current_liabilities": 14_700_000_000.0,
        "total_assets": 45_200_000_000.0,
        "shares_outstanding": 393_200_000.0,
        "market_cap": 291_990_000_000.0,
        "market_cap_currency": "EUR",
        "market_cap_fx_to_base": 1.0842,
        "used_current_assets_fallback": False,
    },
    "BRK B": {
        "ticker": "BRK-B",
        "period_end": "2026-09-30",
        "frequency": "quarterly",
        "currency": "USD",
        "base_currency": "USD",
        "fx_to_base": 1.0,
        "cash_and_st_investments": 325_200_000_000.0,
        "receivables": 48_100_000_000.0,
        "inventory": 24_800_000_000.0,
        "current_assets": 415_000_000_000.0,
        "current_liabilities": 112_000_000_000.0,
        "total_assets": 1_140_000_000_000.0,
        "shares_outstanding": 2_155_000_000.0,
        "market_cap": 1_073_728_000_000.0,
        "market_cap_currency": "USD",
        "market_cap_fx_to_base": 1.0,
        "used_current_assets_fallback": False,
    },
    "XOM": {
        "ticker": "XOM",
        "period_end": "2026-09-30",
        "frequency": "quarterly",
        "currency": "USD",
        "base_currency": "USD",
        "fx_to_base": 1.0,
        "cash_and_st_investments": 26_900_000_000.0,
        "receivables": 42_300_000_000.0,
        "inventory": 23_500_000_000.0,
        "current_assets": 99_800_000_000.0,
        "current_liabilities": 71_400_000_000.0,
        "total_assets": 452_000_000_000.0,
        "shares_outstanding": 4_402_000_000.0,
        "market_cap": 527_579_000_000.0,
        "market_cap_currency": "USD",
        "market_cap_fx_to_base": 1.0,
        "used_current_assets_fallback": False,
    },
}
