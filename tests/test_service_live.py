"""The live-price service: caching, gating and graceful degradation."""

import dataclasses

import pytest

from backend.config import Settings
from backend.models import (AccountSummary, CashBalance, NavPoint,
                            PortfolioSnapshot, Position)
from backend.service import DashboardService
from backend.store import SnapshotStore

MU = Position(symbol="MU", exchange="NASDAQ", currency="USD", quantity=100,
              mark_price=95.31, market_value=9531.0)
OR = Position(symbol="OR", exchange="SBF", currency="EUR", quantity=10,
              mark_price=100.0, market_value=1000.0)


def _snapshot() -> PortfolioSnapshot:
    summary = AccountSummary(net_liquidation=10601.0, total_cash=70.0,
                             securities_gross_value=10531.0)
    return PortfolioSnapshot(
        provider="flex",
        fetched_at="2026-11-09T20:00:00+00:00",
        summary=summary,
        positions=[MU, OR],
        cash=[CashBalance(currency="USD", amount=70.0, amount_base=70.0)],
        trades=[],
        nav_history=[NavPoint(as_of="2026-11-09", nav=10601.0)],
        warnings=[],
    )


def _service_with_snapshot(settings: Settings, store: SnapshotStore) -> DashboardService:
    store.save_snapshot(_snapshot())
    return DashboardService(dataclasses.replace(settings, provider="flex"), store)


def _quote_payload(price: float, currency: str = "USD", ts: int = 1794324900) -> dict:
    return {"chart": {"result": [{"meta": {"currency": currency,
                                           "regularMarketPrice": price,
                                           "regularMarketTime": ts}}]}}


def _fixed_quote(url: str) -> dict:
    if url.endswith("/MU"):
        return _quote_payload(96.0)
    if url.endswith("/OR.PA"):
        return _quote_payload(101.0, "EUR")
    if url.endswith("/EURUSD=X"):
        return _quote_payload(1.1)
    raise AssertionError(f"unexpected fetch: {url}")


def _boom(url: str) -> dict:
    raise AssertionError(f"network should not be touched: {url}")


def test_live_is_disabled_for_the_demo_provider(settings, store):
    service = DashboardService(settings, store)
    assert service.live(fetch_json=_boom)["enabled"] is False


def test_second_call_inside_the_ttl_makes_no_request(settings, store):
    calls: list[str] = []

    def get_json(url: str) -> dict:
        calls.append(url)
        return _fixed_quote(url)

    service = _service_with_snapshot(settings, store)
    first = service.live(fetch_json=get_json)
    second = service.live(fetch_json=get_json)
    assert len(calls) == len(first["live"]["quotes"]) + 1   # quotes + one FX pair
    assert second["live"]["as_of"] == first["live"]["as_of"]


def test_a_sync_drops_the_cached_live_payload(settings, store):
    service = _service_with_snapshot(settings, store)
    first = service.live(fetch_json=_fixed_quote)
    service.invalidate_live()
    second = service.live(fetch_json=_fixed_quote)
    assert second["live"] is not first["live"]   # rebuilt, not served from cache


def test_live_reports_a_missing_quote_without_raising(settings, store):
    def get_json(url: str) -> dict:
        if "OR.PA" in url:
            raise RuntimeError("yahoo said no")
        return _fixed_quote(url)

    service = _service_with_snapshot(settings, store)
    payload = service.live(fetch_json=get_json)
    assert payload["enabled"] is True
    assert [m["symbol"] for m in payload["live"]["missing"]] == ["OR"]
    assert payload["dashboard"]["summary"]["net_liquidation"] > 0


def test_the_hero_change_follows_the_live_nav(settings, store):
    # The page prints "since <last close>", so the change it shows has to be
    # the live one, not the statement's own day change.
    service = _service_with_snapshot(settings, store)
    payload = service.live(fetch_json=_fixed_quote)
    live = payload["live"]
    summary = payload["dashboard"]["summary"]
    assert summary["day_change"] == pytest.approx(live["totals"]["change_since_last_close"])
    assert summary["day_change_pct"] == pytest.approx(
        live["totals"]["change_since_last_close"] / live["last_close"]["nav"] * 100
    )


def test_live_is_disabled_when_the_setting_is_off(settings, store):
    service = _service_with_snapshot(settings, store)
    service.settings = dataclasses.replace(service.settings, live_prices=False)
    assert service.live(fetch_json=_boom)["enabled"] is False


def test_a_book_without_a_snapshot_is_not_revalued(settings, store):
    service = DashboardService(dataclasses.replace(settings, provider="flex"), store)
    assert service.live(fetch_json=_boom)["enabled"] is False
