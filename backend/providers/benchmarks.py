"""Benchmark index prices for the "compare to the market" overlay on the NAV
chart.

QQQ tracks the Nasdaq-100 and is the standard tradable stand-in for "the
Nasdaq" in a portfolio comparison -- the raw Composite Index isn't a security
anyone can actually hold, so it doesn't answer "how did I do against the
market" the way an ETF a reader could have bought instead does.

The fetch itself lives in :mod:`backend.providers.prices`, which the Allocation
drill-down also uses for the securities held; this module only pins the two
tickers and their labels.
"""

from __future__ import annotations

from .base import ProviderError
from .prices import fetch_daily_closes

# symbol -> (Yahoo ticker, display label)
BENCHMARKS: dict[str, tuple[str, str]] = {
    "SPY": ("SPY", "S&P 500 (SPY)"),
    "QQQ": ("QQQ", "Nasdaq-100 (QQQ)"),
}


def fetch_benchmark_series(symbol: str, days: int = 800) -> list[dict]:
    """Daily closes for one benchmark, oldest first, as [{"as_of", "close"}]."""
    if symbol not in BENCHMARKS:
        raise ProviderError(f"Unknown benchmark {symbol!r}.")
    yahoo_symbol, label = BENCHMARKS[symbol]
    return fetch_daily_closes(yahoo_symbol, days=days, label=label)
