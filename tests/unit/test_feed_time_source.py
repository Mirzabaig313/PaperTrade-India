"""The price feed and its caches run on an injectable time source.

A replay moves the broker clock, not the wall clock. These tests drive a
fake time source by hand: no sleeps, no network.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest

from papertrade_india import CachedLastKnownProvider, PriceFeed, PriceUnavailableError
from papertrade_india.providers import (
    InMemoryShortCache,
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderInfo,
)


class _Seconds:
    """Hand-driven time source returning epoch seconds."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _Stub:
    """Legacy provider: a bare ``get_price``."""

    def __init__(self, price: float) -> None:
        self.price = price
        self.calls = 0

    def get_price(self, symbol: str) -> float | None:
        self.calls += 1
        return self.price


class _Stamped(MarketDataProvider):
    """New-style provider whose quote carries a chosen timestamp."""

    def __init__(self, last: float, stamp: datetime) -> None:
        self.last = last
        self.stamp = stamp

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="stamped", description="test",
            capabilities=ProviderCapability.LAST_PRICE,
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        return MarketQuote(last=self.last, timestamp=self.stamp, source="stamped")


# ── Short cache ──────────────────────────────────────────────────


def test_short_cache_expires_on_the_injected_time_source():
    clock = _Seconds()
    cache = InMemoryShortCache(ttl_seconds=5.0, time_source=clock)
    cache.put("X", 100.0)
    assert cache.get("X") is not None
    clock.advance(4.9)
    assert cache.get("X") is not None
    clock.advance(0.2)
    assert cache.get("X") is None


def test_short_cache_records_the_injected_time():
    clock = _Seconds(1_234.0)
    cache = InMemoryShortCache(ttl_seconds=5.0, time_source=clock)
    cache.put("X", 100.0)
    assert cache.get("X") == (100.0, 1_234.0, True)


def test_short_cache_defaults_to_wall_time():
    cache = InMemoryShortCache(ttl_seconds=60)
    before = time.time()
    cache.put("X", 1.0)
    entry = cache.get("X")
    assert entry is not None
    assert before <= entry[1] <= time.time()


# ── Long cache ───────────────────────────────────────────────────


def test_long_cache_expires_on_the_injected_time_source():
    clock = _Seconds()
    cache = CachedLastKnownProvider(ttl_seconds=60, time_source=clock)
    cache.update("X", 100.0)
    clock.advance(60)
    assert cache.get_price("X") == 100.0
    clock.advance(1)
    assert cache.get_price("X") is None


def test_long_cache_stamps_with_the_injected_time():
    clock = _Seconds(1_800_000_000.0)
    cache = CachedLastKnownProvider(time_source=clock)
    cache.update("X", 100.0)
    q = cache.get_quote("X")
    assert q is not None
    assert q.timestamp == datetime.fromtimestamp(1_800_000_000.0)


# ── Feed ─────────────────────────────────────────────────────────


def test_feed_refetches_after_simulated_time_passes_the_ttl():
    clock = _Seconds()
    stub = _Stub(100.0)
    feed = PriceFeed(providers=[stub], short_cache_ttl_seconds=5.0, time_source=clock)
    assert feed.get_price("X") == 100.0
    stub.price = 110.0
    # Same simulated instant: served from the short cache.
    assert feed.get_price("X") == 100.0
    assert stub.calls == 1
    # Three simulated days later the cached quote is long expired.
    clock.advance(3 * 86_400)
    assert feed.get_price("X") == 110.0
    assert stub.calls == 2


def test_feed_stamps_legacy_quotes_from_the_time_source():
    clock = _Seconds(1_800_000_000.0)
    feed = PriceFeed(providers=[_Stub(100.0)], short_cache_ttl_seconds=0, time_source=clock)
    assert feed.get_quote("X").fetched_at == datetime.fromtimestamp(1_800_000_000.0)
    assert feed.get_market_quote("X").timestamp == datetime.fromtimestamp(1_800_000_000.0)


def test_feed_long_cache_follows_the_time_source():
    clock = _Seconds()
    stub = _Stub(100.0)
    feed = PriceFeed(
        providers=[stub], cache_ttl_seconds=3600, short_cache_ttl_seconds=0,
        time_source=clock,
    )
    feed.get_price("X")
    stub.price = None  # every live provider now fails
    clock.advance(3599)
    q = feed.get_quote("X")
    assert (q.price, q.is_stale) == (100.0, True)
    clock.advance(2)
    with pytest.raises(PriceUnavailableError):
        feed.get_quote("X")


def test_feed_without_a_time_source_uses_wall_time():
    feed = PriceFeed(providers=[_Stub(100.0)])
    assert feed.time_source is time.time
    assert feed.reject_future_quotes is False


# ── Quotes from the future ───────────────────────────────────────


_NOW = 1_800_000_000.0


@pytest.mark.parametrize(
    "stamp",
    [
        datetime.fromtimestamp(_NOW + 60),                     # naive, local
        datetime.fromtimestamp(_NOW + 60).astimezone(),        # aware
    ],
    ids=["naive", "aware"],
)
def test_future_stamped_quote_is_not_served(stamp: datetime):
    feed = PriceFeed(
        providers=[_Stamped(500.0, stamp), _Stub(100.0)],
        short_cache_ttl_seconds=0,
        time_source=_Seconds(_NOW),
        reject_future_quotes=True,
    )
    # The bar from the future is skipped; the next provider answers.
    assert feed.get_price("X") == 100.0
    assert feed.get_market_quote("X").last == 100.0


def test_future_stamped_quote_alone_is_unavailable():
    feed = PriceFeed(
        providers=[_Stamped(500.0, datetime.fromtimestamp(_NOW + 1))],
        short_cache_ttl_seconds=0,
        time_source=_Seconds(_NOW),
        reject_future_quotes=True,
    )
    with pytest.raises(PriceUnavailableError):
        feed.get_price("X")


def test_quote_stamped_at_or_before_now_is_served():
    clock = _Seconds(_NOW)
    feed = PriceFeed(
        providers=[_Stamped(500.0, datetime.fromtimestamp(_NOW))],
        short_cache_ttl_seconds=0,
        time_source=clock,
        reject_future_quotes=True,
    )
    assert feed.get_price("X") == 500.0
    feed.providers = [_Stamped(400.0, datetime.fromtimestamp(_NOW) - timedelta(days=1))]
    assert feed.get_price("X") == 400.0


def test_future_quotes_are_served_unless_asked_otherwise():
    # Off by default, so a live feed behaves exactly as before.
    feed = PriceFeed(
        providers=[_Stamped(500.0, datetime.fromtimestamp(_NOW + 3600))],
        short_cache_ttl_seconds=0,
        time_source=_Seconds(_NOW),
    )
    assert feed.get_price("X") == 500.0
