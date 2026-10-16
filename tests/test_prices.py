"""Yahoo ticker guessing and price-history fetching for held securities."""

import httpx
import pytest

from backend.providers import prices
from backend.providers.base import ProviderError

CHART_PAYLOAD = {
    "chart": {
        "result": [
            {
                "timestamp": [1767225600, 1767312000],
                "indicators": {"adjclose": [{"adjclose": [468.0, 470.0]}]},
            }
        ],
        "error": None,
    }
}


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self):
        return self._payload


# ------------------------------------------------------------- ticker guessing


def test_a_us_venue_uses_the_bare_ticker():
    assert prices.candidate_tickers("NVDA", "NASDAQ", "USD") == ["NVDA"]


def test_a_known_foreign_venue_gets_its_yahoo_suffix_first():
    assert prices.candidate_tickers("ASM", "AEB", "EUR")[0] == "ASM.AS"
    assert prices.candidate_tickers("DSY", "SBF", "EUR")[0] == "DSY.PA"
    assert prices.candidate_tickers("SEMI", "LSEETF", "GBP")[0] == "SEMI.L"


def test_the_bare_ticker_is_always_a_fallback():
    # Plenty of IBKR rows carry a local venue code for a name that also
    # trades -- and is quoted -- in the US.
    assert "ASM" in prices.candidate_tickers("ASM", "AEB", "EUR")


def test_an_unmapped_foreign_venue_falls_back_to_currency_guesses():
    guesses = prices.candidate_tickers("FOO", "SOMEWHERE", "CHF")
    assert guesses[0] == "FOO.SW"
    assert guesses[-1] == "FOO"


def test_a_us_venue_never_gets_a_foreign_suffix():
    assert prices.candidate_tickers("SPY", "ARCA", "USD") == ["SPY"]


def test_class_share_spellings_are_offered():
    assert prices.candidate_tickers("BRK B", "NYSE", "USD")[0] == "BRK-B"


def test_an_empty_symbol_has_no_candidates():
    assert prices.candidate_tickers("", "NYSE", "USD") == []


def test_candidates_are_deduplicated():
    tickers = prices.candidate_tickers("SPY", "ARCA", "USD")
    assert len(tickers) == len(set(tickers))


# ------------------------------------------------------------------- fetching


def test_chart_payload_is_parsed_into_sorted_close_prices(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _FakeResponse(CHART_PAYLOAD))
    points = prices.fetch_daily_closes("NVDA")
    assert points == [
        {"as_of": "2026-01-01", "close": 468.0},
        {"as_of": "2026-01-02", "close": 470.0},
    ]


def test_network_failure_is_a_readable_provider_error(monkeypatch):
    def _raise(*a, **k):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx, "get", _raise)
    with pytest.raises(ProviderError, match="Could not fetch NVDA"):
        prices.fetch_daily_closes("NVDA")


def test_non_json_response_is_a_readable_provider_error(monkeypatch):
    class _NotJson:
        def raise_for_status(self):
            pass

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(httpx, "get", lambda *a, **k: _NotJson())
    with pytest.raises(ProviderError, match="unreadable response"):
        prices.fetch_daily_closes("NVDA")


def test_an_error_payload_names_the_reason(monkeypatch):
    payload = {
        "chart": {"result": None, "error": {"code": "Not Found", "description": "No data found"}}
    }
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _FakeResponse(payload))
    with pytest.raises(ProviderError, match="No data found"):
        prices.fetch_daily_closes("NOPE")


def test_rows_with_a_null_close_are_skipped(monkeypatch):
    payload = {
        "chart": {
            "result": [
                {
                    "timestamp": [1767225600, 1767312000],
                    "indicators": {"adjclose": [{"adjclose": [None, 470.0]}]},
                }
            ],
            "error": None,
        }
    }
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _FakeResponse(payload))
    assert prices.fetch_daily_closes("NVDA") == [{"as_of": "2026-01-02", "close": 470.0}]


def test_a_label_is_used_in_error_messages(monkeypatch):
    def _raise(*a, **k):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(httpx, "get", _raise)
    with pytest.raises(ProviderError, match="S&P 500"):
        prices.fetch_daily_closes("SPY", label="S&P 500 (SPY)")
