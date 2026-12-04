"""Derived portfolio metrics.

Everything here is a pure function of a :class:`PortfolioSnapshot` (plus, for
the NAV series, whatever history the store has accumulated). No I/O, so it is
straightforward to test.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Callable, Iterable

from .models import NavPoint, PortfolioSnapshot, Position

TRADING_DAYS_PER_YEAR = 252

ASSET_CLASS_LABELS = {
    "STK": "Stocks",
    "ETF": "ETFs",
    "FUND": "Funds",
    "OPT": "Options",
    "FUT": "Futures",
    "FOP": "Futures options",
    "CASH": "Forex",
    "BOND": "Bonds",
    "WAR": "Warrants",
    "CFD": "CFDs",
    "CRYPTO": "Crypto",
}


# --------------------------------------------------------------------- buckets


def _bucket(
    positions: Iterable[Position],
    key: Callable[[Position], str],
    label: Callable[[str], str] | None = None,
) -> list[dict[str, Any]]:
    """Group market value by a positional attribute, largest first."""
    totals: dict[str, float] = defaultdict(float)
    counts: dict[str, int] = defaultdict(int)
    pnl: dict[str, float] = defaultdict(float)

    for position in positions:
        bucket = key(position) or "Unclassified"
        totals[bucket] += position.market_value
        counts[bucket] += 1
        pnl[bucket] += position.unrealized_pnl

    grand_total = sum(abs(v) for v in totals.values())
    rows = [
        {
            "key": name,
            "label": label(name) if label else name,
            "value": round(value, 2),
            "weight_pct": round(abs(value) / grand_total * 100.0, 4)
            if grand_total
            else 0.0,
            "count": counts[name],
            "unrealized_pnl": round(pnl[name], 2),
        }
        for name, value in totals.items()
    ]
    rows.sort(key=lambda r: abs(r["value"]), reverse=True)
    return rows


def allocation(snapshot: PortfolioSnapshot) -> dict[str, list[dict[str, Any]]]:
    """Allocation broken out four ways, plus cash as its own slice."""
    positions = snapshot.positions
    cash_total = sum(c.amount_base for c in snapshot.cash)

    by_asset_class = _bucket(
        positions,
        key=lambda p: p.asset_class,
        label=lambda k: ASSET_CLASS_LABELS.get(k, k.title()),
    )
    if cash_total:
        by_asset_class = _reweight(
            by_asset_class
            + [
                {
                    "key": "CASH_BALANCE",
                    "label": "Cash",
                    "value": round(cash_total, 2),
                    "weight_pct": 0.0,
                    "count": len(snapshot.cash),
                    "unrealized_pnl": 0.0,
                }
            ]
        )

    currency_rows = _bucket(positions, key=lambda p: p.currency)
    for balance in snapshot.cash:
        row = next((r for r in currency_rows if r["key"] == balance.currency), None)
        if row:
            row["value"] = round(row["value"] + balance.amount_base, 2)
        else:
            currency_rows.append(
                {
                    "key": balance.currency,
                    "label": balance.currency,
                    "value": round(balance.amount_base, 2),
                    "weight_pct": 0.0,
                    "count": 0,
                    "unrealized_pnl": 0.0,
                }
            )
    currency_rows = _reweight(currency_rows)

    return {
        "by_asset_class": by_asset_class,
        "by_sector": _bucket(positions, key=lambda p: p.sector),
        "by_security_type": _bucket(positions, key=lambda p: p.security_type),
        "by_currency": currency_rows,
        "by_country": _bucket(positions, key=lambda p: p.country or "Unknown"),
    }


def _reweight(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    total = sum(abs(r["value"]) for r in rows)
    for row in rows:
        row["weight_pct"] = round(abs(row["value"]) / total * 100.0, 4) if total else 0.0
    rows.sort(key=lambda r: abs(r["value"]), reverse=True)
    return rows


# --------------------------------------------------- group performance series

# Allocation dimension -> the Position attribute it groups on. Kept next to
# ``allocation()`` so the drill-down can never disagree with the bar the user
# actually clicked.
ALLOCATION_FIELDS = {
    "by_asset_class": "asset_class",
    "by_sector": "sector",
    "by_security_type": "security_type",
    "by_currency": "currency",
    "by_country": "country",
}

# The placeholder ``_bucket`` uses when a position has nothing in that field;
# ``positions_in_group`` has to spell it the same way or a drill-down on
# "Unclassified" would come back empty.
GROUP_PLACEHOLDER = {"by_country": "Unknown"}


def group_key(position: Position, dim: str) -> str:
    """The bucket name one position falls under, matching ``allocation()``."""
    field = ALLOCATION_FIELDS[dim]
    value = getattr(position, field, "") or ""
    return value or GROUP_PLACEHOLDER.get(dim, "Unclassified")


def positions_in_group(
    positions: Iterable[Position], dim: str, key: str
) -> list[Position]:
    if dim not in ALLOCATION_FIELDS:
        return []
    return [p for p in positions if group_key(p, dim) == key]


def value_series_for_positions(
    positions: list[Position],
    series_by_symbol: dict[str, list[dict]],
    days: int | None = None,
) -> dict[str, Any]:
    """Reprice one allocation group's holdings backwards through time.

    Today's quantities are held fixed and only the price moves, so the line
    answers "how did the shares I own now behave?" -- not "what did my account
    happen to be worth", which would need a holdings history none of the IBKR
    providers report. Every point is therefore a complete basket: the line
    starts only once *every* covered holding has a price, rather than ramping
    up as each one's history begins.

    The last point is scaled to match the group's actual market value, so the
    line ends on the same number the allocation bar shows instead of on the
    small drift between a provider's mark and a Yahoo close.
    """
    usable: list[tuple[Position, list[dict]]] = []
    missing: list[str] = []
    for position in positions:
        series = series_by_symbol.get(position.symbol) or []
        if len(series) >= 2:
            usable.append((position, sorted(series, key=lambda p: p["as_of"])))
        else:
            missing.append(position.symbol)

    empty = {
        "points": [],
        "start_value": 0.0,
        "end_value": 0.0,
        "return_pct": 0.0,
        "max_drawdown_pct": 0.0,
        "covered": len(usable),
        "total": len(positions),
        "missing": missing,
    }
    if not usable:
        return empty

    # A complete basket from the first date on which every holding is priced.
    start_date = max(series[0]["as_of"] for _, series in usable)
    dates = sorted(
        {
            point["as_of"]
            for _, series in usable
            for point in series
            if point["as_of"] >= start_date
        }
    )
    if days and dates:
        cutoff = (date.fromisoformat(dates[-1]) - timedelta(days=days)).isoformat()
        dates = [d for d in dates if d >= cutoff]
    if len(dates) < 2:
        empty["missing"] = missing
        return empty

    cursors = [0] * len(usable)
    values: list[float] = []
    for day in dates:
        total = 0.0
        for i, (position, series) in enumerate(usable):
            cursor = cursors[i]
            while cursor + 1 < len(series) and series[cursor + 1]["as_of"] <= day:
                cursor += 1
            cursors[i] = cursor
            if series[cursor]["as_of"] > day:
                continue
            total += (
                position.quantity
                * position.multiplier
                * position.fx_rate_to_base
                * series[cursor]["close"]
            )
        values.append(total)

    # Anchor the end of the line to the group's real market value.
    target = sum(p.market_value for p, _ in usable)
    factor = (target / values[-1]) if values[-1] else 1.0
    values = [v * factor for v in values]

    peak = values[0]
    max_dd = 0.0
    for value in values:
        peak = max(peak, value)
        if peak:
            max_dd = min(max_dd, value / peak - 1.0)

    points = [
        {"as_of": day, "value": round(value, 2)} for day, value in zip(dates, values)
    ]
    return {
        "points": points,
        "start_value": points[0]["value"],
        "end_value": points[-1]["value"],
        "return_pct": round((values[-1] / values[0] - 1.0) * 100.0, 4)
        if values[0]
        else 0.0,
        "max_drawdown_pct": round(max_dd * 100.0, 4),
        "covered": len(usable),
        "total": len(positions),
        "missing": missing,
    }


# ------------------------------------------------------------------- holdings


def ranked_positions(snapshot: PortfolioSnapshot) -> list[dict[str, Any]]:
    """Positions with portfolio weight attached, largest position first."""
    total = sum(abs(p.market_value) for p in snapshot.positions)
    rows = []
    for position in snapshot.positions:
        row = position.to_dict()
        row["weight_pct"] = (
            round(abs(position.market_value) / total * 100.0, 4) if total else 0.0
        )
        rows.append(row)
    rows.sort(key=lambda r: abs(r["market_value"]), reverse=True)
    return rows


def concentration(snapshot: PortfolioSnapshot) -> dict[str, Any]:
    """How lopsided is the book?

    ``hhi`` is the Herfindahl-Hirschman index over position weights, expressed
    on 0-10,000. Its reciprocal, ``effective_holdings``, reads as "this book
    behaves like N equally sized positions".
    """
    total = sum(abs(p.market_value) for p in snapshot.positions)
    if not total:
        return {
            "hhi": 0.0,
            "effective_holdings": 0.0,
            "top1_pct": 0.0,
            "top5_pct": 0.0,
            "top10_pct": 0.0,
            "position_count": 0,
        }

    weights = sorted(
        (abs(p.market_value) / total for p in snapshot.positions), reverse=True
    )
    hhi = sum((w * 100.0) ** 2 for w in weights)
    return {
        "hhi": round(hhi, 2),
        "effective_holdings": round(10_000.0 / hhi, 2) if hhi else 0.0,
        "top1_pct": round(weights[0] * 100.0, 2),
        "top5_pct": round(sum(weights[:5]) * 100.0, 2),
        "top10_pct": round(sum(weights[:10]) * 100.0, 2),
        "position_count": len(weights),
    }


def winners_and_losers(
    snapshot: PortfolioSnapshot, limit: int = 8
) -> dict[str, list[dict[str, Any]]]:
    rows = [
        {
            "symbol": p.symbol,
            "description": p.description,
            "unrealized_pnl": round(p.unrealized_pnl, 2),
            "unrealized_pnl_pct": round(p.unrealized_pnl_pct, 2),
            "market_value": round(p.market_value, 2),
        }
        for p in snapshot.positions
    ]
    ranked = sorted(rows, key=lambda r: r["unrealized_pnl"], reverse=True)
    return {
        "winners": [r for r in ranked if r["unrealized_pnl"] > 0][:limit],
        "losers": [r for r in reversed(ranked) if r["unrealized_pnl"] < 0][:limit],
    }


# ------------------------------------------------------------------ NAV series


def nav_metrics(points: list[NavPoint]) -> dict[str, Any]:
    """Return, volatility and drawdown from the NAV series.

    Returns are computed on the NAV itself, so deposits and withdrawals show up
    as performance. That is the honest caveat for any statement-derived series:
    it is a money-weighted picture, not a time-weighted one.
    """
    series = [p for p in sorted(points, key=lambda p: p.as_of) if p.nav]
    if len(series) < 2:
        return {
            "points": [p.to_dict() for p in series],
            "start_nav": series[0].nav if series else 0.0,
            "end_nav": series[-1].nav if series else 0.0,
            "total_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "max_drawdown_date": None,
            "volatility_annualized_pct": 0.0,
            "best_day_pct": 0.0,
            "worst_day_pct": 0.0,
            "observations": len(series),
            "caveat": "Not enough history yet -- sync again tomorrow to build the series.",
        }

    navs = [p.nav for p in series]
    daily_returns = [
        (navs[i] / navs[i - 1] - 1.0) for i in range(1, len(navs)) if navs[i - 1]
    ]

    peak = navs[0]
    max_dd = 0.0
    max_dd_date = series[0].as_of
    drawdown_series = []
    for point in series:
        peak = max(peak, point.nav)
        dd = (point.nav / peak - 1.0) if peak else 0.0
        drawdown_series.append({"as_of": point.as_of, "drawdown_pct": round(dd * 100.0, 4)})
        if dd < max_dd:
            max_dd = dd
            max_dd_date = point.as_of

    volatility = 0.0
    if len(daily_returns) > 1:
        mean = sum(daily_returns) / len(daily_returns)
        variance = sum((r - mean) ** 2 for r in daily_returns) / (
            len(daily_returns) - 1
        )
        volatility = math.sqrt(variance) * math.sqrt(TRADING_DAYS_PER_YEAR) * 100.0

    return {
        "points": [p.to_dict() for p in series],
        "drawdown": drawdown_series,
        "start_nav": round(navs[0], 2),
        "end_nav": round(navs[-1], 2),
        "start_date": series[0].as_of,
        "end_date": series[-1].as_of,
        "total_return_pct": round((navs[-1] / navs[0] - 1.0) * 100.0, 4)
        if navs[0]
        else 0.0,
        "max_drawdown_pct": round(max_dd * 100.0, 4),
        "max_drawdown_date": max_dd_date,
        "volatility_annualized_pct": round(volatility, 4),
        "best_day_pct": round(max(daily_returns) * 100.0, 4) if daily_returns else 0.0,
        "worst_day_pct": round(min(daily_returns) * 100.0, 4) if daily_returns else 0.0,
        "observations": len(series),
        "caveat": (
            "Return is money-weighted: deposits and withdrawals move the NAV line "
            "and are not stripped out."
        ),
    }


def trade_activity(snapshot: PortfolioSnapshot, months: int = 12) -> list[dict[str, Any]]:
    """Realized P&L and commissions grouped by month, oldest first."""
    buckets: dict[str, dict[str, float]] = defaultdict(
        lambda: {"realized_pnl": 0.0, "commission": 0.0, "trades": 0.0, "volume": 0.0}
    )
    for trade in snapshot.trades:
        month = trade.trade_date[:7]
        if len(month) != 7:
            continue
        bucket = buckets[month]
        bucket["realized_pnl"] += trade.realized_pnl
        bucket["commission"] += trade.commission
        bucket["trades"] += 1
        bucket["volume"] += abs(trade.quantity * trade.price)

    rows = [
        {
            "month": month,
            "realized_pnl": round(values["realized_pnl"], 2),
            "commission": round(values["commission"], 2),
            "trades": int(values["trades"]),
            "volume": round(values["volume"], 2),
        }
        for month, values in buckets.items()
    ]
    rows.sort(key=lambda r: r["month"])
    return rows[-months:]


# ----------------------------------------------------------------- top-level


def build_dashboard(
    snapshot: PortfolioSnapshot, nav_points: list[NavPoint] | None = None
) -> dict[str, Any]:
    """Assemble the single payload the frontend renders."""
    points = nav_points if nav_points else snapshot.nav_history
    return {
        "generated_at": date.today().isoformat(),
        "provider": snapshot.provider,
        "fetched_at": snapshot.fetched_at,
        "summary": snapshot.summary.to_dict(),
        "positions": ranked_positions(snapshot),
        "cash": [c.to_dict() for c in snapshot.cash],
        "trades": [t.to_dict() for t in snapshot.trades],
        "allocation": allocation(snapshot),
        "concentration": concentration(snapshot),
        "movers": winners_and_losers(snapshot),
        "nav": nav_metrics(points),
        "activity": trade_activity(snapshot),
        "warnings": list(snapshot.warnings),
    }


def _trade_dict(trade: Any) -> dict[str, Any]:
    if isinstance(trade, dict):
        return dict(trade)
    if hasattr(trade, "to_dict"):
        return trade.to_dict()
    return {
        "trade_date": getattr(trade, "trade_date", ""),
        "symbol": getattr(trade, "symbol", ""),
        "side": getattr(trade, "side", ""),
        "quantity": getattr(trade, "quantity", 0.0),
        "price": getattr(trade, "price", 0.0),
        "proceeds": getattr(trade, "proceeds", 0.0),
        "commission": getattr(trade, "commission", 0.0),
        "realized_pnl": getattr(trade, "realized_pnl", 0.0),
        "currency": getattr(trade, "currency", "USD"),
        "asset_class": getattr(trade, "asset_class", "STK"),
        "account_id": getattr(trade, "account_id", ""),
    }


def holding_trade_summary(
    symbol: str,
    quantity: float,
    all_trades: list[Any],
    splits: list[dict] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Split-adjusted trade markers, history table rows, and holding duration."""
    wanted = str(symbol or "").strip().upper()
    ref_today = today or date.today()
    raw_all = [_trade_dict(t) for t in (all_trades or [])]

    all_dates = [
        str(t.get("trade_date") or "").strip()
        for t in raw_all
        if str(t.get("trade_date") or "").strip()
    ]
    earliest_window_date = min(all_dates) if all_dates else None

    symbol_trades = [
        t
        for t in raw_all
        if str(t.get("symbol") or "").strip().upper() == wanted
        and str(t.get("trade_date") or "").strip()
    ]
    symbol_trades.sort(key=lambda t: str(t.get("trade_date") or ""))

    valid_splits = [
        s
        for s in (splits or [])
        if str(s.get("as_of") or "").strip() and float(s.get("ratio") or 0.0) > 0
    ]

    enriched: list[dict[str, Any]] = []
    buy_count = 0
    sell_count = 0
    last_buy_date: str | None = None
    net_adj_qty = 0.0

    for t in symbol_trades:
        t_date = str(t.get("trade_date") or "").strip()
        raw_qty = float(t.get("quantity") or 0.0)
        raw_price = float(t.get("price") or 0.0)
        raw_side = str(t.get("side") or "").strip().upper()
        norm_side = "SELL" if (raw_side.startswith("SELL") or raw_qty < 0) else "BUY"

        factor = 1.0
        for s in valid_splits:
            if str(s["as_of"]) > t_date:
                factor *= float(s["ratio"])

        abs_raw_qty = abs(raw_qty)
        adj_qty = abs_raw_qty * factor
        adj_price = (raw_price / factor) if factor > 0 else raw_price

        if norm_side == "BUY":
            buy_count += 1
            last_buy_date = t_date
            net_adj_qty += adj_qty
        else:
            sell_count += 1
            net_adj_qty -= adj_qty

        row = dict(t)
        row["side"] = norm_side
        row["adj_quantity"] = round(adj_qty, 4)
        row["adj_price"] = round(adj_price, 4)
        row["split_factor"] = round(factor, 6)
        enriched.append(row)

    eps = max(1e-4, abs(float(quantity)) * 1e-4)
    opening_qty = float(quantity) - net_adj_qty
    running = opening_qty if opening_qty > eps else 0.0
    held_since: str | None = None
    exact = opening_qty <= eps

    for row in enriched:
        t_date = str(row["trade_date"])
        adj_qty = float(row["adj_quantity"])
        if row["side"] == "BUY":
            if running <= eps and held_since is None:
                held_since = t_date
                exact = True
            running += adj_qty
        else:
            running = max(0.0, running - adj_qty)
            if running <= eps:
                held_since = None
                exact = True

    def _days_since(iso_date: str | None) -> int | None:
        if not iso_date:
            return None
        try:
            return max(0, (ref_today - date.fromisoformat(iso_date)).days)
        except ValueError:
            return None

    if exact and held_since:
        held_days = _days_since(held_since)
    else:
        exact = False
        held_since = earliest_window_date
        held_days = _days_since(earliest_window_date)

    # Aggregate same-day same-side fills into chart markers (oldest-first).
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in enriched:
        grouped[(str(row["trade_date"]), str(row["side"]))].append(row)

    markers: list[dict[str, Any]] = []
    for (m_date, m_side) in sorted(grouped.keys()):
        items = grouped[(m_date, m_side)]
        sum_adj_qty = sum(float(i["adj_quantity"]) for i in items)
        sum_raw_qty = sum(abs(float(i.get("quantity") or 0.0)) for i in items)
        avg_adj = (
            sum(float(i["adj_quantity"]) * float(i["adj_price"]) for i in items) / sum_adj_qty
            if sum_adj_qty > 0
            else 0.0
        )
        avg_raw = (
            sum(abs(float(i.get("quantity") or 0.0)) * float(i.get("price") or 0.0) for i in items)
            / sum_raw_qty
            if sum_raw_qty > 0
            else 0.0
        )
        markers.append(
            {
                "as_of": m_date,
                "side": m_side,
                "quantity": round(sum_adj_qty, 4),
                "raw_quantity": round(sum_raw_qty, 4),
                "avg_price": round(avg_adj, 4),
                "raw_avg_price": round(avg_raw, 4),
                "split_adjusted": any(abs(float(i["split_factor"]) - 1.0) > 1e-6 for i in items),
                "count": len(items),
            }
        )

    return {
        "holding_period": {
            "held_since": held_since,
            "exact": exact,
            "held_days": held_days,
            "earliest_window_date": earliest_window_date,
            "last_buy_date": last_buy_date,
            "buy_count": buy_count,
            "sell_count": sell_count,
        },
        "markers": markers,
        "trades": list(reversed(enriched)),
    }


def compute_ma_status(
    bars: list[dict], current_price: float | None = None
) -> dict[str, Any]:
    """Latest 50-day and 200-day simple moving averages and distance vs price."""
    closes = [float(b["close"]) for b in (bars or []) if b.get("close")]
    price = (
        float(current_price)
        if current_price and float(current_price) > 0
        else (closes[-1] if closes else None)
    )
    sma50 = round(sum(closes[-50:]) / 50.0, 4) if len(closes) >= 50 else None
    sma200 = round(sum(closes[-200:]) / 200.0, 4) if len(closes) >= 200 else None
    vs_sma50_pct = (
        round((price / sma50 - 1.0) * 100.0, 2) if price and sma50 else None
    )
    vs_sma200_pct = (
        round((price / sma200 - 1.0) * 100.0, 2) if price and sma200 else None
    )
    below_sma50 = (price < sma50) if price and sma50 else None
    below_sma200 = (price < sma200) if price and sma200 else None
    return {
        "price": round(price, 4) if price else None,
        "sma50": sma50,
        "sma200": sma200,
        "vs_sma50_pct": vs_sma50_pct,
        "vs_sma200_pct": vs_sma200_pct,
        "below_sma50": below_sma50,
        "below_sma200": below_sma200,
        "bars_count": len(closes),
        "as_of": bars[-1]["as_of"] if bars else None,
    }
