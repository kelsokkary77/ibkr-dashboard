"""End-to-end checks over the HTTP surface, using the demo provider."""

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.providers import ProviderError, describe_providers, get_provider
from backend.service import DashboardService
from backend.store import SnapshotStore


@pytest.fixture
def client(tmp_path, monkeypatch):
    from backend import main

    settings = Settings(provider="demo", db_path=tmp_path / "api.sqlite3")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(
        main, "service", DashboardService(settings, SnapshotStore(settings.db_path))
    )
    return TestClient(main.app)


def test_health_reports_an_empty_cache_before_any_sync(client):
    body = client.get("/api/health").json()
    assert body["status"] == "ok"
    assert body["has_data"] is False


def test_sync_then_health_reports_data(client):
    assert client.post("/api/sync").json()["ok"] is True
    assert client.get("/api/health").json()["has_data"] is True


def test_sync_reports_what_it_pulled(client):
    body = client.post("/api/sync").json()
    assert body["provider"] == "demo"
    assert body["positions"] > 0 and body["nav_points"] > 0
    assert any("sample portfolio" in w for w in body["warnings"])


def test_dashboard_auto_syncs_on_a_cold_cache(client):
    body = client.get("/api/dashboard").json()
    assert body["summary"]["net_liquidation"] > 0
    assert len(body["positions"]) > 0


def test_dashboard_payload_has_every_section(client):
    body = client.get("/api/dashboard").json()
    assert {
        "summary", "positions", "cash", "trades", "allocation", "concentration",
        "movers", "nav", "activity", "warnings", "base_currency", "storage",
        "total_deposited",
    } <= set(body)


def test_dashboard_reports_total_deposited_from_settings(tmp_path, monkeypatch):
    from backend import main

    settings = Settings(
        provider="demo", db_path=tmp_path / "deposits.sqlite3", total_deposited=250_000.0
    )
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(
        main, "service", DashboardService(settings, SnapshotStore(settings.db_path))
    )
    body = TestClient(main.app).get("/api/dashboard").json()
    assert body["total_deposited"] == 250_000.0


def test_dashboard_defaults_total_deposited_to_zero(client):
    body = client.get("/api/dashboard").json()
    assert body["total_deposited"] == 0.0


def test_position_weights_sum_to_one_hundred(client):
    positions = client.get("/api/positions").json()["positions"]
    assert sum(p["weight_pct"] for p in positions) == pytest.approx(100.0, abs=0.01)


@pytest.mark.parametrize("path", ["/api/nav", "/api/allocation", "/api/trades", "/api/providers"])
def test_sub_routes_return_200(client, path):
    assert client.get(path).status_code == 200


def test_trades_respects_the_limit(client):
    assert len(client.get("/api/trades?limit=3").json()["trades"]) == 3


def test_trade_limit_is_validated(client):
    assert client.get("/api/trades?limit=0").status_code == 422


def test_unknown_provider_is_rejected_with_a_helpful_message(client):
    body = client.post("/api/sync?provider=nope").json()
    assert "Unknown provider" in body["error"]
    assert "demo" in body["error"]


def test_unconfigured_flex_explains_the_missing_setting(client):
    body = client.post("/api/sync?provider=flex").json()
    assert "IBKR_FLEX_TOKEN" in body["error"]


def test_a_failed_sync_is_recorded_in_the_log(client):
    client.post("/api/sync?provider=flex")
    assert client.get("/api/health").json()["last_sync"]["ok"] == 0


def test_index_and_static_assets_are_served(client):
    assert "IBKR Portfolio Dashboard" in client.get("/").text
    for asset in ("app.js", "charts.js", "styles.css"):
        assert client.get(f"/static/{asset}").status_code == 200


def test_repeated_syncs_do_not_multiply_nav_rows(client):
    first = client.post("/api/sync").json()["nav_points"]
    client.post("/api/sync")
    assert client.get("/api/dashboard").json()["storage"]["nav_points"] == first


def test_provider_registry_lists_all_three(client):
    names = {p["name"] for p in client.get("/api/providers").json()["providers"]}
    assert names == {"demo", "flex", "cpapi"}


def test_flex_setup_instructions_are_exposed(client):
    steps = client.get("/api/providers").json()["flex_setup"]
    assert any("Flex Web Service" in s for s in steps)


# ------------------------------------------------------------- benchmarks


def test_benchmarks_route_returns_every_default_symbol(client, monkeypatch):
    from backend.providers import benchmarks as benchmarks_provider

    monkeypatch.setattr(
        benchmarks_provider,
        "fetch_benchmark_series",
        lambda symbol, days: [{"as_of": "2026-01-01", "close": 100.0}],
    )
    body = client.get("/api/benchmarks").json()
    assert body["series"]["SPY"] == [{"as_of": "2026-01-01", "close": 100.0}]
    assert body["series"]["QQQ"] == [{"as_of": "2026-01-01", "close": 100.0}]
    assert body["warnings"] == []


def test_benchmarks_route_respects_the_symbols_param(client, monkeypatch):
    from backend.providers import benchmarks as benchmarks_provider

    monkeypatch.setattr(benchmarks_provider, "fetch_benchmark_series", lambda symbol, days: [])
    body = client.get("/api/benchmarks?symbols=SPY").json()
    assert set(body["series"]) == {"SPY"}


def test_benchmarks_route_reports_a_fetch_failure_as_a_warning(client, monkeypatch):
    from backend.providers import benchmarks as benchmarks_provider

    def failing(symbol, days):
        raise ProviderError(f"could not reach {symbol}")

    monkeypatch.setattr(benchmarks_provider, "fetch_benchmark_series", failing)
    body = client.get("/api/benchmarks?symbols=SPY").json()
    assert "could not reach SPY" in body["warnings"][0]
    assert body["series"]["SPY"] == []


# ------------------------------------------------------- allocation series


def test_allocation_series_reprices_a_group(client, monkeypatch):
    from backend.providers import prices as prices_provider

    monkeypatch.setattr(
        prices_provider,
        "fetch_daily_closes",
        lambda ticker, days: [
            {"as_of": "2000-01-01", "close": 10.0},
            {"as_of": "2000-01-02", "close": 11.0},
        ],
    )
    client.post("/api/sync")
    body = client.get("/api/allocation/series?dim=by_currency&key=USD").json()
    assert body["dim"] == "by_currency" and body["key"] == "USD"
    assert len(body["points"]) == 2
    assert body["end_value"] > 0


def test_allocation_series_rejects_an_unknown_dimension(client, monkeypatch):
    client.post("/api/sync")
    body = client.get("/api/allocation/series?dim=by_astrology&key=Leo").json()
    assert "Unknown allocation dimension" in body["error"]


def test_allocation_series_validates_the_window(client):
    assert client.get("/api/allocation/series?dim=by_sector&key=X&days=0").status_code == 422


# ------------------------------------------------------------ service layer


def test_unknown_provider_raises_provider_error(settings):
    with pytest.raises(ProviderError, match="Unknown provider"):
        get_provider(settings, "nope")


def test_describe_providers_marks_the_selected_one(settings):
    rows = describe_providers(settings)
    assert [r["name"] for r in rows if r["selected"]] == ["demo"]


def test_dashboard_without_data_and_without_sync_raises(settings, tmp_path):
    service = DashboardService(settings, SnapshotStore(tmp_path / "x.sqlite3"))
    with pytest.raises(ProviderError, match="No data cached"):
        service.dashboard(allow_sync=False)


# --------------------------------------------------------------- basic auth


def _protected_client(tmp_path, monkeypatch, username: str = "doc", password: str = "secret"):
    from backend import main

    protected = Settings(
        provider="demo",
        db_path=tmp_path / "auth.sqlite3",
        auth_username=username,
        auth_password=password,
    )
    monkeypatch.setattr(main, "settings", protected)
    monkeypatch.setattr(
        main, "service", DashboardService(protected, SnapshotStore(protected.db_path))
    )
    return TestClient(main.app)


def test_no_credentials_configured_means_no_login_prompt(client):
    assert client.get("/api/health").status_code == 200


def test_missing_credentials_are_rejected(tmp_path, monkeypatch):
    client = _protected_client(tmp_path, monkeypatch)
    resp = client.get("/api/health")
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"].startswith("Basic")


def test_wrong_password_is_rejected(tmp_path, monkeypatch):
    client = _protected_client(tmp_path, monkeypatch)
    resp = client.get("/api/health", auth=("doc", "wrong"))
    assert resp.status_code == 401


def test_correct_credentials_are_accepted(tmp_path, monkeypatch):
    client = _protected_client(tmp_path, monkeypatch)
    resp = client.get("/api/health", auth=("doc", "secret"))
    assert resp.status_code == 200


def test_auth_protects_the_frontend_too(tmp_path, monkeypatch):
    client = _protected_client(tmp_path, monkeypatch)
    assert client.get("/").status_code == 401
    assert client.get("/static/app.js").status_code == 401


def test_stored_nav_history_outlives_a_single_snapshot(settings, tmp_path):
    """A cpapi-style point-in-time sync accumulates into a real series."""
    from backend.models import AccountSummary, NavPoint, PortfolioSnapshot

    store = SnapshotStore(tmp_path / "hist.sqlite3")
    service = DashboardService(settings, store)
    for day, nav in [("2026-01-01", 100.0), ("2026-01-02", 110.0), ("2026-01-03", 120.0)]:
        store.save_snapshot(
            PortfolioSnapshot(
                provider="cpapi",
                summary=AccountSummary(account_id="U1", net_liquidation=nav),
                nav_history=[NavPoint(day, nav)],
            )
        )
    payload = service.dashboard(allow_sync=False)
    assert payload["nav"]["observations"] == 3
    assert payload["nav"]["total_return_pct"] == pytest.approx(20.0)


def test_api_live_is_inert_for_the_demo_provider(client):
    body = client.get("/api/live").json()
    assert body["enabled"] is False
    assert body["live"] is None and body["dashboard"] is None


# ------------------------------------------------------------ holding charts


def test_holding_chart_returns_demo_ohlcv_position_and_holding_period(client):
    res = client.get("/api/holdings/BRK%20B/chart")
    assert res.status_code == 200
    body = res.json()
    assert body["symbol"] == "BRK B"
    assert body["yahoo_ticker"] == "BRK-B"
    assert len(body["bars"]) > 250
    assert body["position"]["cost_basis_price"] > 0
    assert "holding_period" in body
    assert body["stale"] is False
    assert body["warning"] == ""


def test_holding_chart_returns_404_for_unknown_symbol(client):
    assert client.get("/api/holdings/NOT_IN_BOOK/chart").status_code == 404


def test_holding_chart_gracefully_returns_warning_when_ohlcv_unavailable(tmp_path, monkeypatch):
    from backend import main
    from backend.models import AccountSummary, PortfolioSnapshot, Position, Trade
    from backend.providers import ohlcv as ohlcv_provider

    settings = Settings(provider="flex", db_path=tmp_path / "flex_chart.sqlite3")
    store = SnapshotStore(settings.db_path)
    store.save_snapshot(
        PortfolioSnapshot(
            provider="flex",
            summary=AccountSummary(account_id="U1", base_currency="USD", net_liquidation=2000.0),
            positions=[
                Position(
                    symbol="SMH",
                    exchange="LSEETF",
                    currency="USD",
                    quantity=10,
                    mark_price=90.0,
                    cost_basis_price=80.0,
                )
            ],
            trades=[
                Trade(trade_date="2026-04-01", symbol="SMH", side="BUY", quantity=10, price=80.0)
            ],
        )
    )
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "service", DashboardService(settings, store))
    monkeypatch.setattr(
        ohlcv_provider,
        "fetch_ohlcv",
        lambda _pos, _days: (_ for _ in ()).throw(ProviderError("Yahoo offline")),
    )

    res = TestClient(main.app).get("/api/holdings/SMH/chart")
    assert res.status_code == 200
    body = res.json()
    assert body["bars"] == []
    assert "Yahoo offline" in body["warning"]
    assert body["holding_period"]["exact"] is True
    assert body["holding_period"]["held_since"] == "2026-04-01"


def test_holding_chart_uses_stale_cache_when_refresh_fails(tmp_path, monkeypatch):
    from backend import main
    from backend.models import AccountSummary, PortfolioSnapshot, Position
    from backend.providers import ohlcv as ohlcv_provider

    settings = Settings(provider="flex", db_path=tmp_path / "stale_chart.sqlite3")
    store = SnapshotStore(settings.db_path)
    store.save_snapshot(
        PortfolioSnapshot(
            provider="flex",
            summary=AccountSummary(account_id="U1", base_currency="USD", net_liquidation=1000.0),
            positions=[
                Position(
                    symbol="NVDA",
                    exchange="NASDAQ",
                    currency="USD",
                    quantity=5,
                    mark_price=150.0,
                    cost_basis_price=100.0,
                )
            ],
        )
    )
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "service", DashboardService(settings, store))

    good_result = ohlcv_provider.OHLCVResult(
        ticker="NVDA",
        currency="USD",
        bars=[{"as_of": "2026-11-28", "open": 148.0, "high": 152.0, "low": 147.0, "close": 150.0, "volume": 1000.0}],
        splits=[],
    )
    monkeypatch.setattr(ohlcv_provider, "fetch_ohlcv", lambda _pos, _days: good_result)
    tc = TestClient(main.app)
    first = tc.get("/api/holdings/NVDA/chart").json()
    assert len(first["bars"]) == 1 and first["stale"] is False

    monkeypatch.setattr(
        ohlcv_provider,
        "fetch_ohlcv",
        lambda _pos, _days: (_ for _ in ()).throw(ProviderError("timeout")),
    )
    refreshed = tc.get("/api/holdings/NVDA/chart?refresh=true").json()
    assert len(refreshed["bars"]) == 1
    assert refreshed["stale"] is True
    assert "timeout" in refreshed["warning"]


def test_charts_static_modules_are_served_with_cache_busting(client):
    app_js = client.get("/static/app.js")
    assert app_js.status_code == 200
    assert "./charts_tab.js?v=" in app_js.text

    charts_tab = client.get("/static/charts_tab.js")
    assert charts_tab.status_code == 200
    assert "./stock_chart.js?v=" in charts_tab.text
    assert "./charts.js?v=" in charts_tab.text

    stock_chart = client.get("/static/stock_chart.js")
    assert stock_chart.status_code == 200
    assert "./charts.js?v=" in stock_chart.text


def test_holdings_technicals_returns_sma50_and_sma200_for_demo_positions(client):
    res = client.get("/api/holdings/technicals")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] > 0
    assert body["covered"] == body["total"]
    assert body["warnings"] == []
    nvda = body["items"]["NVDA"]
    assert nvda["sma50"] is not None
    assert nvda["sma200"] is not None
    assert isinstance(nvda["below_sma50"], bool)
    assert isinstance(nvda["below_sma200"], bool)


def test_holdings_technicals_reuses_sqlite_cache_and_handles_fetch_failure(tmp_path, monkeypatch):
    from backend import main
    from backend.models import AccountSummary, PortfolioSnapshot, Position
    from backend.providers import ohlcv as ohlcv_provider

    settings = Settings(provider="flex", db_path=tmp_path / "tech_cache.sqlite3")
    store = SnapshotStore(settings.db_path)
    store.save_snapshot(
        PortfolioSnapshot(
            provider="flex",
            summary=AccountSummary(account_id="U1", base_currency="USD", net_liquidation=5000.0),
            positions=[
                Position(symbol="NVDA", exchange="NASDAQ", currency="USD", quantity=10, mark_price=90.0),
                Position(symbol="FAIL", exchange="NASDAQ", currency="USD", quantity=5, mark_price=50.0),
            ],
        )
    )
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "service", DashboardService(settings, store))

    calls = 0
    from datetime import date, timedelta
    start_d = date(2025, 1, 1)
    bars_200 = [
        {"as_of": (start_d + timedelta(days=i)).isoformat(), "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000.0}
        for i in range(200)
    ]

    def fake_fetch(pos, _days):
        nonlocal calls
        calls += 1
        if pos.symbol == "FAIL":
            raise ProviderError("no data")
        return ohlcv_provider.OHLCVResult(ticker="NVDA", currency="USD", bars=bars_200, splits=[])

    monkeypatch.setattr(ohlcv_provider, "fetch_ohlcv", fake_fetch)
    tc = TestClient(main.app)

    first = tc.get("/api/holdings/technicals").json()
    assert calls == 2
    assert first["covered"] == 1 and first["total"] == 2
    assert first["items"]["NVDA"]["below_sma50"] is True
    assert first["items"]["NVDA"]["below_sma200"] is True
    assert first["items"]["FAIL"]["sma50"] is None
    assert len(first["warnings"]) == 1

    second = tc.get("/api/holdings/technicals").json()
    assert calls == 2  # served from SQLite cache + negative cache
    assert second["items"]["NVDA"]["sma200"] == pytest.approx(100.0)
