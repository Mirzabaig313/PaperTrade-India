"""Integration tests: T+1 settlement + intraday auto-square-off."""

from __future__ import annotations

from datetime import datetime, time

import pytest

from papertrade_india import (
    InsufficientSharesError,
    LimitOrderWatcher,
    ProductType,
    SettlementConfig,
    SettlementMode,
)
from papertrade_india.infrastructure.clock import ReplayClock


@pytest.fixture()
def t1_broker(tmp_path, price_feed):
    """A broker in T+1 mode with a controlled clock."""
    from papertrade_india import IndiaPaperBroker
    clock = ReplayClock(start_at=datetime(2026, 5, 22, 10, 0, 0))
    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "t1.db",
        price_feed=price_feed,
        enforce_market_hours=False,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_1),
        clock=clock,
    )


# ── T+1 BUY blocks same-day SELL (delivery) ─────────────────────────


def test_buy_then_sell_same_day_blocked_under_t1(t1_broker) -> None:
    t1_broker.buy("RELIANCE", 10)
    # Default product = DELIVERY.
    with pytest.raises(InsufficientSharesError, match="deliverable"):
        t1_broker.sell("RELIANCE", 10)


def test_buy_then_sell_intraday_allowed(t1_broker) -> None:
    t1_broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    # Intraday round-trip is allowed even on same day.
    order = t1_broker.sell(
        "RELIANCE", 10, product_type=ProductType.INTRADAY,
    )
    assert order.filled_qty == 10


def test_partial_sell_within_deliverable_qty(t1_broker) -> None:
    # Open with 20, then buy another 10 today (in flight).
    t1_broker.buy("RELIANCE", 20)
    # Settle T+1 manually so the 20 is deliverable.
    t1_broker.clock.set(datetime(2026, 5, 26, 9, 30))
    t1_broker.settle_due()
    # Buy 10 more today (T+1 in flight).
    t1_broker.buy("RELIANCE", 10)
    # We hold 30, only 20 deliverable.
    order = t1_broker.sell("RELIANCE", 20)  # OK
    assert order.filled_qty == 20
    with pytest.raises(InsufficientSharesError):
        t1_broker.sell("RELIANCE", 5)  # nothing left after the 20


# ── Settle-due rolls pending rows ─────────────────────────────────


def test_settle_due_clears_pending(t1_broker) -> None:
    t1_broker.buy("RELIANCE", 5)
    with t1_broker.persistence.read() as conn:
        rows_before = conn.execute(
            "SELECT COUNT(*) AS n FROM pending_settlements WHERE status='pending'",
        ).fetchone()["n"]
    assert rows_before == 1

    # Move clock forward past T+1.
    t1_broker.clock.set(datetime(2026, 5, 26, 10, 0))
    n = t1_broker.settle_due()
    assert n == 1

    with t1_broker.persistence.read() as conn:
        rows_after = conn.execute(
            "SELECT COUNT(*) AS n FROM pending_settlements WHERE status='pending'",
        ).fetchone()["n"]
    assert rows_after == 0


# ── Auto-square-off intraday ─────────────────────────────────────


def test_square_off_closes_intraday_positions(tmp_path, price_feed) -> None:
    from papertrade_india import IndiaPaperBroker
    clock = ReplayClock(start_at=datetime(2026, 5, 22, 10, 0))
    broker = IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "intraday.db",
        price_feed=price_feed,
        enforce_market_hours=False,
        settlement_config=SettlementConfig(
            mode=SettlementMode.T_PLUS_1,
            auto_square_off_at=time(15, 15),
        ),
        clock=clock,
    )
    broker.buy("RELIANCE", 5, product_type=ProductType.INTRADAY)
    broker.buy("INFY", 3, product_type=ProductType.INTRADAY)
    # Plus a delivery position that should NOT get squared off.
    broker.buy("TCS", 2, product_type=ProductType.DELIVERY)

    n = broker.square_off_intraday()
    assert n == 2  # RELIANCE + INFY

    positions = {p.symbol for p in broker.get_positions()}
    assert "RELIANCE" not in positions
    assert "INFY" not in positions
    assert "TCS" in positions  # delivery untouched


def test_watcher_auto_square_off_at_clock_time(
    tmp_path, price_feed,
) -> None:
    from papertrade_india import IndiaPaperBroker
    clock = ReplayClock(start_at=datetime(2026, 5, 22, 14, 0))
    broker = IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "watcher.db",
        price_feed=price_feed,
        enforce_market_hours=False,
        settlement_config=SettlementConfig(
            mode=SettlementMode.T_PLUS_1,
            auto_square_off_at=time(15, 15),
        ),
        clock=clock,
    )
    broker.buy("RELIANCE", 5, product_type=ProductType.INTRADAY)

    w = LimitOrderWatcher(
        broker, interval_seconds=0.1, auto_square_off_intraday=True,
    )
    # Pre-square-off: tick should not close.
    w.tick()
    assert any(p.symbol == "RELIANCE" for p in broker.get_positions())

    # Move clock past 15:15.
    clock.set(datetime(2026, 5, 22, 15, 16))
    w.tick()
    assert not any(p.symbol == "RELIANCE" for p in broker.get_positions())


# ── Per-product inventory at fill time ─────────────────────────


def test_intraday_sell_cannot_consume_unsettled_delivery_shares(t1_broker) -> None:
    t1_broker.buy("RELIANCE", 5)  # DELIVERY, settles T+1
    with pytest.raises(InsufficientSharesError):
        t1_broker.sell("RELIANCE", 5, product_type=ProductType.INTRADAY)
    assert t1_broker.get_position("RELIANCE").qty == 5


def test_delivery_sell_cannot_consume_same_day_intraday_shares(t1_broker) -> None:
    """Intraday shares are squared off, never delivered, so a DELIVERY
    sell may not take them either (the product switch in reverse)."""
    t1_broker.buy("RELIANCE", 5, product_type=ProductType.INTRADAY)
    with pytest.raises(InsufficientSharesError):
        t1_broker.sell("RELIANCE", 5)
    assert t1_broker.get_position("RELIANCE").qty == 5


def _bracket_children(broker, parent_id):
    from papertrade_india import OrderType

    kids = [o for o in broker.get_orders(limit=20)
            if o.parent_order_id == parent_id]
    target = next(o for o in kids if o.order_type == OrderType.LIMIT)
    stop = next(o for o in kids if o.order_type == OrderType.STOP_MARKET)
    return target, stop


def test_bracket_target_cannot_sell_same_day_delivery_shares(
    t1_broker, stub_provider,
) -> None:
    """A direct delivery sell of today's buy is refused, so the bracket
    target leg must be too. It ends REJECTED with a reason."""
    from papertrade_india import OrderStatus, OrderType

    stub_provider.set("RELIANCE", 2500.0)
    parent = t1_broker.buy("RELIANCE", 5, order_type=OrderType.BRACKET,
                           stop_price=2400.0, target_price=2600.0)
    assert parent.status == OrderStatus.FILLED
    with pytest.raises(InsufficientSharesError):
        t1_broker.sell("RELIANCE", 5)

    stub_provider.set("RELIANCE", 2610.0)
    w = LimitOrderWatcher(t1_broker, interval_seconds=999)
    w.tick()
    w.tick()

    target, stop = _bracket_children(t1_broker, parent.id)
    assert target.status == OrderStatus.REJECTED
    assert "InsufficientSharesError" in (target.rejection_reason or "")
    assert target.filled_qty == 0
    assert stop.status == OrderStatus.PENDING
    assert t1_broker.get_position("RELIANCE").qty == 5
    assert t1_broker.verify_cash_invariant()


def test_bracket_stop_leg_cannot_sell_same_day_delivery_shares(
    t1_broker, stub_provider,
) -> None:
    """The stop leg (filled via the pending-market path) follows the
    same deliverability rule and ends REJECTED rather than re-triggering
    on every tick."""
    from papertrade_india import OrderStatus, OrderType

    stub_provider.set("RELIANCE", 2500.0)
    parent = t1_broker.buy("RELIANCE", 5, order_type=OrderType.BRACKET,
                           stop_price=2400.0, target_price=2600.0)
    stub_provider.set("RELIANCE", 2390.0)
    w = LimitOrderWatcher(t1_broker, interval_seconds=999)
    w.tick()
    w.tick()

    target, stop = _bracket_children(t1_broker, parent.id)
    assert stop.status == OrderStatus.REJECTED
    assert "InsufficientSharesError" in (stop.rejection_reason or "")
    assert target.status == OrderStatus.PENDING
    assert t1_broker.get_position("RELIANCE").qty == 5
    assert t1_broker.verify_cash_invariant()


# ── Intraday cutoff and repeatable square-off ────────────────────────


def _cutoff_broker(tmp_path, price_feed, clock, *, market_hours=True,
                   cap=None, fresh=False):
    """T+1 broker with a 15:15 square-off, exact prices, and optional
    partial fills of ``cap`` shares per tick."""
    from papertrade_india import (
        IndiaPaperBroker,
        LatencyConfig,
        OrderBookConfig,
        PartialFillConfig,
        RejectionConfig,
        SlippageConfig,
    )

    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "cutoff.db",
        price_feed=price_feed,
        enforce_market_hours=market_hours,
        enforce_fresh_prices=fresh,
        clock=clock,
        settlement_config=SettlementConfig(
            mode=SettlementMode.T_PLUS_1, auto_square_off_at=time(15, 15),
        ),
        order_book_config=OrderBookConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
        partial_fill_config=(
            PartialFillConfig(enabled=True, max_per_tick=cap)
            if cap is not None else PartialFillConfig(enabled=False)
        ),
    )


def test_intraday_buy_refused_after_cutoff_at_submission(
    tmp_path, price_feed,
) -> None:
    from papertrade_india import MarketClosedError, OrderType
    from papertrade_india.domain.exceptions import IntradayCutoffError
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 15, 20, tzinfo=IST))
    broker = _cutoff_broker(tmp_path, price_feed, clock)
    with pytest.raises(IntradayCutoffError) as info:
        broker.buy("RELIANCE", 2, order_type=OrderType.LIMIT,
                   limit_price=2500.0, product_type=ProductType.INTRADAY)
    assert isinstance(info.value, MarketClosedError)
    with pytest.raises(IntradayCutoffError):
        broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    assert broker.get_orders(limit=10) == []
    # Delivery buys are not affected by the intraday cutoff.
    broker.buy("RELIANCE", 1)


def test_intraday_exit_still_allowed_after_cutoff(tmp_path, price_feed) -> None:
    from papertrade_india import OrderStatus
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = _cutoff_broker(tmp_path, price_feed, clock)
    broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 15, 20, tzinfo=IST))
    sold = broker.sell("RELIANCE", 2, product_type=ProductType.INTRADAY)
    assert sold.status == OrderStatus.FILLED
    assert broker.get_position("RELIANCE") is None


def test_pending_intraday_buy_does_not_fill_after_cutoff(
    tmp_path, price_feed, stub_provider,
) -> None:
    """A pending intraday buy is left open but cannot fill after the
    cutoff; as a DAY order it expires at the close."""
    from papertrade_india import OrderStatus, OrderType
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = _cutoff_broker(tmp_path, price_feed, clock)
    stub_provider.set("RELIANCE", 2500.0)
    order = broker.buy("RELIANCE", 2, order_type=OrderType.LIMIT,
                       limit_price=2400.0, product_type=ProductType.INTRADAY)
    w = LimitOrderWatcher(broker, interval_seconds=999)
    w.tick()

    clock.set(datetime(2026, 5, 25, 15, 20, tzinfo=IST))
    stub_provider.set("RELIANCE", 2390.0)  # crosses the limit
    assert w.tick() == 0
    w.tick()
    assert broker.get_order(order.id).status == OrderStatus.PENDING
    assert broker.get_position("RELIANCE") is None

    clock.set(datetime(2026, 5, 25, 15, 45, tzinfo=IST))
    w.tick()
    assert broker.get_order(order.id).status == OrderStatus.EXPIRED


def test_pending_intraday_stop_buy_does_not_trigger_after_cutoff(
    tmp_path, price_feed, stub_provider,
) -> None:
    from papertrade_india import OrderStatus, OrderType
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = _cutoff_broker(tmp_path, price_feed, clock)
    stub_provider.set("RELIANCE", 2500.0)
    stop = broker.buy("RELIANCE", 2, order_type=OrderType.STOP_MARKET,
                      stop_price=2600.0, product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 15, 20, tzinfo=IST))
    stub_provider.set("RELIANCE", 2610.0)
    LimitOrderWatcher(broker, interval_seconds=999).tick()
    after = broker.get_order(stop.id)
    assert after.status == OrderStatus.PENDING
    assert after.triggered_at is None
    assert broker.get_position("RELIANCE") is None


def test_intraday_shares_bought_after_a_pass_are_closed_by_the_next(
    tmp_path, price_feed, stub_provider,
) -> None:
    """Manually driven broker (no session rules): shares that fill after
    a square-off pass are closed by the next tick's pass, not left open
    until a later day."""
    from papertrade_india import OrderType

    clock = ReplayClock(datetime(2026, 5, 25, 15, 16))
    broker = _cutoff_broker(tmp_path, price_feed, clock, market_hours=False)
    stub_provider.set("RELIANCE", 2500.0)
    w = LimitOrderWatcher(broker, interval_seconds=999)
    w.tick()  # the pass runs with nothing to close

    broker.buy("RELIANCE", 2, order_type=OrderType.LIMIT, limit_price=2500.0,
               product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 15, 20))
    w.tick()  # fills the buy
    clock.set(datetime(2026, 5, 25, 15, 21))
    w.tick()
    assert broker.get_position("RELIANCE") is None


def test_square_off_refusal_is_retried_on_later_ticks(
    tmp_path, price_feed, stub_provider,
) -> None:
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = _cutoff_broker(tmp_path, price_feed, clock, fresh=True)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    w = LimitOrderWatcher(broker, interval_seconds=999)

    clock.set(datetime(2026, 5, 25, 15, 16, tzinfo=IST))
    stub_provider.prices.pop("RELIANCE")  # only a stale cached price left
    w.tick()
    assert broker.get_position("RELIANCE").qty == 2

    clock.set(datetime(2026, 5, 25, 15, 17, tzinfo=IST))
    stub_provider.set("RELIANCE", 2490.0)
    w.tick()
    assert broker.get_position("RELIANCE") is None


def test_square_off_closes_shares_of_a_cancelled_partial_intraday_order(
    tmp_path, price_feed, stub_provider,
) -> None:
    from papertrade_india import OrderType

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0))
    broker = _cutoff_broker(tmp_path, price_feed, clock, market_hours=False,
                            cap=3)
    stub_provider.set("RELIANCE", 2500.0)
    order = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                       limit_price=2500.0, product_type=ProductType.INTRADAY)
    LimitOrderWatcher(broker, interval_seconds=999,
                      auto_square_off_intraday=False).tick()
    assert broker.cancel_order(order.id)
    assert broker.get_position("RELIANCE").qty == 3

    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE") is None
    assert broker.verify_cash_invariant()


def test_square_off_closes_intraday_exposure_left_from_an_earlier_day(
    tmp_path, price_feed, stub_provider,
) -> None:
    clock = ReplayClock(datetime(2026, 5, 25, 14, 0))
    broker = _cutoff_broker(tmp_path, price_feed, clock, market_hours=False)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    broker.buy("RELIANCE", 1)  # delivery, must stay
    broker.settle_due()

    clock.set(datetime(2026, 5, 26, 15, 16))  # Monday's pass never ran
    broker.settle_due()
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == 1
    assert broker.square_off_intraday() == 0  # nothing left to close


def test_fill_time_rejection_is_logged_as_a_rejection_once(
    t1_broker, stub_provider, caplog,
) -> None:
    """The watcher must not call a committed fill-time rejection a race
    ("cleared between selection and fill"), nor repeat its WARNING."""
    import logging

    from papertrade_india import OrderStatus, OrderType

    stub_provider.set("RELIANCE", 2500.0)
    parent = t1_broker.buy("RELIANCE", 5, order_type=OrderType.BRACKET,
                           stop_price=2400.0, target_price=2600.0)
    stub_provider.set("RELIANCE", 2610.0)
    with caplog.at_level(logging.DEBUG, logger="papertrade_india"):
        LimitOrderWatcher(t1_broker, interval_seconds=999).tick()

    target, _ = _bracket_children(t1_broker, parent.id)
    assert target.status == OrderStatus.REJECTED
    about_target = [r for r in caplog.records if target.id in r.getMessage()]
    assert not any("cleared between selection" in r.getMessage()
                   for r in about_target)
    assert any("rejected at fill" in r.getMessage()
               and r.name == "papertrade_india.workers.limit_orders"
               for r in about_target)
    warnings = [r for r in about_target if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].name == "papertrade_india.orders.state"


def test_earlier_intraday_sell_does_not_hide_a_later_intraday_buy(
    tmp_path, price_feed, stub_provider,
) -> None:
    """An intraday sale of settled delivery shares on one day must not
    offset intraday shares bought on a later day."""
    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _cutoff_broker(tmp_path, price_feed, clock, market_hours=False)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 5)  # delivery
    clock.set(datetime(2026, 5, 25, 10, 0))
    broker.settle_due()
    broker.sell("RELIANCE", 5, product_type=ProductType.INTRADAY)
    broker.buy("RELIANCE", 3)  # delivery, unsettled until tomorrow

    clock.set(datetime(2026, 5, 26, 10, 0))
    broker.settle_due()
    broker.buy("RELIANCE", 5, product_type=ProductType.INTRADAY)

    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == 3


def test_square_off_never_sells_delivery_shares_in_t0(
    tmp_path, price_feed, stub_provider,
) -> None:
    """In T+0 every product draws on one pool: intraday shares already
    sold by a plain sale must not leave a phantom exposure that a later
    pass would take out of a delivery position."""
    from papertrade_india import IndiaPaperBroker

    clock = ReplayClock(datetime(2026, 5, 25, 10, 0))
    broker = IndiaPaperBroker(
        initial_capital=1_000_000, db_path=tmp_path / "t0.db",
        price_feed=price_feed, enforce_market_hours=False, clock=clock,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
    )
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 5, product_type=ProductType.INTRADAY)
    broker.sell("RELIANCE", 5)  # default product

    clock.set(datetime(2026, 5, 26, 10, 0))
    broker.buy("RELIANCE", 5)  # delivery
    assert broker.square_off_intraday() == 0
    assert broker.get_position("RELIANCE").qty == 5


def test_intraday_left_open_on_monday_is_closed_at_tuesdays_open(
    tmp_path, price_feed, stub_provider,
) -> None:
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = _cutoff_broker(tmp_path, price_feed, clock, fresh=True)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    w = LimitOrderWatcher(broker, interval_seconds=999)

    stub_provider.prices.pop("RELIANCE")  # every Monday pass is refused
    for minute in (16, 20, 29):
        clock.set(datetime(2026, 5, 25, 15, minute, tzinfo=IST))
        w.tick()
    assert broker.get_position("RELIANCE").qty == 2

    # Tuesday before the open: no session, nothing sold.
    clock.set(datetime(2026, 5, 26, 9, 5, tzinfo=IST))
    stub_provider.set("RELIANCE", 2480.0)
    w.tick()
    assert broker.get_position("RELIANCE").qty == 2

    # First REGULAR tick: Monday's leftover is closed straight away, it
    # does not wait for Tuesday's 15:15 cutoff.
    clock.set(datetime(2026, 5, 26, 9, 16, tzinfo=IST))
    w.tick()
    assert broker.get_position("RELIANCE") is None
    assert broker.verify_cash_invariant()


def test_todays_intraday_waits_for_the_cutoff_while_yesterdays_is_closed(
    tmp_path, price_feed, stub_provider,
) -> None:
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = _cutoff_broker(tmp_path, price_feed, clock, fresh=True)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    w = LimitOrderWatcher(broker, interval_seconds=999)
    stub_provider.prices.pop("RELIANCE")
    clock.set(datetime(2026, 5, 25, 15, 20, tzinfo=IST))
    w.tick()  # Monday's pass refused: two shares carried over

    clock.set(datetime(2026, 5, 26, 10, 0, tzinfo=IST))
    stub_provider.set("RELIANCE", 2480.0)
    broker.buy("RELIANCE", 3, product_type=ProductType.INTRADAY)
    w.tick()
    # Only the two carried-over shares are sold; today's three stay
    # open until the cutoff.
    assert broker.get_position("RELIANCE").qty == 3
    clock.set(datetime(2026, 5, 26, 11, 0, tzinfo=IST))
    w.tick()
    assert broker.get_position("RELIANCE").qty == 3

    clock.set(datetime(2026, 5, 26, 15, 16, tzinfo=IST))
    w.tick()
    assert broker.get_position("RELIANCE") is None


def test_carried_over_intraday_is_left_alone_without_market_hours(
    tmp_path, price_feed, stub_provider,
) -> None:
    """A manually driven broker has no session, so the open-of-session
    close-out does not run; the cutoff pass still closes everything."""
    clock = ReplayClock(datetime(2026, 5, 25, 14, 0))
    broker = _cutoff_broker(tmp_path, price_feed, clock, market_hours=False)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    w = LimitOrderWatcher(broker, interval_seconds=999)
    clock.set(datetime(2026, 5, 26, 10, 0))
    w.tick()
    assert broker.get_position("RELIANCE").qty == 2


def test_carried_over_intraday_is_left_alone_with_auto_square_off_disabled(
    tmp_path, price_feed, stub_provider,
) -> None:
    """With the automatic square-off switched off, the watcher sells no
    intraday shares at all: not at the cutoff, and not at the next
    session's open either."""
    from papertrade_india import (
        IndiaPaperBroker,
        LatencyConfig,
        OrderBookConfig,
        RejectionConfig,
        SlippageConfig,
    )
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = IndiaPaperBroker(
        initial_capital=1_000_000, db_path=tmp_path / "noauto.db",
        price_feed=price_feed, enforce_market_hours=True,
        enforce_fresh_prices=False, clock=clock,
        settlement_config=SettlementConfig(
            mode=SettlementMode.T_PLUS_1, auto_square_off_enabled=False,
        ),
        order_book_config=OrderBookConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
    )
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    w = LimitOrderWatcher(broker, interval_seconds=999)
    clock.set(datetime(2026, 5, 25, 15, 20, tzinfo=IST))
    w.tick()
    assert broker.get_position("RELIANCE").qty == 2

    clock.set(datetime(2026, 5, 26, 9, 16, tzinfo=IST))
    w.tick()
    clock.set(datetime(2026, 5, 26, 11, 0, tzinfo=IST))
    w.tick()
    assert broker.get_position("RELIANCE").qty == 2


def _square_off_warnings(caplog, symbol):
    import logging

    return [r for r in caplog.records
            if r.name.startswith("papertrade_india")
            and r.levelno >= logging.WARNING
            and "quare-off" in r.getMessage() and symbol in r.getMessage()]


def test_square_off_refusal_warns_once_per_symbol_reason_and_day(
    tmp_path, price_feed, stub_provider, caplog,
) -> None:
    import logging

    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = _cutoff_broker(tmp_path, price_feed, clock, fresh=True)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 2, product_type=ProductType.INTRADAY)
    w = LimitOrderWatcher(broker, interval_seconds=999)
    stub_provider.prices.pop("RELIANCE")  # only a stale cached price

    with caplog.at_level(logging.DEBUG, logger="papertrade_india"):
        for minute in (16, 17, 18, 19):
            clock.set(datetime(2026, 5, 25, 15, minute, tzinfo=IST))
            w.tick()
        assert len(_square_off_warnings(caplog, "RELIANCE")) == 1
        repeats = [r for r in caplog.records
                   if r.levelno == logging.DEBUG
                   and "quare-off" in r.getMessage()
                   and "RELIANCE" in r.getMessage()]
        assert len(repeats) == 3

        # A new day: the first refusal is loud again.
        clock.set(datetime(2026, 5, 26, 9, 16, tzinfo=IST))
        w.tick()
        clock.set(datetime(2026, 5, 26, 9, 17, tzinfo=IST))
        w.tick()
        assert len(_square_off_warnings(caplog, "RELIANCE")) == 2
    assert broker.get_position("RELIANCE").qty == 2  # still retried


def test_square_off_refusal_warns_again_when_the_reason_changes(
    tmp_path, caplog,
) -> None:
    import logging

    from papertrade_india import (
        Exchange,
        IndiaPaperBroker,
        LatencyConfig,
        OrderBookConfig,
        PriceFeed,
        RejectionConfig,
        SlippageConfig,
    )
    from papertrade_india.infrastructure.market_hours import IST
    from papertrade_india.providers import (
        MarketDataProvider,
        MarketQuote,
        ProviderCapability,
        ProviderInfo,
    )

    class _Rich(MarketDataProvider):
        last: float | None = 100.0

        @property
        def info(self) -> ProviderInfo:
            return ProviderInfo(
                name="rich", description="test",
                capabilities=(ProviderCapability.LAST_PRICE
                              | ProviderCapability.QUOTE
                              | ProviderCapability.REAL_TIME),
            )

        def get_quote(self, symbol: str) -> MarketQuote | None:
            if self.last is None:
                return None
            return MarketQuote(last=self.last, timestamp=datetime.now(),
                               prev_close=100.0, source="rich",
                               is_real_time=True)

    provider = _Rich()
    clock = ReplayClock(datetime(2026, 5, 25, 14, 0, tzinfo=IST))
    broker = IndiaPaperBroker(
        initial_capital=1_000_000, db_path=tmp_path / "reason.db",
        price_feed=PriceFeed(providers=[provider], short_cache_ttl_seconds=0),
        enforce_market_hours=True, enforce_fresh_prices=True, clock=clock,
        settlement_config=SettlementConfig(
            mode=SettlementMode.T_PLUS_1, auto_square_off_at=time(15, 15),
        ),
        order_book_config=OrderBookConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
    )
    with broker.persistence.transaction() as conn:
        broker.symbol_master.upsert(conn, symbol="X", exchange=Exchange.NSE,
                                    lot_size=1, tick_size=0.05,
                                    daily_band_pct=0.20)
    broker.buy("X", 2, product_type=ProductType.INTRADAY)
    w = LimitOrderWatcher(broker, interval_seconds=999)

    with caplog.at_level(logging.DEBUG, logger="papertrade_india"):
        provider.last = None  # stale cache only
        clock.set(datetime(2026, 5, 25, 15, 16, tzinfo=IST))
        w.tick()
        clock.set(datetime(2026, 5, 25, 15, 17, tzinfo=IST))
        w.tick()
        provider.last = 70.0  # live again, but below the 80 lower band
        clock.set(datetime(2026, 5, 25, 15, 18, tzinfo=IST))
        w.tick()
        clock.set(datetime(2026, 5, 25, 15, 19, tzinfo=IST))
        w.tick()
    loud = _square_off_warnings(caplog, "X")
    assert len(loud) == 2
    assert "StalePriceRejected" in loud[0].getMessage()
    assert "PriceBandViolation" in loud[1].getMessage()
    assert broker.get_position("X").qty == 2


# ── Bracket legs and delivery shares around the square-off ───────────


def _settled_delivery_then_intraday_bracket(tmp_path, price_feed,
                                            stub_provider):
    """T+1 broker holding 100 settled DELIVERY shares of RELIANCE plus a
    filled 50-share INTRADAY market-entry bracket (stop 2400, target
    2600). Returns (broker, clock, parent)."""
    from papertrade_india import OrderStatus, OrderType

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _cutoff_broker(tmp_path, price_feed, clock, market_hours=False)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 100)  # delivery
    clock.set(datetime(2026, 5, 25, 10, 0))
    broker.settle_due()
    parent = broker.buy("RELIANCE", 50, order_type=OrderType.BRACKET,
                        stop_price=2400.0, target_price=2600.0,
                        product_type=ProductType.INTRADAY)
    assert parent.status == OrderStatus.FILLED
    assert broker.get_position("RELIANCE").qty == 150
    return broker, clock, parent


def test_square_off_cancels_open_intraday_bracket_legs(
    tmp_path, price_feed, stub_provider,
) -> None:
    """After the square-off sells the bracket's intraday shares, its
    stop leg must not fire later and sell settled delivery shares."""
    from papertrade_india import OrderStatus

    broker, clock, parent = _settled_delivery_then_intraday_bracket(
        tmp_path, price_feed, stub_provider,
    )
    clock.set(datetime(2026, 5, 25, 15, 15))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == 100

    target, stop = _bracket_children(broker, parent.id)
    for leg in (target, stop):
        assert leg.status == OrderStatus.CANCELLED
        assert leg.cancelled_at is not None
        assert "square-off" in (leg.rejection_reason or "")
    cancelled = {ev.order_id for ev in
                 broker.get_events(event_types=("order_cancelled",))}
    assert {target.id, stop.id} <= cancelled

    clock.set(datetime(2026, 5, 25, 15, 20))
    stub_provider.set("RELIANCE", 2390.0)  # through the stop
    LimitOrderWatcher(broker, interval_seconds=999,
                      auto_square_off_intraday=False).tick()
    assert broker.get_position("RELIANCE").qty == 100
    assert broker.verify_cash_invariant()


def test_bracket_leg_cannot_sell_more_than_open_intraday_shares(
    tmp_path, price_feed, stub_provider,
) -> None:
    """The intraday shares were closed by a plain intraday sell, so the
    legs are still open. The stop leg may sell only intraday shares that
    are still open (none), never the settled delivery shares."""
    from papertrade_india import OrderStatus

    broker, clock, parent = _settled_delivery_then_intraday_bracket(
        tmp_path, price_feed, stub_provider,
    )
    broker.sell("RELIANCE", 50, product_type=ProductType.INTRADAY)
    assert broker.get_position("RELIANCE").qty == 100

    stub_provider.set("RELIANCE", 2390.0)  # through the stop
    LimitOrderWatcher(broker, interval_seconds=999,
                      auto_square_off_intraday=False).tick()

    _, stop = _bracket_children(broker, parent.id)
    assert stop.status == OrderStatus.REJECTED
    assert "InsufficientSharesError" in (stop.rejection_reason or "")
    assert broker.get_position("RELIANCE").qty == 100
    assert broker.verify_cash_invariant()


def _trades_of(broker, order_id):
    with broker.persistence.read() as conn:
        return [r["qty"] for r in conn.execute(
            "SELECT qty FROM trades WHERE order_id = ?", (order_id,),
        )]


def test_bracket_stop_leg_after_a_partial_manual_sell_closes_the_rest(
    tmp_path, price_feed, stub_provider,
) -> None:
    """15 of the bracket's 50 intraday shares were sold by hand. The stop
    leg sells the 35 still open (its quantity shrinks to match), the
    target leg is cancelled, and the delivery shares are untouched."""
    from papertrade_india import OrderStatus

    broker, clock, parent = _settled_delivery_then_intraday_bracket(
        tmp_path, price_feed, stub_provider,
    )
    broker.sell("RELIANCE", 15, product_type=ProductType.INTRADAY)
    assert broker.get_position("RELIANCE").qty == 135

    stub_provider.set("RELIANCE", 2390.0)  # through the stop
    LimitOrderWatcher(broker, interval_seconds=999,
                      auto_square_off_intraday=False).tick()

    target, stop = _bracket_children(broker, parent.id)
    assert stop.status == OrderStatus.FILLED
    assert stop.qty == 35
    assert stop.filled_qty == 35
    assert _trades_of(broker, stop.id) == [35]
    assert target.status == OrderStatus.CANCELLED
    assert broker.get_position("RELIANCE").qty == 100
    assert broker.verify_cash_invariant()


def test_bracket_target_leg_after_a_partial_manual_sell_closes_the_rest(
    tmp_path, price_feed, stub_provider,
) -> None:
    from papertrade_india import OrderStatus

    broker, clock, parent = _settled_delivery_then_intraday_bracket(
        tmp_path, price_feed, stub_provider,
    )
    broker.sell("RELIANCE", 15, product_type=ProductType.INTRADAY)

    stub_provider.set("RELIANCE", 2610.0)  # through the target
    LimitOrderWatcher(broker, interval_seconds=999,
                      auto_square_off_intraday=False).tick()

    target, stop = _bracket_children(broker, parent.id)
    assert target.status == OrderStatus.FILLED
    assert target.qty == 35
    assert target.filled_qty == 35
    assert _trades_of(broker, target.id) == [35]
    assert stop.status == OrderStatus.CANCELLED
    assert broker.get_position("RELIANCE").qty == 100
    assert broker.verify_cash_invariant()


def test_bracket_leg_is_capped_by_its_own_bracket_not_the_symbol(
    tmp_path, price_feed, stub_provider,
) -> None:
    """Two intraday brackets on one symbol share its open intraday
    balance (50 + 30). A leg of the 50-share bracket may fill at most
    what its own bracket still holds (parent fill minus what both of its
    legs sold), never the other bracket's shares, and is refused only
    when its own bracket holds nothing."""
    from dataclasses import replace

    from papertrade_india import OrderSide, OrderStatus, OrderType
    from papertrade_india.orders import state as _state

    broker, clock, a = _settled_delivery_then_intraday_bracket(
        tmp_path, price_feed, stub_provider,
    )
    b = broker.buy("RELIANCE", 30, order_type=OrderType.BRACKET,
                   stop_price=2400.0, target_price=2600.0,
                   product_type=ProductType.INTRADAY)
    assert b.status == OrderStatus.FILLED
    _, a_stop = _bracket_children(broker, a.id)
    ctx = broker._ctx

    with broker.persistence.read() as conn:
        assert _state.intraday_open_qty(ctx, conn, "RELIANCE") == 80
        # A leg asking for more than its bracket holds is shrunk to the
        # bracket's 50, not the symbol's 80.
        oversized = replace(a_stop, qty=80)
        assert _state.bracket_exit_fill_qty(ctx, conn, oversized, 80) == 50
        with pytest.raises(InsufficientSharesError):
            _state.revalidate_fill(
                ctx, conn, OrderSide.SELL, "RELIANCE", 80, 2390.0, 0.0,
                ProductType.INTRADAY, order=oversized,
            )

    # A's target sells 20 of its 50: A's legs may now take 30 together.
    with broker.persistence.transaction() as conn:
        conn.execute("UPDATE orders SET filled_qty = 20 WHERE id = ?",
                     (_bracket_children(broker, a.id)[0].id,))
    with broker.persistence.read() as conn:
        assert _state.bracket_exit_fill_qty(ctx, conn, a_stop, 50) == 30

    # A's legs have sold all 50: B's 30 open shares are not A's to sell.
    with broker.persistence.transaction() as conn:
        conn.execute("UPDATE orders SET filled_qty = 50 WHERE id = ?",
                     (_bracket_children(broker, a.id)[0].id,))
    with broker.persistence.read() as conn, \
            pytest.raises(InsufficientSharesError):
        _state.revalidate_fill(
            ctx, conn, OrderSide.SELL, "RELIANCE", 30, 2390.0, 0.0,
            ProductType.INTRADAY, order=replace(a_stop, qty=30),
        )


def test_plain_intraday_sell_may_still_sell_settled_delivery_shares(
    tmp_path, price_feed, stub_provider,
) -> None:
    """Only bracket exit legs are held to the open intraday balance; a
    plain INTRADAY sell of settled delivery shares is still accepted."""
    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _cutoff_broker(tmp_path, price_feed, clock, market_hours=False)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 10)
    clock.set(datetime(2026, 5, 25, 10, 0))
    broker.settle_due()
    sold = broker.sell("RELIANCE", 10, product_type=ProductType.INTRADAY)
    assert sold.filled_qty == 10
    assert broker.get_position("RELIANCE") is None


# ── Square-off recomputes the open intraday balance when it sells ────


def _delivery_plus_intraday_broker(tmp_path, feed, stub_provider):
    """T+1 broker with 10 settled DELIVERY and 5 open INTRADAY shares of
    RELIANCE, its clock in the square-off window."""
    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _cutoff_broker(tmp_path, feed, clock, market_hours=False)
    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 10)  # delivery
    clock.set(datetime(2026, 5, 25, 10, 0))
    broker.settle_due()
    broker.buy("RELIANCE", 5, product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 15, 16))
    return broker


def test_square_off_skips_shares_sold_after_it_read_the_exposure(
    tmp_path, stub_provider,
) -> None:
    """A user's intraday sell commits between the square-off's exposure
    read and its sale (here: while the square-off is fetching its
    price). The square-off must sell nothing rather than take delivery
    shares."""
    from papertrade_india import PriceFeed

    class _SellsDuringPriceFetch:
        """Wraps the stub: when armed, the next price fetch commits a
        competing intraday sell of the 5 shares before answering."""

        def __init__(self, inner) -> None:
            self.inner = inner
            self.broker = None
            self.armed = False

        def get_price(self, symbol):
            if self.armed:
                self.armed = False
                self.broker.sell("RELIANCE", 5,
                                 product_type=ProductType.INTRADAY)
            return self.inner.get_price(symbol)

    provider = _SellsDuringPriceFetch(stub_provider)
    feed = PriceFeed(providers=[provider], short_cache_ttl_seconds=0)
    broker = _delivery_plus_intraday_broker(tmp_path, feed, stub_provider)
    provider.broker = broker

    provider.armed = True
    assert broker.square_off_intraday() == 0
    assert broker.get_position("RELIANCE").qty == 10
    assert broker.verify_cash_invariant()


def test_overlapping_square_off_passes_sell_the_intraday_shares_once(
    tmp_path, stub_provider,
) -> None:
    """Two square-off passes both read the exposure before either sells
    (a barrier inside the price fetch holds them there). Only one may
    sell; the other finds nothing open and the delivery shares stay."""
    import threading

    from papertrade_india import OrderSide, PriceFeed

    class _BarrierProvider:
        """When a barrier is set, each thread's first price fetch waits
        on it, so both passes have read the exposure before either
        prices, let alone writes."""

        def __init__(self, inner) -> None:
            self.inner = inner
            self.barrier: threading.Barrier | None = None
            self.seen: set[int] = set()

        def get_price(self, symbol):
            b = self.barrier
            me = threading.get_ident()
            if b is not None and me not in self.seen:
                self.seen.add(me)
                b.wait(timeout=10)
            return self.inner.get_price(symbol)

    provider = _BarrierProvider(stub_provider)
    feed = PriceFeed(providers=[provider], short_cache_ttl_seconds=0)
    broker = _delivery_plus_intraday_broker(tmp_path, feed, stub_provider)

    provider.barrier = threading.Barrier(2)
    results: list[int] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(broker.square_off_intraday())
        except BaseException as e:  # noqa: BLE001 — surfaced below
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    assert sorted(results) == [0, 1]
    assert broker.get_position("RELIANCE").qty == 10
    sells = [o for o in broker.get_orders(limit=20)
             if o.side == OrderSide.SELL]
    assert len(sells) == 1 and sells[0].filled_qty == 5
    assert broker.verify_cash_invariant()


# ── reset() and pending settlements ──────────────────────────────────


def _settlement_rows(broker, account_id: str) -> int:
    with broker.persistence.read() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM pending_settlements WHERE account_id = ?",
            (account_id,),
        ).fetchone()["n"]


def test_reset_clears_pending_settlements(t1_broker) -> None:
    """A delivery buy made before a reset must not keep reducing sellable
    shares after it: intraday shares bought after the reset can be sold
    and squared off the same day."""
    t1_broker.buy("RELIANCE", 10)  # delivery, settles T+1
    assert _settlement_rows(t1_broker, t1_broker.account_id) == 1

    t1_broker.reset(initial_capital=1_000_000)

    assert _settlement_rows(t1_broker, t1_broker.account_id) == 0
    t1_broker.buy("RELIANCE", 5, product_type=ProductType.INTRADAY)
    order = t1_broker.sell("RELIANCE", 5, product_type=ProductType.INTRADAY)
    assert order.filled_qty == 5
    t1_broker.buy("RELIANCE", 3, product_type=ProductType.INTRADAY)
    assert t1_broker.square_off_intraday() == 1
    assert t1_broker.get_position("RELIANCE") is None
    assert t1_broker.verify_cash_invariant()


def test_reset_clears_every_per_account_table_and_only_this_account(
    tmp_path, price_feed,
) -> None:
    """Reset wipes orders, trades, retry keys, positions, settlements and
    the ledger (re-seeded with one opening row) for its own account. It
    keeps the event history, which records the reset itself, and never
    touches another account's rows."""
    from papertrade_india import IndiaPaperBroker

    db = tmp_path / "reset.db"

    def make(account_id: str) -> IndiaPaperBroker:
        return IndiaPaperBroker(
            initial_capital=1_000_000, db_path=db, account_id=account_id,
            price_feed=price_feed, enforce_market_hours=False,
            settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_1),
            clock=ReplayClock(start_at=datetime(2026, 5, 22, 10, 0)),
        )

    mine, other = make("mine"), make("other")
    for b in (mine, other):
        b.buy("RELIANCE", 10, idempotency_key=f"k-{b.account_id}")

    tables = ("orders", "trades", "idempotency_keys", "positions",
              "pending_settlements", "cash_movements", "events")

    def counts(account_id: str) -> dict[str, int]:
        with mine.persistence.read() as conn:
            return {
                t: conn.execute(
                    f"SELECT COUNT(*) AS n FROM {t} WHERE account_id = ?",
                    (account_id,),
                ).fetchone()["n"]
                for t in tables
            }

    other_before = counts("other")
    events_before = counts("mine")["events"]
    assert all(counts("mine")[t] > 0 for t in tables)

    mine.reset()

    after = counts("mine")
    assert {t: after[t] for t in tables[:5]} == dict.fromkeys(tables[:5], 0)
    assert after["cash_movements"] == 1  # the re-seeded opening balance
    assert after["events"] == events_before + 1  # history kept + the reset
    assert counts("other") == other_before
    assert mine.verify_cash_invariant()
    assert other.verify_cash_invariant()


# ── The intraday replay reads only what it needs ─────────────────────


def _reference_intraday_lots(broker, t_plus_1):
    """Replay every trade and split of the account, unfiltered, in time
    order (trade first at a tie): open intraday lots per symbol as
    ``(session, qty)``. Written independently of the broker's replay."""
    import json

    ctx = broker._ctx
    with broker.persistence.read() as conn:
        trades = conn.execute(
            "SELECT t.rowid AS rid, t.symbol, t.side, t.qty, t.executed_at, "
            "o.product_type FROM trades t JOIN orders o ON o.id = t.order_id "
            "WHERE t.account_id = ?", (broker.account_id,),
        ).fetchall()
        events = conn.execute(
            "SELECT rowid AS rid, payload, recorded_at FROM events "
            "WHERE account_id = ? AND event_type = 'corporate_action'",
            (broker.account_id,),
        ).fetchall()
    timeline = [(r["executed_at"], 0, r["rid"], r) for r in trades]
    for e in events:
        p = json.loads(e["payload"])
        if p.get("type") in ("split", "bonus"):
            timeline.append((e["recorded_at"], 1, e["rid"],
                             (p["symbol"], p["new_qty"] / p["old_qty"])))
    timeline.sort(key=lambda x: x[:3])
    lots: dict[str, list[list]] = {}
    for at, kind, _, item in timeline:
        if kind == 1:
            for lot in lots.get(item[0], []):
                lot[1] *= item[1]
            continue
        intraday = item["product_type"] == "intraday"
        if item["side"] == "buy":
            if intraday:
                session = ctx.calendar.session_date_for(
                    datetime.fromisoformat(at))
                lots.setdefault(item["symbol"], []).append(
                    [session, item["qty"]])
        elif intraday or not t_plus_1:
            left = item["qty"]
            open_lots = lots.get(item["symbol"], [])
            while left > 1e-9 and open_lots:
                take = min(left, open_lots[0][1])
                open_lots[0][1] -= take
                left -= take
                if open_lots[0][1] <= 1e-9:
                    open_lots.pop(0)
    return {s: [(sess, q) for sess, q in ls] for s, ls in lots.items() if ls}


@pytest.mark.parametrize("mode", [SettlementMode.T_PLUS_0,
                                  SettlementMode.T_PLUS_1])
def test_intraday_replay_matches_a_full_replay_of_a_mixed_history(
    tmp_path, price_feed, stub_provider, mode,
) -> None:
    """Delivery and intraday buys and sells over three sessions and three
    symbols, with a split in the middle: the open intraday shares (in
    total, per symbol, and carried over from earlier sessions) equal a
    replay of the whole unfiltered history. In T+0 a DELIVERY sell
    closes intraday shares first, so it must still be read."""
    from papertrade_india import IndiaPaperBroker
    from papertrade_india.orders import state as _state

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = IndiaPaperBroker(
        initial_capital=10_000_000, db_path=tmp_path / "mixed.db",
        price_feed=price_feed, enforce_market_hours=False, clock=clock,
        settlement_config=SettlementConfig(mode=mode),
    )
    intraday = ProductType.INTRADAY

    def at(day, minute):
        clock.set(datetime(2026, 5, day, 10, minute))

    at(22, 0)
    broker.buy("RELIANCE", 20)
    broker.buy("INFY", 5)
    at(25, 0)
    broker.settle_due()
    at(25, 1)
    broker.buy("RELIANCE", 10, product_type=intraday)
    at(25, 2)
    broker.sell("RELIANCE", 4, product_type=intraday)
    at(25, 3)
    broker.buy("INFY", 6, product_type=intraday)
    at(25, 4)
    broker.sell("RELIANCE", 5)  # delivery
    at(25, 5)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    at(25, 6)
    broker.buy("TCS", 3, product_type=intraday)
    at(25, 7)
    broker.sell("INFY", 2, product_type=intraday)
    at(25, 8)
    broker.buy("RELIANCE", 7)  # delivery
    at(26, 0)
    broker.buy("RELIANCE", 4, product_type=intraday)
    at(26, 1)
    broker.sell("RELIANCE", 3, product_type=intraday)

    expected = _reference_intraday_lots(
        broker, mode == SettlementMode.T_PLUS_1,
    )
    assert expected  # the history leaves intraday shares open
    current = broker._ctx.calendar.session_date_for(clock.now())
    want_open = {s: sum(q for _, q in ls) for s, ls in expected.items()}
    want_carried = {s: sum(q for sess, q in ls if sess < current)
                    for s, ls in expected.items()}
    want_carried = {s: q for s, q in want_carried.items() if q > 1e-9}
    assert want_carried  # and some of them from an earlier session

    ctx = broker._ctx
    with broker.persistence.read() as conn:
        got_open = _state._intraday_balances(ctx, conn)
        got_carried = _state._carried_over_balances(ctx, conn)
        per_symbol = {s: _state.intraday_open_qty(ctx, conn, s)
                      for s in ("RELIANCE", "INFY", "TCS", "HDFCBANK")}
    assert got_open == pytest.approx(want_open)
    assert got_carried == pytest.approx(want_carried)
    assert per_symbol == pytest.approx(
        {s: want_open.get(s, 0.0) for s in per_symbol},
    )


# ── Holiday-aware settlement dates and unsettled sale proceeds ────────


def _fixture_calendar(tmp_path, holidays=(), exchange="NSE"):
    """A calendar knowing only ``holidays`` (no bundled holiday data)."""
    from papertrade_india import NSECalendar

    empty = tmp_path / "no-holiday-files"
    empty.mkdir(exist_ok=True)
    return NSECalendar(holidays_dir=empty, exchange=exchange,
                       holidays=list(holidays))


def _cash_broker(tmp_path, price_feed, clock, *, calendar=None,
                 mode=SettlementMode.T_PLUS_1, partial=False,
                 db_name="cash.db", **kwargs):
    """A deterministic broker: no slippage, latency, rejections or book,
    so every cash movement is the trade value and its fees."""
    from papertrade_india import (
        IndiaPaperBroker,
        LatencyConfig,
        OrderBookConfig,
        PartialFillConfig,
        RejectionConfig,
        SlippageConfig,
    )

    if partial:
        pf = PartialFillConfig(enabled=True, max_pct_per_tick=0.5,
                               min_fill_qty=1)
    else:
        pf = PartialFillConfig(enabled=False)
    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / db_name,
        price_feed=price_feed,
        calendar=calendar,
        enforce_market_hours=False,
        enforce_fresh_prices=False,
        settlement_config=SettlementConfig(mode=mode),
        order_book_config=OrderBookConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
        partial_fill_config=pf,
        mark_to_bid=False,
        clock=clock,
        **kwargs,
    )


def _sell_rows(broker):
    with broker.persistence.read() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM pending_settlements WHERE side = 'sell' "
            "ORDER BY created_at",
        )]


def _cash(broker) -> float:
    return broker.get_account().cash


def _sell_after_settled_buy(broker, clock, sell_day, qty=10,
                            symbol="RELIANCE"):
    """Buy ``qty`` a week before ``sell_day`` (settled by then), then
    sell it at 11:00 on ``sell_day``. Returns the cash the sale added."""
    from datetime import timedelta

    clock.set(datetime.combine(sell_day - timedelta(days=7), time(10, 0)))
    broker.buy(symbol, qty)
    clock.set(datetime.combine(sell_day, time(11, 0)))
    broker.settle_due()
    before = _cash(broker)
    broker.sell(symbol, qty)
    return _cash(broker) - before


def test_broker_hands_its_calendar_to_the_settlement_engine(
    tmp_path, price_feed,
) -> None:
    from papertrade_india import Exchange

    clock = ReplayClock(start_at=datetime(2026, 5, 22, 10, 0))
    nse = _cash_broker(tmp_path, price_feed, clock, db_name="nse.db")
    assert nse.settlement.calendar is nse.calendar
    bse = _cash_broker(tmp_path, price_feed, clock, db_name="bse.db",
                       exchange=Exchange.BSE)
    assert bse.settlement.calendar is bse.calendar
    assert bse.settlement.calendar.exchange == "BSE"


def test_friday_sale_settles_monday(tmp_path, price_feed) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 5, 15, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock,
                          calendar=_fixture_calendar(tmp_path))
    _sell_after_settled_buy(broker, clock, date(2026, 5, 22))
    assert _sell_rows(broker)[0]["settle_on"] == "2026-05-25"


def test_sale_before_a_holiday_settles_after_it(tmp_path, price_feed) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 5, 26, 10, 0))
    broker = _cash_broker(
        tmp_path, price_feed, clock,
        calendar=_fixture_calendar(tmp_path, [date(2026, 6, 3)]),
    )
    _sell_after_settled_buy(broker, clock, date(2026, 6, 2))
    assert _sell_rows(broker)[0]["settle_on"] == "2026-06-04"
    # On the holiday the proceeds are still unsettled.
    clock.set(datetime(2026, 6, 3, 12, 0))
    assert broker.get_account().unsettled_cash > 0
    clock.set(datetime(2026, 6, 4, 9, 0))
    assert broker.get_account().unsettled_cash == 0.0


def test_friday_sale_before_a_monday_holiday_settles_tuesday(
    tmp_path, price_feed,
) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 5, 29, 10, 0))
    broker = _cash_broker(
        tmp_path, price_feed, clock,
        calendar=_fixture_calendar(tmp_path, [date(2026, 6, 8)]),
    )
    _sell_after_settled_buy(broker, clock, date(2026, 6, 5))
    assert _sell_rows(broker)[0]["settle_on"] == "2026-06-09"


def test_bse_broker_settles_on_the_bse_calendar(tmp_path, price_feed) -> None:
    import json
    from datetime import date

    from papertrade_india import Exchange, NSECalendar

    hol = tmp_path / "holidays"
    hol.mkdir()
    # BSE closed Wednesday 3 June, NSE closed Thursday 4 June.
    (hol / "bse_holidays_2026.json").write_text(
        json.dumps({"holidays": ["2026-06-03"]}))
    (hol / "nse_holidays_2026.json").write_text(
        json.dumps({"holidays": ["2026-06-04"]}))
    clock = ReplayClock(start_at=datetime(2026, 5, 26, 10, 0))
    broker = _cash_broker(
        tmp_path, price_feed, clock, exchange=Exchange.BSE,
        calendar=NSECalendar(holidays_dir=hol, exchange="BSE"),
    )
    _sell_after_settled_buy(broker, clock, date(2026, 6, 2))
    assert _sell_rows(broker)[0]["settle_on"] == "2026-06-04"


def test_delivery_buy_before_a_holiday_is_sellable_after_it(
    tmp_path, price_feed,
) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 6, 2, 10, 0))
    broker = _cash_broker(
        tmp_path, price_feed, clock,
        calendar=_fixture_calendar(tmp_path, [date(2026, 6, 3)]),
    )
    broker.buy("RELIANCE", 10)
    clock.set(datetime(2026, 6, 3, 10, 0))
    broker.settle_due()
    with pytest.raises(InsufficientSharesError):
        broker.sell("RELIANCE", 10)
    clock.set(datetime(2026, 6, 4, 10, 0))
    broker.settle_due()
    assert broker.sell("RELIANCE", 10).filled_qty == 10


def test_unsettled_cash_appears_after_a_delivery_sell(
    tmp_path, price_feed,
) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 5, 15, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock,
                          calendar=_fixture_calendar(tmp_path))
    before = broker.get_account()
    assert before.unsettled_cash == 0.0
    assert before.settled_cash == pytest.approx(before.cash)

    credited = _sell_after_settled_buy(broker, clock, date(2026, 5, 22))
    a = broker.get_account()
    assert credited > 0
    # Net of fees: exactly what the sale added to cash.
    assert a.unsettled_cash == pytest.approx(credited)
    assert a.settled_cash == pytest.approx(a.cash - credited)
    assert a.buying_power == pytest.approx(a.cash)  # still usable to buy
    assert broker.verify_cash_invariant()


def test_unsettled_cash_clears_on_the_settlement_date_without_a_watcher(
    tmp_path, price_feed,
) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 5, 15, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock,
                          calendar=_fixture_calendar(tmp_path))
    _sell_after_settled_buy(broker, clock, date(2026, 5, 22))
    clock.set(datetime(2026, 5, 24, 23, 59))  # Sunday: still pending
    assert broker.get_account().unsettled_cash > 0
    clock.set(datetime(2026, 5, 25, 0, 1))
    a = broker.get_account()
    assert a.unsettled_cash == 0.0
    assert a.settled_cash == pytest.approx(a.cash)
    # Nothing ran settle_due: the row is still pending, the read is not
    # a write.
    assert _sell_rows(broker)[0]["status"] == "pending"
    assert broker.verify_cash_invariant()


def test_unsettled_cash_clears_after_a_restart_past_the_settlement_date(
    tmp_path, price_feed,
) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 5, 15, 10, 0))
    cal = _fixture_calendar(tmp_path)
    broker = _cash_broker(tmp_path, price_feed, clock, calendar=cal)
    _sell_after_settled_buy(broker, clock, date(2026, 5, 22))
    assert broker.get_account().unsettled_cash > 0

    later = ReplayClock(start_at=datetime(2026, 5, 27, 10, 0))
    reopened = _cash_broker(tmp_path, price_feed, later, calendar=cal)
    a = reopened.get_account()
    assert a.unsettled_cash == 0.0
    assert a.settled_cash == pytest.approx(a.cash)
    assert reopened.verify_cash_invariant()


def test_unsettled_cash_clears_when_the_watcher_rolls_the_day(
    tmp_path, price_feed,
) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 5, 15, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock,
                          calendar=_fixture_calendar(tmp_path))
    _sell_after_settled_buy(broker, clock, date(2026, 5, 22))
    w = LimitOrderWatcher(broker, interval_seconds=999,
                          auto_square_off_intraday=False)
    w.tick()
    assert broker.get_account().unsettled_cash > 0
    assert _sell_rows(broker)[0]["status"] == "pending"

    clock.set(datetime(2026, 5, 25, 9, 30))
    w.tick()
    assert _sell_rows(broker)[0]["status"] == "settled"
    a = broker.get_account()
    assert a.unsettled_cash == 0.0
    assert a.settled_cash == pytest.approx(a.cash)
    assert broker.verify_cash_invariant()


def test_unsettled_proceeds_can_buy_the_same_day(tmp_path, price_feed) -> None:
    clock = ReplayClock(start_at=datetime(2026, 5, 15, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock,
                          calendar=_fixture_calendar(tmp_path))
    # Spend almost all cash on RELIANCE, a week before the sale.
    clock.set(datetime(2026, 5, 15, 10, 0))
    broker.buy("RELIANCE", 390)  # ₹975,000 plus fees
    clock.set(datetime(2026, 5, 22, 11, 0))
    broker.settle_due()
    cash_before_sale = _cash(broker)
    assert cash_before_sale < 30_000

    broker.sell("RELIANCE", 100)
    credited = _cash(broker) - cash_before_sale
    # A ₹200,000 buy is only possible with the unsettled proceeds.
    order = broker.buy("TCS", 50)
    assert order.filled_qty == 50
    a = broker.get_account()
    assert a.unsettled_cash == pytest.approx(credited)
    # The proceeds were spent: nothing is withdrawable.
    assert a.cash < a.unsettled_cash
    assert a.settled_cash == 0.0
    assert broker.verify_cash_invariant()


def test_intraday_sell_has_no_unsettled_cash(tmp_path, price_feed) -> None:
    clock = ReplayClock(start_at=datetime(2026, 5, 22, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock,
                          calendar=_fixture_calendar(tmp_path))
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    broker.sell("RELIANCE", 10, product_type=ProductType.INTRADAY)
    a = broker.get_account()
    assert a.unsettled_cash == 0.0
    assert a.settled_cash == pytest.approx(a.cash)
    assert broker.verify_cash_invariant()


def test_t_plus_0_sell_has_no_unsettled_cash(tmp_path, price_feed) -> None:
    clock = ReplayClock(start_at=datetime(2026, 5, 22, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock,
                          calendar=_fixture_calendar(tmp_path),
                          mode=SettlementMode.T_PLUS_0)
    broker.buy("RELIANCE", 10)
    broker.sell("RELIANCE", 10)
    a = broker.get_account()
    assert a.unsettled_cash == 0.0
    assert a.settled_cash == pytest.approx(a.cash)
    assert broker.verify_cash_invariant()


def test_reset_clears_unsettled_cash(tmp_path, price_feed) -> None:
    from datetime import date

    clock = ReplayClock(start_at=datetime(2026, 5, 15, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock,
                          calendar=_fixture_calendar(tmp_path))
    _sell_after_settled_buy(broker, clock, date(2026, 5, 22))
    assert broker.get_account().unsettled_cash > 0
    broker.reset(initial_capital=500_000)
    a = broker.get_account()
    assert a.unsettled_cash == 0.0
    assert a.settled_cash == pytest.approx(500_000)
    assert broker.verify_cash_invariant()


def test_partially_filled_limit_sell_counts_every_slice(
    tmp_path, price_feed,
) -> None:
    from papertrade_india import OrderType

    clock = ReplayClock(start_at=datetime(2026, 5, 15, 10, 0))
    broker = _cash_broker(tmp_path, price_feed, clock, partial=True,
                          calendar=_fixture_calendar(tmp_path))
    broker.buy("RELIANCE", 20)
    clock.set(datetime(2026, 5, 22, 11, 0))
    broker.settle_due()
    before = _cash(broker)
    order = broker.sell("RELIANCE", 20, order_type=OrderType.LIMIT,
                        limit_price=2500.0)
    w = LimitOrderWatcher(broker, interval_seconds=999,
                          auto_square_off_intraday=False)
    for _ in range(20):  # half of what is left per tick
        if broker.get_order(order.id).filled_qty >= 20:
            break
        w.tick()
    assert broker.get_order(order.id).filled_qty == 20
    assert len(_sell_rows(broker)) >= 2  # one row per filled slice
    a = broker.get_account()
    assert a.unsettled_cash == pytest.approx(a.cash - before)
    assert broker.verify_cash_invariant()
