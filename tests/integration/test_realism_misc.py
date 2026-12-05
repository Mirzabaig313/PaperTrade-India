"""Integration tests for the rest of the realism suite:
   - Mark-to-bid for unrealized P&L
   - Latency simulation
   - Random rejection
   - Order-book impact on market fills
"""

from __future__ import annotations

from datetime import datetime

import pytest

from papertrade_india import (
    IndiaPaperBroker,
    LatencyConfig,
    OrderBookConfig,
    PriceFeed,
    RandomBrokerRejection,
    RejectionConfig,
    RejectScenario,
)
from papertrade_india.providers import (
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderInfo,
)


class _StubRichProvider(MarketDataProvider):
    """Provider that returns full :class:`MarketQuote`s, not just floats."""

    def __init__(self, quotes: dict[str, MarketQuote]) -> None:
        self.quotes = quotes
        self.calls = 0

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="stub-rich",
            description="test stub returning rich MarketQuotes",
            capabilities=ProviderCapability.LAST_PRICE | ProviderCapability.QUOTE,
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        self.calls += 1
        return self.quotes.get(symbol)


def _broker_with_rich_quotes(
    tmp_path,
    quotes: dict[str, MarketQuote],
    **broker_kwargs,
) -> IndiaPaperBroker:
    feed = PriceFeed(providers=[_StubRichProvider(quotes)], short_cache_ttl_seconds=0)
    broker_kwargs.setdefault("initial_capital", 1_000_000)
    return IndiaPaperBroker(
        db_path=tmp_path / "rich.db",
        price_feed=feed,
        enforce_market_hours=False,
        **broker_kwargs,
    )


# ── Mark-to-bid ──────────────────────────────────────────────────────


class TestMarkToBid:
    def test_default_marks_off_bid(self, tmp_path) -> None:
        # As of the realism flip, ``mark_to_bid`` is True by default —
        # this matches what real brokers do for unrealized P&L on longs.
        quotes = {
            "RELIANCE": MarketQuote(
                last=2500.0, timestamp=datetime.now(),
                bid=2495.0, ask=2505.0, source="t",
            ),
        }
        broker = _broker_with_rich_quotes(tmp_path, quotes)
        broker.buy("RELIANCE", 1)
        pos = broker.get_position("RELIANCE")
        assert pos.mark_basis == "bid"
        assert pos.current_price == 2495.0

    def test_opt_out_marks_off_last(self, tmp_path) -> None:
        # Pass ``mark_to_bid=False`` to fall back to legacy last-price marking.
        quotes = {
            "RELIANCE": MarketQuote(
                last=2500.0, timestamp=datetime.now(),
                bid=2495.0, ask=2505.0, source="t",
            ),
        }
        broker = _broker_with_rich_quotes(tmp_path, quotes, mark_to_bid=False)
        broker.buy("RELIANCE", 1)
        pos = broker.get_position("RELIANCE")
        assert pos.mark_basis == "last"
        assert pos.current_price == 2500.0

    def test_mark_to_bid_uses_bid_for_long(self, tmp_path) -> None:
        quotes = {
            "RELIANCE": MarketQuote(
                last=2500.0, timestamp=datetime.now(),
                bid=2495.0, ask=2505.0, source="t",
            ),
        }
        broker = _broker_with_rich_quotes(tmp_path, quotes, mark_to_bid=True)
        broker.buy("RELIANCE", 1)
        pos = broker.get_position("RELIANCE")
        assert pos.mark_basis == "bid"
        assert pos.current_price == 2495.0

    def test_mark_to_bid_falls_back_to_last_without_bid(self, tmp_path) -> None:
        # Quote has no bid/ask — should land on "last".
        quotes = {
            "RELIANCE": MarketQuote(
                last=2500.0, timestamp=datetime.now(), source="t",
            ),
        }
        broker = _broker_with_rich_quotes(tmp_path, quotes, mark_to_bid=True)
        broker.buy("RELIANCE", 1)
        pos = broker.get_position("RELIANCE")
        assert pos.mark_basis == "last"


# ── Latency ──────────────────────────────────────────────────────────


class TestLatency:
    def test_zero_latency_no_sleep(self, tmp_path, stub_provider, price_feed) -> None:
        broker = IndiaPaperBroker(
            initial_capital=1_000_000,
            db_path=tmp_path / "no_lat.db",
            price_feed=price_feed,
            enforce_market_hours=False,
            latency_config=LatencyConfig(submit_ms_mean=0.0),
        )
        # Just confirm the order completes; timing is too flaky to assert.
        order = broker.buy("RELIANCE", 1)
        assert order.filled_qty == 1

    def test_small_latency_does_not_break_orders(
        self, tmp_path, stub_provider, price_feed,
    ) -> None:
        broker = IndiaPaperBroker(
            initial_capital=1_000_000,
            db_path=tmp_path / "lat.db",
            price_feed=price_feed,
            enforce_market_hours=False,
            latency_config=LatencyConfig(
                submit_ms_mean=5.0, submit_ms_p99=10.0, seed=1,
            ),
        )
        order = broker.buy("RELIANCE", 1)
        assert order.filled_qty == 1


# ── Random rejection ─────────────────────────────────────────────────


class TestRandomRejection:
    def test_zero_rate_never_rejects(self, tmp_path, price_feed) -> None:
        broker = IndiaPaperBroker(
            initial_capital=1_000_000,
            db_path=tmp_path / "no_rej.db",
            price_feed=price_feed,
            enforce_market_hours=False,
            rejection_config=RejectionConfig(rate=0.0),
        )
        for _ in range(20):
            broker.buy("RELIANCE", 1)

    def test_full_rate_always_rejects(self, tmp_path, price_feed) -> None:
        broker = IndiaPaperBroker(
            initial_capital=1_000_000,
            db_path=tmp_path / "rej.db",
            price_feed=price_feed,
            enforce_market_hours=False,
            rejection_config=RejectionConfig(
                rate=1.0,
                scenarios=[RejectScenario.FREEZE_QTY],
                seed=1,
            ),
        )
        with pytest.raises(RandomBrokerRejection, match="freeze_qty"):
            broker.buy("RELIANCE", 1)


# ── Order book impact ────────────────────────────────────────────────


class TestOrderBookImpact:
    def test_enabled_by_default(self, tmp_path) -> None:
        # The order book is on by default. With provider bid/ask in
        # place, a small market order fills at the ask (top of book),
        # not at last.
        quotes = {
            "RELIANCE": MarketQuote(
                last=2500.0, timestamp=datetime.now(),
                bid=2499.95, ask=2500.05, volume=10_000_000,
                source="t",
            ),
        }
        broker = _broker_with_rich_quotes(tmp_path, quotes)
        order = broker.buy("RELIANCE", 1)
        assert order.filled_avg_price == 2500.05

    def test_disabled_by_explicit_opt_out(self, broker) -> None:
        # The shared ``broker`` fixture has the realism layers off.
        order = broker.buy("RELIANCE", 5)
        assert order.filled_avg_price == 2500.0  # the stub last

    def test_enabled_walks_book(self, tmp_path) -> None:
        quotes = {
            "RELIANCE": MarketQuote(
                last=2500.0, timestamp=datetime.now(),
                bid=2499.95, ask=2500.05, volume=10_000,
                source="t",
            ),
        }
        broker = _broker_with_rich_quotes(
            tmp_path, quotes,
            initial_capital=2_000_000,  # room for both orders below
            order_book_config=OrderBookConfig(
                enabled=True, levels=5, depth_pct_of_adv=0.01, shape_decay=0.5,
            ),
        )
        # 1% of 10k = 100 at touch, then 50, 25, 12, 6: 193 shares in
        # five levels. A 150-share order walks past level 0.
        order = broker.buy("RELIANCE", 150)
        # VWAP must be > best ask (2500.05) due to walking.
        assert order.filled_avg_price > 2500.05
        # And not above the 5th level (2500.05 + 4 * 0.05 = 2500.25).
        assert order.filled_avg_price < 2500.25
        # 250 shares is more than the synthetic book's 193. A fully
        # synthetic book is a price-impact model, not evidence that
        # liquidity is missing, so the order fills: the 193 modelled
        # shares at their levels and the other 57 at the worst level.
        big = broker.buy("RELIANCE", 250)
        assert big.filled_qty == 250
        walked = (100 * 2500.05 + 50 * 2500.10 + 25 * 2500.15
                  + 12 * 2500.20 + 6 * 2500.25)
        expected = (walked + 57 * 2500.25) / 250
        assert big.filled_avg_price == pytest.approx(expected, abs=1e-6)

    def test_book_on_without_bid_or_ask_falls_back_to_slippage(
        self, tmp_path,
    ) -> None:
        # No bid and no ask: there is no book to walk, so the configured
        # slippage applies, exactly as with the book simulator off.
        from papertrade_india import SlippageConfig

        quotes = {
            "RELIANCE": MarketQuote(
                last=2500.0, timestamp=datetime.now(), source="t",
            ),
        }
        broker = _broker_with_rich_quotes(
            tmp_path, quotes,
            order_book_config=OrderBookConfig(enabled=True),
            slippage_config=SlippageConfig(bps=10.0),
            latency_config=LatencyConfig(submit_ms_mean=0.0),
            rejection_config=RejectionConfig(rate=0.0),
            enforce_fresh_prices=False,
        )
        order = broker.buy("RELIANCE", 4)
        assert order.filled_avg_price == pytest.approx(2502.5)

    def test_queue_position_tracked_for_limits(self, tmp_path) -> None:
        from papertrade_india.domain.models import OrderSide, OrderType
        quotes = {
            "RELIANCE": MarketQuote(
                last=2500.0, timestamp=datetime.now(),
                bid=2499.95, ask=2500.05, volume=10_000,
                source="t",
            ),
        }
        broker = _broker_with_rich_quotes(
            tmp_path, quotes,
            order_book_config=OrderBookConfig(
                enabled=True, levels=3, depth_pct_of_adv=0.01,
            ),
        )
        broker.buy(
            "RELIANCE", 5,
            order_type=OrderType.LIMIT, limit_price=2499.95,
        )
        pos = broker.get_queue_position(
            "RELIANCE", OrderSide.BUY, 2499.95,
        )
        assert pos is not None
        assert pos > 0  # there's other size ahead in the book


def test_reset_empties_the_order_book_queue(tmp_path) -> None:
    # Queue entries belong to resting orders. A reset deletes those
    # orders, so their place in the queue must go with them.
    quotes = {
        "RELIANCE": MarketQuote(
            last=2500.0, timestamp=datetime.now(),
            bid=2499.95, ask=2500.05, volume=10_000_000, source="t",
        ),
    }
    broker = _broker_with_rich_quotes(tmp_path, quotes)
    broker.buy("RELIANCE", 10, limit_price=2400.0)
    # Seed the queue directly: whether a resting order lands on a tracked
    # level depends on the book model, which is not what this test is about.
    broker._book_sim._queue[("RELIANCE", "buy", 2400.0)] = 50

    broker.reset()

    assert broker._book_sim._queue == {}
    assert broker.get_orders() == []


# ── Queue ahead of a resting limit order ─────────────────────────────
#
# Book of 3 levels at 1% of ADV: with volume 10,000 (used as ADV) the
# touch holds 100 shares, so a BUY limit at the best bid 2499.95 joins
# with 100 shares ahead of it.

_LIMIT = 2499.95


def _quote(last, *, bid, ask, volume):
    return MarketQuote(
        last=last, timestamp=datetime.now(), bid=bid, ask=ask,
        volume=volume, source="t", is_real_time=True,
    )


def _queue_broker(tmp_path, quotes, microstructure_config=None,
                  **book) -> IndiaPaperBroker:
    from papertrade_india import PartialFillConfig
    from papertrade_india.infrastructure.clock import ReplayClock

    cfg = {"enabled": True, "levels": 3, "depth_pct_of_adv": 0.01}
    cfg.update(book)
    extra = {}
    if microstructure_config is not None:
        extra["microstructure_config"] = microstructure_config
    return _broker_with_rich_quotes(
        tmp_path, quotes,
        order_book_config=OrderBookConfig(**cfg),
        partial_fill_config=PartialFillConfig(enabled=False),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
        clock=ReplayClock(start_at=datetime(2026, 5, 22, 11, 0)),
        **extra,
    )


def _resting_buy(tmp_path, **book):
    """A broker with one BUY limit at 2499.95 resting behind 100 shares."""
    from papertrade_india import LimitOrderWatcher
    from papertrade_india.domain.models import OrderType

    quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.05,
                                 volume=10_000)}
    broker = _queue_broker(tmp_path, quotes, **book)
    order = broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                       limit_price=_LIMIT)
    return broker, quotes, order, LimitOrderWatcher(broker,
                                                    interval_seconds=999)


def _ahead(broker, side=None, price=_LIMIT):
    from papertrade_india.domain.models import OrderSide

    return broker.get_queue_position("RELIANCE", side or OrderSide.BUY,
                                     price)


def _status(broker, order) -> str:
    return broker.get_order(order.id).status.value


class TestLimitQueue:
    def test_fill_at_the_limit_waits_until_volume_works_off_the_queue(
        self, tmp_path,
    ) -> None:
        broker, quotes, order, w = _resting_buy(tmp_path)
        assert _ahead(broker) == 100

        # Trades at the limit, but no volume since the order joined.
        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=10_000)
        assert w.tick() == 0
        assert _status(broker, order) == "pending"
        assert _ahead(broker) == 100

        # 60 shares traded since the previous tick: 40 still ahead.
        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=10_060)
        assert w.tick() == 0
        assert _status(broker, order) == "pending"
        assert _ahead(broker) == 40

        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=10_100)
        assert w.tick() == 1
        filled = broker.get_order(order.id)
        assert filled.status.value == "filled"
        assert filled.filled_avg_price == pytest.approx(_LIMIT)

    def test_trading_through_the_limit_fills_whatever_the_queue(
        self, tmp_path,
    ) -> None:
        broker, quotes, order, w = _resting_buy(tmp_path)
        quotes["RELIANCE"] = _quote(2499.90, bid=2499.85, ask=2499.90,
                                    volume=10_000)
        assert w.tick() == 1
        assert broker.get_order(order.id).filled_avg_price == pytest.approx(
            2499.90)

    def test_without_volume_a_fraction_of_the_queue_goes_per_tick(
        self, tmp_path,
    ) -> None:
        from papertrade_india import LimitOrderWatcher
        from papertrade_india.domain.models import OrderType

        # No volume: the book uses default_adv 100,000, so 1,000 ahead.
        quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.05,
                                     volume=None)}
        broker = _queue_broker(tmp_path, quotes,
                               queue_no_volume_fraction=0.5)
        order = broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                           limit_price=_LIMIT)
        w = LimitOrderWatcher(broker, interval_seconds=999)
        assert _ahead(broker) == 1000

        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=None)
        assert w.tick() == 0
        assert _ahead(broker) == 500
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    def test_option_off_fills_at_the_limit_as_before(self, tmp_path) -> None:
        broker, quotes, order, w = _resting_buy(
            tmp_path, queue_gates_limit_fills=False,
        )
        assert _ahead(broker) == 100
        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=10_000)
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    def test_book_disabled_fills_at_the_limit_as_before(self, tmp_path) -> None:
        broker, quotes, order, w = _resting_buy(tmp_path, enabled=False)
        assert _ahead(broker) is None
        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=10_000)
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    def test_last_price_off_the_limit_by_float_noise_counts_as_at_it(
        self, tmp_path,
    ) -> None:
        broker, quotes, order, w = _resting_buy(tmp_path, enabled=False)
        quotes["RELIANCE"] = _quote(_LIMIT + 1e-9, bid=2499.90, ask=_LIMIT,
                                    volume=10_000)
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    def test_unknown_queue_after_a_restart_joins_at_the_back(
        self, tmp_path,
    ) -> None:
        from papertrade_india import LimitOrderWatcher

        first, quotes, order, _ = _resting_buy(tmp_path)
        # A new broker object on the same database: the queue estimate
        # lived in the old one's memory.
        broker = _queue_broker(tmp_path, quotes)
        assert _ahead(broker) is None
        w = LimitOrderWatcher(broker, interval_seconds=999)

        quotes["RELIANCE"] = _quote(_LIMIT, bid=_LIMIT, ask=2500.0,
                                    volume=20_000)
        # Joined behind the bid shown now (1% of 20,000), not drained on
        # the tick that joined it.
        assert w.tick() == 0
        assert _ahead(broker) == 200
        assert _status(broker, order) == "pending"

        quotes["RELIANCE"] = _quote(_LIMIT, bid=_LIMIT, ask=2500.0,
                                    volume=20_200)
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    def test_waiting_on_the_queue_is_not_a_refusal(
        self, tmp_path, caplog,
    ) -> None:
        import logging

        broker, quotes, order, w = _resting_buy(tmp_path)
        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=10_000)
        with caplog.at_level(logging.DEBUG):
            w.tick()
            w.tick()
        assert _status(broker, order) == "pending"
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert w._refusals == {}

    def test_triggered_stop_limit_joins_the_queue_and_waits(
        self, tmp_path,
    ) -> None:
        from papertrade_india import LimitOrderWatcher
        from papertrade_india.domain.models import OrderType

        quotes = {"RELIANCE": _quote(2499.0, bid=2498.95, ask=2499.05,
                                     volume=10_000)}
        broker = _queue_broker(tmp_path, quotes)
        order = broker.buy("RELIANCE", 5, order_type=OrderType.STOP_LIMIT,
                           stop_price=2500.0, limit_price=2500.0)
        w = LimitOrderWatcher(broker, interval_seconds=999)

        quotes["RELIANCE"] = _quote(2500.0, bid=2500.0, ask=2500.05,
                                    volume=10_000)
        w.tick()  # counts the trigger itself as one
        assert broker.get_order(order.id).order_type == OrderType.LIMIT
        assert _status(broker, order) == "pending"
        assert _ahead(broker, price=2500.0) == 100

        quotes["RELIANCE"] = _quote(2500.0, bid=2500.0, ask=2500.05,
                                    volume=10_100)
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    def test_bracket_target_leg_joins_the_queue_once_the_parent_fills(
        self, tmp_path,
    ) -> None:
        from papertrade_india import LimitOrderWatcher, ProductType
        from papertrade_india.domain.models import OrderSide, OrderType

        quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.05,
                                     volume=10_000)}
        broker = _queue_broker(tmp_path, quotes)
        parent = broker.buy("RELIANCE", 5, order_type=OrderType.BRACKET,
                            stop_price=2490.0,
                            target_price=2500.10,
                            product_type=ProductType.INTRADAY)
        assert parent.status.value == "filled"
        target = next(o for o in broker.get_orders()
                      if o.parent_order_id == parent.id
                      and o.limit_price == 2500.10)
        w = LimitOrderWatcher(broker, interval_seconds=999)

        quotes["RELIANCE"] = _quote(2500.10, bid=2500.05, ask=2500.10,
                                    volume=10_000)
        assert w.tick() == 0
        assert _ahead(broker, OrderSide.SELL, 2500.10) == 100
        assert _status(broker, target) == "pending"

        quotes["RELIANCE"] = _quote(2500.10, bid=2500.05, ask=2500.10,
                                    volume=10_100)
        assert w.tick() == 1
        assert _status(broker, target) == "filled"

    def test_limit_deeper_than_the_book_joins_when_the_price_arrives(
        self, tmp_path,
    ) -> None:
        from papertrade_india import LimitOrderWatcher
        from papertrade_india.domain.models import OrderType

        quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.05,
                                     volume=10_000)}
        broker = _queue_broker(tmp_path, quotes)
        deep = 2498.95  # 20 ticks below the bid; the book shows 3 levels
        order = broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                           limit_price=deep)
        # Unknown, not "nothing ahead": the book says nothing about it.
        assert _ahead(broker, price=deep) is None
        w = LimitOrderWatcher(broker, interval_seconds=999)

        quotes["RELIANCE"] = _quote(deep, bid=deep, ask=2499.0,
                                    volume=10_000)
        assert w.tick() == 0
        assert _ahead(broker, price=deep) == 100
        quotes["RELIANCE"] = _quote(deep, bid=deep, ask=2499.0,
                                    volume=10_100)
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    def test_limit_better_than_the_best_bid_has_nothing_ahead(
        self, tmp_path,
    ) -> None:
        from papertrade_india.domain.models import OrderType

        quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.10,
                                     volume=10_000)}
        broker = _queue_broker(tmp_path, quotes)
        broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                   limit_price=2500.0)
        assert _ahead(broker, price=2500.0) == 0

    def test_stale_snapshot_works_off_nothing(self, tmp_path) -> None:
        from papertrade_india.domain.models import FillQuote
        from papertrade_india.orders.book_helpers import observe_limit_queues

        broker, _, _, _ = _resting_buy(tmp_path)
        stale = FillQuote(price=_LIMIT, is_stale=True, is_real_time=False)
        for _ in range(5):
            observe_limit_queues(broker._ctx, {"RELIANCE": stale})
        assert _ahead(broker) == 100

    def test_queue_of_a_closed_order_does_not_delay_the_next_one(
        self, tmp_path,
    ) -> None:
        from papertrade_india.domain.models import OrderType

        broker, quotes, order, w = _resting_buy(tmp_path)
        broker.cancel_order(order.id)
        w.tick()  # forgets the level: no open order rests there now
        assert _ahead(broker) is None

        broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                   limit_price=_LIMIT)
        assert _ahead(broker) == 100

    # ── The level is the order's own price, whatever the tick says now ──

    def test_level_is_worked_off_after_the_tick_size_changes(
        self, tmp_path,
    ) -> None:
        from papertrade_india import Exchange, LimitOrderWatcher
        from papertrade_india.domain.models import OrderType

        quotes = {"ABC": _ladder_quote(
            100.10, volume=1_000,
            bids=((100.05, 3000), (100.0, 500)),
            asks=((100.10, 500), (100.15, 500)),
        )}
        broker = _queue_broker(tmp_path, quotes)
        with broker.persistence.transaction() as conn:
            broker.symbol_master.upsert(conn, "ABC", Exchange.NSE,
                                        lot_size=1, tick_size=0.05)
        order = broker.buy("ABC", 10, order_type=OrderType.LIMIT,
                           limit_price=100.05)
        assert broker.get_queue_position("ABC", _buy(), 100.05) == 3000
        # The tick grows (a symbol sync does this): 100.05 is now off it.
        with broker.persistence.transaction() as conn:
            broker.symbol_master.upsert(conn, "ABC", Exchange.NSE,
                                        lot_size=1, tick_size=0.10)
        w = LimitOrderWatcher(broker, interval_seconds=999)

        volume = 1_000
        for expected in (2000, 1000):
            volume += 1_000
            quotes["ABC"] = _ladder_quote(
                100.05, volume=volume,
                bids=((100.05, 3000), (100.0, 500)),
                asks=((100.10, 500), (100.15, 500)),
            )
            assert w.tick() == 0
            assert _status(broker, order) == "pending"
            assert broker.get_queue_position("ABC", _buy(), 100.05) == expected
        quotes["ABC"] = _ladder_quote(
            100.05, volume=volume + 1_000,
            bids=((100.05, 3000), (100.0, 500)),
            asks=((100.10, 500), (100.15, 500)),
        )
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    def test_synthetic_book_level_survives_a_tick_size_change(
        self, tmp_path,
    ) -> None:
        from papertrade_india import Exchange, LimitOrderWatcher
        from papertrade_india.domain.models import OrderType

        quotes = {"ABC": _quote(100.10, bid=100.05, ask=100.10,
                                volume=10_000)}
        broker = _queue_broker(tmp_path, quotes)
        with broker.persistence.transaction() as conn:
            broker.symbol_master.upsert(conn, "ABC", Exchange.NSE,
                                        lot_size=1, tick_size=0.05)
        # Joins behind the synthetic touch: 1% of 10,000.
        order = broker.buy("ABC", 10, order_type=OrderType.LIMIT,
                           limit_price=100.05)
        assert broker.get_queue_position("ABC", _buy(), 100.05) == 100
        with broker.persistence.transaction() as conn:
            broker.symbol_master.upsert(conn, "ABC", Exchange.NSE,
                                        lot_size=1, tick_size=0.10)
        w = LimitOrderWatcher(broker, interval_seconds=999)
        quotes["ABC"] = _quote(100.05, bid=100.05, ask=100.10,
                               volume=10_000)
        # Not re-joined on a 0.10 grid where 100.05 shows no queue.
        assert w.tick() == 0
        assert _status(broker, order) == "pending"
        assert broker.get_queue_position("ABC", _buy(), 100.05) == 100

    def test_limit_off_the_tick_grid_is_worked_off(self, tmp_path) -> None:
        from papertrade_india import LimitOrderWatcher, MicrostructureConfig
        from papertrade_india.domain.models import OrderType

        quotes = {"XYZ": _ladder_quote(
            100.10, volume=1_000,
            bids=((100.05, 500), (100.04, 500), (100.03, 5000)),
            asks=((100.10, 500), (100.11, 500)),
        )}
        broker = _queue_broker(
            tmp_path, quotes,
            microstructure_config=MicrostructureConfig(enforce_tick_size=False),
        )
        order = broker.buy("XYZ", 10, order_type=OrderType.LIMIT,
                           limit_price=100.03)
        assert broker.get_queue_position("XYZ", _buy(), 100.03) == 5000
        w = LimitOrderWatcher(broker, interval_seconds=999)

        fills = 0
        volume = 1_000
        for _ in range(3):
            volume += 2_000
            quotes["XYZ"] = _ladder_quote(
                100.03, volume=volume,
                bids=((100.03, 5000), (100.02, 500)),
                asks=((100.04, 500), (100.05, 500)),
            )
            fills += w.tick()
        assert fills == 1
        assert _status(broker, order) == "filled"

    # ── A day volume that never rises ────────────────────────────────

    @pytest.mark.parametrize("volume", [10_000, 0])
    def test_constant_day_volume_still_works_off_the_queue(
        self, tmp_path, volume,
    ) -> None:
        from papertrade_india import LimitOrderWatcher
        from papertrade_india.domain.models import OrderType

        quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.05,
                                     volume=volume)}
        broker = _queue_broker(tmp_path, quotes)
        order = broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                           limit_price=_LIMIT)
        w = LimitOrderWatcher(broker, interval_seconds=999)
        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=volume)
        # Default fraction 0.25: the first tick only confirms the join's
        # baseline, then a quarter of the queue per tick.
        for _ in range(4):
            assert w.tick() == 0
            assert _status(broker, order) == "pending"
        assert w.tick() == 1
        assert _status(broker, order) == "filled"

    # ── Queue state of an order that ended is dropped at once ────────

    def test_cancel_drops_the_level_without_a_watcher(self, tmp_path) -> None:
        from papertrade_india.domain.models import OrderType

        broker, _, order, _ = _resting_buy(tmp_path)
        assert broker.cancel_order(order.id)
        assert _ahead(broker) is None
        _assert_no_queue_state(broker)
        # A new order at that price does not stack behind a phantom.
        broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                   limit_price=_LIMIT)
        assert _ahead(broker) == 100

    def test_level_kept_while_another_order_still_rests_there(
        self, tmp_path,
    ) -> None:
        from papertrade_india.domain.models import OrderType

        broker, _, first, _ = _resting_buy(tmp_path)
        broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                   limit_price=_LIMIT)
        assert _ahead(broker) == 200
        broker.cancel_order(first.id)
        assert _ahead(broker) == 200

    def test_fill_with_the_gate_off_drops_the_level(self, tmp_path) -> None:
        broker, quotes, order, w = _resting_buy(
            tmp_path, queue_gates_limit_fills=False,
        )
        quotes["RELIANCE"] = _quote(_LIMIT, bid=2499.90, ask=_LIMIT,
                                    volume=10_000)
        assert w.tick() == 1
        assert _status(broker, order) == "filled"
        _assert_no_queue_state(broker)

    def test_expired_day_order_drops_its_level(self, tmp_path) -> None:
        broker, _, order, _ = _resting_buy(tmp_path)
        assert broker.expire_stale_day_orders() == 1
        assert _status(broker, order) == "expired"
        _assert_no_queue_state(broker)

    def test_cancel_all_drops_every_level(self, tmp_path) -> None:
        from papertrade_india.domain.models import OrderType

        broker, _, _, _ = _resting_buy(tmp_path)
        broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                   limit_price=2499.90)
        assert broker.cancel_all_orders() == 2
        _assert_no_queue_state(broker)

    def test_rejection_at_fill_drops_the_level(self, tmp_path) -> None:
        from papertrade_india import LimitOrderWatcher, ProductType
        from papertrade_india.domain.models import OrderSide, OrderType

        quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.05,
                                     volume=10_000)}
        broker = _queue_broker(tmp_path, quotes)
        # An intraday sell is accepted ahead of its shares and refused
        # at fill when they never came.
        order = broker.sell("RELIANCE", 5, order_type=OrderType.LIMIT,
                            limit_price=2500.05,
                            product_type=ProductType.INTRADAY)
        assert _ahead(broker, OrderSide.SELL, 2500.05) == 100
        w = LimitOrderWatcher(broker, interval_seconds=999)
        quotes["RELIANCE"] = _quote(2500.10, bid=2500.05, ask=2500.10,
                                    volume=10_000)
        w.tick()
        assert _status(broker, order) == "rejected"
        _assert_no_queue_state(broker)

    def test_bracket_target_level_dropped_when_the_stop_leg_fills(
        self, tmp_path,
    ) -> None:
        from papertrade_india import LimitOrderWatcher, ProductType
        from papertrade_india.domain.models import OrderSide, OrderType

        quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.05,
                                     volume=10_000)}
        broker = _queue_broker(tmp_path, quotes)
        parent = broker.buy("RELIANCE", 5, order_type=OrderType.BRACKET,
                            stop_price=2490.0, target_price=2500.10,
                            product_type=ProductType.INTRADAY)
        target = next(o for o in broker.get_orders()
                      if o.parent_order_id == parent.id
                      and o.limit_price == 2500.10)
        w = LimitOrderWatcher(broker, interval_seconds=999)
        quotes["RELIANCE"] = _quote(2500.10, bid=2500.05, ask=2500.10,
                                    volume=10_000)
        w.tick()
        assert _ahead(broker, OrderSide.SELL, 2500.10) == 100

        # The stop leg fires; OCO cancels the target leg in its fill.
        quotes["RELIANCE"] = _quote(2489.0, bid=2488.95, ask=2489.05,
                                    volume=10_000)
        w.tick()
        assert _status(broker, target) == "cancelled"
        _assert_no_queue_state(broker)

    def test_square_off_drops_the_bracket_target_level(self, tmp_path) -> None:
        from papertrade_india import LimitOrderWatcher, ProductType
        from papertrade_india.domain.models import OrderSide, OrderType

        quotes = {"RELIANCE": _quote(2500.0, bid=_LIMIT, ask=2500.05,
                                     volume=10_000)}
        broker = _queue_broker(tmp_path, quotes)
        parent = broker.buy("RELIANCE", 5, order_type=OrderType.BRACKET,
                            stop_price=2490.0, target_price=2500.10,
                            product_type=ProductType.INTRADAY)
        target = next(o for o in broker.get_orders()
                      if o.parent_order_id == parent.id
                      and o.limit_price == 2500.10)
        quotes["RELIANCE"] = _quote(2500.10, bid=2500.05, ask=2500.10,
                                    volume=10_000)
        LimitOrderWatcher(broker, interval_seconds=999).tick()
        assert _ahead(broker, OrderSide.SELL, 2500.10) == 100

        # The square-off sells the shares and cancels the exit legs.
        assert broker.square_off_intraday() == 1
        assert _status(broker, target) == "cancelled"
        _assert_no_queue_state(broker)


def _ladder_quote(last, *, volume, bids, asks):
    """A two-sided quote carrying a real depth ladder."""
    return MarketQuote(
        last=last, timestamp=datetime.now(), bid=bids[0][0], ask=asks[0][0],
        volume=volume, source="t", is_real_time=True, prev_close=100.0,
        bids=bids, asks=asks,
    )


def _buy():
    from papertrade_india.domain.models import OrderSide

    return OrderSide.BUY


def _assert_no_queue_state(broker) -> None:
    sim = broker._book_sim
    assert sim._queue == {}
    assert sim._queue_seed == {}
    assert sim._queue_volume == {}
