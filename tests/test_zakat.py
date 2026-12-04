"""Tests for Zakat calculation engine, fundamentals parser, persistence, and API."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import zakat
from backend.config import Settings
from backend.models import AccountSummary, CashBalance, PortfolioSnapshot, Position, Trade
from backend.providers import fundamentals as fund_provider
from backend.providers.base import ProviderError
from backend.service import DashboardService
from backend.store import SnapshotStore
from backend.zakat_service import ZakatService


def _pos(
    symbol: str,
    *,
    qty: float = 100.0,
    mv: float = 10000.0,
    sec_type: str = "COMMON",
    asset_class: str = "STK",
    currency: str = "USD",
    exchange: str = "NASDAQ",
    desc: str = "",
) -> dict:
    return {
        "symbol": symbol,
        "description": desc or f"{symbol} CORP",
        "asset_class": asset_class,
        "security_type": sec_type,
        "currency": currency,
        "exchange": exchange,
        "quantity": qty,
        "mark_price": mv / qty if qty else 0.0,
        "market_value": mv,
    }


def _fund(
    symbol: str,
    *,
    cash: float = 1000.0,
    rec: float = 500.0,
    inv: float = 500.0,
    liab: float = 800.0,
    shares: float = 1000.0,
    mcap: float | None = None,
    currency: str = "USD",
    fx: float = 1.0,
    mcap_ccy: str | None = None,
    mcap_fx: float | None = None,
    period_end: str = "2026-09-30",
) -> dict:
    return {
        "symbol": symbol,
        "ticker": symbol,
        "status": "ok",
        "period_end": period_end,
        "currency": currency,
        "data": {
            "ticker": symbol,
            "period_end": period_end,
            "frequency": "quarterly",
            "currency": currency,
            "base_currency": "USD",
            "fx_to_base": fx,
            "cash_and_st_investments": cash,
            "receivables": rec,
            "inventory": inv,
            "current_liabilities": liab,
            "shares_outstanding": shares,
            "market_cap": mcap,
            "market_cap_currency": mcap_ccy or currency,
            "market_cap_fx_to_base": mcap_fx if mcap_fx is not None else fx,
        },
        "error": "",
        "fetched_at": "2026-11-20T00:00:00+00:00",
    }


# ------------------------------------------------------------------ pure math


def test_aaoifi_net_per_share_and_cri_gross_differ_by_liabilities():
    pos = _pos("NVDA", qty=100, mv=10000.0)
    # CRI = 1000 + 500 + 500 = 2000; Liab = 800; Net = 1200 across 1000 shares -> $1.20/sh -> $120 zakatable
    f = _fund("NVDA", cash=1000, rec=500, inv=500, liab=800, shares=1000)

    net_row = zakat.calculate_holding_zakat(
        pos, method="aaoifi_net", rate=zakat.LUNAR_RATE, proxy_pct=30.0, fundamental=f
    )
    assert net_row["zakatable_amount"] == pytest.approx(120.0)
    assert net_row["zakat_due"] == pytest.approx(3.0)
    assert net_row["basis"] == "balance_sheet"

    # CRI Gross = 2000 across 1000 shares -> $2.00/sh -> $200 zakatable
    gross_row = zakat.calculate_holding_zakat(
        pos, method="cri_gross", rate=zakat.LUNAR_RATE, proxy_pct=30.0, fundamental=f
    )
    assert gross_row["zakatable_amount"] == pytest.approx(200.0)
    assert gross_row["zakat_due"] == pytest.approx(5.0)


def test_negative_working_capital_floors_at_zero_and_never_offsets_others():
    snap = {
        "base_currency": "USD",
        "positions": [
            _pos("DEBTY", qty=100, mv=10000.0),
            _pos("CASHY", qty=100, mv=10000.0),
        ],
        "cash": [],
        "trades": [],
    }
    funds = {
        # CRI = 500, Liab = 2000 -> -1500, must floor at 0 (not subtract $150 from CASHY)
        "DEBTY": _fund("DEBTY", cash=500, rec=0, inv=0, liab=2000, shares=1000),
        "CASHY": _fund("CASHY", cash=2000, rec=0, inv=0, liab=0, shares=1000),
    }
    report = zakat.build_zakat_report(
        snap, settings={"method": "aaoifi_net", "include_cash": False}, fundamentals=funds
    )
    by_sym = {r["symbol"]: r for r in report["positions"]}
    assert by_sym["DEBTY"]["zakatable_amount"] == 0.0
    assert by_sym["DEBTY"]["basis"] == "balance_sheet_zero"
    assert by_sym["CASHY"]["zakatable_amount"] == pytest.approx(200.0)
    assert report["summary"]["stocks_zakatable"] == pytest.approx(200.0)
    assert report["summary"]["stocks_zakat"] == pytest.approx(5.0)


def test_proxy_and_market_value_and_solar_calendar_rates():
    pos = _pos("MSFT", qty=10, mv=10000.0)
    proxy_25 = zakat.calculate_holding_zakat(
        pos, method="proxy", rate=zakat.LUNAR_RATE, proxy_pct=25.0
    )
    assert proxy_25["zakatable_amount"] == pytest.approx(2500.0)
    assert proxy_25["zakat_due"] == pytest.approx(62.5)

    mval_solar = zakat.calculate_holding_zakat(
        pos, method="market_value", rate=zakat.SOLAR_RATE, proxy_pct=30.0
    )
    assert mval_solar["zakatable_amount"] == pytest.approx(10000.0)
    assert mval_solar["zakat_due"] == pytest.approx(257.75)


def test_eur_balance_sheet_uses_fx_to_base_currency():
    pos = _pos("ASML", qty=10, mv=10800.0, currency="EUR", exchange="AEB")
    # Net = 1000 EUR across 1000 shares = 1 EUR/sh; fx=1.08 USD/EUR -> $1.08/sh * 10 = $10.80
    f = _fund("ASML", cash=1500, rec=0, inv=0, liab=500, shares=1000, currency="EUR", fx=1.08)
    row = zakat.calculate_holding_zakat(
        pos, method="aaoifi_net", rate=zakat.LUNAR_RATE, proxy_pct=30.0, fundamental=f
    )
    assert row["zakatable_amount"] == pytest.approx(10.80)


def test_adr_uses_market_cap_ratio_to_avoid_share_ratio_distortion():
    # Suppose 1 ADR = 5 ordinary shares. Balance sheet reports 5000 ordinary shares,
    # Net pool = 1000 TWD, FX = 0.03 USD/TWD ($30 USD total pool), Market Cap = $300 USD.
    # Holding $100 of ADRs (1 ADR at $100) owns 1/3 of the company -> $10 zakatable (NOT $0.06!).
    pos = _pos("TSM", qty=1, mv=100.0, sec_type="ADR", exchange="NYSE")
    f = _fund(
        "TSM",
        cash=1500.0,
        rec=0.0,
        inv=0.0,
        liab=500.0,
        shares=5000.0,
        mcap=300.0,
        currency="TWD",
        fx=0.03,
        mcap_ccy="USD",
        mcap_fx=1.0,
    )
    row = zakat.calculate_holding_zakat(
        pos, method="aaoifi_net", rate=zakat.LUNAR_RATE, proxy_pct=30.0, fundamental=f
    )
    assert row["balance_sheet"]["valuation_mode"] == "market_cap_ratio"
    assert row["zakatable_amount"] == pytest.approx(10.0)
    assert row["zakat_due"] == pytest.approx(0.25)


def test_gold_etf_auto_detected_as_100_pct_but_gold_miner_is_equity():
    gld = _pos("GLD", qty=10, mv=3000.0, sec_type="ETF", desc="SPDR GOLD SHARES")
    igln = _pos("IGLN", qty=10, mv=2000.0, sec_type="ETF", desc="ISHARES PHYSICAL GOLD ETC")
    gdx = _pos("GDX", qty=10, mv=1000.0, sec_type="ETF", desc="VANECK GOLD MINERS ETF")
    cspx = _pos("CSPX", qty=10, mv=10000.0, sec_type="ETF", desc="ISHARES CORE S&P 500 UCITS ETF")

    assert zakat.classify_position(gld) == "gold_etf"
    assert zakat.classify_position(igln) == "gold_etf"
    assert zakat.classify_position(gdx) == "etf"
    assert zakat.classify_position(cspx) == "etf"

    gld_row = zakat.calculate_holding_zakat(
        gld, method="aaoifi_net", rate=zakat.LUNAR_RATE, proxy_pct=30.0
    )
    assert gld_row["zakatable_amount"] == pytest.approx(3000.0)
    assert gld_row["basis"] == "gold_etf"

    cspx_row = zakat.calculate_holding_zakat(
        cspx, method="aaoifi_net", rate=zakat.LUNAR_RATE, proxy_pct=30.0
    )
    assert cspx_row["zakatable_amount"] == pytest.approx(3000.0)
    assert cspx_row["basis"] == "etf_proxy"


def test_per_stock_overrides_and_cash_and_nisab_comparison():
    snap = {
        "base_currency": "USD",
        "positions": [
            _pos("AAPL", qty=10, mv=1000.0),
            _pos("NVDA", qty=10, mv=1000.0),
            _pos("TSLA", qty=10, mv=1000.0),
        ],
        "cash": [{"currency": "USD", "amount": 5000.0, "amount_base": 5000.0}],
        "trades": [],
    }
    overrides = {
        "AAPL": {"intent": "exempt", "custom_ratio_pct": None, "notes": "Hawl not met"},
        "NVDA": {"intent": "active_trade", "custom_ratio_pct": None, "notes": "Swing trade"},
        "TSLA": {"intent": "long_term", "custom_ratio_pct": 15.0, "notes": "Manual ratio"},
    }
    nisab = {"gold_nisab": 7000.0, "silver_nisab": 600.0, "gold_oz_usd": 2560.0, "silver_oz_usd": 31.0}
    report = zakat.build_zakat_report(
        snap,
        settings={"method": "aaoifi_net", "include_cash": True, "nisab_standard": "gold"},
        overrides=overrides,
        nisab=nisab,
        scorecard_items={"TSLA": {"sharia": "fail"}},
    )
    by_sym = {r["symbol"]: r for r in report["positions"]}
    assert by_sym["AAPL"]["zakatable_amount"] == 0.0
    assert by_sym["NVDA"]["zakatable_amount"] == 1000.0
    assert by_sym["TSLA"]["zakatable_amount"] == 150.0
    assert report["summary"]["cash_zakatable"] == 5000.0
    assert report["summary"]["total_zakatable"] == pytest.approx(6150.0)
    assert report["summary"]["total_zakat"] == pytest.approx(6150.0 * 0.025)
    assert report["nisab"]["above_nisab"] is False  # 6150 < 7000 gold nisab
    assert report["summary"]["non_compliant_symbols"] == ["TSLA"]
    assert set(report["comparison"].keys()) == set(zakat.VALID_METHODS)


def test_hawl_hints_from_trade_history():
    positions = [
        _pos("OLD", qty=50, mv=5000),
        _pos("NEW", qty=50, mv=5000),
        _pos("ADDED", qty=50, mv=5000),
    ]
    trades = [
        {"symbol": "OLD", "side": "BUY", "quantity": 50, "trade_date": "2024-01-10"},
        {"symbol": "NEW", "side": "BUY", "quantity": 50, "trade_date": "2026-09-01"},
        {"symbol": "ADDED", "side": "BUY", "quantity": 20, "trade_date": "2026-10-01"},
    ]
    hints = zakat.compute_hawl_hints(positions, trades, calendar="lunar", today=date(2026, 11, 22))
    assert hints["OLD"]["status"] == "full_hawl"
    assert hints["NEW"]["status"] == "recent_buy"
    assert hints["ADDED"]["status"] == "partial_hawl"


# ------------------------------------------------------- Yahoo parser & Nisab


def test_yahoo_timeseries_parser_selects_latest_quarterly_period():
    payload = {
        "timeseries": {
            "result": [
                {
                    "meta": {"type": ["quarterlyCashCashEquivalentsAndShortTermInvestments"]},
                    "quarterlyCashCashEquivalentsAndShortTermInvestments": [
                        {"asOfDate": "2026-03-31", "currencyCode": "USD", "reportedValue": {"raw": 100.0}},
                        {"asOfDate": "2026-06-30", "currencyCode": "USD", "reportedValue": {"raw": 150.0}},
                    ],
                },
                {
                    "meta": {"type": ["quarterlyAccountsReceivable"]},
                    "quarterlyAccountsReceivable": [
                        {"asOfDate": "2026-06-30", "currencyCode": "USD", "reportedValue": {"raw": 40.0}},
                    ],
                },
                {
                    "meta": {"type": ["quarterlyCurrentLiabilities"]},
                    "quarterlyCurrentLiabilities": [
                        {"asOfDate": "2026-06-30", "currencyCode": "USD", "reportedValue": {"raw": 60.0}},
                    ],
                },
                {
                    "meta": {"type": ["quarterlyOrdinarySharesNumber"]},
                    "quarterlyOrdinarySharesNumber": [
                        {"asOfDate": "2026-06-30", "currencyCode": "USD", "reportedValue": {"raw": 1000.0}},
                    ],
                },
                {
                    "meta": {"type": ["trailingMarketCap"]},
                    "trailingMarketCap": [
                        {"asOfDate": "2026-11-20", "currencyCode": "USD", "reportedValue": {"raw": 5000.0}},
                    ],
                },
            ]
        }
    }
    parsed = fund_provider.parse_timeseries_balance_sheet("NVDA", payload)
    assert parsed["period_end"] == "2026-06-30"
    assert parsed["frequency"] == "quarterly"
    assert parsed["cash_and_st_investments"] == 150.0
    assert parsed["receivables"] == 40.0
    assert parsed["inventory"] == 0.0
    assert parsed["current_liabilities"] == 60.0
    assert parsed["shares_outstanding"] == 1000.0
    assert parsed["market_cap"] == 5000.0


def test_fetch_nisab_prices_computes_85g_gold_and_595g_silver_in_eur():
    def fake_get(url: str, _params=None):
        if "GC=F" in url:
            return {"chart": {"result": [{"meta": {"currency": "USD", "regularMarketPrice": 3110.34768, "regularMarketTime": 1795000000}}]}}
        if "SI=F" in url:
            return {"chart": {"result": [{"meta": {"currency": "USD", "regularMarketPrice": 31.1034768, "regularMarketTime": 1795000000}}]}}
        if "USDEUR=X" in url:
            return {"chart": {"result": [{"meta": {"currency": "EUR", "regularMarketPrice": 0.9, "regularMarketTime": 1795000000}}]}}
        raise AssertionError(f"Unexpected URL {url}")

    res = fund_provider.fetch_nisab_prices("EUR", get_json=fake_get)
    # 3110.34768 / 31.1034768 = $100/g * 0.9 = 90 EUR/g * 85g = 7650 EUR
    assert res["gold_nisab"] == pytest.approx(7650.0)
    # 31.1034768 / 31.1034768 = $1/g * 0.9 = 0.9 EUR/g * 595g = 535.5 EUR
    assert res["silver_nisab"] == pytest.approx(535.5)


# ------------------------------------------------------- store & worker service


def test_zakat_service_queues_and_drains_non_demo_holdings(tmp_path):
    store = SnapshotStore(tmp_path / "zakat.sqlite3")
    settings = Settings(provider="flex", db_path=tmp_path / "zakat.sqlite3")
    snap = PortfolioSnapshot(
        provider="flex",
        summary=AccountSummary(account_id="U1", base_currency="USD", net_liquidation=12000.0),
        positions=[
            Position(symbol="AAPL", security_type="COMMON", exchange="NASDAQ", quantity=10, mark_price=200.0, market_value=2000.0),
            Position(symbol="CSPX", security_type="ETF", exchange="LSEETF", quantity=10, mark_price=500.0, market_value=5000.0),
        ],
        cash=[CashBalance(currency="USD", amount=5000.0, amount_base=5000.0)],
        trades=[Trade(trade_date="2025-01-01", symbol="AAPL", side="BUY", quantity=10, price=180.0)],
    )
    store.save_snapshot(snap)
    dash_svc = DashboardService(settings, store)

    calls: list[str] = []

    def fake_fetch_fund(position: Position, base_currency: str = "USD"):
        calls.append(position.symbol)
        return _fund(position.symbol, cash=5000, rec=1000, inv=0, liab=2000, shares=100)["data"]

    def fake_fetch_nisab(base_currency: str = "USD"):
        return {
            "base_currency": base_currency,
            "gold_oz_usd": 2650.0,
            "silver_oz_usd": 31.2,
            "usd_to_base": 1.0,
            "gold_nisab": 7242.0,
            "silver_nisab": 596.8,
        }

    svc = ZakatService(
        settings,
        store,
        dash_svc,
        fetch_fundamentals=fake_fetch_fund,
        fetch_nisab=fake_fetch_nisab,
        sleep=lambda _s: None,
    )
    # Prevent daemon race in unit test by calling _schedule_missing then run_pending
    initial = svc.report()
    assert "AAPL" in calls or initial["worker"]["total"] == 1
    if svc._thread is not None:
        svc._thread.join(timeout=2.0)

    final = svc.report()
    assert final["worker"]["status"] == "idle"
    assert final["worker"]["done"] == 1
    assert final["nisab"]["available"] is True
    by_sym = {r["symbol"]: r for r in final["positions"]}
    # AAPL: (5000+1000-2000)/100 * 10 = $400 zakatable -> $10 zakat
    assert by_sym["AAPL"]["zakatable_amount"] == pytest.approx(400.0)
    assert by_sym["AAPL"]["zakat_due"] == pytest.approx(10.0)
    # CSPX: ETF -> 30% of $5000 = $1500 zakatable -> $37.50 zakat (never fetched balance sheet)
    assert by_sym["CSPX"]["zakatable_amount"] == pytest.approx(1500.0)
    assert calls == ["AAPL"]


# ------------------------------------------------------------------ FastAPI API


@pytest.fixture
def zakat_client(tmp_path, monkeypatch):
    from backend import main

    settings = Settings(provider="demo", db_path=tmp_path / "api_zakat.sqlite3")
    store = SnapshotStore(settings.db_path)
    dash_svc = DashboardService(settings, store)
    z_svc = ZakatService(settings, store, dash_svc, sleep=lambda _s: None)

    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "service", dash_svc)
    monkeypatch.setattr(main, "zakat_service", z_svc)
    return TestClient(main.app)


def test_api_zakat_demo_endpoints_and_persistence(zakat_client):
    res = zakat_client.get("/api/zakat")
    assert res.status_code == 200
    body = res.json()
    assert body["worker"]["status"] == "idle"
    assert body["settings"]["method"] == "aaoifi_net"
    assert body["summary"]["total_zakat"] > 0
    assert len(body["comparison"]) == 4

    # Switch to solar + 25% proxy
    updated = zakat_client.put(
        "/api/zakat/settings",
        json={"method": "proxy", "proxy_pct": 25.0, "calendar": "solar", "include_cash": False},
    ).json()
    assert updated["settings"]["method"] == "proxy"
    assert updated["settings"]["proxy_pct"] == 25.0
    assert updated["settings"]["calendar"] == "solar"
    assert updated["summary"]["cash_zakat"] == 0.0

    # Per-stock override + validation + delete
    bad = zakat_client.put("/api/zakat/overrides/AAPL", json={"intent": "bogus"})
    assert bad.status_code == 422

    ovr = zakat_client.put(
        "/api/zakat/overrides/AAPL",
        json={"intent": "exempt", "notes": "Held < 1 year"},
    ).json()
    aapl = next(r for r in ovr["positions"] if r["symbol"] == "AAPL")
    assert aapl["zakatable_amount"] == 0.0
    assert aapl["notes"] == "Held < 1 year"

    cleared = zakat_client.delete("/api/zakat/overrides/AAPL").json()
    aapl_cleared = next(r for r in cleared["positions"] if r["symbol"] == "AAPL")
    assert aapl_cleared["intent"] == "auto"
    assert aapl_cleared["zakatable_amount"] > 0


def test_api_serves_zakat_frontend_module_with_version_stamp(zakat_client):
    html = zakat_client.get("/").text
    assert 'id="tab-zakat"' in html
    assert 'id="panel-zakat"' in html

    app_js = zakat_client.get("/static/app.js").text
    assert "./zakat.js?v=" in app_js

    zakat_js = zakat_client.get("/static/zakat.js")
    assert zakat_js.status_code == 200
    assert "./charts.js?v=" in zakat_js.text
