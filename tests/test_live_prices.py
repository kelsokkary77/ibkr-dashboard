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
