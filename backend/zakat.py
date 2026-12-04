"""Pure scholarly Zakat calculation engine for stocks, ETFs, REITs, and cash.

All functions in this module are pure and deterministic (no network or disk
I/O), mirroring ``backend/analytics.py``. It implements four mainstream
contemporary scholarly methodologies:

1. ``aaoifi_net`` — AAOIFI Shari'ah Standard No. 35 Net Zakatable Assets:
   ``max(0, Cash & ST Investments + Receivables + Inventory - Current Liabilities)``
   pro-rated to the investor's ownership share (per-share for ordinary stocks,
   market-cap ratio for ADRs / multi-share depository receipts), with proxy
   fallback for ETFs or holdings awaiting balance sheets.
2. ``cri_gross`` — Gross Liquid Assets / CRI (Joe Bradford / Zoya style):
   ``Cash & ST Investments + Receivables + Inventory`` without deducting
   current liabilities.
3. ``proxy`` — Scholarly Proxy Rule (default 30%, selectable 25% or custom):
   applies a fixed liquid-asset ratio to long-term stocks and equity ETFs.
4. ``market_value`` — Full Market Value (2.5% on 100% of market value):
   the standard treatment for active / short-term trading portfolios
   (``urud al-tijarah``) and a precautionary upper bound.

Gold / precious-metal ETFs are automatically treated as 100% zakatable
(bullion backing), while gold/silver miners are kept as ordinary equities.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

LUNAR_RATE = 0.025
SOLAR_RATE = 0.025775

VALID_METHODS = ("aaoifi_net", "cri_gross", "proxy", "market_value")
VALID_CALENDARS = ("lunar", "solar")
VALID_INTENTS = ("auto", "long_term", "active_trade", "gold_etf", "exempt")
VALID_NISAB_STANDARDS = ("gold", "silver")

DEFAULT_SETTINGS: dict[str, Any] = {
    "method": "aaoifi_net",
    "calendar": "lunar",
    "proxy_pct": 30.0,
    "include_cash": True,
    "nisab_standard": "gold",
}

GOLD_METAL_TICKERS = {
    "GLD",
    "GLDM",
    "IAU",
    "IAUM",
    "SGOL",
    "BAR",
    "OUNZ",
    "AAAU",
    "PHYS",
    "IGLN",
    "SGLN",
    "SGLD",
    "PHAU",
    "EGLN",
    "4GLD",
    "XGDU",
    "XGLD",
    "ZGLD",
    "GBS",
    "SLV",
    "SIVR",
    "PSLV",
    "ISLN",
    "PHAG",
    "PPLT",
    "PALL",
    "GLTR",
    "CEF",
}
_MINER_KEYWORDS = ("MINER", "MINERS", "MINING", "GDX", "GDXJ", "SIL", "SILJ", "RING", "GOAU")
_METAL_KEYWORDS = ("GOLD", "SILVER", "BULLION", "PLATINUM", "PALLADIUM", "PRECIOUS METAL")


def normalize_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize global Zakat settings with safe defaults."""
    data = raw if isinstance(raw, dict) else {}
    method = str(data.get("method") or DEFAULT_SETTINGS["method"]).strip().lower()
    if method not in VALID_METHODS:
        method = DEFAULT_SETTINGS["method"]

    calendar = str(data.get("calendar") or DEFAULT_SETTINGS["calendar"]).strip().lower()
    if calendar not in VALID_CALENDARS:
        calendar = DEFAULT_SETTINGS["calendar"]

    try:
        proxy_pct = float(data.get("proxy_pct", DEFAULT_SETTINGS["proxy_pct"]))
    except (TypeError, ValueError):
        proxy_pct = DEFAULT_SETTINGS["proxy_pct"]
    if proxy_pct != proxy_pct:  # NaN
        proxy_pct = DEFAULT_SETTINGS["proxy_pct"]
    proxy_pct = round(max(0.0, min(100.0, proxy_pct)), 2)

    include_cash = bool(data.get("include_cash", DEFAULT_SETTINGS["include_cash"]))

    nisab_standard = str(
        data.get("nisab_standard") or DEFAULT_SETTINGS["nisab_standard"]
    ).strip().lower()
    if nisab_standard not in VALID_NISAB_STANDARDS:
        nisab_standard = DEFAULT_SETTINGS["nisab_standard"]

    return {
        "method": method,
        "calendar": calendar,
        "proxy_pct": proxy_pct,
        "include_cash": include_cash,
        "nisab_standard": nisab_standard,
    }


def normalize_override(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate a per-holding override payload."""
    data = raw if isinstance(raw, dict) else {}
    intent = str(data.get("intent") or "auto").strip().lower()
    if intent not in VALID_INTENTS:
        raise ValueError(f"Unsupported intent {intent!r}.")

    custom_ratio_pct: float | None = None
    raw_ratio = data.get("custom_ratio_pct")
    if raw_ratio is not None and raw_ratio != "":
        try:
            custom_ratio_pct = float(raw_ratio)
        except (TypeError, ValueError) as exc:
            raise ValueError("custom_ratio_pct must be a number between 0 and 100.") from exc
        if custom_ratio_pct != custom_ratio_pct or custom_ratio_pct < 0 or custom_ratio_pct > 100:
            raise ValueError("custom_ratio_pct must be between 0 and 100.")
        custom_ratio_pct = round(custom_ratio_pct, 2)

    notes = str(data.get("notes") or "").strip()[:500]
    return {
        "intent": intent,
        "custom_ratio_pct": custom_ratio_pct,
        "notes": notes,
    }


def zakat_rate(calendar: str) -> float:
    return SOLAR_RATE if calendar == "solar" else LUNAR_RATE


def is_gold_or_metal_etf(symbol: str, description: str = "", security_type: str = "", asset_class: str = "") -> bool:
    """Detect physical/backed Gold or Precious-Metal ETFs (excluding miners)."""
    sym = str(symbol or "").strip().upper()
    desc = str(description or "").strip().upper()
    sec_type = str(security_type or "").strip().upper()
    cls = str(asset_class or "").strip().upper()

    if sym in GOLD_METAL_TICKERS:
        return True
    if not (sec_type == "ETF" or cls in {"ETF", "FUND"}):
        return False
    if any(word in desc for word in _MINER_KEYWORDS):
        return False
    return any(word in desc for word in _METAL_KEYWORDS)


def classify_position(position: dict[str, Any]) -> str:
    """Return ``gold_etf``, ``etf``, ``reit``, or ``stock``."""
    symbol = str(position.get("symbol") or "").strip().upper()
    desc = str(position.get("description") or "")
    sec_type = str(position.get("security_type") or "").strip().upper()
    cls = str(position.get("asset_class") or "").strip().upper()

    if is_gold_or_metal_etf(symbol, desc, sec_type, cls):
        return "gold_etf"
    if sec_type == "ETF" or cls in {"ETF", "FUND"}:
        return "etf"
    if sec_type == "REIT":
        return "reit"
    return "stock"


def aggregate_positions(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse multi-account rows sharing a ticker into one Zakat row per symbol."""
    grouped: dict[str, dict[str, Any]] = {}
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        sym = str(pos.get("symbol") or "").strip().upper()
        if not sym:
            continue
        qty = float(pos.get("quantity") or 0.0)
        mv = float(pos.get("market_value") or 0.0)
        if sym not in grouped:
            grouped[sym] = {
                "symbol": sym,
                "description": str(pos.get("description") or ""),
                "asset_class": str(pos.get("asset_class") or "STK").upper(),
                "security_type": str(pos.get("security_type") or "Unclassified"),
                "currency": str(pos.get("currency") or "USD").upper(),
                "exchange": str(pos.get("exchange") or ""),
                "sector": str(pos.get("sector") or "Unclassified"),
                "country": str(pos.get("country") or ""),
                "quantity": qty,
                "market_value": mv,
                "mark_price": float(pos.get("mark_price") or 0.0),
            }
        else:
            existing = grouped[sym]
            existing["quantity"] += qty
            existing["market_value"] += mv
            if existing["quantity"] > 0:
                existing["mark_price"] = existing["market_value"] / existing["quantity"]
    return list(grouped.values())


def requires_fundamentals(
    position: dict[str, Any], override: dict[str, Any] | None = None
) -> bool:
    """True when the holding is a stock or REIT that uses corporate balance sheets."""
    category = classify_position(position)
    if category not in {"stock", "reit"}:
        return False
    if override:
        intent = override.get("intent", "auto")
        if intent in {"exempt", "active_trade", "gold_etf"}:
            return False
        if override.get("custom_ratio_pct") is not None:
            return False
    return True


def compute_hawl_hints(
    positions: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    *,
    calendar: str = "lunar",
    today: date | None = None,
) -> dict[str, dict[str, Any]]:
    """Inspect synced BUY trades to flag holdings bought or added within 1 Hawl."""
    ref_day = today or date.today()
    hawl_days = 354 if calendar == "lunar" else 365
    cutoff = (ref_day - timedelta(days=hawl_days)).isoformat()

    if not trades:
        return {
            p["symbol"]: {
                "status": "unknown",
                "label": "No trade history",
                "recent_buy_qty": 0.0,
                "latest_buy_date": None,
            }
            for p in positions
        }

    recent_qty: dict[str, float] = {}
    latest_buy: dict[str, str] = {}
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        sym = str(trade.get("symbol") or "").strip().upper()
        side = str(trade.get("side") or "").strip().upper()
        qty = abs(float(trade.get("quantity") or 0.0))
        t_date = str(trade.get("trade_date") or "").strip()
        if not sym or qty <= 0:
            continue
        if side in {"BUY", "B", "BOT"} or float(trade.get("quantity") or 0.0) > 0:
            if t_date >= cutoff:
                recent_qty[sym] = recent_qty.get(sym, 0.0) + qty
                if sym not in latest_buy or t_date > latest_buy[sym]:
                    latest_buy[sym] = t_date

    hints: dict[str, dict[str, Any]] = {}
    for pos in positions:
        sym = pos["symbol"]
        held = float(pos.get("quantity") or 0.0)
        bought = recent_qty.get(sym, 0.0)
        last_date = latest_buy.get(sym)
        if bought <= 0 or held <= 0:
            hints[sym] = {
                "status": "full_hawl",
                "label": ">= 1 yr (no recent buys)",
                "recent_buy_qty": 0.0,
                "latest_buy_date": None,
            }
        elif bought >= held * 0.99:
            hints[sym] = {
                "status": "recent_buy",
                "label": "< 1 yr (bought recently)",
                "recent_buy_qty": round(bought, 4),
                "latest_buy_date": last_date,
            }
        else:
            hints[sym] = {
                "status": "partial_hawl",
                "label": "Added < 1 yr",
                "recent_buy_qty": round(bought, 4),
                "latest_buy_date": last_date,
            }
    return hints


def _balance_sheet_zakatable(
    position: dict[str, Any],
    fundamental: dict[str, Any],
    *,
    method: str,
) -> dict[str, Any] | None:
    """Compute zakatable amount from cached balance-sheet data, or None if unusable."""
    if fundamental.get("status") != "ok":
        return None
    data = fundamental.get("data") or {}
    if not isinstance(data, dict) or not data:
        return None

    fx_to_base = data.get("fx_to_base")
    if fx_to_base is None or float(fx_to_base) <= 0:
        return None
    fx = float(fx_to_base)

    cash = max(0.0, float(data.get("cash_and_st_investments") or 0.0))
    receivables = max(0.0, float(data.get("receivables") or 0.0))
    inventory = max(0.0, float(data.get("inventory") or 0.0))
    cri = cash + receivables + inventory
    used_ca_fallback = False
    if cri == 0.0 and data.get("used_current_assets_fallback") and data.get("current_assets"):
        cri = max(0.0, float(data["current_assets"]))
        used_ca_fallback = True

    liabilities = max(0.0, float(data.get("current_liabilities") or 0.0))
    if method == "aaoifi_net":
        raw_pool = cri - liabilities
        floored = raw_pool < 0
        pool_rep = max(0.0, raw_pool)
    else:  # cri_gross
        raw_pool = cri
        floored = False
        pool_rep = max(0.0, cri)

    shares = data.get("shares_outstanding")
    mcap = data.get("market_cap")
    mcap_fx = data.get("market_cap_fx_to_base")
    sec_type = str(position.get("security_type") or "").strip().upper()
    qty = float(position.get("quantity") or 0.0)
    mv = float(position.get("market_value") or 0.0)

    # Decide between exact per-share ownership and Market-Cap Ratio (mandatory
    # for ADRs / NY Reg Shares where 1 depository receipt != 1 ordinary share).
    use_mcap_ratio = False
    has_valid_mcap = bool(mcap and float(mcap) > 0 and mcap_fx and float(mcap_fx) > 0)
    if sec_type in {"ADR", "NY REG SHRS"} and has_valid_mcap:
        use_mcap_ratio = True
    elif shares and float(shares) > 0 and has_valid_mcap and mv > 0 and qty > 0:
        implied_mcap = float(shares) * (mv / qty)
        reported_mcap_base = float(mcap) * float(mcap_fx)
        if reported_mcap_base > 0 and abs(implied_mcap - reported_mcap_base) / reported_mcap_base > 0.15:
            use_mcap_ratio = True

    if use_mcap_ratio and has_valid_mcap:
        pool_base = pool_rep * fx
        mcap_base = float(mcap) * float(mcap_fx)
        zakatable = mv * (pool_base / mcap_base) if mv > 0 else 0.0
        mode = "market_cap_ratio"
    elif shares and float(shares) > 0:
        per_share_base = (pool_rep / float(shares)) * fx
        zakatable = max(0.0, per_share_base * qty)
        mode = "per_share"
    elif has_valid_mcap:
        pool_base = pool_rep * fx
        mcap_base = float(mcap) * float(mcap_fx)
        zakatable = mv * (pool_base / mcap_base) if mv > 0 else 0.0
        mode = "market_cap_ratio"
    else:
        return None

    return {
        "zakatable_amount": zakatable,
        "valuation_mode": mode,
        "floored_at_zero": floored,
        "raw_pool_rep": raw_pool,
        "pool_rep": pool_rep,
        "cri_rep": cri,
        "cash_and_st_investments": cash,
        "receivables": receivables,
        "inventory": inventory,
        "current_liabilities": liabilities,
        "shares_outstanding": float(shares) if shares else None,
        "market_cap": float(mcap) if mcap else None,
        "market_cap_currency": data.get("market_cap_currency") or data.get("currency"),
        "market_cap_fx_to_base": float(mcap_fx) if mcap_fx else None,
        "fx_to_base": fx,
        "reporting_currency": data.get("currency") or fundamental.get("currency") or "",
        "period_end": data.get("period_end") or fundamental.get("period_end") or "",
        "frequency": data.get("frequency") or "",
        "yahoo_ticker": data.get("ticker") or fundamental.get("ticker") or "",
        "used_current_assets_fallback": used_ca_fallback,
    }


def calculate_holding_zakat(
    position: dict[str, Any],
    *,
    method: str,
    rate: float,
    proxy_pct: float,
    fundamental: dict[str, Any] | None = None,
    override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Calculate Zakat and full audit trail for one aggregated holding."""
    mv = max(0.0, float(position.get("market_value") or 0.0))
    category = classify_position(position)
    ovr = override or {}
    intent = str(ovr.get("intent") or "auto").lower()
    custom_ratio = ovr.get("custom_ratio_pct")
    notes = str(ovr.get("notes") or "")

    # Resolve effective intent.
    if intent == "auto":
        effective_intent = "gold_etf" if category == "gold_etf" else "long_term"
    else:
        effective_intent = intent

    basis = "proxy"
    basis_label = ""
    bs_detail: dict[str, Any] | None = None

    if effective_intent == "exempt":
        zakatable = 0.0
        basis = "exempt"
        basis_label = "Exempt (manual)"
    elif custom_ratio is not None:
        ratio = float(custom_ratio) / 100.0
        zakatable = mv * ratio
        basis = "custom_ratio"
        basis_label = f"Custom {float(custom_ratio):.1f}%"
    elif effective_intent == "active_trade":
        zakatable = mv
        basis = "active_trade"
        basis_label = "Active trade · 100%"
    elif effective_intent == "gold_etf":
        zakatable = mv
        basis = "gold_etf"
        basis_label = "Gold/Metal ETF · 100%"
    elif method == "market_value":
        zakatable = mv
        basis = "market_value"
        basis_label = "Market value · 100%"
    elif method == "proxy":
        zakatable = mv * (proxy_pct / 100.0)
        basis = "proxy"
        basis_label = f"Proxy {proxy_pct:g}%"
    else:
        # Look-through methods: aaoifi_net or cri_gross
        if category == "etf":
            zakatable = mv * (proxy_pct / 100.0)
            basis = "etf_proxy"
            basis_label = f"ETF · {proxy_pct:g}% proxy"
        else:
            parsed = _balance_sheet_zakatable(position, fundamental or {}, method=method)
            if parsed is not None:
                zakatable = parsed["zakatable_amount"]
                bs_detail = parsed
                period = parsed["period_end"]
                if parsed["floored_at_zero"]:
                    basis = "balance_sheet_zero"
                    basis_label = f"Net ≤ 0 ({period})" if period else "Net ≤ 0"
                else:
                    basis = "balance_sheet"
                    basis_label = f"Balance sheet ({period})" if period else "Balance sheet"
            else:
                zakatable = mv * (proxy_pct / 100.0)
                f_status = (fundamental or {}).get("status")
                if f_status == "error":
                    basis = "proxy_error"
                    basis_label = f"No filing · {proxy_pct:g}% proxy"
                else:
                    basis = "proxy_pending"
                    basis_label = f"Pending · {proxy_pct:g}% proxy"

    effective_ratio_pct = (zakatable / mv * 100.0) if mv > 0 else 0.0
    zakat_due = zakatable * rate

    return {
        "symbol": position["symbol"],
        "description": position.get("description", ""),
        "asset_class": position.get("asset_class", "STK"),
        "security_type": position.get("security_type", "Unclassified"),
        "category": category,
        "currency": position.get("currency", "USD"),
        "exchange": position.get("exchange", ""),
        "quantity": round(float(position.get("quantity") or 0.0), 4),
        "mark_price": round(float(position.get("mark_price") or 0.0), 4),
        "market_value": round(mv, 2),
        "intent": intent,
        "effective_intent": effective_intent,
        "custom_ratio_pct": custom_ratio,
        "notes": notes,
        "basis": basis,
        "basis_label": basis_label,
        "effective_ratio_pct": round(effective_ratio_pct, 2),
        "zakatable_amount": round(zakatable, 2),
        "zakat_due": round(zakat_due, 2),
        "balance_sheet": bs_detail,
        "fundamental_status": (fundamental or {}).get("status", "missing" if category in {"stock", "reit"} else "not_applicable"),
        "fundamental_error": (fundamental or {}).get("error", ""),
    }


def build_zakat_report(
    snapshot_dict: dict[str, Any],
    *,
    settings: dict[str, Any] | None = None,
    fundamentals: dict[str, dict[str, Any]] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
    nisab: dict[str, Any] | None = None,
    scorecard_items: dict[str, dict[str, Any]] | None = None,
    worker_status: dict[str, Any] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Compute the full portfolio Zakat report + 4-method comparison."""
    cfg = normalize_settings(settings)
    rate = zakat_rate(cfg["calendar"])
    funds = fundamentals or {}
    ovrs = overrides or {}
    sc_items = scorecard_items or {}

    base_currency = str(
        snapshot_dict.get("base_currency")
        or (snapshot_dict.get("summary") or {}).get("base_currency")
        or "USD"
    ).upper()

    positions = aggregate_positions(snapshot_dict.get("positions") or [])
    hawl_hints = compute_hawl_hints(
        positions,
        snapshot_dict.get("trades") or [],
        calendar=cfg["calendar"],
        today=today,
    )

    rows: list[dict[str, Any]] = []
    non_compliant: list[str] = []
    for pos in positions:
        sym = pos["symbol"]
        row = calculate_holding_zakat(
            pos,
            method=cfg["method"],
            rate=rate,
            proxy_pct=cfg["proxy_pct"],
            fundamental=funds.get(sym),
            override=ovrs.get(sym),
        )
        row["hawl"] = hawl_hints.get(sym, {"status": "unknown", "label": "No trade history"})
        sc = sc_items.get(sym) or {}
        sharia = sc.get("sharia")
        row["sharia"] = sharia
        if sharia == "fail":
            non_compliant.append(sym)
        rows.append(row)

    rows.sort(key=lambda r: (-r["zakat_due"], -r["market_value"], r["symbol"]))

    # Cash Zakat
    cash_rows: list[dict[str, Any]] = []
    for c in snapshot_dict.get("cash") or []:
        if not isinstance(c, dict):
            continue
        amt_base = float(c.get("amount_base") or 0.0)
        zakatable_cash = max(0.0, amt_base) if cfg["include_cash"] else 0.0
        cash_rows.append(
            {
                "currency": str(c.get("currency") or base_currency).upper(),
                "amount": round(float(c.get("amount") or 0.0), 2),
                "amount_base": round(amt_base, 2),
                "zakatable_amount": round(zakatable_cash, 2),
                "zakat_due": round(zakatable_cash * rate, 2),
            }
        )
    cash_rows.sort(key=lambda r: -r["amount_base"])

    stocks_market_value = round(sum(r["market_value"] for r in rows), 2)
    stocks_zakatable = round(sum(r["zakatable_amount"] for r in rows), 2)
    stocks_zakat = round(sum(r["zakat_due"] for r in rows), 2)

    cash_market_value = round(sum(max(0.0, r["amount_base"]) for r in cash_rows), 2)
    cash_zakatable = round(sum(r["zakatable_amount"] for r in cash_rows), 2)
    cash_zakat = round(sum(r["zakat_due"] for r in cash_rows), 2)

    total_zakatable = round(stocks_zakatable + cash_zakatable, 2)
    total_zakat = round(stocks_zakat + cash_zakat, 2)
    total_wealth = round(stocks_market_value + (cash_market_value if cfg["include_cash"] else 0.0), 2)
    effective_portfolio_ratio = (
        round((stocks_zakatable / stocks_market_value) * 100.0, 2)
        if stocks_market_value > 0
        else 0.0
    )

    # 4-method comparison strip
    comparison: dict[str, dict[str, Any]] = {}
    for m in VALID_METHODS:
        m_stocks_zakatable = 0.0
        m_stocks_zakat = 0.0
        for pos in positions:
            sym = pos["symbol"]
            calc = calculate_holding_zakat(
                pos,
                method=m,
                rate=rate,
                proxy_pct=cfg["proxy_pct"],
                fundamental=funds.get(sym),
                override=ovrs.get(sym),
            )
            m_stocks_zakatable += calc["zakatable_amount"]
            m_stocks_zakat += calc["zakat_due"]
        m_total_zakatable = round(m_stocks_zakatable + cash_zakatable, 2)
        m_total_zakat = round(m_stocks_zakat + cash_zakat, 2)
        comparison[m] = {
            "method": m,
            "stocks_zakatable": round(m_stocks_zakatable, 2),
            "stocks_zakat": round(m_stocks_zakat, 2),
            "total_zakatable": m_total_zakatable,
            "total_zakat": m_total_zakat,
            "effective_ratio_pct": round(
                (m_stocks_zakatable / stocks_market_value) * 100.0, 2
            )
            if stocks_market_value > 0
            else 0.0,
        }

    # Nisab evaluation
    nisab_info: dict[str, Any] = {
        "standard": cfg["nisab_standard"],
        "available": False,
        "gold_nisab": None,
        "silver_nisab": None,
        "threshold": None,
        "gold_oz_usd": None,
        "silver_oz_usd": None,
        "above_nisab": None,
        "fetched_at": None,
    }
    if nisab and nisab.get("gold_nisab") and nisab.get("silver_nisab"):
        gold_n = float(nisab["gold_nisab"])
        silver_n = float(nisab["silver_nisab"])
        threshold = gold_n if cfg["nisab_standard"] == "gold" else silver_n
        nisab_info.update(
            {
                "available": True,
                "gold_nisab": round(gold_n, 2),
                "silver_nisab": round(silver_n, 2),
                "threshold": round(threshold, 2),
                "gold_oz_usd": nisab.get("gold_oz_usd"),
                "silver_oz_usd": nisab.get("silver_oz_usd"),
                "above_nisab": total_zakatable >= threshold,
                "fetched_at": nisab.get("fetched_at"),
            }
        )

    return {
        "base_currency": base_currency,
        "provider": snapshot_dict.get("provider", ""),
        "fetched_at": snapshot_dict.get("fetched_at"),
        "settings": cfg,
        "rate": rate,
        "rate_pct": round(rate * 100.0, 4),
        "nisab": nisab_info,
        "summary": {
            "total_wealth": total_wealth,
            "stocks_market_value": stocks_market_value,
            "stocks_zakatable": stocks_zakatable,
            "stocks_zakat": stocks_zakat,
            "effective_stocks_ratio_pct": effective_portfolio_ratio,
            "cash_market_value": cash_market_value,
            "cash_zakatable": cash_zakatable,
            "cash_zakat": cash_zakat,
            "total_zakatable": total_zakatable,
            "total_zakat": total_zakat,
            "holding_count": len(rows),
            "override_count": sum(
                1 for r in rows if r["intent"] != "auto" or r["custom_ratio_pct"] is not None
            ),
            "non_compliant_symbols": sorted(non_compliant),
        },
        "comparison": comparison,
        "positions": rows,
        "cash": cash_rows,
        "worker": worker_status
        or {"status": "idle", "done": len(rows), "total": len(rows)},
    }
