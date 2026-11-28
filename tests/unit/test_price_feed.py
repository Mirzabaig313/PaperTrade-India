"""Unit tests for the multi-provider price feed."""

from __future__ import annotations

import sys
import time
import types
from datetime import datetime

import pytest

from papertrade_india import (
    CachedLastKnownProvider,
    PriceFeed,
    PriceUnavailableError,
)
from papertrade_india.providers import (
    InMemoryShortCache,
    JugaadDataProvider,
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderInfo,
)


class FailingProvider:
    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc
        self.calls = 0

    def get_price(self, symbol: str) -> float | None:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return None


class StaticProvider:
    def __init__(self, price: float | None) -> None:
        self.price = price
        self.calls = 0

    def get_price(self, symbol: str) -> float | None:
        self.calls += 1
        return self.price


def test_first_provider_wins():
    p1 = StaticProvider(100.0)
    p2 = StaticProvider(200.0)
    feed = PriceFeed(providers=[p1, p2], short_cache_ttl_seconds=0)
    assert feed.get_price("X") == 100.0
    assert p1.calls == 1
    assert p2.calls == 0  # never reached


def test_fallback_when_first_returns_none():
    p1 = StaticProvider(None)
    p2 = StaticProvider(200.0)
    feed = PriceFeed(providers=[p1, p2], short_cache_ttl_seconds=0)
    assert feed.get_price("X") == 200.0
    assert p1.calls == 1
    assert p2.calls == 1


def test_provider_exception_falls_through():
    p1 = FailingProvider(RuntimeError("boom"))
    p2 = StaticProvider(150.0)
    feed = PriceFeed(providers=[p1, p2], short_cache_ttl_seconds=0)
    assert feed.get_price("X") == 150.0
    assert p1.calls == 1
    assert p2.calls == 1


def test_cache_serves_when_all_providers_fail():
    """First call populates cache; second call uses cache."""
    p = StaticProvider(123.0)
    feed = PriceFeed(providers=[p], short_cache_ttl_seconds=0)
    assert feed.get_price("X") == 123.0
    p.price = None  # All live providers fail
    # Long cache (default 1h) should still serve.
    assert feed.get_price("X") == 123.0


def test_raises_when_no_provider_and_no_cache():
    feed = PriceFeed(providers=[StaticProvider(None)], short_cache_ttl_seconds=0)
    with pytest.raises(PriceUnavailableError):
        feed.get_price("UNKNOWN")


def test_short_cache_absorbs_repeat_calls():
    p = StaticProvider(50.0)
    feed = PriceFeed(providers=[p], short_cache_ttl_seconds=10.0)
    feed.get_price("X")
    feed.get_price("X")
    feed.get_price("X")
    # Only one underlying call thanks to the short cache.
    assert p.calls == 1


def test_prime_seeds_cache():
    feed = PriceFeed(providers=[StaticProvider(None)], short_cache_ttl_seconds=10.0)
    feed.prime("ABC", 42.0)
    assert feed.get_price("ABC") == 42.0


def test_long_cache_expires():
    cache = CachedLastKnownProvider(ttl_seconds=0)
    cache.update("X", 1.0)
    # ttl=0 means immediately expired.
    time.sleep(0.01)
    assert cache.get_price("X") is None


# ── Non-finite / non-positive prices and seeded closes ──────────


_BAD_PRICES = [float("nan"), float("inf"), float("-inf"), 0.0, -5.0]


@pytest.mark.parametrize("bad", _BAD_PRICES)
def test_invalid_legacy_price_falls_through(bad: float):
    p1 = StaticProvider(bad)
    p2 = StaticProvider(200.0)
    feed = PriceFeed(providers=[p1, p2], short_cache_ttl_seconds=0)
    assert feed.get_price("X") == 200.0
    assert p2.calls == 1


class _QuoteProvider(MarketDataProvider):
    def __init__(self, last: float) -> None:
        self._last = last

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="q", description="test",
            capabilities=ProviderCapability.LAST_PRICE,
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        return MarketQuote(
            last=self._last, timestamp=datetime.now(),
            source="q", is_real_time=True,
        )


@pytest.mark.parametrize("bad", _BAD_PRICES)
def test_invalid_quote_price_falls_through(bad: float):
    feed = PriceFeed(
        providers=[_QuoteProvider(bad), _QuoteProvider(150.0)],
        short_cache_ttl_seconds=0,
    )
    assert feed.get_quote("X").price == 150.0
    assert feed.get_market_quote("X").last == 150.0


@pytest.mark.parametrize("bad", _BAD_PRICES)
def test_invalid_price_is_not_cached(bad: float):
    feed = PriceFeed(providers=[StaticProvider(bad)], short_cache_ttl_seconds=10.0)
    with pytest.raises(PriceUnavailableError):
        feed.get_price("X")


def test_seeded_close_is_not_real_time():
    feed = PriceFeed(providers=[StaticProvider(None)], short_cache_ttl_seconds=10.0)
    feed.prime("ABC", 42.0)
    q = feed.get_quote("ABC")
    assert q.price == 42.0
    assert q.is_real_time is False


@pytest.mark.parametrize("bad", _BAD_PRICES)
def test_invalid_seed_is_ignored(bad: float):
    feed = PriceFeed(providers=[StaticProvider(None)], short_cache_ttl_seconds=10.0)
    feed.prime("ABC", bad)
    with pytest.raises(PriceUnavailableError):
        feed.get_price("ABC")


def test_seeded_close_rejected_by_enforce_real_time(tmp_path):
    from papertrade_india import IndiaPaperBroker, StalePriceRejected

    feed = PriceFeed(providers=[StaticProvider(None)], short_cache_ttl_seconds=10.0)
    broker = IndiaPaperBroker(
        db_path=tmp_path / "seed.db",
        price_feed=feed,
        enforce_market_hours=False,
        enforce_real_time=True,
    )
    feed.prime("ABC", 42.0)
    with pytest.raises(StalePriceRejected, match="delayed feed"):
        broker.buy("ABC", 1)


# ── Venue-bound default chain and cache keys ────────────────────


@pytest.fixture
def fake_yfinance(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    requested: list[str] = []
    prices = {"X.NS": 100.0, "X.BO": 120.0}

    class _Ticker:
        def __init__(self, sym: str) -> None:
            requested.append(sym)
            self._sym = sym

        @property
        def fast_info(self) -> dict[str, float]:
            p = prices.get(self._sym)
            return {"lastPrice": p} if p is not None else {}

        def history(self, *_a: object, **_kw: object) -> None:
            return None

    mod = types.ModuleType("yfinance")
    mod.Ticker = _Ticker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", mod)
    return requested


def test_default_chain_follows_exchange(fake_yfinance: list[str]):
    assert PriceFeed(exchange="BSE", short_cache_ttl_seconds=0).get_price("X") == 120.0
    assert PriceFeed(short_cache_ttl_seconds=0).get_price("X") == 100.0
    assert fake_yfinance == ["X.BO", "X.NS"]


def test_bse_default_chain_has_no_nse_only_provider():
    feed = PriceFeed(exchange="BSE")
    assert not any(isinstance(p, JugaadDataProvider) for p in feed.providers)
    assert all(
        not isinstance(p, MarketDataProvider)
        or p.supports(ProviderCapability.SUPPORTS_BSE)
        for p in feed.providers
    )


def test_long_cache_keys_by_exchange():
    cache = CachedLastKnownProvider()
    cache.update("X", 100.0, exchange="NSE")
    assert cache.get_price("X", exchange="NSE") == 100.0
    assert cache.get_price("X", exchange="BSE") is None
    # Legacy un-namespaced calls keep working.
    cache.update("Y", 5.0)
    assert cache.get_price("Y") == 5.0


def test_short_cache_keys_by_exchange():
    cache = InMemoryShortCache(ttl_seconds=60)
    cache.put("X", 100.0, exchange="NSE")
    assert cache.get("X", exchange="NSE") is not None
    assert cache.get("X", exchange="BSE") is None


def test_feed_cache_entries_are_venue_scoped():
    nse = PriceFeed(providers=[StaticProvider(100.0)], short_cache_ttl_seconds=10.0)
    bse = PriceFeed(
        providers=[StaticProvider(None)], short_cache_ttl_seconds=10.0,
        exchange="BSE",
    )
    # Share the caches to prove the key, not the instance, separates venues.
    bse.cache = nse.cache
    bse._short_cache = nse._short_cache
    assert nse.get_price("X") == 100.0
    with pytest.raises(PriceUnavailableError):
        bse.get_price("X")
