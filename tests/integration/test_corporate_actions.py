"""Tests for corporate-action handling: splits and cash dividends."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.integration


# ── Splits ────────────────────────────────────────────────────────────


def test_two_for_one_split_doubles_qty_halves_avg(broker, stub_provider):
    """2:1 split: 10 @ ₹2000 → 20 @ ₹1000. Cost basis preserved."""
    stub_provider.set("RELIANCE", 2000)
    buy = broker.buy("RELIANCE", 10)
    pre = broker.get_position("RELIANCE")
    pre_basis = pre.qty * pre.avg_cost  # qty * avg_cost = full basis

    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)

    post = broker.get_position("RELIANCE")
    assert post.qty == pytest.approx(20.0)
    assert post.avg_cost == pytest.approx(pre.avg_cost / 2)
    # Total basis preserved.
    assert post.qty * post.avg_cost == pytest.approx(pre_basis)
    # Realized P&L unchanged (split is cash-neutral).
    assert broker.get_account().realized_pl_total == 0
    # Cash unchanged.
    expected_cash = 1_000_000 - 10 * 2000 - buy.fees_paid
    assert broker.get_account().cash == pytest.approx(expected_cash)


def test_one_for_one_bonus_is_two_for_one_split(broker, stub_provider):
    """A 1:1 bonus issue (one new share per share held) is the same math
    as a 2:1 split."""
    stub_provider.set("INFY", 1500)
    buy = broker.buy("INFY", 5)
    pre = broker.get_position("INFY")
    pre_basis = pre.qty * pre.avg_cost  # = 5*1500 + buy_fees

    broker.apply_split("INFY", ratio_num=2, ratio_den=1, notes="1:1 bonus")
    pos = broker.get_position("INFY")

    assert pos.qty == pytest.approx(10.0)
    # Avg cost halves; total basis preserved.
    assert pos.avg_cost == pytest.approx(pre.avg_cost / 2, abs=0.01)
    assert pos.qty * pos.avg_cost == pytest.approx(pre_basis, abs=0.01)
    # Free shares: extra qty came at zero marginal cost (the
    # buy.fees_paid is already inside pre_basis).
    assert buy.fees_paid > 0  # sanity


def test_reverse_split_collapses_qty(broker, stub_provider):
    """1:5 reverse split: 100 @ ₹10 → 20 @ ₹50."""
    stub_provider.set("PENNY", 10)
    broker.buy("PENNY", 100)
    broker.apply_split("PENNY", ratio_num=1, ratio_den=5)
    pos = broker.get_position("PENNY")
    assert pos.qty == pytest.approx(20.0)
    # avg_cost was ~10 (plus tiny buy fees); after 1:5 reverse → ~50.
    assert pos.avg_cost > 49


def test_split_without_holding_records_action_only(broker):
    """A split on an unheld symbol records the audit row without error."""
    action_id = broker.apply_split("UNHELD", ratio_num=2, ratio_den=1)
    assert action_id is not None
    assert broker.get_position("UNHELD") is None


def test_split_invalid_ratio_raises(broker):
    with pytest.raises(ValueError):
        broker.apply_split("RELIANCE", ratio_num=0)
    with pytest.raises(ValueError):
        broker.apply_split("RELIANCE", ratio_num=2, ratio_den=-1)


def test_split_does_not_violate_cash_invariant(broker, stub_provider):
    stub_provider.set("RELIANCE", 1000)
    broker.buy("RELIANCE", 4)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    assert broker.verify_cash_invariant()


# ── Dividends ────────────────────────────────────────────────────────


def test_dividend_credits_cash_proportionally(broker, stub_provider):
    """Dividend ₹50/share × 10 shares = ₹500 credit."""
    stub_provider.set("ITC", 400)
    broker.buy("ITC", 10)
    cash_before = broker.get_account().cash
    broker.apply_dividend("ITC", amount_per_share=50.0)
    cash_after = broker.get_account().cash
    assert cash_after - cash_before == pytest.approx(500.0)


def test_dividend_records_ledger_row(broker, stub_provider):
    stub_provider.set("ITC", 400)
    broker.buy("ITC", 10)
    broker.apply_dividend("ITC", amount_per_share=12.5, notes="Q4 FY26")
    # Most recent ledger row should be the dividend.
    movements = broker.get_cash_movements()
    div = next(m for m in movements if m.reason == "dividend")
    assert div.amount == pytest.approx(125.0)
    assert div.symbol == "ITC"
    assert div.notes is not None
    assert "12.5" in div.notes


def test_dividend_when_no_holding_records_no_credit(broker):
    """Dividend on an unheld symbol is recorded for audit but credits
    nothing — no shares to pay dividends on."""
    cash_before = broker.get_account().cash
    broker.apply_dividend("UNHELD", amount_per_share=10.0)
    cash_after = broker.get_account().cash
    assert cash_after == cash_before


def test_dividend_does_not_violate_cash_invariant(broker, stub_provider):
    stub_provider.set("ITC", 400)
    broker.buy("ITC", 5)
    broker.apply_dividend("ITC", amount_per_share=10.0)
    assert broker.verify_cash_invariant()


def test_invalid_dividend_amount_raises(broker):
    with pytest.raises(ValueError):
        broker.apply_dividend("RELIANCE", amount_per_share=0)
    with pytest.raises(ValueError):
        broker.apply_dividend("RELIANCE", amount_per_share=-5.0)


def test_dividend_does_not_change_realized_pl(broker, stub_provider):
    """Dividends are income, not P&L — they don't roll into
    ``realized_pl_total`` (which is reserved for trading P&L)."""
    stub_provider.set("ITC", 400)
    broker.buy("ITC", 10)
    pl_before = broker.get_account().realized_pl_total
    broker.apply_dividend("ITC", amount_per_share=20.0)
    pl_after = broker.get_account().realized_pl_total
    assert pl_after == pl_before


# ── Combined: split → dividend ──────────────────────────────────────


def test_dividend_after_split_uses_post_split_qty(broker, stub_provider):
    """A dividend declared after a split pays on the post-split share count."""
    stub_provider.set("RELIANCE", 2000)
    broker.buy("RELIANCE", 10)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    cash_before = broker.get_account().cash
    broker.apply_dividend("RELIANCE", amount_per_share=5.0)
    cash_after = broker.get_account().cash
    # Post-split qty = 20; dividend = 20 * 5 = ₹100.
    assert cash_after - cash_before == pytest.approx(100.0)


# ── Splits and bonuses while intraday shares are open ─────────────────


def _intraday_broker(tmp_path, price_feed, clock, account_id="ca"):
    """T+1 broker with exact prices on a replay clock (no session rules)."""
    from papertrade_india import (
        IndiaPaperBroker,
        LatencyConfig,
        OrderBookConfig,
        RejectionConfig,
        SettlementConfig,
        SettlementMode,
        SlippageConfig,
    )

    return IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "ca_intraday.db",
        account_id=account_id,
        price_feed=price_feed,
        enforce_market_hours=False,
        enforce_fresh_prices=False,
        clock=clock,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_1),
        order_book_config=OrderBookConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
    )


def _settled_delivery(broker, clock, symbol, qty):
    """Buy ``qty`` DELIVERY shares on Fri 22 May and settle them by Mon."""
    from datetime import datetime

    clock.set(datetime(2026, 5, 22, 10, 0))
    broker.buy(symbol, qty)
    clock.set(datetime(2026, 5, 25, 10, 0))
    broker.settle_due()


def test_forward_split_scales_open_intraday_shares(
    tmp_path, price_feed, stub_provider,
):
    """10 intraday shares become 20 in a 2:1 split; all 20 are squared
    off, none silently turn deliverable."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    _settled_delivery(broker, clock, "RELIANCE", 4)
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 10, 5))
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    assert broker.get_position("RELIANCE").qty == pytest.approx(28)

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == pytest.approx(8)
    assert broker.square_off_intraday() == 0


def test_reverse_split_scales_open_intraday_shares(
    tmp_path, price_feed, stub_provider,
):
    """10 intraday + 10 delivery shares, then a 1:2 reverse split: 5 of
    the 10 remaining shares are intraday, and the square-off must not
    sell the 5 delivery shares."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    _settled_delivery(broker, clock, "RELIANCE", 10)
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 10, 5))
    broker.apply_split("RELIANCE", ratio_num=1, ratio_den=2)
    assert broker.get_position("RELIANCE").qty == pytest.approx(10)

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == pytest.approx(5)


def test_bonus_scales_open_intraday_shares(tmp_path, price_feed, stub_provider):
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    _settled_delivery(broker, clock, "INFY", 2)
    broker.buy("INFY", 6, product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 10, 5))
    broker.apply_bonus("INFY", ratio_num=1, ratio_den=2)  # 1 new per 2 held
    assert broker.get_position("INFY").qty == pytest.approx(12)

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("INFY").qty == pytest.approx(3)


def test_intraday_bought_after_a_split_is_not_rescaled(
    tmp_path, price_feed, stub_provider,
):
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    _settled_delivery(broker, clock, "RELIANCE", 4)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)  # 4 -> 8
    clock.set(datetime(2026, 5, 25, 10, 5))
    broker.buy("RELIANCE", 3, product_type=ProductType.INTRADAY)

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == pytest.approx(8)


def test_trade_and_split_at_the_same_instant_replay_the_trade_first(
    tmp_path, price_feed, stub_provider,
):
    """With a frozen clock a buy and a split can share a timestamp. The
    split records the last trade it saw, so the buy committed before it
    is rescaled (and a buy committed after it is not; see the tests
    below)."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    _settled_delivery(broker, clock, "RELIANCE", 4)
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)  # same instant

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == pytest.approx(8)


def test_split_applied_on_another_account_does_not_rescale_this_one(
    tmp_path, price_feed, stub_provider,
):
    """Splits are applied per account (only the calling account's
    position is rescaled), so another account's split must not change
    this account's open intraday shares."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    mine = _intraday_broker(tmp_path, price_feed, clock, account_id="mine")
    other = _intraday_broker(tmp_path, price_feed, clock, account_id="other")
    _settled_delivery(mine, clock, "RELIANCE", 4)
    mine.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    other.buy("RELIANCE", 1, product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 10, 5))
    other.apply_split("RELIANCE", ratio_num=2, ratio_den=1)

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert mine.square_off_intraday() == 1
    assert mine.get_position("RELIANCE").qty == pytest.approx(4)


def test_intraday_buy_after_a_split_at_the_same_instant_is_not_rescaled(
    tmp_path, price_feed, stub_provider,
):
    """Split-then-buy at one frozen instant: the split happened before
    the buy, so the 10 intraday shares stay 10 and the square-off leaves
    all 200 delivery shares alone."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    _settled_delivery(broker, clock, "RELIANCE", 100)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)  # 100 -> 200
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    assert broker.get_position("RELIANCE").qty == pytest.approx(210)

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == pytest.approx(200)


def test_buy_split_and_sell_at_one_instant_replay_in_commit_order(
    tmp_path, price_feed, stub_provider,
):
    """Buy 10 intraday, split 2:1, sell 5 intraday, all at one instant:
    15 intraday shares are left open (20 after the split, minus 5), not
    10 (sell first, then double)."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock
    from papertrade_india.orders import state as _state

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    _settled_delivery(broker, clock, "RELIANCE", 4)
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)  # 14 -> 28
    broker.sell("RELIANCE", 5, product_type=ProductType.INTRADAY)
    with broker.persistence.read() as conn:
        assert _state.intraday_open_qty(
            broker._ctx, conn, "RELIANCE",
        ) == pytest.approx(15)

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == pytest.approx(8)


def test_split_from_before_a_reset_does_not_rescale_later_intraday_shares(
    tmp_path, price_feed, stub_provider,
):
    """A backtest re-run on the same account with an earlier clock: the
    first run's split (dated after the second run's trades) belongs to
    history the reset wiped and must not double the new intraday buy."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    first = _intraday_broker(
        tmp_path, price_feed, ReplayClock(datetime(2026, 3, 2, 10, 0)),
    )
    first.buy("RELIANCE", 100)
    first.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    first.sell("RELIANCE", 10, product_type=ProductType.INTRADAY)
    first.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    first.reset(initial_capital=1_000_000)

    clock = ReplayClock(datetime(2026, 1, 30, 10, 0))
    second = _intraday_broker(tmp_path, price_feed, clock)
    second.buy("RELIANCE", 100)
    clock.set(datetime(2026, 2, 2, 10, 0))
    second.settle_due()
    second.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    assert second.get_position("RELIANCE").qty == pytest.approx(110)

    clock.set(datetime(2026, 2, 2, 15, 16))
    assert second.square_off_intraday() == 1
    assert second.get_position("RELIANCE").qty == pytest.approx(100)


def test_intraday_buy_before_a_split_is_rescaled_when_a_later_buy_is_stamped_earlier(
    tmp_path, price_feed, stub_provider,
):
    """A replay clock rewound without a reset: buy A (10 intraday) at
    10:00, a 2:1 split, then buy B (3 intraday) stamped 09:00. B replays
    first by timestamp, but A committed before the split and B after it,
    so A counts 20 and B 3: 23 intraday shares, not 13."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock
    from papertrade_india.orders import state as _state

    broker = _intraday_broker(
        tmp_path, price_feed, ReplayClock(datetime(2026, 5, 25, 10, 0)),
    )
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)  # 10 -> 20
    rewound = _intraday_broker(
        tmp_path, price_feed, ReplayClock(datetime(2026, 5, 25, 9, 0)),
    )
    rewound.buy("RELIANCE", 3, product_type=ProductType.INTRADAY)
    assert rewound.get_position("RELIANCE").qty == pytest.approx(23)
    with rewound.persistence.read() as conn:
        assert _state.intraday_open_qty(
            rewound._ctx, conn, "RELIANCE",
        ) == pytest.approx(23)


def test_rewound_clock_replay_keeps_a_sale_in_the_units_it_was_made_in(
    tmp_path, price_feed, stub_provider,
):
    """Buy 10 and sell 4 intraday at 10:00, split 2:1 (6 -> 12), then a
    buy of 3 stamped 09:00 by a rewound clock. The sale was made in
    pre-split shares and the late-stamped buy in post-split shares:
    12 + 3 = 15 intraday shares are open."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock
    from papertrade_india.orders import state as _state

    broker = _intraday_broker(
        tmp_path, price_feed, ReplayClock(datetime(2026, 5, 25, 10, 0)),
    )
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    broker.sell("RELIANCE", 4, product_type=ProductType.INTRADAY)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)  # 6 -> 12
    rewound = _intraday_broker(
        tmp_path, price_feed, ReplayClock(datetime(2026, 5, 25, 9, 0)),
    )
    rewound.buy("RELIANCE", 3, product_type=ProductType.INTRADAY)
    assert rewound.get_position("RELIANCE").qty == pytest.approx(15)
    with rewound.persistence.read() as conn:
        assert _state.intraday_open_qty(
            rewound._ctx, conn, "RELIANCE",
        ) == pytest.approx(15)


def test_split_event_with_an_unnormalized_symbol_still_rescales(
    tmp_path, price_feed, stub_provider,
):
    """A split event stored before symbols were normalized names the
    symbol in lower case (and, being old, records no trade mark). It
    still rescales the open intraday shares now keyed in upper case."""
    import json
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 22, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    _settled_delivery(broker, clock, "RELIANCE", 4)
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    with broker.persistence.transaction() as conn:
        conn.execute(
            "INSERT INTO events (id, account_id, event_type, payload, "
            "recorded_at) VALUES ('oldsplit', ?, 'corporate_action', ?, ?)",
            (broker.account_id,
             json.dumps({"type": "split", "symbol": "reliance",
                         "ratio_num": 2, "ratio_den": 1,
                         "old_qty": 14, "new_qty": 28}),
             datetime(2026, 5, 25, 10, 5).isoformat()),
        )
        conn.execute(
            "UPDATE positions SET qty = 28 "
            "WHERE account_id = ? AND symbol = 'RELIANCE'",
            (broker.account_id,),
        )

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == pytest.approx(8)


# ── Splits and bonuses with T+1 delivery buys still unsettled ─────────


def _unsettled(broker, symbol):
    with broker.persistence.read() as conn:
        return broker.settlement.unsettled_buy_qty(
            conn, account_id=broker.account_id, symbol=symbol,
            as_of=broker.clock.now().date(),
        )


def test_forward_split_rescales_unsettled_delivery_buys(
    tmp_path, price_feed, stub_provider,
):
    """Buy 100 for delivery today, split 2:1: all 200 shares are still
    undelivered, so no delivery sell may take any of them."""
    from datetime import datetime

    from papertrade_india import InsufficientSharesError
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 25, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    broker.buy("RELIANCE", 100)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    assert broker.get_position("RELIANCE").qty == pytest.approx(200)
    assert _unsettled(broker, "RELIANCE") == pytest.approx(200)
    with pytest.raises(InsufficientSharesError):
        broker.sell("RELIANCE", 1)

    clock.set(datetime(2026, 5, 26, 10, 0))
    broker.settle_due()
    assert broker.sell("RELIANCE", 200).filled_qty == pytest.approx(200)


def test_reverse_split_rescales_unsettled_delivery_buys(
    tmp_path, price_feed, stub_provider,
):
    """100 unsettled delivery + 10 intraday shares, then a 1:2 reverse
    split: 50 unsettled and 5 intraday remain, and the square-off can
    still close the 5 intraday shares."""
    from datetime import datetime

    from papertrade_india import ProductType
    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 25, 10, 0))
    broker = _intraday_broker(tmp_path, price_feed, clock)
    broker.buy("RELIANCE", 100)
    broker.buy("RELIANCE", 10, product_type=ProductType.INTRADAY)
    clock.set(datetime(2026, 5, 25, 10, 5))
    broker.apply_split("RELIANCE", ratio_num=1, ratio_den=2)
    assert broker.get_position("RELIANCE").qty == pytest.approx(55)
    assert _unsettled(broker, "RELIANCE") == pytest.approx(50)

    clock.set(datetime(2026, 5, 25, 15, 16))
    assert broker.square_off_intraday() == 1
    assert broker.get_position("RELIANCE").qty == pytest.approx(50)


def test_split_rescales_only_this_accounts_unsettled_buys(
    tmp_path, price_feed, stub_provider,
):
    from datetime import datetime

    from papertrade_india.infrastructure.clock import ReplayClock

    clock = ReplayClock(datetime(2026, 5, 25, 10, 0))
    mine = _intraday_broker(tmp_path, price_feed, clock, account_id="mine")
    other = _intraday_broker(tmp_path, price_feed, clock, account_id="other")
    mine.buy("RELIANCE", 10)
    other.buy("RELIANCE", 10)
    mine.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    assert _unsettled(mine, "RELIANCE") == pytest.approx(20)
    assert _unsettled(other, "RELIANCE") == pytest.approx(10)


# ── Resting orders when a split or bonus takes effect ─────────────────


def _resting_broker(tmp_path, price_feed, account_id="rest"):
    """T+0 broker, exact prices, partial fills of half the order per tick."""
    from papertrade_india import (
        IndiaPaperBroker,
        LatencyConfig,
        OrderBookConfig,
        PartialFillConfig,
        RejectionConfig,
        SettlementConfig,
        SettlementMode,
        SlippageConfig,
    )

    return IndiaPaperBroker(
        initial_capital=10_000_000,
        db_path=tmp_path / "resting.db",
        account_id=account_id,
        price_feed=price_feed,
        enforce_market_hours=False,
        enforce_fresh_prices=False,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        order_book_config=OrderBookConfig(enabled=False),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
        partial_fill_config=PartialFillConfig(
            enabled=True, max_pct_per_tick=0.5, min_fill_qty=1),
        mark_to_bid=False,
    )


def _place_resting_orders(broker, stub_provider):
    """Every kind of open order on RELIANCE, plus one on INFY.

    Returns ``(ids_on_reliance, partial_id, infy_id)``."""
    from papertrade_india import LimitOrderWatcher, OrderType, ProductType

    stub_provider.set("RELIANCE", 2500.0)
    broker.buy("RELIANCE", 100)
    # A limit buy that fills half on one tick, then rests.
    partial = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                         limit_price=2500.0)
    LimitOrderWatcher(broker, interval_seconds=999,
                      auto_square_off_intraday=False).tick()
    assert broker.get_order(partial.id).status.value == "partially_filled"
    ids = [partial.id]
    ids.append(broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                          limit_price=2000.0).id)
    ids.append(broker.sell("RELIANCE", 5, order_type=OrderType.LIMIT,
                           limit_price=3000.0).id)
    ids.append(broker.sell("RELIANCE", 5, order_type=OrderType.STOP_MARKET,
                           stop_price=2000.0).id)
    ids.append(broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                          limit_price=2000.0, time_in_force="GTT").id)
    ids.append(broker.buy("RELIANCE", 5, time_in_force="AMO").id)
    # A bracket waiting on its limit entry: parent and two dormant legs.
    resting_bracket = broker.buy(
        "RELIANCE", 4, order_type=OrderType.BRACKET, limit_price=2000.0,
        stop_price=1900.0, target_price=2200.0)
    # A bracket whose market entry filled: two live exit legs.
    live_bracket = broker.buy(
        "RELIANCE", 6, order_type=OrderType.BRACKET, stop_price=2300.0,
        target_price=2800.0, product_type=ProductType.INTRADAY)
    assert broker.get_order(live_bracket.id).status.value == "filled"
    with broker.persistence.read() as conn:
        for parent in (resting_bracket.id, live_bracket.id):
            ids.extend(r["id"] for r in conn.execute(
                "SELECT id FROM orders WHERE parent_order_id = ?", (parent,)))
    ids.append(resting_bracket.id)
    infy = broker.buy("INFY", 2, order_type=OrderType.LIMIT,
                      limit_price=1500.0)
    return ids, partial.id, infy.id


def test_split_cancels_every_resting_order_on_the_symbol(
    tmp_path, price_feed, stub_provider,
):
    """Unexecuted orders are cancelled when a split takes effect: every
    open order on the symbol, any type, ends CANCELLED with a reason
    naming the action and its own order_cancelled event. A partially
    filled order keeps what it filled; other symbols are untouched."""
    broker = _resting_broker(tmp_path, price_feed)
    ids, partial_id, infy_id = _place_resting_orders(broker, stub_provider)
    assert len(ids) == 11
    with broker.persistence.read() as conn:
        partial_before = dict(conn.execute(
            "SELECT filled_qty, filled_avg_price, fees_paid FROM orders "
            "WHERE id = ?", (partial_id,)).fetchone())
        trades_before = conn.execute(
            "SELECT * FROM trades ORDER BY rowid").fetchall()
    broker._book_sim._queue[("RELIANCE", "buy", 2000.0)] = 50
    broker._book_sim._queue[("INFY", "buy", 1500.0)] = 70

    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)

    for oid in ids:
        order = broker.get_order(oid)
        assert order.status.value == "cancelled", oid
        assert order.cancelled_at is not None
        assert order.rejection_reason == "cancelled by 2:1 split"
    events = broker.get_events(event_types=("order_cancelled",))
    assert sorted(e.order_id for e in events) == sorted(ids)
    assert all(e.payload["reason"] == "corporate_action" for e in events)
    with broker.persistence.read() as conn:
        assert dict(conn.execute(
            "SELECT filled_qty, filled_avg_price, fees_paid FROM orders "
            "WHERE id = ?", (partial_id,)).fetchone()) == partial_before
        assert conn.execute(
            "SELECT * FROM trades ORDER BY rowid").fetchall() == trades_before
    assert broker.get_order(infy_id).status.value == "pending"
    assert broker._book_sim._queue == {("INFY", "buy", 1500.0): 70}
    assert broker.verify_cash_invariant()


def test_no_order_fills_after_a_split_cancelled_it(
    tmp_path, price_feed, stub_provider,
):
    """A watcher tick at prices that would have filled or triggered the
    old orders fills nothing on the split symbol."""
    from papertrade_india import LimitOrderWatcher

    broker = _resting_broker(tmp_path, price_feed)
    _place_resting_orders(broker, stub_provider)
    broker.apply_split("RELIANCE", ratio_num=2, ratio_den=1)

    def reliance_trades():
        with broker.persistence.read() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM trades WHERE symbol = 'RELIANCE'"
            ).fetchone()[0]

    trades_before = reliance_trades()
    position = broker.get_position("RELIANCE").qty
    for price in (1000.0, 1800.0, 3500.0):
        stub_provider.set("RELIANCE", price)
        LimitOrderWatcher(broker, interval_seconds=999,
                          auto_square_off_intraday=False).tick()
        broker.fire_amo_orders()

    assert reliance_trades() == trades_before
    assert broker.get_position("RELIANCE").qty == pytest.approx(position)


def test_bonus_cancels_resting_orders_on_the_symbol(
    tmp_path, price_feed, stub_provider,
):
    broker = _resting_broker(tmp_path, price_feed)
    ids, _, infy_id = _place_resting_orders(broker, stub_provider)

    broker.apply_bonus("RELIANCE", ratio_num=1, ratio_den=1)

    for oid in ids:
        order = broker.get_order(oid)
        assert order.status.value == "cancelled", oid
        assert order.rejection_reason == "cancelled by 1:1 bonus"
    assert broker.get_order(infy_id).status.value == "pending"


def test_split_cancels_resting_orders_without_a_holding(
    broker, stub_provider,
):
    """A resting buy on a symbol the account does not hold is just as
    wrong by the split factor, and is cancelled too."""
    from papertrade_india import OrderType

    order = broker.buy("TCS", 5, order_type=OrderType.LIMIT,
                       limit_price=3000.0)
    broker.apply_split("TCS", ratio_num=5, ratio_den=1)
    after = broker.get_order(order.id)
    assert after.status.value == "cancelled"
    assert after.rejection_reason == "cancelled by 5:1 split"
    assert [e.order_id for e in broker.get_events(
        event_types=("order_cancelled",))] == [order.id]


def test_split_leaves_another_accounts_orders_alone(
    tmp_path, price_feed, stub_provider,
):
    from papertrade_india import OrderType

    mine = _resting_broker(tmp_path, price_feed, account_id="mine")
    other = _resting_broker(tmp_path, price_feed, account_id="other")
    theirs = other.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                       limit_price=2000.0)
    mine.buy("RELIANCE", 5, order_type=OrderType.LIMIT, limit_price=2000.0)
    mine.apply_split("RELIANCE", ratio_num=2, ratio_den=1)
    assert other.get_order(theirs.id).status.value == "pending"


def test_rights_and_dividends_cancel_no_order(broker, stub_provider):
    from papertrade_india import OrderType

    broker.buy("RELIANCE", 10)
    resting = broker.buy("RELIANCE", 5, order_type=OrderType.LIMIT,
                         limit_price=2000.0)
    broker.apply_rights("RELIANCE", ratio_num=1, ratio_den=5,
                        subscription_price=2000.0, subscribe=True)
    broker.apply_dividend("RELIANCE", amount_per_share=10.0)
    assert broker.get_order(resting.id).status.value == "pending"
