import pytest
import asyncio


@pytest.fixture(scope="session")
def event_loop():
    """Create event loop for async tests"""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(autouse=True)
def _no_exchange_rate_lookup(monkeypatch):
    """The Performance page asks Yahoo for USD/KRW behind its answer. Tests
    must not depend on the network; one that is about the rate puts its own
    function in."""
    from src.analytics import benchmark, tax

    def offline(*_):
        raise OSError("no exchange rate in tests")

    monkeypatch.setattr(tax, "_fetch_usdkrw", offline)
    monkeypatch.setattr(tax, "_rates_cache", {})
    monkeypatch.setattr(tax, "_refreshing", {})
    monkeypatch.setattr(benchmark, "_fetch", offline)
    monkeypatch.setattr(benchmark, "_cache", {})
    monkeypatch.setattr(benchmark, "_fetching", {})
