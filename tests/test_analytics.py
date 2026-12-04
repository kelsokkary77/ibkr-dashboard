from datetime import date

import pytest

from backend import analytics
from backend.models import (
    AccountSummary,
    CashBalance,
    NavPoint,
    PortfolioSnapshot,
    Position,
    Trade,
)


def make_snapshot() -> PortfolioSnapshot:
    return PortfolioSnapshot(
        provider="test",
        summary=AccountSummary(account_id="U1", base_currency="USD"),
        positions=[
            Position(symbol="A", asset_class="STK", currency="USD", sector="Tech",
                     security_type="Common Stock",
                     country="US", quantity=10, mark_price=60.0, cost_basis_price=40.0),
            Position(symbol="B", asset_class="ETF", currency="USD", sector="Broad",
                     security_type="ETF",
                     country="IE", quantity=10, mark_price=30.0, cost_basis_price=35.0),
            Position(symbol="C", asset_class="STK", currency="EUR", sector="Tech",
                     security_type="Common Stock",
                     country="NL", quantity=10, mark_price=10.0, cost_basis_price=8.0),
        ],
        cash=[CashBalance(currency="USD", amount=100.0, amount_base=100.0)],
        trades=[
            Trade(trade_date="2026-01-15", symbol="A", quantity=1, price=50.0,
                  realized_pnl=10.0, commission=-1.0),
            Trade(trade_date="2026-02-20", symbol="A", quantity=-1, price=60.0,
                  realized_pnl=-4.0, commission=-1.0),
            Trade(trade_date="2026-02-25", symbol="B", quantity=2, price=30.0,
                  realized_pnl=6.0, commission=-1.0),
        ],
    )


# ------------------------------------------------------------------ allocation


def test_allocation_weights_sum_to_one_hundred():
    alloc = analytics.allocation(make_snapshot())
    for dimension, rows in alloc.items():
        assert sum(r["weight_pct"] for r in rows) == pytest.approx(100.0, abs=0.01), dimension


def test_cash_appears_as_its_own_asset_class_slice():
    rows = analytics.allocation(make_snapshot())["by_asset_class"]
    cash = next(r for r in rows if r["key"] == "CASH_BALANCE")
    assert cash["value"] == 100.0
    assert cash["label"] == "Cash"


def test_asset_class_codes_get_readable_labels():
    rows = analytics.allocation(make_snapshot())["by_asset_class"]
    assert {"Stocks", "ETFs", "Cash"} <= {r["label"] for r in rows}


def test_security_type_is_a_separate_dimension_from_sector():
    """Sector (Technology, Healthcare) and security type (Common Stock, ETF)
    are two different classifications -- they must not collapse into one."""
    rows = analytics.allocation(make_snapshot())["by_security_type"]
    labels = {r["key"] for r in rows}
    assert labels == {"Common Stock", "ETF"}


def test_currency_allocation_merges_positions_and_cash():
    rows = analytics.allocation(make_snapshot())["by_currency"]
    usd = next(r for r in rows if r["key"] == "USD")
    # 600 (A) + 300 (B) + 100 cash
    assert usd["value"] == pytest.approx(1000.0)


def test_allocation_rows_are_sorted_largest_first():
    rows = analytics.allocation(make_snapshot())["by_asset_class"]
    values = [abs(r["value"]) for r in rows]
    assert values == sorted(values, reverse=True)


def test_empty_portfolio_does_not_divide_by_zero():
    empty = PortfolioSnapshot(provider="test")
    assert analytics.allocation(empty)["by_asset_class"] == []
    assert analytics.concentration(empty)["hhi"] == 0.0
    assert analytics.build_dashboard(empty)["positions"] == []


# --------------------------------------------------------------- concentration


def test_concentration_of_an_equal_weight_book():
    positions = [
        Position(symbol=s, quantity=1, mark_price=100.0, cost_basis_price=100.0)
        for s in "ABCD"
    ]
    conc = analytics.concentration(PortfolioSnapshot(provider="t", positions=positions))
    assert conc["hhi"] == pytest.approx(2500.0)           # 4 x 25^2
    assert conc["effective_holdings"] == pytest.approx(4.0)
    assert conc["top1_pct"] == pytest.approx(25.0)


def test_concentration_top_slices_are_capped_at_the_book():
    conc = analytics.concentration(make_snapshot())
    assert conc["top5_pct"] == pytest.approx(100.0)
    assert conc["position_count"] == 3


# ----------------------------------------------------------------- NAV metrics


def test_nav_metrics_return_and_drawdown():
    points = [
        NavPoint("2026-01-01", 100.0),
        NavPoint("2026-01-02", 110.0),
        NavPoint("2026-01-03", 88.0),   # -20% from the 110 peak
        NavPoint("2026-01-04", 121.0),
    ]
    m = analytics.nav_metrics(points)
    assert m["total_return_pct"] == pytest.approx(21.0)
    assert m["max_drawdown_pct"] == pytest.approx(-20.0)
    assert m["max_drawdown_date"] == "2026-01-03"
    assert m["best_day_pct"] == pytest.approx(37.5)
    assert m["observations"] == 4


def test_nav_metrics_sorts_unordered_input():
    shuffled = [NavPoint("2026-01-03", 120.0), NavPoint("2026-01-01", 100.0)]
    assert analytics.nav_metrics(shuffled)["total_return_pct"] == pytest.approx(20.0)


def test_nav_metrics_with_one_point_reports_insufficient_history():
    m = analytics.nav_metrics([NavPoint("2026-01-01", 100.0)])
    assert m["total_return_pct"] == 0.0
    assert "Not enough history" in m["caveat"]


def test_nav_metrics_with_no_points_is_safe():
    assert analytics.nav_metrics([])["observations"] == 0


def test_nav_metrics_states_the_money_weighted_caveat():
    points = [NavPoint("2026-01-01", 100.0), NavPoint("2026-01-02", 110.0)]
    assert "money-weighted" in analytics.nav_metrics(points)["caveat"]


# -------------------------------------------------------------------- activity


def test_trade_activity_groups_by_month_oldest_first():
    rows = analytics.trade_activity(make_snapshot())
    assert [r["month"] for r in rows] == ["2026-01", "2026-02"]
    assert rows[1]["realized_pnl"] == pytest.approx(2.0)   # -4 + 6
    assert rows[1]["trades"] == 2


def test_ranked_positions_carry_weights_and_sort_by_size():
    rows = analytics.ranked_positions(make_snapshot())
    assert [r["symbol"] for r in rows] == ["A", "B", "C"]
    assert sum(r["weight_pct"] for r in rows) == pytest.approx(100.0, abs=0.01)


def test_winners_and_losers_are_split_by_sign():
    movers = analytics.winners_and_losers(make_snapshot())
    assert [w["symbol"] for w in movers["winners"]] == ["A", "C"]
    assert [l["symbol"] for l in movers["losers"]] == ["B"]


def test_build_dashboard_exposes_every_section_the_ui_reads():
    payload = analytics.build_dashboard(make_snapshot())
    assert {
        "summary", "positions", "cash", "trades", "allocation",
        "concentration", "movers", "nav", "activity", "warnings",
    } <= set(payload)


# ------------------------------------------------------------- holding trades


def test_holding_trade_summary_exact_in_window_with_partial_sell():
    trades = [
        Trade(trade_date="2026-03-10", symbol="NVDA", side="BUY", quantity=10, price=100.0),
        Trade(trade_date="2026-05-01", symbol="NVDA", side="SELL", quantity=-4, price=120.0),
        Trade(trade_date="2026-06-15", symbol="NVDA", side="BUY", quantity=6, price=130.0),
    ]
    res = analytics.holding_trade_summary("NVDA", 12.0, trades, today=date(2026, 11, 30))
    hp = res["holding_period"]
    assert hp["exact"] is True
    assert hp["held_since"] == "2026-03-10"
    assert hp["held_days"] == (date(2026, 11, 30) - date(2026, 3, 10)).days
    assert hp["last_buy_date"] == "2026-06-15"
    assert hp["buy_count"] == 2
    assert hp["sell_count"] == 1
    assert [t["trade_date"] for t in res["trades"]] == ["2026-06-15", "2026-05-01", "2026-03-10"]


def test_holding_trade_summary_zero_trades_falls_back_to_window_start():
    trades = [
        Trade(trade_date="2026-01-02", symbol="OTHER", side="BUY", quantity=5, price=10.0),
    ]
    res = analytics.holding_trade_summary("ASML", 25.0, trades, today=date(2026, 11, 30))
    hp = res["holding_period"]
    assert hp["exact"] is False
    assert hp["held_since"] == "2026-01-02"
    assert hp["earliest_window_date"] == "2026-01-02"
    assert hp["last_buy_date"] is None
    assert res["markers"] == []


def test_holding_trade_summary_pre_window_with_adds_stays_inexact():
    trades = [
        Trade(trade_date="2026-01-02", symbol="OTHER", side="BUY", quantity=1, price=10.0),
        Trade(trade_date="2026-04-10", symbol="ARM", side="BUY", quantity=5, price=140.0),
    ]
    res = analytics.holding_trade_summary("ARM", 15.0, trades, today=date(2026, 11, 30))
    hp = res["holding_period"]
    assert hp["exact"] is False
    assert hp["held_since"] == "2026-01-02"
    assert hp["last_buy_date"] == "2026-04-10"


def test_holding_trade_summary_detects_close_and_rebuy_of_pre_window_holding():
    trades = [
        Trade(trade_date="2026-01-02", symbol="OTHER", side="BUY", quantity=1, price=10.0),
        Trade(trade_date="2026-02-10", symbol="TSM", side="SELL", quantity=-12, price=200.0),
        Trade(trade_date="2026-05-14", symbol="TSM", side="SELL", quantity=-10, price=210.0),
        Trade(trade_date="2026-07-29", symbol="TSM", side="BUY", quantity=5, price=379.8),
        Trade(trade_date="2026-11-06", symbol="TSM", side="BUY", quantity=3, price=375.0),
    ]
    res = analytics.holding_trade_summary("TSM", 8.0, trades, today=date(2026, 11, 30))
    hp = res["holding_period"]
    assert hp["exact"] is True
    assert hp["held_since"] == "2026-07-29"
    assert hp["last_buy_date"] == "2026-11-06"


def test_holding_trade_summary_split_adjusts_markers_and_reconciles_quantity():
    trades = [
        Trade(trade_date="2026-03-01", symbol="KXIAY", side="BUY", quantity=20, price=60.0),
        Trade(trade_date="2026-06-01", symbol="KXIAY", side="BUY", quantity=37, price=45.0),
    ]
    splits = [{"as_of": "2026-07-15", "numerator": 3.0, "denominator": 1.0, "ratio": 3.0}]
    res = analytics.holding_trade_summary("KXIAY", 171.0, trades, splits=splits, today=date(2026, 11, 30))
    hp = res["holding_period"]
    assert hp["exact"] is True
    assert hp["held_since"] == "2026-03-01"
    assert res["markers"][0]["quantity"] == pytest.approx(60.0)
    assert res["markers"][0]["raw_quantity"] == pytest.approx(20.0)
    assert res["markers"][0]["avg_price"] == pytest.approx(20.0)
    assert res["markers"][0]["raw_avg_price"] == pytest.approx(60.0)
    assert res["markers"][0]["split_adjusted"] is True
    # Raw trade fields stay untouched in trades table while adj_* carry split-adjusted numbers.
    assert res["trades"][-1]["quantity"] == 20.0
    assert res["trades"][-1]["price"] == 60.0
    assert res["trades"][-1]["adj_price"] == pytest.approx(20.0)


def test_holding_trade_summary_aggregates_same_day_same_side_fills():
    trades = [
        Trade(trade_date="2026-08-01", symbol="MU", side="BUY", quantity=10, price=100.0),
        Trade(trade_date="2026-08-01", symbol="MU", side="BUY", quantity=30, price=120.0),
    ]
    res = analytics.holding_trade_summary("MU", 40.0, trades, today=date(2026, 11, 30))
    assert len(res["markers"]) == 1
    m = res["markers"][0]
    assert m["quantity"] == 40.0
    assert m["avg_price"] == pytest.approx(115.0)
    assert m["count"] == 2


# --------------------------------------------------------------- ma status


def test_compute_ma_status_detects_below_50_and_200_ma():
    # 200 bars: first 150 at 100.0, last 50 at 120.0 -> SMA50=120.0, SMA200=105.0
    bars = [
        {"as_of": f"2026-01-{i + 1:02d}", "close": 100.0 if i < 150 else 120.0}
        for i in range(200)
    ]
    res_below_both = analytics.compute_ma_status(bars, current_price=102.0)
    assert res_below_both["sma50"] == pytest.approx(120.0)
    assert res_below_both["sma200"] == pytest.approx(105.0)
    assert res_below_both["below_sma50"] is True
    assert res_below_both["below_sma200"] is True
    assert res_below_both["vs_sma50_pct"] == pytest.approx(-15.0)
    assert res_below_both["vs_sma200_pct"] == pytest.approx((102.0 / 105.0 - 1.0) * 100.0, abs=0.01)

    res_below_50_only = analytics.compute_ma_status(bars, current_price=110.0)
    assert res_below_50_only["below_sma50"] is True
    assert res_below_50_only["below_sma200"] is False


def test_compute_ma_status_handles_short_history_without_crashing():
    short = [{"as_of": f"2026-01-{i + 1:02d}", "close": 50.0} for i in range(30)]
    r_short = analytics.compute_ma_status(short)
    assert r_short["sma50"] is None and r_short["sma200"] is None
    assert r_short["below_sma50"] is None and r_short["below_sma200"] is None
    assert r_short["bars_count"] == 30

    mid = [{"as_of": f"2026-01-{i + 1:02d}", "close": 50.0} for i in range(80)]
    r_mid = analytics.compute_ma_status(mid, current_price=45.0)
    assert r_mid["sma50"] == pytest.approx(50.0)
    assert r_mid["sma200"] is None
    assert r_mid["below_sma50"] is True
    assert r_mid["below_sma200"] is None
