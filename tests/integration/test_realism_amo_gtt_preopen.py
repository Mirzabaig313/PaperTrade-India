"""Integration tests: AMO, GTT, pre-open auction, margin/pledge guard."""

from __future__ import annotations

from datetime import datetime

import pytest

from papertrade_india import (
    AMOWindowClosedError,
    IndiaPaperBroker,
    LimitOrderWatcher,
    MarginNotSupported,
    OrderStatus,
    OrderType,
    ProductType,
    SettlementConfig,
    SettlementMode,
)
from papertrade_india.infrastructure.clock import ReplayClock
from papertrade_india.infrastructure.market_hours import IST
from papertrade_india.providers import MarketDataProvider


def _broker_with_clock(tmp_path, price_feed, clock):
    """Broker with market-hours enforcement so AMO/pre-open windows
    actually have meaning. T+0 to keep the test surface narrow."""
    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "amo.db",
        price_feed=price_feed,
        enforce_market_hours=True,
        clock=clock,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
    )


# ── Margin / Pledge guard ────────────────────────────────────────────


class TestMarginGuard:
    def test_margin_product_rejected(self, broker) -> None:
        with pytest.raises(MarginNotSupported, match="margin"):
            broker.buy("RELIANCE", 1, product_type=ProductType.MARGIN)

    def test_pledge_product_rejected(self, broker) -> None:
        with pytest.raises(MarginNotSupported, match="pledge"):
            broker.buy("RELIANCE", 1, product_type=ProductType.PLEDGE)

    def test_delivery_and_intraday_still_work(self, broker) -> None:
        broker.buy("RELIANCE", 1, product_type=ProductType.DELIVERY)
        broker.buy("RELIANCE", 1, product_type=ProductType.INTRADAY)


# ── AMO ──────────────────────────────────────────────────────────────


class TestAMO:
    def test_amo_inside_regular_session_rejected(self, tmp_path, price_feed) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 11, 0, tzinfo=IST))
        broker = _broker_with_clock(tmp_path, price_feed, clock)
        with pytest.raises(AMOWindowClosedError):
            broker.buy("RELIANCE", 1, time_in_force="AMO")

    def test_amo_market_queues_overnight(self, tmp_path, price_feed) -> None:
        # Submit at 18:00 IST (outside session, AMO window).
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        broker = _broker_with_clock(tmp_path, price_feed, clock)
        order = broker.buy("RELIANCE", 1, time_in_force="AMO")
        assert order.status == OrderStatus.PENDING
        assert order.time_in_force == "AMO"
        assert order.order_type == OrderType.MARKET

    def test_amo_fires_at_open_via_watcher(self, tmp_path, price_feed) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        broker = _broker_with_clock(tmp_path, price_feed, clock)
        broker.buy("RELIANCE", 1, time_in_force="AMO")

        # Advance to next REGULAR session: Mon 2026-05-25 09:30 IST.
        clock.set(datetime(2026, 5, 25, 9, 30, tzinfo=IST))
        watcher = LimitOrderWatcher(broker, interval_seconds=999)
        watcher.tick()

        # AMO should have fired.
        orders = broker.get_orders(limit=10)
        assert any(
            o.status == OrderStatus.FILLED and o.time_in_force == "AMO"
            for o in orders
        )

    def test_fire_amo_orders_directly(self, tmp_path, price_feed) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        broker = _broker_with_clock(tmp_path, price_feed, clock)
        broker.buy("RELIANCE", 1, time_in_force="AMO")
        broker.buy("INFY", 2, time_in_force="AMO")
        # Without changing the clock, fire all AMO orders.
        n = broker.fire_amo_orders()
        assert n == 2
        # Re-firing fires zero (no PENDING AMOs left).
        assert broker.fire_amo_orders() == 0


class TestAMOExpiry:
    """An AMO belongs to the first regular session after it was placed."""

    def test_amo_unfilled_through_its_session_expires_at_close(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        amo = broker.buy("RELIANCE", 1, time_in_force="AMO")
        w = LimitOrderWatcher(broker, interval_seconds=999,
                              fire_amo_at_open=False)

        clock.set(datetime(2026, 5, 25, 15, 30, tzinfo=IST))
        w.tick()  # its session (Monday) is still open
        assert broker.get_order(amo.id).status == OrderStatus.PENDING

        clock.set(datetime(2026, 5, 25, 15, 31, tzinfo=IST))
        w.tick()
        expired = broker.get_order(amo.id)
        assert expired.status == OrderStatus.EXPIRED
        assert expired.expired_at is not None
        events = broker.get_events(event_types=("order_expired",))
        assert [e.order_id for e in events] == [amo.id]

        # Never fires in a later session.
        clock.set(datetime(2026, 5, 26, 9, 30, tzinfo=IST))
        assert broker.fire_amo_orders() == 0
        assert broker.get_position("RELIANCE") is None

    def test_amo_placed_before_the_open_belongs_to_that_days_session(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 25, 9, 10, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        amo = broker.buy("RELIANCE", 1, time_in_force="AMO")
        clock.set(datetime(2026, 5, 25, 15, 45, tzinfo=IST))
        assert broker.expire_stale_day_orders() == 1
        assert broker.get_order(amo.id).status == OrderStatus.EXPIRED

    def test_amo_placed_after_the_close_survives_that_evening(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 25, 15, 45, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        amo = broker.buy("RELIANCE", 1, time_in_force="AMO")
        clock.set(datetime(2026, 5, 25, 23, 0, tzinfo=IST))
        assert broker.expire_stale_day_orders() == 0
        clock.set(datetime(2026, 5, 26, 15, 31, tzinfo=IST))
        assert broker.expire_stale_day_orders() == 1
        assert broker.get_order(amo.id).status == OrderStatus.EXPIRED

    def test_expired_amo_bracket_parent_cancels_its_children(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        parent = broker.buy("RELIANCE", 5, order_type=OrderType.BRACKET,
                            time_in_force="AMO", stop_price=2400.0,
                            target_price=2600.0)
        clock.set(datetime(2026, 5, 25, 15, 31, tzinfo=IST))
        assert broker.expire_stale_day_orders() == 1
        assert broker.get_order(parent.id).status == OrderStatus.EXPIRED
        kids = [o for o in broker.get_orders(limit=10)
                if o.parent_order_id == parent.id]
        assert len(kids) == 2
        assert all(k.status == OrderStatus.CANCELLED for k in kids)
        assert all(k.rejection_reason == "parent expired" for k in kids)

    def test_exit_legs_of_a_filled_amo_bracket_do_not_expire(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        parent = broker.buy("RELIANCE", 5, order_type=OrderType.BRACKET,
                            time_in_force="AMO", stop_price=2400.0,
                            target_price=2600.0)
        clock.set(datetime(2026, 5, 25, 9, 30, tzinfo=IST))
        assert broker.fire_amo_orders() == 1
        clock.set(datetime(2026, 5, 26, 15, 31, tzinfo=IST))
        assert broker.expire_stale_day_orders() == 0
        kids = [o for o in broker.get_orders(limit=10)
                if o.parent_order_id == parent.id]
        assert all(k.status == OrderStatus.PENDING for k in kids)

    def test_amo_left_alone_without_market_hours(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        broker = IndiaPaperBroker(
            initial_capital=1_000_000, db_path=tmp_path / "nohours.db",
            price_feed=price_feed, enforce_market_hours=False, clock=clock,
            settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        )
        amo = broker.buy("RELIANCE", 1, time_in_force="AMO")
        clock.set(datetime(2026, 5, 27, 18, 0, tzinfo=IST))
        assert broker.expire_stale_day_orders() == 0
        assert broker.get_order(amo.id).status == OrderStatus.PENDING


# ── GTT ──────────────────────────────────────────────────────────────


class TestGTT:
    def test_gtt_survives_day_expiry(self, broker) -> None:
        # Place a regular DAY limit and a GTT limit. expire_stale_day_orders
        # should only kill the DAY one.
        day_order = broker.buy(
            "RELIANCE", 1,
            order_type=OrderType.LIMIT, limit_price=2000.00,
            time_in_force="DAY",
        )
        gtt_order = broker.buy(
            "INFY", 1,
            order_type=OrderType.LIMIT, limit_price=1700.00,
            time_in_force="GTT",
        )
        n = broker.expire_stale_day_orders()
        assert n == 1
        assert broker.get_order(day_order.id).status == OrderStatus.EXPIRED
        assert broker.get_order(gtt_order.id).status == OrderStatus.PENDING

    def test_gtc_alias_also_survives(self, broker) -> None:
        # GTC is accepted as an alias for GTT in the legacy test.
        gtc_order = broker.buy(
            "INFY", 1,
            order_type=OrderType.LIMIT, limit_price=1700.00,
            time_in_force="GTC",
        )
        broker.expire_stale_day_orders()
        assert broker.get_order(gtc_order.id).status == OrderStatus.PENDING


# ── DAY expiry follows the session each order belongs to ─────────────


def _session_broker(tmp_path, price_feed, clock, *, cap: int | None = None):
    """Market-hours broker for the session sweep: T+0, exact prices, and
    partial fills of ``cap`` shares per tick when ``cap`` is set."""
    from papertrade_india import (
        LatencyConfig,
        OrderBookConfig,
        PartialFillConfig,
        RejectionConfig,
        SlippageConfig,
    )

    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "session.db",
        price_feed=price_feed,
        enforce_market_hours=True,
        enforce_fresh_prices=False,
        clock=clock,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        order_book_config=OrderBookConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
        partial_fill_config=(
            PartialFillConfig(enabled=True, max_per_tick=cap)
            if cap is not None else PartialFillConfig(enabled=False)
        ),
    )


class TestSessionDayExpiry:
    def test_evening_day_limit_survives_pre_market_tick_and_trades(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        """A DAY limit queued after Friday's close belongs to Monday's
        session: a tick at 08:55 Monday must not expire it."""
        clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        stub_provider.set("RELIANCE", 2500.0)
        order = broker.buy("RELIANCE", 2, order_type=OrderType.LIMIT,
                           limit_price=2400.0)
        w = LimitOrderWatcher(broker, interval_seconds=999)

        clock.set(datetime(2026, 5, 25, 8, 55, tzinfo=IST))
        w.tick()
        assert broker.get_order(order.id).status == OrderStatus.PENDING

        clock.set(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        stub_provider.set("RELIANCE", 2390.0)
        w.tick()
        assert broker.get_order(order.id).status == OrderStatus.FILLED

    def test_day_limit_expires_after_its_own_session_closes(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        stub_provider.set("RELIANCE", 2500.0)
        order = broker.buy("RELIANCE", 2, order_type=OrderType.LIMIT,
                           limit_price=2400.0)
        w = LimitOrderWatcher(broker, interval_seconds=999)

        clock.set(datetime(2026, 5, 25, 15, 30, tzinfo=IST))
        w.tick()  # still inside the session
        assert broker.get_order(order.id).status == OrderStatus.PENDING

        clock.set(datetime(2026, 5, 25, 15, 31, tzinfo=IST))
        w.tick()
        expired = broker.get_order(order.id)
        assert expired.status == OrderStatus.EXPIRED
        assert expired.expired_at is not None

    def test_restarted_watcher_expires_yesterdays_order_before_filling(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        """No tick ran after Monday's close. A watcher started fresh on
        Tuesday morning must expire Monday's DAY order, not fill it."""
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        stub_provider.set("RELIANCE", 2500.0)
        order = broker.buy("RELIANCE", 2, order_type=OrderType.LIMIT,
                           limit_price=2400.0)

        clock.set(datetime(2026, 5, 26, 9, 20, tzinfo=IST))
        stub_provider.set("RELIANCE", 2390.0)  # would cross the limit
        LimitOrderWatcher(broker, interval_seconds=999).tick()

        assert broker.get_order(order.id).status == OrderStatus.EXPIRED
        assert broker.get_position("RELIANCE") is None

    def test_partial_day_remainder_does_not_survive_the_close(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock, cap=3)
        stub_provider.set("RELIANCE", 2500.0)
        order = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                           limit_price=2500.0)
        w = LimitOrderWatcher(broker, interval_seconds=999)
        w.tick()
        partial = broker.get_order(order.id)
        assert partial.status == OrderStatus.PARTIALLY_FILLED
        cash_after_fill = broker.get_account().cash

        clock.set(datetime(2026, 5, 25, 15, 45, tzinfo=IST))
        w.tick()
        closed = broker.get_order(order.id)
        assert closed.status == OrderStatus.CANCELLED
        assert closed.cancelled_at is not None
        assert closed.filled_qty == 3
        assert closed.fees_paid == partial.fees_paid
        assert closed.filled_avg_price == partial.filled_avg_price
        assert broker.get_position("RELIANCE").qty == 3
        assert broker.get_account().cash == pytest.approx(cash_after_fill)
        events = broker.get_events(event_types=("order_expired",))
        assert [e.order_id for e in events] == [order.id]

        # The next session must not fill the old remainder.
        clock.set(datetime(2026, 5, 26, 10, 0, tzinfo=IST))
        w.tick()
        assert broker.get_order(order.id).filled_qty == 3
        assert broker.get_position("RELIANCE").qty == 3
        assert broker.verify_cash_invariant()

    def test_partial_bracket_parent_expiry_cancels_its_children(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock, cap=3)
        stub_provider.set("RELIANCE", 2500.0)
        parent = broker.buy("RELIANCE", 10, order_type=OrderType.BRACKET,
                            limit_price=2500.0, stop_price=2400.0,
                            target_price=2600.0)
        w = LimitOrderWatcher(broker, interval_seconds=999)
        w.tick()
        assert broker.get_order(parent.id).status == OrderStatus.PARTIALLY_FILLED

        clock.set(datetime(2026, 5, 25, 15, 45, tzinfo=IST))
        w.tick()
        assert broker.get_order(parent.id).status == OrderStatus.CANCELLED
        kids = [o for o in broker.get_orders(limit=10)
                if o.parent_order_id == parent.id]
        assert len(kids) == 2
        assert all(k.status == OrderStatus.CANCELLED for k in kids)
        assert broker.get_position("RELIANCE").qty == 3

    def test_gtt_order_is_not_expired_by_the_session_sweep(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 25, 10, 0, tzinfo=IST))
        broker = _session_broker(tmp_path, price_feed, clock)
        stub_provider.set("RELIANCE", 2500.0)
        gtt = broker.buy("RELIANCE", 1, order_type=OrderType.LIMIT,
                         limit_price=2400.0, time_in_force="GTT")
        clock.set(datetime(2026, 5, 26, 9, 20, tzinfo=IST))
        LimitOrderWatcher(broker, interval_seconds=999).tick()
        assert broker.get_order(gtt.id).status == OrderStatus.PENDING


# ── Pre-open auction ─────────────────────────────────────────────────


class TestPreOpenAuction:
    def test_auction_fills_overlapping_limits(self, tmp_path, price_feed,
                                               stub_provider) -> None:
        # Run setup during REGULAR (so we can establish a position with
        # a market order), then jump to PRE_OPEN to test the auction
        # over PENDING limit orders.
        clock = ReplayClock(datetime(2026, 5, 22, 11, 0, tzinfo=IST))
        broker = _broker_with_clock(tmp_path, price_feed, clock)
        stub_provider.set("RELIANCE", 2500.0)

        # Build a position to sell from later.
        broker.buy("RELIANCE", 10)

        # Jump to PRE_OPEN of the next trading day. Place crossing
        # buy and sell limits.
        clock.set(datetime(2026, 5, 25, 9, 5, tzinfo=IST))
        broker.buy(
            "RELIANCE", 5,
            order_type=OrderType.LIMIT, limit_price=2502.00,
            time_in_force="DAY",
        )
        broker.sell(
            "RELIANCE", 5,
            order_type=OrderType.LIMIT, limit_price=2498.00,
            time_in_force="DAY",
        )

        match = broker.run_pre_open_auction()
        assert match.equilibrium_price is not None
        assert match.matched_volume > 0

    def test_matched_volume_counts_one_leg_not_both(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        """Five shares crossed against five report a volume of five,
        while both the buy fill and the sell fill stay visible."""
        clock = ReplayClock(datetime(2026, 5, 22, 11, 0, tzinfo=IST))
        broker = _broker_with_clock(tmp_path, price_feed, clock)
        stub_provider.set("RELIANCE", 2500.0)
        broker.buy("RELIANCE", 10)

        clock.set(datetime(2026, 5, 25, 9, 5, tzinfo=IST))
        buy = broker.buy(
            "RELIANCE", 5,
            order_type=OrderType.LIMIT, limit_price=2502.00,
            time_in_force="DAY",
        )
        sell = broker.sell(
            "RELIANCE", 5,
            order_type=OrderType.LIMIT, limit_price=2498.00,
            time_in_force="DAY",
        )

        match = broker.run_pre_open_auction()

        assert match.matched_volume == 5
        fills_by_id = {oid: qty for oid, qty, _ in match.fills}
        assert fills_by_id == {buy.id: 5, sell.id: 5}

    def test_one_sided_book_does_not_split_the_matched_legs(
        self, tmp_path,
    ) -> None:
        """The auction crosses resting orders with each other, not with
        the displayed book. A book showing bids and no asks during the
        auction must not refuse the buy leg while its sell leg fills."""
        clock = ReplayClock(datetime(2026, 5, 22, 11, 0, tzinfo=IST))
        provider = _LadderProvider()
        broker = _ladder_broker(tmp_path, provider, clock)
        broker.buy("X", 10)

        clock.set(datetime(2026, 5, 25, 9, 5, tzinfo=IST))
        buy = broker.buy("X", 5, order_type=OrderType.LIMIT,
                         limit_price=101.0, time_in_force="DAY")
        sell = broker.sell("X", 5, order_type=OrderType.LIMIT,
                           limit_price=99.0, time_in_force="DAY")
        # Only buyers show in the depth ladder; the ask side is padding.
        provider.bids = ((100.0, 500), (99.95, 300))
        provider.asks = ((100.05, 0),)

        match = broker.run_pre_open_auction()

        assert {oid for oid, _, _ in match.fills} == {buy.id, sell.id}
        assert broker.get_order(buy.id).status == OrderStatus.FILLED
        assert broker.get_order(sell.id).status == OrderStatus.FILLED
        assert broker.get_position("X").qty == 10
        assert broker.verify_cash_invariant()

    def test_auction_price_outside_the_band_leaves_both_legs_pending(
        self, tmp_path,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 11, 0, tzinfo=IST))
        provider = _LadderProvider()
        broker = _ladder_broker(tmp_path, provider, clock)
        broker.buy("X", 10)

        clock.set(datetime(2026, 5, 25, 9, 5, tzinfo=IST))
        # Limits are checked against the band at submission, so move the
        # previous close after placing them: the matched price 125 is
        # then above the 120 upper band.
        buy = broker.buy("X", 5, order_type=OrderType.LIMIT,
                         limit_price=125.0, time_in_force="DAY")
        sell = broker.sell("X", 5, order_type=OrderType.LIMIT,
                           limit_price=125.0, time_in_force="DAY")
        provider.prev_close = 100.0

        match = broker.run_pre_open_auction()

        assert match.fills == []
        assert broker.get_order(buy.id).status == OrderStatus.PENDING
        assert broker.get_order(sell.id).status == OrderStatus.PENDING

    def test_leg_rejected_for_funds_leaves_its_counter_leg_unfilled(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        """The buy leg cannot be paid for. It is rejected as at any fill;
        the sell it crossed with must not fill alone, and nothing counts
        as matched."""
        broker = _auction_broker(tmp_path, price_feed, capital=30_000.0)
        broker.buy("RELIANCE", 10)  # leaves about ₹4,970
        cash_before = broker.get_account().cash
        buy = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                         limit_price=2600.0)
        sell = broker.sell("RELIANCE", 10, order_type=OrderType.LIMIT,
                           limit_price=2400.0)

        match = broker.run_pre_open_auction()

        assert match.matched_volume == 0
        assert match.fills == []
        rejected = broker.get_order(buy.id)
        assert rejected.status == OrderStatus.REJECTED
        assert "InsufficientFundsError" in (rejected.rejection_reason or "")
        kept = broker.get_order(sell.id)
        assert kept.status == OrderStatus.PENDING
        assert kept.filled_qty == 0
        assert broker.get_position("RELIANCE").qty == 10
        assert broker.get_account().cash == pytest.approx(cash_before)
        assert broker.verify_cash_invariant()

    def test_legs_are_validated_together_not_one_at_a_time(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        """Two buys that are each affordable alone but not together: the
        second one is rejected, and neither the first buy nor the sell
        fills on its own."""
        broker = _auction_broker(tmp_path, price_feed, capital=100_000.0)
        broker.buy("RELIANCE", 20)  # leaves just under ₹50,000
        buy1 = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                          limit_price=2500.0)
        buy2 = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                          limit_price=2500.0)
        sell = broker.sell("RELIANCE", 20, order_type=OrderType.LIMIT,
                           limit_price=2400.0)

        match = broker.run_pre_open_auction()

        assert match.matched_volume == 0
        assert match.fills == []
        assert broker.get_order(buy2.id).status == OrderStatus.REJECTED
        assert broker.get_order(buy1.id).status == OrderStatus.PENDING
        assert broker.get_order(sell.id).status == OrderStatus.PENDING
        assert broker.get_position("RELIANCE").qty == 20
        assert broker.verify_cash_invariant()

    def test_both_legs_execute_at_the_matched_price_without_slippage(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        """With slippage on limit orders configured, an auction fill is
        still a cross at one price: buyer and seller both trade there."""
        from papertrade_india import SlippageConfig

        broker = _auction_broker(
            tmp_path, price_feed, capital=1_000_000.0,
            slippage=SlippageConfig(bps=10.0, apply_to_limits=True),
        )
        broker.buy("RELIANCE", 10)
        buy = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                         limit_price=2600.0)
        sell = broker.sell("RELIANCE", 10, order_type=OrderType.LIMIT,
                           limit_price=2400.0)

        match = broker.run_pre_open_auction()

        assert match.matched_volume == 10
        assert {oid: px for oid, _, px in match.fills} == {
            buy.id: match.equilibrium_price, sell.id: match.equilibrium_price,
        }
        for oid in (buy.id, sell.id):
            filled = broker.get_order(oid)
            assert filled.status == OrderStatus.FILLED
            assert filled.filled_avg_price == pytest.approx(
                match.equilibrium_price,
            )
        assert broker.verify_cash_invariant()


    def test_cutoff_refusing_one_leg_leaves_the_whole_match_pending(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        """An INTRADAY buy may not open exposure after the square-off
        cutoff. When that refuses one leg, its counter-leg must not fill
        alone: both stay pending and nothing is rejected."""
        clock = ReplayClock(datetime(2026, 5, 22, 11, 0, tzinfo=IST))
        broker = _broker_with_clock(tmp_path, price_feed, clock)
        stub_provider.set("RELIANCE", 2500.0)
        broker.buy("RELIANCE", 10)

        clock.set(datetime(2026, 5, 25, 9, 5, tzinfo=IST))
        buy = broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                         limit_price=2502.0, time_in_force="DAY",
                         product_type=ProductType.INTRADAY)
        sell = broker.sell("RELIANCE", 5, order_type=OrderType.LIMIT,
                           limit_price=2498.0, time_in_force="DAY")
        clock.set(datetime(2026, 5, 25, 15, 20, tzinfo=IST))

        match = broker.run_pre_open_auction()

        assert match.fills == []
        assert match.matched_volume == 0
        assert broker.get_order(buy.id).status == OrderStatus.PENDING
        assert broker.get_order(sell.id).status == OrderStatus.PENDING
        assert broker.get_position("RELIANCE").qty == 10

    def test_leg_filled_in_part_since_the_match_rolls_the_match_back(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        """A leg that no longer has the quantity it was matched with is
        not filled short while its counter-leg fills in full: nothing is
        applied and nothing is rejected."""
        from papertrade_india.orders import limit as _limit
        from papertrade_india.orders import preopen as _preopen

        broker = _auction_broker(tmp_path, price_feed, capital=1_000_000.0)
        broker.buy("RELIANCE", 10)
        buy = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                         limit_price=2500.0)
        sell = broker.sell("RELIANCE", 10, order_type=OrderType.LIMIT,
                           limit_price=2500.0)
        _limit.fill(broker._ctx, buy, 2500.0, fill_qty=3)

        applied = _preopen._apply_match(
            broker._ctx, [(buy.id, 10.0, 2500.0), (sell.id, 10.0, 2500.0)],
        )

        assert applied == []
        partly = broker.get_order(buy.id)
        assert partly.status == OrderStatus.PARTIALLY_FILLED
        assert partly.filled_qty == 3
        untouched = broker.get_order(sell.id)
        assert untouched.status == OrderStatus.PENDING
        assert untouched.filled_qty == 0
        assert broker.get_position("RELIANCE").qty == 13
        assert broker.verify_cash_invariant()


def _auction_broker(tmp_path, price_feed, *, capital, slippage=None):
    """T+0 broker without session rules and with exact prices, for
    driving the auction by hand."""
    from papertrade_india import (
        LatencyConfig,
        OrderBookConfig,
        PartialFillConfig,
        RejectionConfig,
        SlippageConfig,
    )

    return IndiaPaperBroker(
        initial_capital=capital,
        db_path=tmp_path / "auction.db",
        account_id="auction",
        price_feed=price_feed,
        enforce_market_hours=False,
        enforce_fresh_prices=False,
        mark_to_bid=False,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        order_book_config=OrderBookConfig(enabled=False),
        partial_fill_config=PartialFillConfig(enabled=False),
        slippage_config=slippage or SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
    )


class _LadderProvider(MarketDataProvider):
    """Mutable rich-quote provider with an optional depth ladder."""

    def __init__(self) -> None:
        self.last = 100.0
        self.bid: float | None = 99.95
        self.ask: float | None = 100.05
        self.prev_close: float | None = None
        self.bids: tuple[tuple[float, int], ...] | None = None
        self.asks: tuple[tuple[float, int], ...] | None = None

    @property
    def info(self):
        from papertrade_india.providers import ProviderCapability, ProviderInfo

        return ProviderInfo(
            name="ladderstub", description="test ladder",
            capabilities=(ProviderCapability.LAST_PRICE
                          | ProviderCapability.QUOTE
                          | ProviderCapability.REAL_TIME),
        )

    def get_quote(self, symbol: str):
        from papertrade_india.providers import MarketQuote

        return MarketQuote(
            last=self.last, timestamp=datetime.now(), bid=self.bid,
            ask=self.ask, prev_close=self.prev_close, volume=1_000_000,
            source="ladderstub", is_real_time=True,
            bids=self.bids, asks=self.asks,
        )


def _ladder_broker(tmp_path, provider, clock) -> IndiaPaperBroker:
    """Market-hours T+0 broker with exact prices over ``provider``."""
    from papertrade_india import (
        LatencyConfig,
        PriceFeed,
        RejectionConfig,
        SlippageConfig,
    )

    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "ladder.db",
        price_feed=PriceFeed(providers=[provider], short_cache_ttl_seconds=0),
        enforce_market_hours=True,
        enforce_fresh_prices=False,
        clock=clock,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
    )


# ── Watcher fires pre-open auction at REGULAR open ───────────────────


class TestWatcherPreOpen:
    def test_watcher_runs_auction_on_first_regular_tick(
        self, tmp_path, price_feed, stub_provider,
    ) -> None:
        clock = ReplayClock(datetime(2026, 5, 22, 9, 5, tzinfo=IST))
        broker = _broker_with_clock(tmp_path, price_feed, clock)
        stub_provider.set("RELIANCE", 2500.0)

        # Place a limit during PRE_OPEN that would cross at REGULAR open.
        broker.buy(
            "RELIANCE", 1,
            order_type=OrderType.LIMIT, limit_price=2510.00,
        )

        # Advance to REGULAR open and tick.
        clock.set(datetime(2026, 5, 22, 9, 16, tzinfo=IST))
        w = LimitOrderWatcher(broker, interval_seconds=999)
        # First tick runs the auction (no opposing side, nothing to fill).
        # Then the standard limit-fill loop runs (price 2500 ≤ 2510 → fill).
        w.tick()
        assert broker.get_order(
            broker.get_orders(limit=10)[0].id,
        ).status == OrderStatus.FILLED


# ── Adjusted close on YFinance ───────────────────────────────────────


class TestAdjustedClose:
    def test_quote_carries_adjusted_close_when_auto_adjust_true(
        self,
    ) -> None:
        from papertrade_india import YFinanceProvider

        # We can't hit yfinance from tests, but we can confirm the
        # ``auto_adjust`` flag is plumbed into the provider info.
        p = YFinanceProvider(auto_adjust=True)
        assert p.auto_adjust is True

        p2 = YFinanceProvider(auto_adjust=False)
        assert p2.auto_adjust is False
