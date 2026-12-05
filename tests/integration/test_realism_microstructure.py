"""Integration tests: tick / lot / band enforcement at the broker boundary."""

from __future__ import annotations

from datetime import datetime

import pytest

from papertrade_india import (
    Exchange,
    IndiaPaperBroker,
    LatencyConfig,
    LimitOrderWatcher,
    LotSizeViolation,
    MicrostructureConfig,
    OrderBookConfig,
    OrderStatus,
    OrderType,
    PartialFillConfig,
    PriceBandViolation,
    PriceFeed,
    RejectionConfig,
    SettlementConfig,
    SettlementMode,
    SlippageConfig,
    TickSizeViolation,
)
from papertrade_india.domain.exceptions import InsufficientLiquidityError
from papertrade_india.infrastructure.clock import ReplayClock
from papertrade_india.infrastructure.market_hours import IST
from papertrade_india.providers import (
    MarketDataProvider,
    MarketQuote,
    ProviderCapability,
    ProviderInfo,
)


def _seed_symbol(
    broker: IndiaPaperBroker,
    symbol: str = "RELIANCE",
    *,
    tick_size: float | None = None,
    lot_size: int = 1,
    daily_band_pct: float | None = None,
) -> None:
    """Seed the symbol master with explicit microstructure metadata."""
    with broker.persistence.transaction() as conn:
        broker.symbol_master.upsert(
            conn,
            symbol=symbol,
            exchange=Exchange.NSE,
            lot_size=lot_size,
            tick_size=tick_size,
            daily_band_pct=daily_band_pct,
        )


class TestTickEnforcement:
    def test_misaligned_limit_price_rejected(self, broker, stub_provider) -> None:
        _seed_symbol(broker, tick_size=0.05)
        with pytest.raises(TickSizeViolation):
            broker.buy(
                "RELIANCE", 1, order_type=OrderType.LIMIT, limit_price=2940.07,
            )

    def test_aligned_limit_price_accepted(self, broker) -> None:
        _seed_symbol(broker, tick_size=0.05)
        order = broker.buy(
            "RELIANCE", 1, order_type=OrderType.LIMIT, limit_price=2940.05,
        )
        assert order.limit_price == 2940.05

    def test_market_order_skips_tick_check(self, broker) -> None:
        # Market orders don't carry a price, so tick is N/A.
        _seed_symbol(broker, tick_size=0.05)
        order = broker.buy("RELIANCE", 1)
        assert order.filled_qty == 1

    def test_disable_tick_enforcement(self, tmp_path, price_feed) -> None:
        # Build a separate broker with the check disabled.
        broker = IndiaPaperBroker(
            initial_capital=1_000_000,
            db_path=tmp_path / "no_tick.db",
            price_feed=price_feed,
            enforce_market_hours=False,
            microstructure_config=MicrostructureConfig(enforce_tick_size=False),
        )
        _seed_symbol(broker, tick_size=0.05)
        order = broker.buy(
            "RELIANCE", 1, order_type=OrderType.LIMIT, limit_price=2940.07,
        )
        assert order.limit_price == 2940.07


class TestLotEnforcement:
    def test_non_multiple_qty_rejected(self, broker) -> None:
        _seed_symbol(broker, lot_size=25)
        with pytest.raises(LotSizeViolation, match="multiple"):
            broker.buy("RELIANCE", 30)

    def test_multiple_qty_accepted(self, broker) -> None:
        _seed_symbol(broker, lot_size=25)
        order = broker.buy("RELIANCE", 50)
        assert order.qty == 50

    def test_lot_one_passes_anything(self, broker) -> None:
        # Default lot=1 (no override).
        _seed_symbol(broker, lot_size=1)
        order = broker.buy("RELIANCE", 7)
        assert order.qty == 7


class TestBandEnforcement:
    def test_limit_outside_band_rejected(self, broker, stub_provider) -> None:
        # We need a prev_close — patch the rich quote.
        from datetime import datetime

        from papertrade_india.providers import MarketQuote

        def fake_market_quote(symbol):
            return MarketQuote(
                last=2500.0,
                timestamp=datetime.now(),
                prev_close=2500.0,
                source="test",
            )

        broker.price_feed.get_market_quote = fake_market_quote  # type: ignore[assignment]

        _seed_symbol(broker, tick_size=0.05, daily_band_pct=0.05)
        # +5% band → max 2625, +10% asks for rejection.
        with pytest.raises(PriceBandViolation):
            broker.buy(
                "RELIANCE", 1,
                order_type=OrderType.LIMIT, limit_price=2750.00,
            )

    def test_limit_inside_band_passes(self, broker, stub_provider) -> None:
        from datetime import datetime

        from papertrade_india.providers import MarketQuote

        def fake_market_quote(symbol):
            return MarketQuote(
                last=2500.0,
                timestamp=datetime.now(),
                prev_close=2500.0,
                source="test",
            )

        broker.price_feed.get_market_quote = fake_market_quote  # type: ignore[assignment]

        _seed_symbol(broker, tick_size=0.05, daily_band_pct=0.05)
        order = broker.buy(
            "RELIANCE", 1,
            order_type=OrderType.LIMIT, limit_price=2600.00,
        )
        assert order.limit_price == 2600.00

    def test_no_prev_close_skips_band(self, broker) -> None:
        # Default price feed stub doesn't return prev_close → check skipped.
        _seed_symbol(broker, tick_size=0.05, daily_band_pct=0.05)
        # This price is way outside any reasonable band, but with no
        # prev_close the check is skipped.
        order = broker.buy(
            "RELIANCE", 1,
            order_type=OrderType.LIMIT, limit_price=10_000.00,
        )
        assert order.limit_price == 10_000.00


class _QuoteProvider(MarketDataProvider):
    """Mutable rich-quote stub: tests set last / bid / ask / prev_close."""

    def __init__(self) -> None:
        self.last = 100.0
        self.bid: float | None = None
        self.ask: float | None = None
        self.prev_close: float | None = 100.0
        self.bids: tuple[tuple[float, int], ...] | None = None
        self.asks: tuple[tuple[float, int], ...] | None = None
        self.volume: int | None = 1_000_000

    @property
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            name="quotestub",
            description="test rich quote",
            capabilities=(
                ProviderCapability.LAST_PRICE
                | ProviderCapability.QUOTE
                | ProviderCapability.REAL_TIME
            ),
        )

    def get_quote(self, symbol: str) -> MarketQuote | None:
        return MarketQuote(
            last=self.last,
            timestamp=datetime.now(),
            bid=self.bid,
            ask=self.ask,
            prev_close=self.prev_close,
            volume=self.volume,
            source="quotestub",
            is_real_time=True,
            bids=self.bids,
            asks=self.asks,
        )


def _band_broker(tmp_path, provider, *, book: bool = True,
                 market_hours_clock=None,
                 levels: int | None = None) -> IndiaPaperBroker:
    """Zero-slippage, T+0 broker over ``provider`` with a ±20% band on X.

    ``levels`` sets ``OrderBookConfig.levels`` (default when omitted).
    """
    book_config = (
        OrderBookConfig(enabled=book, levels=levels) if levels is not None
        else OrderBookConfig(enabled=book)
    )
    broker = IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "band.db",
        price_feed=PriceFeed(providers=[provider], short_cache_ttl_seconds=0),
        enforce_market_hours=market_hours_clock is not None,
        clock=market_hours_clock,
        enforce_fresh_prices=False,
        order_book_config=book_config,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        slippage_config=SlippageConfig(bps=0.0),
        partial_fill_config=PartialFillConfig(enabled=False),
        rejection_config=RejectionConfig(rate=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
    )
    _seed_symbol(broker, "X", tick_size=0.05, daily_band_pct=0.20)
    return broker


def _nothing_written(broker: IndiaPaperBroker) -> None:
    assert broker.get_orders(limit=10) == []
    assert broker.get_positions() == []
    assert broker.get_account().cash == pytest.approx(1_000_000)


class TestExecutionPriceBand:
    """The band applies to the price an order executes at."""

    @pytest.mark.parametrize("book", [True, False])
    def test_market_buy_above_upper_band_rejected(self, tmp_path, book) -> None:
        provider = _QuoteProvider()
        provider.last = 125.0  # prev close 100, band ±20% → upper 120
        broker = _band_broker(tmp_path, provider, book=book)
        with pytest.raises(PriceBandViolation):
            broker.buy("X", 10)
        _nothing_written(broker)

    def test_market_sell_below_lower_band_rejected(self, tmp_path) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        broker.buy("X", 10)
        provider.last = 75.0  # lower band 80
        with pytest.raises(PriceBandViolation):
            broker.sell("X", 10)
        assert broker.get_positions()[0].qty == 10

    def test_market_buy_inside_band_fills(self, tmp_path) -> None:
        provider = _QuoteProvider()
        provider.last = 119.0
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10)
        assert order.status == OrderStatus.FILLED
        assert order.filled_avg_price == pytest.approx(119.0)

    def test_market_bracket_parent_above_band_rejected(self, tmp_path) -> None:
        provider = _QuoteProvider()
        provider.last = 125.0
        broker = _band_broker(tmp_path, provider)
        with pytest.raises(PriceBandViolation):
            broker.buy("X", 10, order_type=OrderType.BRACKET,
                       stop_price=110.0, target_price=119.0)
        # Refused before any row is written, like a plain market order.
        _nothing_written(broker)

    def test_amo_outside_band_stays_pending_then_fills(self, tmp_path) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider, market_hours_clock=clock)
        amo = broker.buy("X", 10, time_in_force="AMO")

        clock.set(datetime(2026, 5, 25, 9, 30, tzinfo=IST))
        provider.last = 125.0  # opens above the band
        assert broker.fire_amo_orders() == 0
        assert broker.get_order(amo.id).status == OrderStatus.PENDING
        assert broker.get_positions() == []

        provider.last = 118.0
        assert broker.fire_amo_orders() == 1
        filled = broker.get_order(amo.id)
        assert filled.status == OrderStatus.FILLED
        assert filled.filled_avg_price == pytest.approx(118.0)

    def test_triggered_stop_outside_band_stays_pending(self, tmp_path) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        broker.buy("X", 10)
        sl = broker.sell("X", 10, order_type=OrderType.STOP_MARKET,
                         stop_price=95.0)
        watcher = LimitOrderWatcher(broker, interval_seconds=999)

        provider.last = 75.0  # crosses the stop, but below the 80 band
        watcher.tick()
        assert broker.get_order(sl.id).status == OrderStatus.PENDING
        assert broker.get_positions()[0].qty == 10

        provider.last = 85.0
        watcher.tick()
        filled = broker.get_order(sl.id)
        assert filled.status == OrderStatus.FILLED
        assert filled.filled_avg_price == pytest.approx(85.0)

    def test_limit_never_fills_outside_band(self, tmp_path) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        # Buy limit at 95 is inside the band; the watcher fills at last.
        order = broker.buy("X", 10, order_type=OrderType.LIMIT,
                           limit_price=95.0)
        watcher = LimitOrderWatcher(broker, interval_seconds=999)

        provider.last = 75.0  # crosses the limit, below the 80 band
        watcher.tick()
        assert broker.get_order(order.id).status == OrderStatus.PENDING
        assert broker.get_positions() == []

        provider.last = 90.0
        watcher.tick()
        filled = broker.get_order(order.id)
        assert filled.status == OrderStatus.FILLED
        assert filled.filled_avg_price == pytest.approx(90.0)


class TestLockedSide:
    """No fill when the contra side of the book is empty."""

    @pytest.mark.parametrize("ask", [None, 0.0])
    def test_buy_at_upper_band_with_no_asks_refused(self, tmp_path, ask) -> None:
        provider = _QuoteProvider()
        # Locked at the upper band: bids at 120, nobody selling. Zero
        # slippage, so 120 itself passes the band check.
        provider.last = 120.0
        provider.bid = 120.0
        provider.ask = ask
        broker = _band_broker(tmp_path, provider)
        with pytest.raises(InsufficientLiquidityError, match="no ask"):
            broker.buy("X", 10)
        _nothing_written(broker)

    def test_buy_with_bid_ladder_and_no_asks_refused(self, tmp_path) -> None:
        provider = _QuoteProvider()
        provider.last = 120.0
        provider.bid = 120.0
        provider.bids = ((120.0, 500), (119.95, 300))
        provider.asks = ((120.05, 0),)  # padding level, no size
        broker = _band_broker(tmp_path, provider)
        with pytest.raises(InsufficientLiquidityError):
            broker.buy("X", 10)
        _nothing_written(broker)

    def test_sell_at_lower_band_with_no_bids_refused(self, tmp_path) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        broker.buy("X", 10)
        provider.last = 80.0
        provider.ask = 80.0
        provider.bid = None
        with pytest.raises(InsufficientLiquidityError, match="no bid"):
            broker.sell("X", 10)
        assert broker.get_positions()[0].qty == 10

    def test_bracket_stop_leg_into_locked_bids_stays_pending(self, tmp_path) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        parent = broker.buy("X", 10, order_type=OrderType.BRACKET,
                            stop_price=95.0, target_price=110.0)
        assert parent.status == OrderStatus.FILLED
        children = [o for o in broker.get_orders(limit=10)
                    if o.parent_order_id == parent.id]
        stop = next(c for c in children if c.order_type == OrderType.STOP_MARKET)
        target = next(c for c in children if c.order_type == OrderType.LIMIT)
        watcher = LimitOrderWatcher(broker, interval_seconds=999)

        # Stop crossed, but the depth ladder shows only sellers: nobody
        # to sell to (the bid side holds only an empty padding level).
        provider.last = 90.0
        provider.ask = 90.0
        provider.bid = None
        provider.asks = ((90.0, 500), (90.05, 300))
        provider.bids = ((89.95, 0),)
        watcher.tick()
        assert broker.get_order(stop.id).status == OrderStatus.PENDING
        assert broker.get_order(target.id).status == OrderStatus.PENDING
        assert broker.get_positions()[0].qty == 10

        # A bid appears: the leg fills against it and OCO cancels the target.
        provider.bids = provider.asks = None
        provider.bid = 89.95
        provider.ask = 90.05
        watcher.tick()
        filled = broker.get_order(stop.id)
        assert filled.status == OrderStatus.FILLED
        assert filled.filled_avg_price == pytest.approx(89.95)
        assert broker.get_order(target.id).status == OrderStatus.CANCELLED
        assert broker.get_positions() == []

    def test_locked_side_refused_with_book_disabled(self, tmp_path) -> None:
        provider = _QuoteProvider()
        provider.last = 120.0
        provider.bid = 120.0
        broker = _band_broker(tmp_path, provider, book=False)
        with pytest.raises(InsufficientLiquidityError):
            broker.buy("X", 10)

    def test_buy_limit_at_locked_upper_band_stays_open(self, tmp_path) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10, order_type=OrderType.LIMIT,
                           limit_price=120.0)
        watcher = LimitOrderWatcher(broker, interval_seconds=999)

        # Locked at the upper band: bids at 120, nobody selling.
        provider.last = 120.0
        provider.bid = 120.0
        provider.ask = None
        watcher.tick()
        assert broker.get_order(order.id).status == OrderStatus.PENDING
        assert broker.get_positions() == []
        assert broker.get_account().cash == pytest.approx(1_000_000)

        # Sellers return: the limit fills.
        provider.ask = 120.0
        watcher.tick()
        assert broker.get_order(order.id).status == OrderStatus.FILLED
        assert broker.get_positions()[0].qty == 10

    def test_triggered_stop_limit_into_locked_book_stays_open(
        self, tmp_path,
    ) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10, order_type=OrderType.STOP_LIMIT,
                           stop_price=110.0, limit_price=120.0)
        watcher = LimitOrderWatcher(broker, interval_seconds=999)

        provider.last = 120.0
        provider.bid = 120.0
        provider.ask = None
        watcher.tick()
        after = broker.get_order(order.id)
        assert after.order_type == OrderType.LIMIT  # triggered
        assert after.status == OrderStatus.PENDING
        assert broker.get_positions() == []

    def test_limit_fill_with_a_bare_price_skips_the_book_check(
        self, tmp_path,
    ) -> None:
        # No snapshot, no book: nothing says the side is locked.
        provider = _QuoteProvider()
        provider.bid = 120.0
        provider.ask = None
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10, order_type=OrderType.LIMIT,
                           limit_price=100.0)
        broker._execute_limit_fill(order, 100.0)
        assert broker.get_order(order.id).status == OrderStatus.FILLED

    def test_no_bid_ask_at_all_keeps_legacy_fill(self, tmp_path) -> None:
        # Neither side known (EOD-style feed): nothing says the book is
        # locked, so the last-price fill stays.
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10)
        assert order.status == OrderStatus.FILLED

    def test_one_sided_buy_quote_away_from_band_fills(self, tmp_path) -> None:
        # Some providers send only one side. Bids and no ask, with the
        # last price well inside the band, is not a locked market.
        provider = _QuoteProvider()
        provider.bid = 100.0
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10)
        assert order.status == OrderStatus.FILLED
        assert order.filled_avg_price == pytest.approx(100.0)

    def test_one_sided_sell_quote_away_from_band_fills(self, tmp_path) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        broker.buy("X", 10)
        provider.last = 95.0
        provider.ask = 95.0
        order = broker.sell("X", 10)
        assert order.status == OrderStatus.FILLED
        assert order.filled_avg_price == pytest.approx(95.0)

    def test_one_sided_quote_with_unknown_prev_close_is_not_locked(
        self, tmp_path,
    ) -> None:
        # Without a previous close the band limit cannot be computed, so
        # a bare one-sided quote cannot be shown to sit at it.
        provider = _QuoteProvider()
        provider.prev_close = None
        provider.last = 120.0
        provider.bid = 120.0
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10)
        assert order.status == OrderStatus.FILLED

    def test_bid_ladder_with_empty_asks_away_from_band_refused(
        self, tmp_path,
    ) -> None:
        # A real depth ladder whose ask side has no level with size is
        # locked wherever the price sits.
        provider = _QuoteProvider()
        provider.bid = 100.0
        provider.bids = ((100.0, 500), (99.95, 300))
        provider.asks = ((100.05, 0),)
        broker = _band_broker(tmp_path, provider)
        with pytest.raises(InsufficientLiquidityError, match="no ask"):
            broker.buy("X", 10)
        _nothing_written(broker)

    def test_buy_limit_on_one_sided_quote_away_from_band_fills(
        self, tmp_path,
    ) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10, order_type=OrderType.LIMIT,
                           limit_price=100.0)
        provider.bid = 100.0
        provider.ask = None
        LimitOrderWatcher(broker, interval_seconds=999).tick()
        assert broker.get_order(order.id).status == OrderStatus.FILLED


class TestBandPerBookLevel:
    """Book levels outside the daily band are not tradable."""

    def test_real_levels_beyond_band_are_not_walked(self, tmp_path) -> None:
        # Upper band 120. Three real ask levels and no synthetic tail
        # (levels=3): the 121 level is beyond the band, so only ten
        # shares are tradable, even though the walk's average would sit
        # inside the band.
        provider = _QuoteProvider()
        provider.last = 119.0
        provider.bid = 118.5
        provider.ask = 119.0
        provider.bids = ((118.5, 100),)
        provider.asks = ((119.0, 5), (119.5, 5), (121.0, 100))
        broker = _band_broker(tmp_path, provider, levels=3)
        with pytest.raises(InsufficientLiquidityError, match="10 of 15"):
            broker.buy("X", 15)
        _nothing_written(broker)
        order = broker.buy("X", 10)
        assert order.filled_avg_price == pytest.approx(119.25)

    def test_synthetic_levels_beyond_band_are_not_walked(self, tmp_path) -> None:
        # Fully synthetic book (no depth): 50, 30, 18, ... shares at
        # 119.95, 120.00, 120.05, ... The 120.05 level and beyond are
        # outside the band, so the ten shares past 120.00 are priced at
        # the worst in-band synthetic level, 120.00, not at 120.05.
        provider = _QuoteProvider()
        provider.last = 119.9
        provider.bid = 119.85
        provider.ask = 119.95
        provider.volume = 10_000
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 90)
        assert order.status == OrderStatus.FILLED
        expected = (50 * 119.95 + 40 * 120.0) / 90
        assert order.filled_avg_price == pytest.approx(expected, abs=1e-6)

    def test_no_level_inside_the_band_is_a_band_refusal(self, tmp_path) -> None:
        provider = _QuoteProvider()
        provider.last = 120.0
        provider.bid = 119.95
        provider.ask = 120.05
        broker = _band_broker(tmp_path, provider)
        with pytest.raises(PriceBandViolation):
            broker.buy("X", 10)
        _nothing_written(broker)

    def test_unknown_prev_close_skips_the_level_filter_and_logs_once(
        self, tmp_path, caplog,
    ) -> None:
        import logging

        provider = _QuoteProvider()
        provider.prev_close = None
        provider.last = 119.0
        provider.bid = 118.5
        provider.ask = 119.0
        provider.bids = ((118.5, 100),)
        provider.asks = ((119.0, 5), (121.0, 100))
        broker = _band_broker(tmp_path, provider, levels=2)
        with caplog.at_level(logging.DEBUG,
                             logger="papertrade_india.orders.book_helpers"):
            first = broker.buy("X", 10)
            broker.buy("X", 10)
        # No band without a previous close: the 121 level is walked.
        assert first.filled_avg_price == pytest.approx(120.0)
        notes = [r for r in caplog.records
                 if r.name == "papertrade_india.orders.book_helpers"
                 and "previous close" in r.getMessage()]
        assert len(notes) == 1
        assert notes[0].levelno == logging.DEBUG


_WATCHER_LOGGER = "papertrade_india.workers.limit_orders"


class TestWatcherRetryableRefusals:
    """Expected, retryable refusals of queued orders by the watcher."""

    def test_band_refusal_logged_once_without_traceback(
        self, tmp_path, caplog,
    ) -> None:
        import logging

        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        order = broker.buy("X", 10, order_type=OrderType.LIMIT,
                           limit_price=95.0)
        watcher = LimitOrderWatcher(broker, interval_seconds=999)
        provider.last = 75.0  # crosses the limit, below the 80 band

        with caplog.at_level(logging.DEBUG, logger=_WATCHER_LOGGER):
            for _ in range(3):
                watcher.tick()

        mine = [r for r in caplog.records
                if r.name == _WATCHER_LOGGER and order.id in r.getMessage()]
        loud = [r for r in mine if r.levelno >= logging.WARNING]
        assert len(loud) == 1
        assert "PriceBandViolation" in loud[0].getMessage()
        assert all(r.exc_info is None for r in mine)
        assert broker.get_order(order.id).status == OrderStatus.PENDING

    def test_refused_stop_is_triggered_once_then_only_retried(
        self, tmp_path,
    ) -> None:
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider)
        broker.buy("X", 10)
        sl = broker.sell("X", 10, order_type=OrderType.STOP_MARKET,
                         stop_price=95.0)
        watcher = LimitOrderWatcher(broker, interval_seconds=999)

        provider.last = 75.0  # crosses the stop, below the 80 band
        watcher.tick()
        first = broker.get_order(sl.id).triggered_at
        assert first is not None
        watcher.tick()
        watcher.tick()
        assert broker.get_order(sl.id).triggered_at == first
        assert len(broker.get_events(event_types=("stop_triggered",))) == 1

        # Back inside the band and above the stop: a triggered stop is a
        # market order now, so its fill is retried regardless.
        provider.last = 96.0
        watcher.tick()
        filled = broker.get_order(sl.id)
        assert filled.status == OrderStatus.FILLED
        assert filled.filled_avg_price == pytest.approx(96.0)
        assert len(broker.get_events(event_types=("stop_triggered",))) == 1

    def test_amo_refused_at_open_is_retried_later_in_the_session(
        self, tmp_path,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        provider = _QuoteProvider()
        broker = _band_broker(tmp_path, provider, market_hours_clock=clock)
        amo = broker.buy("X", 10, time_in_force="AMO")
        watcher = LimitOrderWatcher(broker, interval_seconds=999)

        clock.set(datetime(2026, 5, 25, 9, 30, tzinfo=IST))
        provider.last = 125.0  # opens above the band
        watcher.tick()
        assert broker.get_order(amo.id).status == OrderStatus.PENDING

        clock.set(datetime(2026, 5, 25, 9, 31, tzinfo=IST))
        provider.last = 118.0
        watcher.tick()
        filled = broker.get_order(amo.id)
        assert filled.status == OrderStatus.FILLED
        assert filled.filled_avg_price == pytest.approx(118.0)


class TestRememberedPreviousClose:
    """A quote without a previous close falls back to the last previous
    close this broker saw for the symbol in the same trading session."""

    @staticmethod
    def _broker(tmp_path, provider, clock, name="memo.db"):
        broker = IndiaPaperBroker(
            initial_capital=1_000_000,
            db_path=tmp_path / name,
            price_feed=PriceFeed(providers=[provider],
                                 short_cache_ttl_seconds=0),
            enforce_market_hours=False,
            clock=clock,
            enforce_fresh_prices=False,
            order_book_config=OrderBookConfig(enabled=True),
            settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
            slippage_config=SlippageConfig(bps=0.0),
            partial_fill_config=PartialFillConfig(enabled=False),
            rejection_config=RejectionConfig(rate=0.0),
            latency_config=LatencyConfig(submit_ms_mean=0.0),
        )
        _seed_symbol(broker, "X", tick_size=0.05, daily_band_pct=0.20)
        _seed_symbol(broker, "Y", tick_size=0.05, daily_band_pct=0.20)
        return broker

    def test_market_order_checked_against_remembered_close(
        self, tmp_path,
    ) -> None:
        provider = _QuoteProvider()
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = self._broker(tmp_path, provider, clock)
        broker.buy("X", 1)  # sees prev close 100: band [80, 120]

        provider.prev_close = None
        provider.last = 125.0
        clock.set(datetime(2026, 5, 25, 11, 0, tzinfo=IST))
        with pytest.raises(PriceBandViolation):
            broker.buy("X", 1)
        provider.last = 110.0
        assert broker.buy("X", 1).filled_qty == 1

    def test_limit_price_checked_against_remembered_close(
        self, tmp_path,
    ) -> None:
        provider = _QuoteProvider()
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = self._broker(tmp_path, provider, clock)
        broker.buy("X", 1)

        provider.prev_close = None
        with pytest.raises(PriceBandViolation):
            broker.buy("X", 1, order_type=OrderType.LIMIT, limit_price=130.0)

    def test_symbol_never_seen_with_a_close_still_skips_the_band(
        self, tmp_path,
    ) -> None:
        """Only X's close was seen; Y has none, so Y's band is skipped
        (as is any symbol on a broker that never saw one)."""
        provider = _QuoteProvider()
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = self._broker(tmp_path, provider, clock)
        broker.buy("X", 1)

        provider.prev_close = None
        provider.last = 125.0
        assert broker.buy("Y", 1).filled_qty == 1
        fresh = self._broker(tmp_path, provider, clock, name="memo2.db")
        assert fresh.buy("X", 1).filled_qty == 1

    def test_close_remembered_on_an_earlier_session_is_not_used(
        self, tmp_path,
    ) -> None:
        """Monday's previous close says nothing about Tuesday's band."""
        provider = _QuoteProvider()
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = self._broker(tmp_path, provider, clock)
        broker.buy("X", 1)

        provider.prev_close = None
        provider.last = 125.0
        clock.set(datetime(2026, 5, 26, 10, 0, tzinfo=IST))
        assert broker.buy("X", 1).filled_qty == 1

    def test_close_seen_after_the_close_is_not_used_next_session(
        self, tmp_path,
    ) -> None:
        """After 15:30 the calendar's session is already the next trading
        day, whose band rests on today's close. A previous close seen on
        Monday evening is not remembered for Tuesday."""
        provider = _QuoteProvider()
        clock = ReplayClock(datetime(2026, 5, 25, 15, 45, tzinfo=IST))
        broker = self._broker(tmp_path, provider, clock)
        broker.buy("X", 1)

        provider.prev_close = None
        provider.last = 125.0
        clock.set(datetime(2026, 5, 26, 10, 0, tzinfo=IST))
        assert broker.buy("X", 1).filled_qty == 1


class TestUnregisteredSymbols:
    def test_falls_back_to_default_tick(self, broker) -> None:
        # No symbol master entry at all. Default tick = 0.05; price 2940.07
        # should still be rejected.
        with pytest.raises(TickSizeViolation):
            broker.buy(
                "UNKNOWNCO", 1,
                order_type=OrderType.LIMIT, limit_price=2940.07,
            )


# ── Official lot sizes from the exchange instrument master ───────────

# Upstox exchange-file shapes: tick in paise, SME series / group.
_SYNC_RECORDS = {
    "NSE": [
        {"segment": "NSE_EQ", "exchange": "NSE", "instrument_type": "SM",
         "trading_symbol": "KCK", "name": "KCK INDUSTRIES LTD",
         "isin": "INE0J1E01027", "instrument_key": "NSE_EQ|INE0J1E01027",
         "lot_size": 2500, "tick_size": 5.0},
    ],
    "BSE": [
        {"segment": "BSE_EQ", "exchange": "BSE", "instrument_type": "M",
         "trading_symbol": "EKENNIS", "name": "Ekennis Software Service Limit",
         "isin": "INE0KCM01010", "instrument_key": "BSE_EQ|INE0KCM01010",
         "lot_size": 800, "tick_size": 1.0},
    ],
}
_SYNC_SYMBOL = {"NSE": ("KCK", 2500), "BSE": ("EKENNIS", 800)}


def _venue_broker(tmp_path, venue: str, stub, **kwargs) -> IndiaPaperBroker:
    """A minimal-realism broker on ``venue`` priced by ``stub``."""
    return IndiaPaperBroker(
        initial_capital=10_000_000.0,
        db_path=tmp_path / f"lot_{venue}.db",
        account_id="lot",
        exchange=Exchange(venue),
        price_feed=PriceFeed(providers=[stub], exchange=venue,
                             short_cache_ttl_seconds=0),
        enforce_market_hours=False,
        order_book_config=OrderBookConfig(enabled=False),
        settlement_config=kwargs.pop(
            "settlement_config", SettlementConfig(mode=SettlementMode.T_PLUS_0),
        ),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
        partial_fill_config=PartialFillConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        mark_to_bid=False,
        enforce_fresh_prices=False,
        **kwargs,
    )


def _sync(broker: IndiaPaperBroker, venue: str):
    from papertrade_india.providers.upstox_instruments import (
        UpstoxInstrumentMaster,
        sync_symbols_from_upstox,
    )

    master = UpstoxInstrumentMaster(records=_SYNC_RECORDS[venue], exchange=venue)
    return sync_symbols_from_upstox(broker, exchange=venue, instruments=master)


@pytest.mark.parametrize("venue", ["NSE", "BSE"])
class TestSyncedLotSizes:
    def test_multiple_of_official_lot_accepted(self, tmp_path, stub_provider,
                                               venue) -> None:
        sym, lot = _SYNC_SYMBOL[venue]
        stub_provider.set(sym, 50.0)
        broker = _venue_broker(tmp_path, venue, stub_provider)
        _sync(broker, venue)
        order = broker.buy(sym, 2 * lot)
        assert order.filled_qty == 2 * lot

    def test_non_multiple_of_official_lot_refused(self, tmp_path, stub_provider,
                                                  venue) -> None:
        sym, lot = _SYNC_SYMBOL[venue]
        stub_provider.set(sym, 50.0)
        broker = _venue_broker(tmp_path, venue, stub_provider)
        # Before the sync the symbol is unknown and any quantity passes:
        # this is what the sync fixes.
        assert broker.buy(sym, lot + 1).filled_qty == lot + 1
        _sync(broker, venue)
        with pytest.raises(LotSizeViolation, match=f"multiple of lot size {lot}"):
            broker.buy(sym, lot + 1)


_ORDER_SHAPES = {
    "limit": {"order_type": OrderType.LIMIT, "limit_price": 2500.0},
    "stop_market": {"order_type": OrderType.STOP_MARKET, "stop_price": 2600.0},
    "stop_limit": {"order_type": OrderType.STOP_LIMIT, "stop_price": 2600.0,
                   "limit_price": 2610.0},
    "bracket_limit": {"order_type": OrderType.BRACKET, "limit_price": 2500.0,
                      "stop_price": 2400.0, "target_price": 2700.0},
    "bracket_market": {"order_type": OrderType.BRACKET,
                       "stop_price": 2400.0, "target_price": 2700.0},
    "amo": {"time_in_force": "AMO"},
}


@pytest.mark.parametrize("shape", sorted(_ORDER_SHAPES))
def test_lot_check_applies_to_every_order_type(broker, shape) -> None:
    _seed_symbol(broker, lot_size=25)
    with pytest.raises(LotSizeViolation, match="multiple"):
        broker.buy("RELIANCE", 30, **_ORDER_SHAPES[shape])
    assert broker.get_orders() == []


class TestMissingLotSize:
    def test_default_mode_accepts_unknown_symbol_with_lot_one(
        self, broker, stub_provider,
    ) -> None:
        assert MicrostructureConfig().missing_lot_size == "use_default"
        stub_provider.set("NOTLISTED", 100.0)
        assert broker.buy("NOTLISTED", 7).filled_qty == 7

    def test_strict_mode_refuses_unknown_symbol(self, tmp_path,
                                                stub_provider) -> None:
        from papertrade_india.domain.exceptions import LotSizeUnknown

        stub_provider.set("NOTLISTED", 100.0)
        broker = _venue_broker(
            tmp_path, "NSE", stub_provider,
            microstructure_config=MicrostructureConfig(missing_lot_size="reject"),
        )
        with pytest.raises(LotSizeUnknown) as exc:
            broker.buy("notlisted", 1)
        assert isinstance(exc.value, LotSizeViolation)
        msg = str(exc.value)
        assert "NOTLISTED" in msg
        assert "unknown" in msg
        assert "sync-symbols" in msg
        assert broker.get_orders() == []

    @pytest.mark.parametrize("shape", sorted(_ORDER_SHAPES))
    def test_strict_mode_refuses_every_order_type(self, tmp_path, stub_provider,
                                                  shape) -> None:
        from papertrade_india.domain.exceptions import LotSizeUnknown

        stub_provider.set("NOTLISTED", 2500.0)
        broker = _venue_broker(
            tmp_path, "NSE", stub_provider,
            microstructure_config=MicrostructureConfig(missing_lot_size="reject"),
        )
        with pytest.raises(LotSizeUnknown):
            broker.buy("NOTLISTED", 1, **_ORDER_SHAPES[shape])

    @pytest.mark.parametrize("venue", ["NSE", "BSE"])
    def test_strict_mode_accepts_symbol_after_sync(self, tmp_path, stub_provider,
                                                   venue) -> None:
        sym, lot = _SYNC_SYMBOL[venue]
        stub_provider.set(sym, 50.0)
        broker = _venue_broker(
            tmp_path, venue, stub_provider,
            microstructure_config=MicrostructureConfig(missing_lot_size="reject"),
        )
        _sync(broker, venue)
        assert broker.buy(sym, lot).filled_qty == lot
        with pytest.raises(LotSizeViolation, match="multiple"):
            broker.buy(sym, 1)

    def test_strict_mode_off_when_lot_enforcement_off(self, tmp_path,
                                                      stub_provider) -> None:
        stub_provider.set("NOTLISTED", 100.0)
        broker = _venue_broker(
            tmp_path, "NSE", stub_provider,
            microstructure_config=MicrostructureConfig(
                enforce_lot_size=False, missing_lot_size="reject",
            ),
        )
        assert broker.buy("NOTLISTED", 3).filled_qty == 3

    def test_unknown_policy_value_refused(self) -> None:
        with pytest.raises(ValueError, match="missing_lot_size"):
            MicrostructureConfig(missing_lot_size="sometimes")

    def test_strict_mode_still_sells_a_holding_of_an_unknown_symbol(
        self, tmp_path, stub_provider,
    ) -> None:
        from papertrade_india.domain.exceptions import LotSizeUnknown

        stub_provider.set("NOTLISTED", 100.0)
        lenient = _venue_broker(tmp_path, "NSE", stub_provider)
        assert lenient.buy("NOTLISTED", 3).filled_qty == 3
        # The same account reopened with the strict policy.
        strict = _venue_broker(
            tmp_path, "NSE", stub_provider,
            microstructure_config=MicrostructureConfig(missing_lot_size="reject"),
        )
        assert strict.sell("NOTLISTED", 1).filled_qty == 1
        assert strict.sell("NOTLISTED", 2).filled_qty == 2
        assert strict.get_position("NOTLISTED") is None
        # With nothing held, the unknown lot refuses a sell as before,
        # and a buy is refused whatever is held.
        with pytest.raises(LotSizeUnknown):
            strict.sell("NOTLISTED", 1)
        with pytest.raises(LotSizeUnknown):
            strict.buy("NOTLISTED", 1)


class TestOddLotExit:
    """A holding that is no longer a lot multiple (the lot grew after a
    symbol sync, or a lot-sized buy filled in part) can always be sold
    in full; only a part of it that is not a lot multiple is refused."""

    def _odd_holding(self, tmp_path, stub_provider, qty: int = 7):
        sym, _ = _SYNC_SYMBOL["NSE"]
        stub_provider.set(sym, 50.0)
        broker = _venue_broker(tmp_path, "NSE", stub_provider)
        assert broker.buy(sym, qty).filled_qty == qty   # lot 1 before the sync
        _sync(broker, "NSE")                            # lot now 2500
        return broker, sym

    def test_whole_odd_holding_sells_after_the_lot_grows(
        self, tmp_path, stub_provider,
    ) -> None:
        broker, sym = self._odd_holding(tmp_path, stub_provider)
        order = broker.sell(sym, 7)
        assert order.status == OrderStatus.FILLED
        assert order.filled_qty == 7
        assert broker.get_position(sym) is None

    def test_part_of_an_odd_holding_is_refused_with_a_hint(
        self, tmp_path, stub_provider,
    ) -> None:
        broker, sym = self._odd_holding(tmp_path, stub_provider)
        with pytest.raises(LotSizeViolation, match="whole holding of 7") as exc:
            broker.sell(sym, 5)
        assert "multiple of lot size 2500" in str(exc.value)
        assert broker.get_position(sym).qty == 7

    def test_lot_multiple_out_of_an_odd_holding_then_the_rest(
        self, tmp_path, stub_provider,
    ) -> None:
        broker, sym = self._odd_holding(tmp_path, stub_provider, qty=2507)
        assert broker.sell(sym, 2500).filled_qty == 2500
        assert broker.sell(sym, 7).filled_qty == 7
        assert broker.get_position(sym) is None

    def test_all_open_intraday_shares_sell_beside_a_delivery_holding(
        self, tmp_path, stub_provider,
    ) -> None:
        from papertrade_india import ProductType

        sym, _ = _SYNC_SYMBOL["NSE"]
        stub_provider.set(sym, 50.0)
        broker = _venue_broker(
            tmp_path, "NSE", stub_provider,
            settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_1),
        )
        broker.buy(sym, 7)                                      # delivery
        broker.buy(sym, 3, product_type=ProductType.INTRADAY)
        _sync(broker, "NSE")                                    # lot 2500

        # 3 is neither the whole holding of 10 nor a lot multiple, but it
        # is everything an intraday sell may take.
        order = broker.sell(sym, 3, product_type=ProductType.INTRADAY)
        assert order.filled_qty == 3
        assert broker.get_position(sym).qty == 7

    def test_part_of_the_intraday_shares_is_refused_with_their_count(
        self, tmp_path, stub_provider,
    ) -> None:
        from papertrade_india import ProductType

        sym, _ = _SYNC_SYMBOL["NSE"]
        stub_provider.set(sym, 50.0)
        broker = _venue_broker(
            tmp_path, "NSE", stub_provider,
            settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_1),
        )
        broker.buy(sym, 7)
        broker.buy(sym, 3, product_type=ProductType.INTRADAY)
        _sync(broker, "NSE")

        with pytest.raises(LotSizeViolation, match="whole holding of 3"):
            broker.sell(sym, 2, product_type=ProductType.INTRADAY)

    def test_buys_keep_the_lot_rule(self, tmp_path, stub_provider) -> None:
        broker, sym = self._odd_holding(tmp_path, stub_provider)
        with pytest.raises(LotSizeViolation, match="multiple of lot size 2500"):
            broker.buy(sym, 7)

    def test_stop_sell_of_the_whole_odd_holding_is_accepted(
        self, tmp_path, stub_provider,
    ) -> None:
        broker, sym = self._odd_holding(tmp_path, stub_provider)
        stop = broker.sell(sym, 7, order_type=OrderType.STOP_MARKET,
                           stop_price=40.0)
        assert stop.status == OrderStatus.PENDING
        with pytest.raises(LotSizeViolation, match="whole holding"):
            broker.sell(sym, 5, order_type=OrderType.STOP_MARKET,
                        stop_price=40.0)
        stub_provider.set(sym, 40.0)
        LimitOrderWatcher(broker, interval_seconds=999).tick()
        assert broker.get_order(stop.id).status == OrderStatus.FILLED
        assert broker.get_position(sym) is None

    def test_bracket_exit_leg_closes_an_odd_holding(
        self, broker, stub_provider,
    ) -> None:
        from papertrade_india import ProductType

        stub_provider.set("RELIANCE", 2500.0)
        parent = broker.buy("RELIANCE", 7, order_type=OrderType.BRACKET,
                            stop_price=2400.0, target_price=2600.0,
                            product_type=ProductType.INTRADAY)
        assert parent.status == OrderStatus.FILLED
        _seed_symbol(broker, lot_size=25)
        # Exit legs are written with the bracket, never lot-checked again.
        stub_provider.set("RELIANCE", 2600.0)
        LimitOrderWatcher(broker, interval_seconds=999).tick()
        assert broker.get_position("RELIANCE") is None

    def test_square_off_closes_an_odd_intraday_holding(
        self, broker, stub_provider,
    ) -> None:
        from papertrade_india import ProductType

        stub_provider.set("RELIANCE", 2500.0)
        broker.buy("RELIANCE", 7, product_type=ProductType.INTRADAY)
        _seed_symbol(broker, lot_size=25)
        assert broker.square_off_intraday() == 1
        assert broker.get_position("RELIANCE") is None
