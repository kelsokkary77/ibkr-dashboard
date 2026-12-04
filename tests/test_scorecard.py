"""Scorecard layer tests. No network: the HTTP call is always stubbed."""

from __future__ import annotations

import json
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.scorecard import (
    Offline,
    ScorecardService,
    SourceBusy,
    Unsupported,
    blank_item,
    build_item,
    display_url,
    load_cache,
    sharia_state,
    situs_state,
    verdict_kind,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
APP_URL = "https://stock-scorecard.mooo.com"
NOW = 1792704000.0  # 2026-10-22T12:00:00Z, a quiet Thursday
STAMP = datetime.fromtimestamp(NOW, timezone.utc).isoformat(timespec="seconds")


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def report() -> dict:
    return load_fixture("scorecard_analyze_nvda.json")


@pytest.fixture(scope="module")
def screen_row() -> dict:
    return load_fixture("scorecard_screen_nvda.json")["rows"][0]


def position(symbol: str, value: float, *, currency: str = "USD", asset_class: str = "STK"):
    return {
        "symbol": symbol,
        "asset_class": asset_class,
        "currency": currency,
        "market_value": value,
    }


class FakeSource:
    """Stands in for ``scorecard.http_get_json``; records every call."""

    def __init__(self, report: dict | None = None, screen: dict | None = None):
        self.report = report if report is not None else load_fixture("scorecard_analyze_nvda.json")
        self.screen = screen if screen is not None else load_fixture("scorecard_screen_nvda.json")
        self.calls: list[str] = []
        self.errors: dict[str, list[Exception]] = {}
        self.sleeps: list[float] = []

    def fail(self, symbol: str, *errors: Exception) -> None:
        self.errors.setdefault(symbol, []).extend(errors)

    def __call__(self, url: str, timeout: float) -> dict:
        self.calls.append(url)
        if url.endswith("/api/screen"):
            if isinstance(self.screen, Exception):
                raise self.screen
            return self.screen
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        symbol = query["symbol"][0]
        queued = self.errors.get(symbol)
        if queued:
            raise queued.pop(0)
        if isinstance(self.report, Exception):
            raise self.report
        if callable(self.report):
            return self.report(symbol)
        return self.report

    @property
    def analyze_calls(self) -> list[str]:
        return [url for url in self.calls if "/api/analyze" in url]


def poll(service) -> dict:
    """One GET (which queues work) followed by a synchronous drain."""
    service.snapshot()
    service.run_pending()
    return service.snapshot()


def make_service(tmp_path, positions, source, monkeypatch, *, settings=None):
    """A service that never spawns its worker thread; tests call run_pending()."""
    settings = settings or Settings(provider="demo", db_path=tmp_path / "test.sqlite3")
    clock = {"now": NOW}
    service = ScorecardService(
        settings,
        lambda: positions,
        cache_path=tmp_path / "scorecard_cache.json",
        now=lambda: clock["now"],
        sleep=source.sleeps.append,
        fetch=source,
    )

    def no_worker() -> None:
        return None

    monkeypatch.setattr(service, "_start_worker_locked", no_worker)
    return service, clock


# ------------------------------------------------------------ report mapping


def test_build_item_maps_the_real_report(report, screen_row):
    item = build_item(
        "NVDA", report, screen_row, app_url=APP_URL, fetched_at=STAMP
    )

    assert item["ticker"] == "NVDA"
    assert item["state"] == "ok"
    assert item["error"] is None
    assert item["fetched_at"] == STAMP
    assert item["stale"] is False
    assert item["verdict"] == "Fair"
    assert item["verdict_kind"] == "good"
    assert item["price"] == 213.19  # analyze.price, not the screen snapshot
    assert item["base"] == 203.9  # screen.base, rounded for display
    assert item["dev_pct"] == 8.9  # screen.dev is a fraction
    assert item["quality"] == 84  # screen.q is 0-10
    assert item["business"] == 92
    assert item["sharia"] == "pass"
    assert item["situs"] == "US"
    assert item["next_earnings"] == "2026-11-17"  # New York trading date
    assert item["insider"] == {"buys": 0, "sells": 8}
    assert item["flags"] == []
    assert item["report_url"] == "https://stock-scorecard.mooo.com/#NVDA"


def test_build_item_with_only_the_report_leaves_derived_fields_null(report):
    item = build_item("NVDA", report, None, app_url=APP_URL, fetched_at=STAMP)
    assert item["price"] == 213.19
    assert item["next_earnings"] == "2026-11-17"
    assert item["insider"] == {"buys": 0, "sells": 8}
    for field in ("verdict", "verdict_kind", "base", "dev_pct", "quality", "business",
                  "sharia", "situs"):
        assert item[field] is None, field


def test_build_item_survives_a_junk_report():
    item = build_item("X", {}, {}, app_url=APP_URL, fetched_at=STAMP)
    assert item["state"] == "ok"
    assert item["price"] is None and item["next_earnings"] is None
    assert item["insider"] == {"buys": None, "sells": None}
    assert item["flags"] == []


def test_flags_merge_warnings_and_alerts_without_duplicates():
    payload = {
        "warnings": ["timed out, try again shortly: SEC filings"],
        "alerts": ["  insider data\nis stale  ", "timed out, try again shortly: SEC filings"],
    }
    item = build_item("X", payload, None, app_url=APP_URL, fetched_at=STAMP)
    assert item["flags"] == [
        "timed out, try again shortly: SEC filings",
        "insider data is stale",
    ]


def test_insider_codes_are_counted():
    payload = {"insiders": {"trades": [
        {"code": "P"}, {"code": "S"}, {"code": "P"}, {"code": "M"}, {"code": "s"},
    ]}}
    item = build_item("X", payload, None, app_url=APP_URL, fetched_at=STAMP)
    assert item["insider"] == {"buys": 2, "sells": 2}


@pytest.mark.parametrize(
    ("label", "kind", "expected"),
    [
        ("Attractive", None, "good"),
        ("Fair", "good", "good"),
        ("Hold", None, "warn"),
        ("Watch", None, "warn"),
        ("Stretched", None, "warn"),
        ("Speculative", None, "warn"),
        ("Avoid", None, "bad"),
        ("Overpriced", "crit", "bad"),
        ("Not rated", None, "neutral"),
        ("Incomplete", "neutral", "neutral"),
        # the app's own kind wins over its label
        ("Fair", "warn", "warn"),
        ("Weird", None, None),
        (None, None, None),
    ],
)
def test_verdict_kind_follows_the_scorecard_vocabulary(label, kind, expected):
    assert verdict_kind(label, kind) == expected


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("Likely compliant", "pass"),
        ("Compliant", "pass"),
        ("Not compliant", "fail"),
        ("Review", "unclear"),
        ("Not in SEC record", None),
        (None, None),
    ],
)
def test_sharia_translation(word, expected):
    assert sharia_state(word) == expected


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("US situs", "US"),
        ("Non-US", "foreign"),
        ("Not in SEC record", None),
        (None, None),
    ],
)
def test_situs_translation(word, expected):
    assert situs_state(word) == expected


def test_display_url_rewrites_loopback():
    assert display_url("http://127.0.0.1:8765") == "http://localhost:8765"
    assert display_url("http://localhost:9000/") == "http://localhost:9000/"
    assert display_url("http://scorecard.lan:8765") == "http://scorecard.lan:8765"


# ------------------------------------------------------------------- cache


def test_corrupt_cache_file_is_ignored_not_raised(tmp_path, monkeypatch):
    cache_path = tmp_path / "cache.json"
    cache_path.write_text("{this is not json", encoding="utf-8")
    assert load_cache(cache_path) == {}

    source = FakeSource()
    settings = Settings(provider="demo", db_path=tmp_path / "t.sqlite3")
    service = ScorecardService(
        settings,
        lambda: [position("NVDA", 1000.0)],
        cache_path=cache_path,
        now=lambda: NOW,
        sleep=source.sleeps.append,
        fetch=source,
    )
    monkeypatch.setattr(service, "_start_worker_locked", lambda: None)
    body = service.snapshot()
    assert body["status"] in {"running", "ok"}
    assert body["items"]["NVDA"]["state"] == "pending"


def test_cache_entries_with_the_wrong_shape_are_dropped(tmp_path):
    cache_path = tmp_path / "cache.json"
    cache_path.write_text(json.dumps({
        "NVDA": {"fetched_at": STAMP, "item": {"ticker": "NVDA", "state": "ok"}},
        "BROKEN": {"fetched_at": "nope"},
        "LIST": ["not", "a", "dict"],
        "NOITEM": {"fetched_at": STAMP},
    }), encoding="utf-8")
    cache = load_cache(cache_path)
    assert set(cache) == {"NVDA"}


def test_ttl_expiry_marks_stale_then_refetches(tmp_path, monkeypatch):
    source = FakeSource()
    service, clock = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)

    body = poll(service)
    assert body["items"]["NVDA"]["state"] == "ok"
    assert body["items"]["NVDA"]["stale"] is False
    assert body["status"] == "ok"

    clock["now"] += 19 * 3600  # inside the 20h TTL
    assert service.snapshot()["items"]["NVDA"]["stale"] is False

    clock["now"] += 2 * 3600  # now past it
    body = service.snapshot()
    assert body["items"]["NVDA"]["stale"] is True
    assert body["status"] == "running"
    assert len(source.analyze_calls) == 1

    service.run_pending()
    assert len(source.analyze_calls) == 2
    assert service.snapshot()["items"]["NVDA"]["stale"] is False


def test_a_holding_first_analyzed_without_a_screen_row_is_refetched(
    tmp_path, monkeypatch
):
    """The screen index rebuilds for hours; an analysis that lands mid-rebuild
    has no verdict. Once the row exists the same day, it must be refetched
    instead of showing "not scored" until the 20h TTL runs out."""
    source = FakeSource(screen={"rows": []})
    service, clock = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)

    body = poll(service)
    assert body["items"]["NVDA"]["state"] == "ok"
    assert body["items"]["NVDA"]["verdict"] is None
    assert body["items"]["NVDA"]["stale"] is False
    assert len(source.analyze_calls) == 1

    # The index finishes; the analysis is still hours from its TTL.
    source.screen = load_fixture("scorecard_screen_nvda.json")
    clock["now"] += 6 * 60
    body = service.snapshot()
    assert body["items"]["NVDA"]["stale"] is False

    # The worker reloads the index, sees the row, and refetches on its own.
    service.run_pending()
    body = service.snapshot()
    assert body["items"]["NVDA"]["verdict"] == "Fair"
    assert body["items"]["NVDA"]["dev_pct"] is not None
    assert len(source.analyze_calls) == 2

    # Once it has a verdict it is not fetched again before the TTL.
    service.snapshot()
    service.run_pending()
    assert len(source.analyze_calls) == 2


def test_successful_fetch_is_persisted_atomically(tmp_path, monkeypatch):
    source = FakeSource()
    service, _ = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)
    poll(service)

    cache_path = tmp_path / "scorecard_cache.json"
    assert cache_path.is_file()
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    assert data["NVDA"]["fetched_at"] == data["NVDA"]["item"]["fetched_at"]
    assert data["NVDA"]["item"]["state"] == "ok"
    assert not cache_path.with_name(cache_path.name + ".tmp").exists()


# ----------------------------------------------------------------- offline


def test_offline_status_and_backoff(tmp_path, monkeypatch):
    source = FakeSource(screen=Offline("connection refused"))
    service, clock = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)

    body = service.snapshot()
    assert body["status"] == "running"  # the probe has just been queued
    assert body["items"]["NVDA"]["state"] == "pending"
    assert body["items"]["NVDA"]["error"] is None
    assert body["checked_at"] is None

    service.run_pending()
    assert source.calls == ["https://stock-scorecard.mooo.com/api/screen"]

    # Inside the 60s backoff the next poll must not touch the network again.
    clock["now"] += 30
    body = service.snapshot()
    assert body["status"] == "offline"
    service.run_pending()
    assert len(source.calls) == 1

    # After it, one probe is allowed -- and a good answer clears offline.
    clock["now"] += 31
    source.screen = load_fixture("scorecard_screen_nvda.json")
    body = service.snapshot()
    assert body["status"] == "running"
    service.run_pending()
    body = service.snapshot()
    assert body["status"] == "ok"
    assert body["items"]["NVDA"]["state"] == "ok"


def test_offline_keeps_the_last_good_item(tmp_path, monkeypatch):
    source = FakeSource()
    service, clock = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)
    poll(service)

    clock["now"] += 21 * 3600
    source.report = Offline("connection refused")
    service.snapshot()
    service.run_pending()

    item = service.snapshot()["items"]["NVDA"]
    assert item["state"] == "ok"  # cached verdict still shown
    assert item["stale"] is True
    assert service.snapshot()["status"] == "offline"


# ------------------------------------------------------------- unsupported


def test_unsupported_ticker_is_recorded_and_not_retried_same_day(tmp_path, monkeypatch):
    source = FakeSource()
    source.fail("SPWI", Unsupported("No data found for SPWI. Check the ticker."))
    service, clock = make_service(tmp_path, [position("SPWI", 1000.0)], source, monkeypatch)

    body = poll(service)
    item = body["items"]["SPWI"]
    assert item["state"] == "unsupported"
    assert "No data found for SPWI" in item["error"]
    assert item["stale"] is False
    assert item["price"] is None

    service.run_pending()
    assert len(source.analyze_calls) == 1

    clock["now"] += 24 * 3600  # a new day: allowed to try once more
    service.snapshot()
    service.run_pending()
    assert len(source.analyze_calls) == 2


def test_foreign_and_non_usd_holdings_are_unsupported_without_a_fetch(
    tmp_path, monkeypatch
):
    source = FakeSource()
    positions = [
        position("SAP.DE", 2000.0),
        position("RMS", 4000.0, currency="EUR"),
        position("BRK.B", 1000.0),
    ]
    service, _ = make_service(tmp_path, positions, source, monkeypatch)

    body = service.snapshot()
    assert source.calls == []
    assert body["items"]["SAP.DE"]["state"] == "unsupported"
    assert "not a US listing" in body["items"]["SAP.DE"]["error"]
    assert body["items"]["RMS"]["state"] == "unsupported"
    assert "EUR" in body["items"]["RMS"]["error"]
    # a US share class suffix is not a foreign exchange
    assert body["items"]["BRK.B"]["state"] == "pending"
    assert body["summary"]["total_value"] == 7000.0
    assert body["summary"]["covered_value"] == 0.0


# ---------------------------------------------------------------- retries


def test_busy_source_is_retried_twice_with_backoff(tmp_path, monkeypatch):
    source = FakeSource()
    source.fail("NVDA", SourceBusy("busy"), SourceBusy("busy"))
    service, _ = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)

    poll(service)

    assert source.sleeps == [5.0, 15.0]
    assert service.snapshot()["items"]["NVDA"]["state"] == "ok"


def test_a_source_that_stays_busy_becomes_an_error(tmp_path, monkeypatch):
    source = FakeSource()
    source.fail("NVDA", SourceBusy("busy"), SourceBusy("busy"), SourceBusy("busy"))
    service, _ = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)

    poll(service)

    assert source.sleeps == [5.0, 15.0]
    item = service.snapshot()["items"]["NVDA"]
    assert item["state"] == "error"
    assert "503" in item["error"]


# ---------------------------------------------------------------- summary


def _cached_item(ticker: str, **fields) -> dict:
    item = blank_item(ticker, APP_URL)
    item.update(state="ok", fetched_at=STAMP, stale=False, **fields)
    return {"fetched_at": STAMP, "item": item}


def test_summary_arithmetic_over_positions(tmp_path, monkeypatch):
    positions = [
        position("NVDA", 10000.0),
        position("TSM", 2000.0),
        position("SPWI", 1000.0),
        position("RMS", 4000.0, currency="EUR"),
        position("USD", 50000.0, asset_class="CASH"),  # not a stock: excluded
    ]
    source = FakeSource()
    service, _ = make_service(tmp_path, positions, source, monkeypatch)
    service._cache = {
        "NVDA": _cached_item(
            "NVDA", verdict="Avoid", verdict_kind="bad", dev_pct=20.0,
            sharia="fail", situs="US",
        ),
        "TSM": _cached_item(
            "TSM", verdict="Fair", verdict_kind="good", dev_pct=-20.0,
            sharia="pass", situs="foreign",
        ),
        "SPWI": _cached_item(
            "SPWI", verdict="Hold", verdict_kind="warn", dev_pct=0.0,
            sharia="unclear", situs=None,
        ),
    }

    body = service.snapshot()
    summary = body["summary"]

    assert body["progress"] == {"done": 4, "total": 4}
    assert summary["total_value"] == 17000.0
    assert summary["covered_value"] == 13000.0
    assert summary["covered_pct"] == 76.5
    assert summary["avoid_value"] == 10000.0
    # The number is made of specific verdicts; the card names them so a book
    # with no literal "Avoid" does not look like a contradiction.
    assert summary["avoid_breakdown"] == [
        {"verdict": "Avoid", "value": 10000.0, "tickers": ["NVDA"]}
    ]
    assert summary["expensive_value"] == 10000.0
    assert summary["cheap_value"] == 2000.0
    assert summary["non_halal_value"] == 10000.0
    assert summary["us_situs_value"] == 10000.0
    assert summary["us_situs_threshold"] == 60000.0


def test_universe_is_sorted_deduped_and_stock_only(tmp_path, monkeypatch):
    positions = [
        position("nvda", 1000.0),
        position("NVDA", 500.0),
        position("AAPL", 2000.0),
        position("USD", 9000.0, asset_class="CASH"),
    ]
    service, _ = make_service(tmp_path, positions, FakeSource(), monkeypatch)
    totals, currencies = service.universe(positions)
    assert list(totals) == ["AAPL", "NVDA"]
    assert totals["NVDA"] == 1500.0
    assert currencies["NVDA"] == "USD"


def test_refresh_forces_every_ticker_stale_and_non_blocking(tmp_path, monkeypatch):
    source = FakeSource()
    service, _ = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)
    poll(service)
    assert service.snapshot()["items"]["NVDA"]["stale"] is False

    assert service.refresh() == {"started": True}
    body = service.snapshot()
    assert body["items"]["NVDA"]["stale"] is True
    assert body["status"] == "running"

    service.run_pending()
    assert service.snapshot()["items"]["NVDA"]["stale"] is False


def test_failed_ticker_is_retried_after_five_minutes(tmp_path, monkeypatch):
    from backend.scorecard import FetchFailed

    source = FakeSource()
    source.fail("NVDA", FetchFailed("the scorecard app answered with invalid JSON"))
    service, clock = make_service(tmp_path, [position("NVDA", 1000.0)], source, monkeypatch)

    assert poll(service)["items"]["NVDA"]["state"] == "error"

    clock["now"] += 60  # too soon
    poll(service)
    assert len(source.analyze_calls) == 1

    clock["now"] += 300
    poll(service)
    assert len(source.analyze_calls) == 2
    assert service.snapshot()["items"]["NVDA"]["state"] == "ok"


# ------------------------------------------------------------------ routes


class StubDashboard:
    def __init__(self, positions):
        self._positions = positions

    def dashboard(self, allow_sync: bool = True) -> dict:
        return {"positions": self._positions}


def test_routes_serve_the_contract_and_start_refreshes(tmp_path, monkeypatch):
    from backend import main

    positions = [position("NVDA", 1000.0)]
    # This machine's .env turns on Basic Auth; the route test must not need it.
    settings = Settings(provider="demo", db_path=tmp_path / "api.sqlite3")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "service", StubDashboard(positions))
    source = FakeSource()
    service, _ = make_service(
        tmp_path, positions, source, monkeypatch, settings=settings
    )
    monkeypatch.setattr(main, "scorecard", service)
    client = TestClient(main.app)

    body = client.get("/api/scorecard").json()
    assert set(body) == {"status", "checked_at", "progress", "app_url", "summary", "items"}
    assert body["app_url"] == "https://stock-scorecard.mooo.com"
    assert body["progress"] == {"done": 0, "total": 1}
    assert body["items"]["NVDA"]["state"] == "pending"
    assert set(body["items"]["NVDA"]) == {
        "ticker", "state", "error", "fetched_at", "stale", "verdict",
        "verdict_kind", "price", "base", "dev_pct", "quality", "business",
        "sharia", "situs", "next_earnings", "insider", "flags", "report_url",
    }
    assert body["summary"]["us_situs_threshold"] == 60000.0

    assert client.post("/api/scorecard/refresh").json() == {"started": True}


def test_the_worker_starts_to_load_the_index_even_with_nothing_queued(
    tmp_path, monkeypatch
):
    """A cached holding with no verdict is only healed if the index loads."""
    import threading

    source = FakeSource()
    service = ScorecardService(
        Settings(provider="demo", db_path=tmp_path / "test.sqlite3"),
        lambda: [position("NVDA", 1000.0)],
        cache_path=tmp_path / "scorecard_cache.json",
        now=lambda: NOW,
        sleep=source.sleeps.append,
        fetch=source,
    )
    ran = threading.Event()
    monkeypatch.setattr(service, "_worker_main", lambda: ran.set())

    service._start_worker_locked()
    assert ran.wait(2.0), "no index means no verdicts, so the worker must run"

    # With a fresh index and an empty queue there is nothing to do.
    service._busy = False
    service._screen_at = STAMP
    ran.clear()
    service._start_worker_locked()
    assert not ran.wait(0.2)


def test_cached_report_url_is_rewritten_to_configured_app_url(tmp_path, monkeypatch):
    cache_path = tmp_path / "scorecard_cache.json"
    old_item = blank_item("NVDA", "http://localhost:8765")
    old_item["state"] = "ok"
    old_item["verdict"] = "Fair"
    old_item["verdict_kind"] = "good"
    cache_path.write_text(
        json.dumps({"NVDA": {"fetched_at": STAMP, "item": old_item}}),
        encoding="utf-8",
    )
    settings = Settings(
        provider="demo",
        db_path=tmp_path / "t.sqlite3",
        scorecard_url="https://stock-scorecard.mooo.com",
    )
    service = ScorecardService(
        settings,
        lambda: [position("NVDA", 1000.0)],
        cache_path=cache_path,
        now=lambda: NOW,
        fetch=FakeSource(),
    )
    monkeypatch.setattr(service, "_start_worker_locked", lambda: None)
    body = service.snapshot()
    assert body["app_url"] == "https://stock-scorecard.mooo.com"
    assert body["items"]["NVDA"]["report_url"] == "https://stock-scorecard.mooo.com/#NVDA"


def test_make_token_fetcher_logs_in_via_api_login_on_401(monkeypatch):
    import io
    import urllib.error
    import urllib.request
    from backend.scorecard import make_token_fetcher

    calls: list[tuple[str, str, dict[str, str]]] = []
    logged_in = {"ok": False}

    class _FakeResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, req, timeout=10.0):
            url = req.full_url
            method = req.get_method()
            headers = {k.lower(): v for k, v in req.header_items()}
            calls.append((method, url, headers))
            if url.endswith("/api/login"):
                assert json.loads(req.data.decode("utf-8")) == {"token": "secret-tok"}
                logged_in["ok"] = True
                return _FakeResp(b'{"ok":true}')
            if not logged_in["ok"]:
                raise urllib.error.HTTPError(
                    url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"Authentication required"}')
                )
            return _FakeResp(b'{"rows":[]}')

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: _FakeOpener())
    fetcher = make_token_fetcher("https://stock-scorecard.mooo.com", "secret-tok")
    payload = fetcher("https://stock-scorecard.mooo.com/api/screen", 10.0)
    assert payload == {"rows": []}
    assert [c[1] for c in calls] == [
        "https://stock-scorecard.mooo.com/api/screen",
        "https://stock-scorecard.mooo.com/api/login",
        "https://stock-scorecard.mooo.com/api/screen",
    ]
    assert calls[0][2]["authorization"] == "Bearer secret-tok"


def test_refresh_progress_excludes_stale_queued_items_until_refetched(
    tmp_path, monkeypatch
):
    positions = [
        position("NVDA", 1000.0),
        position("SAP.DE", 1000.0, currency="EUR"),
    ]
    source = FakeSource()
    service, _ = make_service(tmp_path, positions, source, monkeypatch)
    service.snapshot()
    service.run_pending()

    done_body = service.snapshot()
    assert done_body["status"] == "ok"
    assert done_body["progress"] == {"done": 2, "total": 2}

    # Forcing a refresh marks holdings stale & queued until refetched.
    service.refresh()
    mid_body = service.snapshot()
    assert mid_body["status"] == "running"
    assert mid_body["progress"] == {"done": 0, "total": 2}

    service.run_pending()
    end_body = service.snapshot()
    assert end_body["status"] == "ok"
    assert end_body["progress"] == {"done": 2, "total": 2}
