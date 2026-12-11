"""Vest renamed its markets on 2026-12-05 (~02:20 UTC): the trade page moved from /trade/NQ-PERP to
/trade/NAS100-PERP; the API symbol stayed NDX-USD-PERP. The bot opens the new route, accepts the old,
and refuses to trade unless the page is the Nasdaq 100 market."""
import pytest

from vestbot.config import Config
from vestbot.edge import (BASE, TRADE_URL, EdgeVenue, NotMapped, Side, Ticket, on_trade_page, symbol_avg_24h,
                          symbol_mark, symbols_in_urls)

TICKER = {"tickers": [{"symbol": "NDX-USD-PERP", "markPrice": "26930.25", "indexPrice": "26923.88",
                       "marginMarkPrice": "26640", "status": "TRADING"},
                      {"symbol": "SPX-USD-PERP", "markPrice": "6850.10", "status": "TRADING"}]}


class _Loc:
    def __init__(self, text):
        self.text = text
        self.first = self

    def inner_text(self, timeout=None):
        return self.text


API = "https://api-gateway.hz.vestmarkets.com"
# The NAS100-PERP page's own requests on 2026-12-06 (browser resource timing list)
NDX_URLS = [f"{API}/v3/ticker/latest", f"{API}/v3/ticker/24hr", f"{BASE}/trade/NAS100-PERP",
            f"{API}/v3/user-state/charts/NDX-USD-PERP", f"{API}/v2/klines?symbol=NDX-USD-PERP&interval=1m",
            f"{API}/v3/executions?account_id=x&symbol=NDX-USD-PERP&from=1&to=2&limit=1000"]


class _Page:
    def __init__(self, url, mid, urls=None):
        self.url, self.mid, self.urls = url, mid, urls

    def evaluate(self, js):
        if self.urls is None:
            raise RuntimeError("no resource list")
        return self.urls

    def on(self, *a):
        pass

    def locator(self, sel):
        return _Loc(f"Mid Price ${self.mid:,.2f}")

    def wait_for_timeout(self, ms):
        pass


# /v3/ticker/24hr as fetched on 2026-12-05: no price field, 24h average = quoteVolume / volume (~26,931)
T24 = {"tickers": [{"symbol": "NDX-USD-PERP", "priceChange": "-681.75", "volume": "226019.1723",
                    "quoteVolume": "6086950581.6078375"},
                   {"symbol": "SPX-USD-PERP", "volume": "100", "quoteVolume": "685010"}]}


def _venue(url, mid, ticker=TICKER, t24=None, urls=NDX_URLS, **cfg):
    v = EdgeVenue(_Page(url, mid, urls), cfg=Config(**cfg))
    if ticker is not None:
        v.seen.bodies["/v3/ticker/latest"] = ticker
    if t24 is not None:
        v.seen.bodies["/v3/ticker/24hr"] = t24
    return v


def test_routes():
    assert TRADE_URL == f"{BASE}/trade/NAS100-PERP"
    assert Config().trade_routes == ["NAS100-PERP", "NQ-PERP"]
    assert on_trade_page(f"{BASE}/trade/NAS100-PERP")
    assert on_trade_page(f"{BASE}/trade/NQ-PERP")                   # old name still accepted
    assert on_trade_page(f"{BASE}/trade/NAS100-PERP?x=1")
    assert not on_trade_page(f"{BASE}/trade/SPX-PERP")
    assert not on_trade_page(f"{BASE}/trade/NAS100-PERP-OLD")
    assert not on_trade_page(f"{BASE}/portfolio")


def test_symbol_mark_uses_mark_not_margin_mark():
    assert symbol_mark(TICKER) == 26930.25
    assert symbol_mark({"tickers": []}) is None


def test_trade_route_from_config():
    v = _venue(f"{BASE}/trade/US100-PERP", 26930.0, trade_routes=["US100-PERP", "NAS100-PERP"])
    assert v.trade_url == f"{BASE}/trade/US100-PERP" and v.on_trade_page()
    assert v.check_market() == 26930.0


def test_check_market_passes_on_new_and_old_route():
    assert _venue(f"{BASE}/trade/NAS100-PERP", 26931.0).check_market() == 26931.0
    assert _venue(f"{BASE}/trade/NQ-PERP", 26931.0).check_market() == 26931.0


def test_refuses_another_page():
    with pytest.raises(NotMapped, match="not on the Nasdaq 100 trade page"):
        _venue(f"{BASE}/trade/SPX-PERP", 26931.0).check_market()


def test_refuses_when_the_mid_is_another_market():
    with pytest.raises(NotMapped, match="wrong market"):
        _venue(f"{BASE}/trade/NAS100-PERP", 6850.10).check_market()      # S&P shown under the NQ route


def test_refuses_when_the_api_symbol_is_gone():
    with pytest.raises(NotMapped, match="could not confirm"):
        _venue(f"{BASE}/trade/NAS100-PERP", 26931.0, ticker={"tickers": []}, urls=None).check_market(wait_s=0)


# /v3/ticker/24hr on Sunday 2026-12-06: the symbol is there, but 24h volume 0, so no average price
T24_WEEKEND = {"tickers": [{"symbol": "NDX-USD-PERP", "priceChange": "-681.75", "volume": "0",
                            "quoteVolume": "0.000000000"}]}


def test_symbols_in_urls():
    assert symbols_in_urls(NDX_URLS) == ["NDX-USD-PERP"] * 3
    assert symbols_in_urls([f"{API}/v2/klines?interval=1m&symbol=SPX-USD-PERP"]) == ["SPX-USD-PERP"]


def test_weekend_zero_volume_confirmed_by_the_pages_own_requests():
    # Adam's dry run, 2026-12-06 22:31 UTC: "NDX-USD-PERP not in the price lists ... (/v3/ticker/24hr)"
    assert symbol_avg_24h(T24_WEEKEND) is None
    v = _venue(f"{BASE}/trade/NAS100-PERP", 26930.25, ticker=None, t24=T24_WEEKEND, urls=NDX_URLS)
    assert v.check_market(wait_s=0) == 26930.25


def test_weekend_without_page_requests_refuses():
    with pytest.raises(NotMapped, match="could not confirm"):
        _venue(f"{BASE}/trade/NAS100-PERP", 26930.25, ticker=None, t24=T24_WEEKEND, urls=None).check_market(wait_s=0)


def test_page_requests_for_another_market_refuse_even_with_a_price():
    urls = NDX_URLS + [f"{API}/v2/klines?symbol=SPX-USD-PERP&interval=1m"]
    with pytest.raises(NotMapped, match="showing SPX-USD-PERP"):
        _venue(f"{BASE}/trade/NAS100-PERP", 26931.0, urls=urls).check_market(wait_s=0)


def test_falls_back_to_the_24h_list_when_ticker_latest_is_not_seen():
    # Adam's dry run, 2026-12-05 16:55 UTC: the page no longer hands the bot /v3/ticker/latest
    assert abs(symbol_avg_24h(T24) - 26931) < 5
    v = _venue(f"{BASE}/trade/NAS100-PERP", 26930.25, ticker=None, t24=T24)
    assert v.check_market(wait_s=0) == 26930.25
    v = _venue(f"{BASE}/trade/NAS100-PERP", 26930.25 * 1.03, ticker=None, t24=T24)   # 3%: a fast day, still NQ
    v.check_market(wait_s=0)
    with pytest.raises(NotMapped, match="wrong market"):
        _venue(f"{BASE}/trade/NAS100-PERP", 6850.10, ticker=None, t24=T24).check_market(wait_s=0)


def test_neither_list_seen_refuses_after_waiting():
    with pytest.raises(NotMapped, match="could not confirm"):
        _venue(f"{BASE}/trade/NAS100-PERP", 26931.0, ticker=None, urls=None).check_market(wait_s=0)


def test_latest_mark_preferred_over_24h_average():
    v = _venue(f"{BASE}/trade/NAS100-PERP", 26931.0, t24=T24)
    assert v.market_reference()[1] == "mark"


def test_submit_pair_checks_before_any_click():
    v = _venue(f"{BASE}/trade/SPX-PERP", 26931.0, live_trading=True)
    legs = [(Ticket("a", Side.LONG, 37500, 26930, 26700), 0, 0), (Ticket("b", Side.SHORT, 37500, 26930, 27160), 0, 0)]
    with pytest.raises(NotMapped):
        v.submit_pair(legs)
    assert v.seen.posts == []
