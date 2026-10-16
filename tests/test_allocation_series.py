"""Group performance series: the pure repricing maths, then the caching layer."""

from datetime import datetime, timedelta, timezone

import pytest

from backend import analytics
from backend.models import PortfolioSnapshot, Position
from backend.providers.base import ProviderError
from backend.service import DashboardService

# Three trading days, rising. Used as the fetched history in the caching tests.
RISING = [
    {"as_of": "2026-01-01", "close": 10.0},
    {"as_of": "2026-01-02", "close": 11.0},
    {"as_of": "2026-01-03", "close": 12.0},
]
FALLING = [
    {"as_of": "2026-01-01", "close": 20.0},
    {"as_of": "2026-01-02", "close": 19.0},
    {"as_of": "2026-01-03", "close": 18.0},
]
# Same shape, but old enough that the "does the cache reach back far enough"
# check is satisfied -- the service tests are about caching, not coverage.
LONG_RISING = [
    {"as_of": "2000-01-01", "close": 10.0},
    {"as_of": "2000-01-02", "close": 11.0},
    {"as_of": "2000-01-03", "close": 12.0},
]


def _position(symbol, **kwargs):
    defaults = dict(
        symbol=symbol,
        sector="Technology",
        quantity=10.0,
        mark_price=10.0,
        market_value=100.0,
        fx_rate_to_base=1.0,
    )
    defaults.update(kwargs)
    return Position(**defaults)


@pytest.fixture
def service(settings, store) -> DashboardService:
    return DashboardService(settings, store)


# ------------------------------------------------------------- group matching


def test_group_matching_uses_the_same_placeholder_as_allocation():
    """A blank country buckets as "Unknown" in the bars -- and must here too,
    or clicking that bar would open an empty chart."""
    rows = analytics.allocation(
        PortfolioSnapshot(provider="demo", positions=[_position("X", country="")])
    )["by_country"]
    assert rows[0]["key"] == "Unknown"

    found = analytics.positions_in_group([_position("X", country="")], "by_country", "Unknown")
    assert [p.symbol for p in found] == ["X"]


def test_group_matching_is_per_dimension():
    positions = [_position("X", sector="Technology"), _position("Y", sector="Energy")]
    assert [p.symbol for p in analytics.positions_in_group(positions, "by_sector", "Technology")] == ["X"]


# --------------------------------------------------------------- repricing


def test_series_is_anchored_to_the_groups_market_value():
    positions = [_position("AAA", quantity=10.0, market_value=120.0)]
    result = analytics.value_series_for_positions(positions, {"AAA": RISING})
    assert result["end_value"] == pytest.approx(120.0)
    assert [p["as_of"] for p in result["points"]] == ["2026-01-01", "2026-01-02", "2026-01-03"]


def test_series_return_follows_the_prices():
    positions = [_position("AAA", quantity=10.0, market_value=120.0)]
    result = analytics.value_series_for_positions(positions, {"AAA": RISING})
    assert result["return_pct"] == pytest.approx(20.0)


def test_a_losing_holding_reports_a_negative_return():
    positions = [_position("AAA", quantity=10.0, market_value=180.0)]
    result = analytics.value_series_for_positions(positions, {"AAA": FALLING})
    assert result["return_pct"] == pytest.approx(-10.0)
    assert result["max_drawdown_pct"] < 0


def test_two_holdings_are_summed_as_one_basket():
    positions = [
        _position("AAA", quantity=10.0, market_value=120.0),
        _position("BBB", quantity=5.0, market_value=100.0),
    ]
    result = analytics.value_series_for_positions(positions, {"AAA": RISING, "BBB": FALLING})
    assert result["end_value"] == pytest.approx(220.0)  # 120 + 100, anchored
    assert result["covered"] == 2 and result["total"] == 2


def test_a_missing_price_history_is_reported_rather_than_hidden():
    positions = [_position("AAA"), _position("ZZZ")]
    result = analytics.value_series_for_positions(positions, {"AAA": RISING})
    assert result["covered"] == 1 and result["total"] == 2
    assert result["missing"] == ["ZZZ"]


def test_the_line_starts_when_every_holding_has_a_price():
    """A basket that silently gains a member halfway along is not a return."""
    late = [{"as_of": "2026-01-02", "close": 5.0}, {"as_of": "2026-01-03", "close": 5.0}]
    positions = [_position("AAA"), _position("BBB")]
    result = analytics.value_series_for_positions(positions, {"AAA": RISING, "BBB": late})
    assert [p["as_of"] for p in result["points"]] == ["2026-01-02", "2026-01-03"]


def test_a_gap_is_forward_filled_from_the_last_known_close():
    gappy = [
        {"as_of": "2026-01-01", "close": 10.0},
        {"as_of": "2026-01-03", "close": 12.0},
    ]
    positions = [_position("AAA")]
    result = analytics.value_series_for_positions(positions, {"AAA": gappy})
    assert [p["as_of"] for p in result["points"]] == ["2026-01-01", "2026-01-03"]


def test_the_window_is_trimmed_to_the_requested_days():
    positions = [_position("AAA")]
    result = analytics.value_series_for_positions(positions, {"AAA": RISING}, days=1)
    assert [p["as_of"] for p in result["points"]] == ["2026-01-02", "2026-01-03"]


def test_no_usable_history_yields_no_points():
    result = analytics.value_series_for_positions([_position("AAA")], {})
    assert result["points"] == []
    assert result["covered"] == 0 and result["total"] == 1


# ----------------------------------------------------------- service caching


def test_first_call_fetches_and_caches(service, store):
    store.save_snapshot(
        PortfolioSnapshot(provider="demo", positions=[_position("AAA", sector="Tech")])
    )
    calls = []

    def fetch(ticker, days):
        calls.append(ticker)
        return LONG_RISING

    result = service.allocation_series("by_sector", "Tech", fetch_fn=fetch)
    assert calls == ["AAA"]
    assert result["points"]
    assert result["dim"] == "by_sector" and result["key"] == "Tech"


def test_a_second_call_reads_the_cache_instead_of_the_network(service, store):
    store.save_snapshot(
        PortfolioSnapshot(provider="demo", positions=[_position("AAA", sector="Tech")])
    )
    service.allocation_series("by_sector", "Tech", fetch_fn=lambda t, d: LONG_RISING)
    calls = []
    service.allocation_series(
        "by_sector", "Tech", fetch_fn=lambda t, d: calls.append(t) or LONG_RISING
    )
    assert calls == []


def test_the_stored_series_covers_every_offered_range(service, store):
    """Range switching must not go back to the network."""
    store.save_snapshot(
        PortfolioSnapshot(provider="demo", positions=[_position("AAA", sector="Tech")])
    )
    seen = []

    def fetch(ticker, days):
        seen.append(days)
        return LONG_RISING

    service.allocation_series("by_sector", "Tech", days=31, fetch_fn=fetch)
    assert seen == [800]


def test_a_failed_lookup_is_not_retried_on_every_open(service, store):
    store.save_snapshot(
        PortfolioSnapshot(provider="demo", positions=[_position("AAA", sector="Tech")])
    )
    calls = []

    def failing(ticker, days):
        calls.append(ticker)
        raise ProviderError("no data")

    first = service.allocation_series("by_sector", "Tech", fetch_fn=failing)
    assert first["points"] == []
    assert first["warnings"]
    attempts = len(calls)
    service.allocation_series("by_sector", "Tech", fetch_fn=failing)
    assert len(calls) == attempts  # negative result was cached


def test_a_foreign_venue_tries_the_suffixed_ticker_first(service, store):
    store.save_snapshot(
        PortfolioSnapshot(
            provider="demo",
            positions=[
                _position("ASM", sector="Tech", exchange="AEB", currency="EUR")
            ],
        )
    )
    tried = []

    def fetch(ticker, days):
        tried.append(ticker)
        if ticker != "ASM.AS":
            raise ProviderError("no data")
        return LONG_RISING

    result = service.allocation_series("by_sector", "Tech", fetch_fn=fetch)
    assert tried == ["ASM.AS"]
    assert result["points"]
    assert store.price_symbol("ASM")["ticker"] == "ASM.AS"


def test_a_stale_cache_is_refetched(service, store):
    store.save_snapshot(
        PortfolioSnapshot(provider="demo", positions=[_position("AAA", sector="Tech")])
    )
    service.allocation_series("by_sector", "Tech", fetch_fn=lambda t, d: LONG_RISING)
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with store._connect() as conn:
        conn.execute("UPDATE price_history SET fetched_at = ?", (old,))
    calls = []
    service.allocation_series(
        "by_sector", "Tech", fetch_fn=lambda t, d: calls.append(t) or LONG_RISING
    )
    assert calls == ["AAA"]


def test_a_stale_cache_survives_a_failed_refetch(service, store):
    store.save_snapshot(
        PortfolioSnapshot(provider="demo", positions=[_position("AAA", sector="Tech")])
    )
    service.allocation_series("by_sector", "Tech", fetch_fn=lambda t, d: LONG_RISING)
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with store._connect() as conn:
        conn.execute("UPDATE price_history SET fetched_at = ?", (old,))

    def failing(ticker, days):
        raise ProviderError("network down")

    result = service.allocation_series("by_sector", "Tech", fetch_fn=failing)
    assert result["points"]  # the old line is better than no line


def test_a_group_with_no_holdings_returns_no_points(service, store):
    store.save_snapshot(
        PortfolioSnapshot(provider="demo", positions=[_position("AAA", sector="Tech")])
    )
    result = service.allocation_series("by_sector", "Energy", fetch_fn=lambda t, d: LONG_RISING)
    assert result["points"] == []
    assert result["total"] == 0


def test_an_unknown_dimension_is_rejected(service, store):
    store.save_snapshot(PortfolioSnapshot(provider="demo", positions=[]))
    with pytest.raises(ProviderError, match="Unknown allocation dimension"):
        service.allocation_series("by_astrology", "Leo", fetch_fn=lambda t, d: LONG_RISING)
