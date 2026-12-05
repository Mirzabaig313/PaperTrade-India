"""Unit tests for tick / lot / band rules and the order-book simulator."""

from __future__ import annotations

import pytest

from papertrade_india import (
    LotSizeViolation,
    OrderBookConfig,
    OrderBookSimulator,
    PriceBandViolation,
    TickSizeViolation,
    round_to_tick,
)
from papertrade_india.domain.models import OrderSide
from papertrade_india.domain.rules.tick_lot_band import (
    is_aligned_to_tick,
    validate_band,
    validate_lot,
    validate_tick,
)

# ── Tick alignment ──────────────────────────────────────────────────


class TestTickRounding:
    def test_round_to_nearest_tick(self) -> None:
        assert round_to_tick(2940.327, 0.05) == 2940.35
        assert round_to_tick(2940.32, 0.05) == 2940.30
        assert round_to_tick(2940.50, 0.05) == 2940.50

    def test_round_to_tick_handles_decimal_drift(self) -> None:
        # Classic IEEE float trap: 0.1 + 0.2 ≠ 0.3
        assert round_to_tick(0.1 + 0.2, 0.05) == 0.30

    def test_round_to_tick_zero_inputs(self) -> None:
        assert round_to_tick(0.0, 0.05) == 0.0
        assert round_to_tick(100.0, 0.0) == 0.0

    def test_is_aligned_with_drift_tolerance(self) -> None:
        assert is_aligned_to_tick(2940.05, 0.05)
        assert is_aligned_to_tick(2940.0, 0.05)
        assert not is_aligned_to_tick(2940.07, 0.05)


class TestValidateTick:
    def test_aligned_price_passes(self) -> None:
        validate_tick(2940.05, 0.05, "limit_price")

    def test_misaligned_raises(self) -> None:
        with pytest.raises(TickSizeViolation, match="2940.07"):
            validate_tick(2940.07, 0.05, "limit_price")

    def test_none_price_passes(self) -> None:
        validate_tick(None, 0.05, "limit_price")

    def test_zero_tick_disables(self) -> None:
        validate_tick(2940.327, 0.0, "limit_price")  # no raise


# ── Lot size ─────────────────────────────────────────────────────────


class TestValidateLot:
    def test_lot_one_always_passes(self) -> None:
        validate_lot(7, 1)
        validate_lot(123, 1)

    def test_multiple_passes(self) -> None:
        validate_lot(50, 25)
        validate_lot(75, 25)

    def test_non_multiple_raises(self) -> None:
        with pytest.raises(LotSizeViolation, match="multiple"):
            validate_lot(60, 25)

    def test_fractional_qty_raises(self) -> None:
        with pytest.raises(LotSizeViolation, match="fractional"):
            validate_lot(0.5, 25)


# ── Price band ───────────────────────────────────────────────────────


class TestValidateBand:
    def test_inside_band_passes(self) -> None:
        validate_band(price=105.0, prev_close=100.0, band_pct=0.10)
        validate_band(price=95.0, prev_close=100.0, band_pct=0.10)

    def test_above_band_raises(self) -> None:
        with pytest.raises(PriceBandViolation, match="outside"):
            validate_band(price=111.0, prev_close=100.0, band_pct=0.10)

    def test_below_band_raises(self) -> None:
        with pytest.raises(PriceBandViolation):
            validate_band(price=89.0, prev_close=100.0, band_pct=0.10)

    def test_no_prev_close_skips(self) -> None:
        validate_band(price=99999, prev_close=None, band_pct=0.10)

    def test_zero_band_disables(self) -> None:
        validate_band(price=99999, prev_close=100.0, band_pct=0.0)


# ── Synthetic order book ─────────────────────────────────────────────


class TestOrderBookSynthesis:
    def test_book_levels_descend_on_bid_ascend_on_ask(self) -> None:
        sim = OrderBookSimulator(OrderBookConfig(enabled=True, levels=5))
        book = sim.synthesize(
            symbol="X", last=100.0, bid=99.95, ask=100.05,
            adv=1_000_000, tick_size=0.05,
        )
        assert len(book.bids) == 5
        assert len(book.asks) == 5
        for i in range(4):
            assert book.bids[i].price > book.bids[i + 1].price
            assert book.asks[i].price < book.asks[i + 1].price

    def test_book_size_decays_geometrically(self) -> None:
        sim = OrderBookSimulator(OrderBookConfig(
            enabled=True, levels=3, depth_pct_of_adv=0.01, shape_decay=0.5,
        ))
        book = sim.synthesize(
            symbol="X", last=100.0, bid=99.95, ask=100.05,
            adv=10_000, tick_size=0.05,
        )
        # depth_pct=1% of 10k = 100 at touch; halves each level.
        assert book.asks[0].size == 100
        assert book.asks[1].size == 50
        assert book.asks[2].size == 25

    def test_book_falls_back_when_bid_ask_missing(self) -> None:
        sim = OrderBookSimulator(OrderBookConfig(enabled=True))
        book = sim.synthesize(
            symbol="X", last=100.0, bid=None, ask=None,
            adv=10_000, tick_size=0.05,
        )
        # Should still produce a valid two-sided book.
        assert book.best_bid is not None
        assert book.best_ask is not None
        assert book.best_ask > book.best_bid


class TestWalkBook:
    def _book(self) -> OrderBookSimulator:
        sim = OrderBookSimulator(OrderBookConfig(
            enabled=True, levels=5, depth_pct_of_adv=0.01, shape_decay=0.5,
        ))
        return sim

    def test_small_buy_clears_at_touch(self) -> None:
        sim = self._book()
        book = sim.synthesize(
            symbol="X", last=100.0, bid=99.95, ask=100.05,
            adv=10_000, tick_size=0.05,  # top size = 100
        )
        fill = sim.walk_book(book, OrderSide.BUY, qty=50)
        assert fill.fully_filled
        assert fill.filled_qty == 50
        assert fill.avg_price == 100.05
        assert fill.impact_bps == pytest.approx(5.0, abs=0.5)

    def test_large_buy_walks_multiple_levels(self) -> None:
        sim = self._book()
        book = sim.synthesize(
            symbol="X", last=100.0, bid=99.95, ask=100.05,
            adv=10_000, tick_size=0.05,
        )
        # Levels: 100 @ 100.05, 50 @ 100.10, 25 @ 100.15, 12 @ 100.20, 6 @ 100.25
        fill = sim.walk_book(book, OrderSide.BUY, qty=160)
        # Should consume top three levels fully then partially the 4th.
        assert fill.filled_qty == 160
        assert fill.avg_price > 100.05  # paid up
        assert fill.avg_price < 100.20

    def test_walk_runs_dry(self) -> None:
        sim = self._book()
        book = sim.synthesize(
            symbol="X", last=100.0, bid=99.95, ask=100.05,
            adv=1_000, tick_size=0.05,
        )
        # Tiny ADV ⇒ tiny book. Order much bigger than total depth.
        fill = sim.walk_book(book, OrderSide.BUY, qty=10_000)
        assert not fill.fully_filled
        assert fill.filled_qty < 10_000


class TestQueuePosition:
    def test_join_queue_returns_seed_size(self) -> None:
        sim = OrderBookSimulator(OrderBookConfig(
            enabled=True, levels=3, depth_pct_of_adv=0.01,
        ))
        book = sim.synthesize(
            symbol="X", last=100.0, bid=99.95, ask=100.05,
            adv=10_000, tick_size=0.05,
        )
        ahead = sim.join_queue("X", OrderSide.BUY, 99.95, book)
        assert ahead == 100  # top-of-book size

    def test_subsequent_joins_stack(self) -> None:
        sim = OrderBookSimulator(OrderBookConfig(
            enabled=True, levels=3, depth_pct_of_adv=0.01,
        ))
        book = sim.synthesize(
            symbol="X", last=100.0, bid=99.95, ask=100.05,
            adv=10_000, tick_size=0.05,
        )
        sim.join_queue("X", OrderSide.BUY, 99.95, book)
        ahead2 = sim.join_queue("X", OrderSide.BUY, 99.95, book)
        # Second order joins behind the first.
        assert ahead2 > 100

    def test_observe_trade_drains_queue(self) -> None:
        sim = OrderBookSimulator(OrderBookConfig(
            enabled=True, levels=3, depth_pct_of_adv=0.01,
        ))
        book = sim.synthesize(
            symbol="X", last=100.0, bid=99.95, ask=100.05,
            adv=10_000, tick_size=0.05,
        )
        sim.join_queue("X", OrderSide.BUY, 99.95, book)
        # A sell hits the bid, eating queue at 99.95.
        sim.observe_trade("X", OrderSide.SELL, 99.95, qty=30)
        assert sim.queue_position("X", OrderSide.BUY, 99.95, 0.05) == 70


def _joined(fraction: float = 0.25, volume: int | None = 5_000):
    """A simulator with one BUY level at 99.95 holding 100 shares ahead."""
    sim = OrderBookSimulator(OrderBookConfig(
        enabled=True, levels=3, depth_pct_of_adv=0.01,
        queue_no_volume_fraction=fraction,
    ))
    book = sim.synthesize(symbol="X", last=100.0, bid=99.95, ask=100.05,
                          adv=10_000, tick_size=0.05)
    sim.join_queue("X", OrderSide.BUY, 99.95, book, volume=volume)
    return sim


def _pos(sim) -> int | None:
    return sim.queue_position("X", OrderSide.BUY, 99.95, 0.05)


class TestQueueWorkOff:
    def test_volume_traded_at_the_price_works_off_the_queue(self) -> None:
        sim = _joined()
        sim.observe_tick("X", 99.95, 5_030)
        assert _pos(sim) == 70
        # Nothing traded since: the fallback step (a quarter of the 100
        # at join) applies, so a volume that stops rising cannot stall.
        sim.observe_tick("X", 99.95, 5_030)
        assert _pos(sim) == 45
        sim.observe_tick("X", 99.95, 5_200)
        assert _pos(sim) == 0

    def test_a_day_volume_that_never_rises_still_finishes(self) -> None:
        sim = _joined()
        seen = []
        for _ in range(6):
            sim.observe_tick("X", 99.95, 5_000)
            seen.append(_pos(sim))
        # The first observation only confirms the join's baseline; then
        # 25 of the 100 at join per tick: at most 1 + ceil(1 / 0.25).
        assert seen == [100, 75, 50, 25, 0, 0]

    def test_unchanged_volume_after_trading_away_takes_the_step(self) -> None:
        sim = _joined()
        sim.observe_tick("X", 100.05, 5_000)   # away from the level
        sim.observe_tick("X", 99.95, 5_000)    # back, nothing traded
        assert _pos(sim) == 75

    def test_volume_that_rose_works_off_only_what_traded(self) -> None:
        sim = _joined()
        sim.observe_tick("X", 99.95, 5_000)
        sim.observe_tick("X", 99.95, 5_001)
        assert _pos(sim) == 99

    def test_level_is_found_by_its_own_price_whatever_the_tick(self) -> None:
        sim = _joined()
        # The tick passed in is ignored: 99.95 is not on a 0.10 grid,
        # and the level is still the one the order joined.
        assert sim.queue_position("X", OrderSide.BUY, 99.95, 0.10) == 100
        assert sim.queue_position("X", OrderSide.BUY, 99.95) == 100
        assert sim.queue_position("X", OrderSide.BUY, 99.9500000001) == 100
        assert sim.queue_position("X", OrderSide.BUY, 100.0) is None

    def test_off_grid_join_stacks_on_the_same_level(self) -> None:
        sim = OrderBookSimulator(OrderBookConfig(levels=3))
        book = sim.book_from_levels("X", last=100.05,
                                    bids=((100.03, 500),),
                                    asks=((100.05, 500),), tick_size=0.05)
        sim.join_queue("X", OrderSide.BUY, 100.03, book)
        sim.join_queue("X", OrderSide.BUY, 100.03 + 1e-9, book)
        assert list(sim._queue) == [("X", "buy", 100.03)]
        assert sim.queue_position("X", OrderSide.BUY, 100.03, 0.05) == 1000
        sim.retain_queue_levels({("X", "buy", 100.03)})
        assert sim.queue_position("X", OrderSide.BUY, 100.03, 0.05) == 1000

    def test_retain_narrowed_to_symbols_leaves_the_others(self) -> None:
        sim = _joined()
        book = sim.synthesize(symbol="Y", last=10.0, bid=9.95, ask=10.05,
                              adv=10_000, tick_size=0.05)
        sim.join_queue("Y", OrderSide.BUY, 9.95, book, volume=1)
        sim.retain_queue_levels((), symbols={"Y"})
        assert _pos(sim) == 100
        assert sim.queue_position("Y", OrderSide.BUY, 9.95) is None
        assert set(sim._queue_volume) == {("X", "buy", 99.95)}

    def test_volume_traded_away_from_the_price_does_not_count(self) -> None:
        sim = _joined()
        sim.observe_tick("X", 100.05, 5_500)  # above a buy limit: no fill
        assert _pos(sim) == 100
        # The baseline moved with that tick, so only the 20 since count.
        sim.observe_tick("X", 99.95, 5_520)
        assert _pos(sim) == 80

    def test_trading_through_the_price_clears_the_queue(self) -> None:
        sim = _joined()
        sim.observe_tick("X", 99.90, 5_000)
        assert _pos(sim) == 0

    def test_a_drop_in_day_volume_rebases_without_draining(self) -> None:
        sim = _joined()
        sim.observe_tick("X", 99.95, 40)  # a new day's counter
        assert _pos(sim) == 100
        sim.observe_tick("X", 99.95, 70)
        assert _pos(sim) == 70

    def test_a_volume_that_falls_every_tick_still_finishes(self) -> None:
        sim = _joined()
        seen = []
        for i in range(6):
            sim.observe_tick("X", 99.95, 5_000 - i - 1)
            seen.append(_pos(sim))
        # The first tick after the join only rebases; each fall after it
        # takes the fallback step (a quarter of the 100 at join).
        assert seen[:5] == [100, 75, 50, 25, 0]

    def test_two_servers_alternating_volumes_still_finish(self) -> None:
        sim = _joined()
        for i in range(12):
            sim.observe_tick("X", 99.95, 4_990 if i % 2 else 5_000)
        assert _pos(sim) == 0

    def test_first_volume_seen_is_only_a_baseline(self) -> None:
        sim = _joined(volume=None)
        sim.observe_tick("X", 99.95, 5_000)
        assert _pos(sim) == 100
        sim.observe_tick("X", 99.95, 5_010)
        assert _pos(sim) == 90

    def test_without_volume_the_fallback_always_finishes(self) -> None:
        sim = _joined(fraction=0.3, volume=None)
        seen = []
        for _ in range(10):
            sim.observe_tick("X", 99.95, None)
            seen.append(_pos(sim))
        # 30 of the 100 shares at join per tick, never stuck above zero.
        assert seen[:4] == [70, 40, 10, 0]
        assert seen[-1] == 0

    def test_other_symbols_and_sides_are_untouched(self) -> None:
        sim = _joined()
        sim.observe_tick("Y", 99.95, 9_999)
        assert _pos(sim) == 100

    def test_clear_queue_forgets_the_volume_baseline(self) -> None:
        sim = _joined()
        sim.clear_queue("X")
        book = sim.synthesize(symbol="X", last=100.0, bid=99.95, ask=100.05,
                              adv=10_000, tick_size=0.05)
        sim.join_queue("X", OrderSide.BUY, 99.95, book)
        # No baseline after the rejoin: the first volume is not a delta.
        sim.observe_tick("X", 99.95, 9_000)
        assert _pos(sim) == 100

    def test_retain_drops_levels_without_a_resting_order(self) -> None:
        sim = _joined()
        sim.retain_queue_levels({("Y", "buy", 10.0)})
        assert _pos(sim) is None

    @pytest.mark.parametrize("fraction", [0.0, -0.1, 1.5])
    def test_fallback_fraction_must_be_in_range(self, fraction) -> None:
        with pytest.raises(ValueError, match="queue_no_volume_fraction"):
            OrderBookConfig(queue_no_volume_fraction=fraction)


class TestAlmgrenImpact:
    def test_zero_when_no_adv(self) -> None:
        sim = OrderBookSimulator()
        assert sim.almgren_impact_bps(qty=1000, adv=None) == 0.0
        assert sim.almgren_impact_bps(qty=1000, adv=0.0) == 0.0

    def test_square_root_scaling(self) -> None:
        sim = OrderBookSimulator(OrderBookConfig(
            almgren_coeff_bps=50.0, almgren_exponent=0.5,
        ))
        # 100% of ADV = 50 bps cost
        assert sim.almgren_impact_bps(qty=100, adv=100) == pytest.approx(50.0)
        # 25% of ADV = 50 * sqrt(0.25) = 25 bps
        assert sim.almgren_impact_bps(qty=25, adv=100) == pytest.approx(25.0)
