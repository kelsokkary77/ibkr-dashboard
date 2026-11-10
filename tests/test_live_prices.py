# tests/test_live_prices.py
import pytest
from backend.live_prices import (Quote, QuoteError, check_quote,
                                 parse_quote, quote_candidates)
from backend.models import Position

SMH = Position(symbol="SMH", exchange="LSEETF", currency="USD",
               quantity=90, mark_price=88.96, market_value=8006.40)
SEMI = Position(symbol="SEMI", exchange="LSEETF", currency="GBP",
                quantity=374, mark_price=12.254, market_value=6160.47)
MU = Position(symbol="MU", exchange="NASDAQ", currency="USD",
              quantity=100, mark_price=95.31, market_value=9531.0)


def _payload(price, currency, ts=1794324782):
    return {"chart": {"result": [{"meta": {"currency": currency,
                                           "regularMarketPrice": price,
                                           "regularMarketTime": ts}}]}}


def test_lse_listing_never_falls_back_to_the_us_namesake():
    assert quote_candidates(SMH) == ["SMH.L"]


def test_us_listing_uses_the_bare_ticker():
    assert quote_candidates(MU) == ["MU"]


def test_currency_mismatch_is_rejected():
    quote = parse_quote("SEMI", _payload(34.49, "USD"))
    assert "currency" in check_quote(SEMI, quote)


def test_implausible_price_is_rejected():
    quote = parse_quote("SMH", _payload(479.71, "USD"))
    assert "off" in check_quote(SMH, quote)


def test_matching_quote_passes():
    assert check_quote(SMH, parse_quote("SMH", _payload(90.16, "USD"))) == ""


def test_pence_is_normalised_to_pounds():
    quote = parse_quote("SEMI", _payload(1244.0, "GBp"))
    assert quote.currency == "GBP" and quote.price == pytest.approx(12.44)


def test_payload_without_a_price_is_an_error():
    with pytest.raises(QuoteError):
        parse_quote("MU", {"chart": {"result": []}})


# --- Task 2 helpers -------------------------------------------------------
from datetime import datetime, timezone

from backend.live_prices import LiveValuation, market_state, revalue
from backend.models import AccountSummary, CashBalance, NavPoint, PortfolioSnapshot


def _pos(symbol, qty, mv, cur="USD", mark=None):
    return Position(symbol=symbol, currency=cur, quantity=qty,
                    multiplier=1.0, mark_price=mark if mark is not None else mv / qty,
                    market_value=mv)


def _snapshot(positions, cash, net_liquidation):
    seats = sum(p.market_value for p in positions) + sum(c.amount_base for c in cash)
    summary = AccountSummary(net_liquidation=net_liquidation,
                             total_cash=sum(c.amount_base for c in cash),
                             securities_gross_value=sum(p.market_value for p in positions))
    return PortfolioSnapshot(provider="flex", summary=summary, positions=positions,
                             cash=cash, trades=[], nav_history=[], warnings=[])


def _q(price, cur="USD", ts=None):
    moment = ts or datetime(2026, 11, 10, 15, 55, tzinfo=timezone.utc)
    return Quote(symbol="X", ticker="X", price=price, currency=cur,
                 quote_time=moment.isoformat(timespec="seconds"), stale=False)


def _now():
    return datetime(2026, 11, 10, 16, 0, tzinfo=timezone.utc)


def _dt(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)


def test_revaluation_preserves_the_flex_residual():
    snap = _snapshot(positions=[_pos("A", qty=10, mv=1000.0),
                                _pos("B", qty=10, mv=500.0)],
                     cash=[CashBalance(currency="USD", amount=70.0,
                                       amount_base=70.0)],
                     net_liquidation=1672.23)   # 102.23 above parts
    live = revalue(snap, {"A": _q(110.0), "B": _q(50.0)}, {}, None, _now())
    assert live.securities == pytest.approx(1600.0)
    assert live.nav == pytest.approx(1672.23 + 100.0)   # residual carried


def test_eur_holding_is_converted_with_the_fx_rate():
    snap = _snapshot(positions=[_pos("OR", qty=10, mv=1000.0, cur="EUR")],
                     cash=[], net_liquidation=1000.0)
    live = revalue(snap, {"OR": _q(120.0, cur="EUR")}, {"EUR": 1.1}, None, _now())
    assert live.positions[0]["market_value"] == pytest.approx(1320.0)


def test_a_missing_quote_keeps_its_synced_value_and_is_reported():
    snap = _snapshot(positions=[_pos("A", qty=10, mv=1000.0),
                                _pos("Z", qty=1, mv=250.0)], cash=[],
                     net_liquidation=1250.0)
    live = revalue(snap, {"A": _q(90.0)}, {}, None, _now())
    assert live.positions[1]["market_value"] == 250.0
    assert [m["symbol"] for m in live.missing] == ["Z"]


def test_market_state_is_closed_when_every_quote_is_from_an_earlier_day():
    friday = _q(90.0, ts=_dt(2026, 11, 6, 20, 0))
    assert market_state({"A": friday}, _dt(2026, 11, 8, 12, 0)) == "closed"
    assert market_state({}, _dt(2026, 11, 8, 12, 0)) == "failed"
    fresh = _q(90.0, ts=_dt(2026, 11, 10, 15, 55))
    assert market_state({"A": fresh}, _dt(2026, 11, 10, 16, 0)) == "open"


def test_change_since_last_close_is_measured_from_the_named_close():
    snap = _snapshot(positions=[_pos("A", qty=10, mv=1000.0)], cash=[],
                     net_liquidation=1000.0)
    close = NavPoint(as_of="2026-11-09", nav=1000.0)
    live = revalue(snap, {"A": _q(101.0)}, {}, close, _now())
    assert live.change_since_last_close == pytest.approx(10.0)


def test_a_missing_fx_rate_keeps_the_synced_value():
    snap = _snapshot(positions=[_pos("OR", qty=10, mv=1000.0, cur="EUR")],
                     cash=[], net_liquidation=1000.0)
    live = revalue(snap, {"OR": _q(120.0, cur="EUR")}, {}, None, _now())
    assert live.positions[0]["market_value"] == 1000.0
    assert live.missing[0]["reason"].startswith("no EUR")


def test_an_unmapped_venue_gets_no_candidate_at_all():
    # A venue we cannot map is the SMH trap in waiting: the bare ticker is a
    # different instrument, and currency + band checks can miss a namesake.
    position = Position(symbol="XYZ", exchange="MEXI", currency="MXN",
                        quantity=10, mark_price=100.0, market_value=1000.0)
    assert quote_candidates(position) == []


def test_a_quiet_feed_after_the_close_reads_closed():
    # 90 minutes after the US close the quotes still carry today's date.
    quote = _q(90.0, ts=_dt(2026, 11, 10, 21, 0))
    assert market_state({"A": quote}, _dt(2026, 11, 10, 22, 30)) == "closed"
