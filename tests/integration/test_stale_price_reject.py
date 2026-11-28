"""Tests for ``enforce_fresh_prices=True`` mode.

When set, the broker refuses to fill an order whose underlying price
came from the long-lived stale cache. The order rolls back; for limit
orders it stays PENDING for the next watcher tick.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from papertrade_india import (
    IndiaPaperBroker,
    LatencyConfig,
    LimitOrderWatcher,
    OrderBookConfig,
    OrderStatus,
    OrderType,
    PartialFillConfig,
    PriceFeed,
    RejectionConfig,
    SettlementConfig,
    SettlementMode,
    SlippageConfig,
    StalePriceRejected,
)
from papertrade_india.providers import (
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderInfo,
)

pytestmark = pytest.mark.integration


def _stub_only_feed(monkeypatch, stub_provider):
    """A feed that uses only the stub provider, so we can deterministically
    flip it to "all live providers fail" by clearing prices."""
    return PriceFeed(providers=[stub_provider], short_cache_ttl_seconds=0)


def test_fresh_quote_is_not_stale(tmp_path, stub_provider):
    """Sanity: when the live provider returns a price, the broker fills."""
    feed = PriceFeed(providers=[stub_provider], short_cache_ttl_seconds=0)
    stub_provider.set("RELIANCE", 2500)
    broker = IndiaPaperBroker(
        initial_capital=500_000,
        db_path=tmp_path / "fresh.db",
        account_id="fresh",
        price_feed=feed,
        enforce_fresh_prices=True,
        enforce_market_hours=False,
    )
    order = broker.buy("RELIANCE", 1)
    assert order.status == OrderStatus.FILLED


def test_stale_price_rejected_in_strict_mode(tmp_path, stub_provider):
    """Once the live provider stops responding, the long-lived cache
    serves stale data — strict mode should reject."""
    feed = PriceFeed(providers=[stub_provider], short_cache_ttl_seconds=0)
    stub_provider.set("RELIANCE", 2500)
    broker = IndiaPaperBroker(
        initial_capital=500_000,
        db_path=tmp_path / "strict.db",
        account_id="strict",
        price_feed=feed,
        enforce_fresh_prices=True,
        enforce_market_hours=False,
    )
    # Prime the long-cache with a fresh fetch.
    feed.get_quote("RELIANCE")
    # Now make the live provider fail. The next get_quote will fall
    # back to the long cache and is_stale=True.
    stub_provider.prices.pop("RELIANCE")

    with pytest.raises(StalePriceRejected):
        broker.buy("RELIANCE", 1)

    # No state mutation: no order, no position, no cash drift.
    assert broker.get_orders() == []
    assert broker.get_position("RELIANCE") is None
    assert broker.get_account().cash == 500_000


def test_stale_price_allowed_when_strict_off(tmp_path, stub_provider):
    """Default mode (``enforce_fresh_prices=False``) accepts cached fills."""
    feed = PriceFeed(providers=[stub_provider], short_cache_ttl_seconds=0)
    stub_provider.set("RELIANCE", 2500)
    broker = IndiaPaperBroker(
        initial_capital=500_000,
        db_path=tmp_path / "lenient.db",
        account_id="lenient",
        price_feed=feed,
        enforce_fresh_prices=False,
        enforce_market_hours=False,
    )
    feed.get_quote("RELIANCE")  # prime cache
    stub_provider.prices.pop("RELIANCE")

    # Lenient mode: fill goes through using the cached price.
    order = broker.buy("RELIANCE", 1)
    assert order.status == OrderStatus.FILLED
    assert order.filled_avg_price > 0


def test_stale_price_rejected_on_limit_fill(tmp_path, stub_provider):
    """The watcher's call into ``_execute_limit_fill`` should also honor
    ``enforce_fresh_prices``.

    We test by asking the broker to fill directly with a stale-source
    quote — easier than racing the watcher.
    """
    feed = PriceFeed(providers=[stub_provider], short_cache_ttl_seconds=0)
    stub_provider.set("RELIANCE", 2500)
    broker = IndiaPaperBroker(
        initial_capital=500_000,
        db_path=tmp_path / "limit_strict.db",
        account_id="strict",
        price_feed=feed,
        enforce_fresh_prices=True,
        enforce_market_hours=False,
    )
    # Limit at 2500 (matches current price); queue it.
    order = broker.buy(
        "RELIANCE", 1,
        order_type=OrderType.LIMIT, limit_price=2500.0,
    )
    assert order.status == OrderStatus.PENDING

    # Live provider goes down. Watcher tries to fill from cached price.
    feed.get_quote("RELIANCE")
    stub_provider.prices.pop("RELIANCE")

    watcher = LimitOrderWatcher(broker, interval_seconds=999)
    fills = watcher.tick()
    # The watcher fetched a stale quote and the broker rejected the fill.
    # The watcher catches the resulting exception via its except branch
    # and logs it; no fill recorded.
    assert fills == 0
    # Order still PENDING for the next live tick.
    assert broker.get_order(order.id).status == OrderStatus.PENDING


# ── The quote that triggers a fill is the quote that is checked and
# prices it ───────────────────────────────────────────────────────────


def _mq(last: float, *, real_time: bool = True, spread: float = 0.05) -> MarketQuote:
    return MarketQuote(
        last=last, timestamp=datetime.now(), bid=last - spread,
        ask=last + spread, volume=1_000_000,
        source="rt" if real_time else "delayed", is_real_time=real_time,
    )


class _QueueProvider(MarketDataProvider):
    """Serves queued quotes one per call, then repeats the last one."""

    def __init__(self, *quotes: MarketQuote) -> None:
        self.queue = list(quotes)
        self.calls = 0

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="queue", description="queued rich quotes",
            capabilities=ProviderCapability.LAST_PRICE | ProviderCapability.QUOTE,
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        self.calls += 1
        return self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]


def _queue_broker(tmp_path, provider, *, real_time=True, book=False,
                  market_hours=False, clock=None) -> IndiaPaperBroker:
    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "queue.db",
        price_feed=PriceFeed(providers=[provider], short_cache_ttl_seconds=0),
        enforce_market_hours=market_hours,
        clock=clock,
        enforce_fresh_prices=True,
        enforce_real_time=real_time,
        order_book_config=OrderBookConfig(enabled=book),
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        slippage_config=SlippageConfig(bps=0.0),
        partial_fill_config=PartialFillConfig(enabled=False),
        rejection_config=RejectionConfig(rate=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
    )


def test_limit_not_filled_from_delayed_quote_when_real_time_enforced(tmp_path):
    provider = _QueueProvider(_mq(2400.0, real_time=False))
    broker = _queue_broker(tmp_path, provider)
    order = broker.buy("RELIANCE", 1, order_type=OrderType.LIMIT,
                       limit_price=2450.0)
    watcher = LimitOrderWatcher(broker, interval_seconds=999)

    assert watcher.tick() == 0
    assert broker.get_order(order.id).status == OrderStatus.PENDING

    provider.queue = [_mq(2400.0)]
    assert watcher.tick() == 1
    assert broker.get_order(order.id).filled_avg_price == pytest.approx(2400.0)


def test_market_fill_price_takes_guards_and_book_from_one_quote(tmp_path):
    """A live quote passes the real-time guard; a delayed one arriving
    on a second fetch must not set the price."""
    from papertrade_india import OrderSide
    from papertrade_india.orders.market import market_fill_price

    provider = _QueueProvider(_mq(100.0))
    broker = _queue_broker(tmp_path, provider, book=True)
    provider.queue = [_mq(100.0), _mq(80.0, real_time=False)]
    provider.calls = 0

    price = market_fill_price(broker._ctx, "X", 1, OrderSide.BUY)

    assert price == pytest.approx(100.05)
    assert provider.calls == 1


def test_amo_fills_from_the_quote_that_passed_the_guards(tmp_path):
    provider = _QueueProvider(_mq(100.0))
    broker = _queue_broker(tmp_path, provider, book=True)
    amo = broker.buy("X", 1, time_in_force="AMO")
    provider.queue = [_mq(100.0), _mq(80.0, real_time=False)]

    assert broker.fire_amo_orders() == 1
    assert broker.get_order(amo.id).filled_avg_price == pytest.approx(100.05)


def test_stop_not_triggered_by_delayed_quote_when_real_time_enforced(tmp_path):
    provider = _QueueProvider(_mq(100.0))
    broker = _queue_broker(tmp_path, provider)
    broker.buy("X", 10)
    stop = broker.sell("X", 10, order_type=OrderType.STOP_MARKET,
                       stop_price=95.0)
    provider.queue = [_mq(90.0, real_time=False)]

    LimitOrderWatcher(broker, interval_seconds=999).tick()

    after = broker.get_order(stop.id)
    assert after.status == OrderStatus.PENDING
    assert after.triggered_at is None
    assert broker.get_events(event_types=("stop_triggered",)) == []
    assert broker.get_position("X").qty == 10


def test_triggered_stop_fills_from_its_trigger_quote(tmp_path):
    provider = _QueueProvider(_mq(100.0))
    broker = _queue_broker(tmp_path, provider, real_time=False)
    broker.buy("X", 10)
    stop = broker.sell("X", 10, order_type=OrderType.STOP_MARKET,
                       stop_price=95.0)
    provider.queue = [_mq(90.0), _mq(120.0)]

    LimitOrderWatcher(broker, interval_seconds=999).tick()

    filled = broker.get_order(stop.id)
    assert filled.status == OrderStatus.FILLED
    assert filled.filled_avg_price == pytest.approx(90.0)
