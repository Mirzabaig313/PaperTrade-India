"""End-to-end: a provider quote with real L2 depth drives the fill.

Feeds a has_depth=True MarketQuote through the full broker fill path
(quickstart → market order → maybe_apply_book_impact → book_from_levels
→ walk_book) and asserts the fill walks the real ladder, rather than
just testing the simulator in isolation.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from papertrade_india import (
    IndiaPaperBroker,
    LatencyConfig,
    OrderBookConfig,
    PriceFeed,
    RejectionConfig,
    quickstart,
)
from papertrade_india.domain.exceptions import InsufficientLiquidityError
from papertrade_india.providers import (
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderInfo,
)


class _DepthProvider(MarketDataProvider):
    """Stub returning a fixed two-level book on each side."""

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="depthstub",
            description="test depth",
            capabilities=(
                ProviderCapability.LAST_PRICE
                | ProviderCapability.QUOTE
                | ProviderCapability.REAL_TIME
            ),
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        return MarketQuote(
            last=100.0,
            timestamp=datetime.now(),
            bid=100.0,
            ask=100.5,
            volume=1_000_000,
            source="depthstub",
            is_real_time=True,
            bids=((100.0, 50), (99.5, 60)),
            asks=((100.5, 40), (101.0, 70)),
        )


@pytest.fixture()
def broker(tmp_path):
    feed = PriceFeed(providers=[_DepthProvider()], short_cache_ttl_seconds=0)
    return quickstart(
        db_path=str(tmp_path / "depth.db"),
        symbol_master=None,
        enforce_market_hours=False,
        enforce_fresh_prices=False,
        price_feed=feed,
    )


def test_market_buy_walks_real_depth(broker) -> None:
    # Buy 60 vs asks [(100.5,40),(101.0,70)] → 40@100.5 + 20@101.0.
    # VWAP = (40*100.5 + 20*101.0) / 60 = 100.6667.
    order = broker.buy("X", 60)
    assert order.status.value == "filled"
    # Fill walked past the touch into the second real level.
    assert 100.5 < order.filled_avg_price < 101.0
    assert order.filled_avg_price == pytest.approx(100.6667, abs=0.01)


def test_small_market_buy_fills_at_touch(broker) -> None:
    # Buy 10 (< best-ask size 40) → all at the touch, no walk.
    order = broker.buy("X", 10)
    assert order.status.value == "filled"
    assert order.filled_avg_price == pytest.approx(100.5, abs=1e-6)


# ── Shallow book ───────────────────────────────────────────────


class _ShallowProvider(_DepthProvider):
    """Two one-share levels a side: two shares available to a buyer."""

    def get_quote(self, symbol: str) -> MarketQuote | None:
        return MarketQuote(
            last=100.0,
            timestamp=datetime.now(),
            bid=100.0,
            ask=100.5,
            volume=1_000_000,
            source="depthstub",
            is_real_time=True,
            bids=((100.0, 1), (99.5, 1)),
            asks=((100.5, 1), (101.0, 1)),
        )


def _shallow_broker(tmp_path, levels: int):
    feed = PriceFeed(providers=[_ShallowProvider()], short_cache_ttl_seconds=0)
    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / f"shallow{levels}.db",
        price_feed=feed,
        enforce_market_hours=False,
        enforce_fresh_prices=False,
        order_book_config=OrderBookConfig(levels=levels),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
    )


def test_shallow_book_without_tail_declines_oversized_market_order(tmp_path) -> None:
    # levels=2 equals the real depth, so no synthetic tail: the book
    # holds two shares. A ten-share market order cannot fill in full,
    # and market orders have no partial state, so it is declined.
    broker = _shallow_broker(tmp_path, levels=2)
    with pytest.raises(InsufficientLiquidityError, match="2 of 10"):
        broker.buy("X", 10)
    assert broker.get_orders(limit=10) == []
    assert broker.get_positions() == []


def test_shallow_book_without_tail_fills_what_it_holds(tmp_path) -> None:
    broker = _shallow_broker(tmp_path, levels=2)
    order = broker.buy("X", 2)
    assert order.status.value == "filled"
    assert order.filled_qty == 2
    assert order.filled_avg_price == pytest.approx(100.75)


def test_shallow_book_with_tail_still_walks_the_tail(tmp_path) -> None:
    # Default levels=10: eight synthetic tail levels of size 1 extend
    # the two real ones, so ten shares fill against real + tail.
    broker = _shallow_broker(tmp_path, levels=10)
    order = broker.buy("X", 10)
    assert order.status.value == "filled"
    assert order.filled_qty == 10
    assert order.filled_avg_price > 100.75


def test_order_past_real_depth_and_tail_fills_at_the_worst_level(tmp_path) -> None:
    # Real depth plus a configured synthetic tail holds ten shares. The
    # tail is a model, so it does not cap the order: the five shares
    # beyond it are priced at the worst (last) tail level.
    broker = _shallow_broker(tmp_path, levels=10)
    order = broker.buy("X", 15)
    assert order.status.value == "filled"
    assert order.filled_qty == 15
    tick = 0.05  # the default tick: X has no symbol-master entry
    levels = [100.5, 101.0] + [101.0 + tick * i for i in range(1, 9)]
    expected = (sum(levels) + 5 * levels[-1]) / 15
    assert order.filled_avg_price == pytest.approx(expected, abs=1e-6)
