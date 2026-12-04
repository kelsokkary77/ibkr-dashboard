"""Unit tests for the strict OHLCV + splits provider."""

from datetime import date, datetime, timezone

import pytest

from backend.models import Position
from backend.providers.base import ProviderError
from backend.providers.ohlcv import (
    OHLCVResult,
    check_ohlcv,
    demo_ohlcv,
    fetch_ohlcv,
    ohlcv_candidates,
    parse_ohlcv_payload,
)


def _ts(iso_day: str) -> int:
    dt = datetime.fromisoformat(f"{iso_day}T14:30:00+00:00")
    return int(dt.astimezone(timezone.utc).timestamp())


def test_ohlcv_candidates_forbids_bare_ticker_on_foreign_venues():
    smh = Position(symbol="SMH", exchange="LSEETF", currency="USD", mark_price=90.0)
    assert ohlcv_candidates(smh) == ["SMH.L"]

    argx = Position(symbol="ARGX", exchange="ENEXT.BE", currency="EUR", mark_price=900.0)
    assert ohlcv_candidates(argx) == ["ARGX.BR"]

    unknown = Position(symbol="XYZ", exchange="UNKNOWN_EX", currency="USD", mark_price=10.0)
    assert ohlcv_candidates(unknown) == []


def test_ohlcv_candidates_handles_class_shares_on_us_venues():
    brk = Position(symbol="BRK B", exchange="NYSE", currency="USD", mark_price=498.0)
    assert ohlcv_candidates(brk) == ["BRK-B", "BRK B"]


def test_parse_ohlcv_normalizes_gbp_pence_and_parses_splits():
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {"currency": "GBp", "symbol": "SEMI.L"},
                    "timestamp": [_ts("2026-07-10"), _ts("2026-07-13")],
                    "indicators": {
                        "quote": [
                            {
                                "open": [1100.0, 1140.0],
                                "high": [1150.0, 1180.0],
                                "low": [1090.0, 1120.0],
                                "close": [1135.0, 1170.0],
                                "volume": [10000, 12500],
                            }
                        ]
                    },
                    "events": {
                        "splits": {
                            "1783641600": {
                                "date": _ts("2026-07-12"),
                                "numerator": 3,
                                "denominator": 1,
                                "splitRatio": "3:1",
                            }
                        }
                    },
                }
            ]
        }
    }
    res = parse_ohlcv_payload("SEMI", "SEMI.L", payload)
    assert res.currency == "GBP"
    assert len(res.bars) == 2
    assert res.bars[0]["open"] == pytest.approx(11.0)
    assert res.bars[0]["close"] == pytest.approx(11.35)
    assert res.bars[0]["volume"] == 10000.0
    assert res.splits == [
        {"as_of": "2026-07-12", "numerator": 3.0, "denominator": 1.0, "ratio": 3.0}
    ]


def test_check_ohlcv_rejects_currency_mismatch_and_implausible_price():
    smh = Position(symbol="SMH", exchange="LSEETF", currency="USD", mark_price=90.0)

    wrong_ccy = OHLCVResult(
        ticker="SMH.L",
        currency="EUR",
        bars=[{"as_of": "2026-11-28", "open": 89.0, "high": 91.0, "low": 88.0, "close": 90.0, "volume": 100.0}],
        splits=[],
    )
    assert "currency" in check_ohlcv(smh, wrong_ccy).lower()

    us_trap = OHLCVResult(
        ticker="SMH",
        currency="USD",
        bars=[{"as_of": "2026-11-28", "open": 470.0, "high": 485.0, "low": 468.0, "close": 480.0, "volume": 100.0}],
        splits=[],
    )
    assert "off the synced mark price" in check_ohlcv(smh, us_trap)

    good = OHLCVResult(
        ticker="SMH.L",
        currency="USD",
        bars=[{"as_of": "2026-11-28", "open": 89.0, "high": 92.0, "low": 88.5, "close": 91.0, "volume": 5000.0}],
        splits=[],
    )
    assert check_ohlcv(smh, good) == ""


def test_fetch_ohlcv_falls_through_candidates_and_errors_cleanly():
    brk = Position(symbol="BRK B", exchange="NYSE", currency="USD", mark_price=498.0)
    seen_urls: list[str] = []

    def fake_get_json(url: str) -> dict:
        seen_urls.append(url)
        if "BRK-B" in url:
            return {
                "chart": {
                    "result": [
                        {
                            "meta": {"currency": "USD"},
                            "timestamp": [_ts("2026-11-28")],
                            "indicators": {
                                "quote": [
                                    {
                                        "open": [495.0],
                                        "high": [501.0],
                                        "low": [494.0],
                                        "close": [498.5],
                                        "volume": [100000],
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        raise AssertionError("Unexpected fallback")

    res = fetch_ohlcv(brk, get_json=fake_get_json)
    assert res.ticker == "BRK-B"
    assert "events=splits" in seen_urls[0]

    with pytest.raises(ProviderError):
        fetch_ohlcv(brk, get_json=lambda _url: {"chart": {"result": [], "error": {"description": "Not found"}}})


def test_demo_ohlcv_is_deterministic_and_ends_at_mark_price():
    pos = Position(symbol="NVDA", exchange="NASDAQ", currency="USD", mark_price=184.20)
    a = demo_ohlcv(pos, days=400, today=date(2026, 11, 30))
    b = demo_ohlcv(pos, days=400, today=date(2026, 11, 30))
    assert a.bars == b.bars
    assert a.bars[-1]["close"] == pytest.approx(184.20)
    assert len(a.bars) > 250
