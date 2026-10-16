"""Daily price history for the securities actually held.

The Allocation card's drill-down answers "how did this subcategory do?" against
time, which needs one price line per holding. None of the IBKR providers report
that, so -- exactly like the NAV chart's benchmark overlay -- the prices come
from Yahoo Finance's public chart endpoint: no signup, no API key, no CAPTCHA.

The hard part is not the fetch, it is the ticker. IBKR identifies a security by
conid and reports its own venue code ("AEB", "SBF", "LSEETF"), while Yahoo
expects an exchange suffix ("ASM.AS", "DSY.PA", "SEMI.L"). :func:`candidate_tickers`
turns one IBKR row into an ordered list of plausible Yahoo tickers, and the
service tries them in turn -- the list is a guess with an exit, not an
authority, so a miss costs one extra request rather than a missing chart.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from .base import ProviderError

# A generic browser UA -- Yahoo's endpoint is more prone to blocking requests
# that identify as a bare script than IBKR's own APIs are.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

# IBKR venue code -> Yahoo exchange suffix, for the venues this dashboard is
# most likely to see. Codes that are already US venues need no suffix at all.
EXCHANGE_SUFFIX: dict[str, str] = {
    "AEB": ".AS",        # Euronext Amsterdam
    "ENEXT.AS": ".AS",
    "ENEXT.BE": ".BR",   # Euronext Brussels
    "SBF": ".PA",        # Euronext Paris
    "ENEXT.PA": ".PA",
    "LSE": ".L",         # London Stock Exchange
    "LSEETF": ".L",      # LSE-listed ETFs (IBKR's own code for them)
    "IOB": ".L",
    "IBIS": ".DE",       # Xetra / Frankfurt
    "XETRA": ".DE",
    "FWB": ".F",
    "SWX": ".SW",        # SIX Swiss
    "EBS": ".SW",
    "VTX": ".SW",
    "BVME": ".MI",       # Borsa Italiana
    "MIL": ".MI",
    "BM": ".MC",         # Bolsa de Madrid
    "MEFF": ".MC",
    "OMX": ".ST",        # Nasdaq Stockholm
    "SFB": ".ST",
    "HEX": ".HE",        # Nasdaq Helsinki
    "CPH": ".CO",        # Nasdaq Copenhagen
    "OSE": ".OL",        # Oslo Bors
    "WSE": ".WA",        # Warsaw
    "TSE": ".T",         # Tokyo
    "SEHK": ".HK",       # Hong Kong
    "ASX": ".AX",        # Australia
    "TSX": ".TO",        # Toronto
    "TSXV": ".V",
    "SGX": ".SI",        # Singapore
}

# Venues where the bare ticker is already the Yahoo ticker.
US_EXCHANGES = {
    "NYSE", "NASDAQ", "ARCA", "AMEX", "BATS", "PINK", "OTC", "IEX", "ISLAND",
    "SMART", "NITE", "PHLX", "CBOE", "BEX", "MEXI", "CHX", "NSDQ", "NASD",
}

# Last-resort suffix guesses when IBKR reports a venue we have no mapping for,
# keyed by the security's trading currency. A wrong guess only costs one
# discarded request -- the bare ticker is always tried after these.
CURRENCY_SUFFIXES: dict[str, tuple[str, ...]] = {
    "EUR": (".AS", ".PA", ".DE", ".BR", ".MI", ".MC"),
    "GBP": (".L",),
    "GBX": (".L",),
    "CHF": (".SW",),
    "SEK": (".ST",),
    "DKK": (".CO",),
    "NOK": (".OL",),
    "JPY": (".T",),
    "HKD": (".HK",),
    "AUD": (".AX",),
    "CAD": (".TO",),
    "SGD": (".SI",),
    "INR": (".NS",),
    "KRW": (".KS",),
    "TWD": (".TW",),
}


def _letter_variants(symbol: str) -> list[str]:
    """Spellings Yahoo may use for a class-share ticker (BRK B -> BRK-B).

    Yahoo's spelling (the dashed one) comes first; the raw IBKR spelling stays
    as a fallback rather than the other way round, so the common case doesn't
    pay for a request that is certain to 404.
    """
    out: list[str] = []
    for variant in (symbol.replace(" ", "-"), symbol.replace(".", "-"), symbol):
        if variant and variant not in out:
            out.append(variant)
    return out


def candidate_tickers(
    symbol: str, exchange: str = "", currency: str = "USD"
) -> list[str]:
    """Plausible Yahoo tickers for one IBKR position, best guess first."""
    base = str(symbol or "").strip().upper()
    if not base:
        return []

    venue = str(exchange or "").strip().upper()
    ccy = str(currency or "").strip().upper()

    out: list[str] = []
    suffix = EXCHANGE_SUFFIX.get(venue)
    if suffix:
        out.extend(base + suffix for base in _letter_variants(base))
    elif venue and venue not in US_EXCHANGES:
        for extra in CURRENCY_SUFFIXES.get(ccy, ()):
            out.extend(base + extra for base in _letter_variants(base))

    # The bare ticker always stays in play: plenty of IBKR rows carry a local
    # venue code for a security that also trades, and is quoted, in the US.
    out.extend(_letter_variants(base))

    deduped: list[str] = []
    for ticker in out:
        if ticker not in deduped:
            deduped.append(ticker)
    return deduped


def fetch_daily_closes(
    yahoo_symbol: str, days: int = 800, label: str | None = None
) -> list[dict]:
    """Daily closes for one ticker, oldest first, as [{"as_of", "close"}].

    ``adjclose`` (dividend/split-adjusted) is used rather than the raw close so
    the line is a total return, matching what the benchmark overlay does and
    what the account's own NAV already reflects.
    """
    name = label or yahoo_symbol
    period2 = int(datetime.now(timezone.utc).timestamp())
    period1 = period2 - max(days, 1) * 86400
    url = YAHOO_CHART_URL.format(symbol=yahoo_symbol)
    params = {"period1": period1, "period2": period2, "interval": "1d"}

    try:
        response = httpx.get(
            url, params=params, headers=_HEADERS, timeout=20, follow_redirects=True
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise ProviderError(f"Could not fetch {name} data: {exc}") from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise ProviderError(
            f"Price source returned an unreadable response for {name}."
        ) from exc

    results = ((payload or {}).get("chart") or {}).get("result") or []
    if not results:
        chart_error = ((payload or {}).get("chart") or {}).get("error") or {}
        detail = chart_error.get("description") or chart_error.get("code") or ""
        suffix = f": {detail}" if detail else ""
        raise ProviderError(f"Price source returned no data for {name}{suffix}.")

    row = results[0]
    timestamps = row.get("timestamp") or []
    adjclose_blocks = (row.get("indicators") or {}).get("adjclose") or [{}]
    closes = adjclose_blocks[0].get("adjclose") or []

    out: list[dict] = []
    for ts, close in zip(timestamps, closes):
        if ts is None or close is None:
            continue
        as_of = datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
        out.append({"as_of": as_of, "close": float(close)})

    if not out:
        raise ProviderError(f"Price source returned no usable rows for {name}.")

    out.sort(key=lambda p: p["as_of"])
    return out
