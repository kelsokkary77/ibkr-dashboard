"""The live-price service: caching, gating and graceful degradation."""

import dataclasses
from datetime import datetime, timedelta, timezone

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


def test_the_headline_unrealized_pnl_is_the_sum_of_live_rows(settings, store):
    # The hero prints this beside live weights and a live table; a statement
    # P&L next to live values is the page contradicting itself.
    service = _service_with_snapshot(settings, store)
    payload = service.live(fetch_json=_fixed_quote)
    summary = payload["dashboard"]["summary"]
    rows = payload["dashboard"]["positions"]
    assert summary["unrealized_pnl"] == pytest.approx(
        sum(row["unrealized_pnl"] for row in rows)
    )


def test_a_sync_through_the_service_drops_the_cache(settings, store, monkeypatch):
    # Calling invalidate_live() directly would stay green if the sync wiring
    # were deleted, so this drives the real sync path.
    service = _service_with_snapshot(settings, store)
    calls = []

    def counting(url: str) -> dict:
        calls.append(url)
        return _fixed_quote(url)

    service.live(fetch_json=counting)
    first = len(calls)

    fresh = _snapshot()
    fresh.fetched_at = "2026-11-10T20:00:00+00:00"

    class FakeProvider:
        name = "flex"

        def fetch(self):
            return fresh

    monkeypatch.setattr(
        "backend.service.get_provider", lambda settings, name=None: FakeProvider()
    )
    service.sync("flex")
    service.live(fetch_json=counting)
    assert len(calls) > first


def test_a_total_feed_failure_reports_failed_and_keeps_the_statement(settings, store):
    service = _service_with_snapshot(settings, store)
    payload = service.live(fetch_json=_boom)
    assert payload["enabled"] is True
    assert payload["live"]["market"] == "failed"
    synced = store.latest_snapshot().summary.net_liquidation
    assert payload["live"]["totals"]["nav"] == pytest.approx(synced)
    assert payload["dashboard"]["summary"]["net_liquidation"] == pytest.approx(synced)


def test_two_pollers_share_one_quote_fetch(settings, store):
    # A second tab must wait for the first build, not fetch all 38 tickers again.
    import threading
    import time

    service = _service_with_snapshot(settings, store)
    release = threading.Event()
    seen = []

    def slow(url: str) -> dict:
        seen.append(url)
        if url.endswith("/MU"):
            release.wait(timeout=5)
        return _fixed_quote(url)

    first = threading.Thread(target=service.live, kwargs={"fetch_json": slow})
    first.start()
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline:
        time.sleep(0.01)
    threading.Timer(0.2, release.set).start()
    second = service.live(fetch_json=slow)
    first.join(timeout=5)
    assert second["enabled"] is True
    assert seen.count("https://query1.finance.yahoo.com/v8/finance/chart/MU") == 1


def test_the_cache_honours_the_configured_cadence(settings, store):
    # A one-minute cadence must really refresh after a minute; the old
    # five-minute default must not be baked in behind it.
    calls: list[str] = []

    def get_json(url: str) -> dict:
        calls.append(url)
        return _fixed_quote(url)

    fast = dataclasses.replace(settings, provider="flex", live_refresh_seconds=15)
    store.save_snapshot(_snapshot())
    service = DashboardService(fast, store)

    first = service.live(fetch_json=get_json)
    assert first["live"]["refresh_seconds"] == 15
    spent = len(calls)

    # Halfway through the cadence: still the same build, no new requests.
    service._live_cache_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    assert service.live(fetch_json=get_json)["live"]["as_of"] == first["live"]["as_of"]
    assert len(calls) == spent

    # Past the cadence: a fresh build, with its own requests.
    service._live_cache_at = datetime.now(timezone.utc) - timedelta(seconds=20)
    second = service.live(fetch_json=get_json)
    assert len(calls) > spent
    assert second["live"] is not first["live"]


def test_one_minute_is_the_default_cadence():
    assert Settings().live_refresh_seconds == 60
