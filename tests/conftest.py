"""Fake pages in the Edge adapter tests carry no URL or ticker: the market guard (check_market) is
tested on its own in test_market.py and stubbed elsewhere."""
import pytest

from vestbot.edge import EdgeVenue


@pytest.fixture(autouse=True)
def _no_market_guard(request, monkeypatch):
    if request.module.__name__.endswith("test_market"):
        return
    monkeypatch.setattr(EdgeVenue, "check_market", lambda self: None)
