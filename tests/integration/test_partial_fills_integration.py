"""Integration tests for partial fills against a real broker + watcher."""

from __future__ import annotations

import pytest

from papertrade_india import (
    IndiaPaperBroker,
    LimitOrderWatcher,
    OrderStatus,
    OrderType,
    PartialFillConfig,
)

pytestmark = pytest.mark.integration


def _broker_with_partials(tmp_path, price_feed, cap: int):
    return IndiaPaperBroker(
        initial_capital=10_000_000,
        db_path=tmp_path / "partial.db",
        account_id="partial",
        price_feed=price_feed,
        partial_fill_config=PartialFillConfig(enabled=True, max_per_tick=cap),
        enforce_market_hours=False,
    )


def test_limit_buy_partially_fills_across_ticks(tmp_path, price_feed, stub_provider):
    """A 10-share buy with cap=3 fills 3 + 3 + 3 + 1 over 4 ticks."""
    stub_provider.set("RELIANCE", 1000)
    broker = _broker_with_partials(tmp_path, price_feed, cap=3)

    order = broker.buy(
        "RELIANCE", 10,
        order_type=OrderType.LIMIT, limit_price=1000.0,
    )
    assert order.status == OrderStatus.PENDING

    watcher = LimitOrderWatcher(broker, interval_seconds=999)

    # Tick 1: fills 3 shares. Status flips to PARTIALLY_FILLED.
    fills = watcher.tick()
    assert fills == 1
    after = broker.get_order(order.id)
    assert after.status == OrderStatus.PARTIALLY_FILLED
    assert after.filled_qty == 3
    pos = broker.get_position("RELIANCE")
    assert pos is not None and pos.qty == 3

    # Tick 2 + 3: fills 3 + 3.
    watcher.tick()
    watcher.tick()
    after = broker.get_order(order.id)
    assert after.filled_qty == 9
    assert after.status == OrderStatus.PARTIALLY_FILLED

    # Tick 4: fills the last 1 share. Order is FILLED.
    watcher.tick()
    after = broker.get_order(order.id)
    assert after.status == OrderStatus.FILLED
    assert after.filled_qty == 10
    assert broker.get_position("RELIANCE").qty == 10


def test_partial_fill_avg_price_is_volume_weighted(
    tmp_path, price_feed, stub_provider,
):
    """When the price moves between slices, ``filled_avg_price`` should
    be volume-weighted across slices.

    Concretely: 4-share buy at limit 1000, cap=2.
      - Tick 1: market at 1000, fill 2 @ 1000.
      - Tick 2: market drops to 950 (still <= limit). The watcher's
        cross-check (``price <= limit_price``) is satisfied at 950, so
        the slice fills at 950. Volume-weighted avg: (2*1000 + 2*950)/4 = 975.
    """
    stub_provider.set("RELIANCE", 1000)
    broker = _broker_with_partials(tmp_path, price_feed, cap=2)

    order = broker.buy(
        "RELIANCE", 4,
        order_type=OrderType.LIMIT, limit_price=1000.0,
    )

    watcher = LimitOrderWatcher(broker, interval_seconds=999)
    watcher.tick()  # fill 2 @ 1000

    stub_provider.set("RELIANCE", 950)
    watcher.tick()  # fill 2 @ 950 (price below limit; watcher fills at last)

    after = broker.get_order(order.id)
    assert after.status == OrderStatus.FILLED
    assert after.filled_qty == 4
    # Volume-weighted across the two slices.
    assert after.filled_avg_price == pytest.approx(975.0)


def test_cancel_partially_filled_order(tmp_path, price_feed, stub_provider):
    """A PARTIALLY_FILLED order can be cancelled. Already-filled qty
    stays in the position; the rest is dropped."""
    stub_provider.set("RELIANCE", 1000)
    broker = _broker_with_partials(tmp_path, price_feed, cap=3)

    order = broker.buy(
        "RELIANCE", 10,
        order_type=OrderType.LIMIT, limit_price=1000.0,
    )
    LimitOrderWatcher(broker, interval_seconds=999).tick()
    assert broker.get_order(order.id).status == OrderStatus.PARTIALLY_FILLED

    # Cancel mid-way.
    assert broker.cancel_order(order.id) is True

    after = broker.get_order(order.id)
    assert after.status == OrderStatus.CANCELLED
    assert after.filled_qty == 3  # what was already filled stays
    pos = broker.get_position("RELIANCE")
    assert pos is not None and pos.qty == 3  # 7 unfilled shares dropped


def test_cancelled_lot_buy_leaves_an_odd_holding_that_sells_in_full(
    tmp_path, price_feed, stub_provider,
):
    """A 25-lot buy that filled 3 shares in a slice and was then
    cancelled leaves 3 shares, not a lot multiple. Selling all of them
    is allowed; selling part of them is not."""
    from papertrade_india import (
        Exchange,
        LotSizeViolation,
        SettlementConfig,
        SettlementMode,
    )

    stub_provider.set("RELIANCE", 1000)
    broker = IndiaPaperBroker(
        initial_capital=10_000_000,
        db_path=tmp_path / "odd_lot.db",
        account_id="partial",
        price_feed=price_feed,
        partial_fill_config=PartialFillConfig(enabled=True, max_per_tick=3),
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        enforce_market_hours=False,
    )
    with broker.persistence.transaction() as conn:
        broker.symbol_master.upsert(conn, symbol="RELIANCE",
                                    exchange=Exchange.NSE, lot_size=25)
    order = broker.buy("RELIANCE", 25, order_type=OrderType.LIMIT,
                       limit_price=1000.0)
    LimitOrderWatcher(broker, interval_seconds=999).tick()
    assert broker.get_order(order.id).filled_qty == 3
    assert broker.cancel_order(order.id) is True

    with pytest.raises(LotSizeViolation, match="whole holding of 3"):
        broker.sell("RELIANCE", 2)
    sell = broker.sell("RELIANCE", 3)
    assert sell.status == OrderStatus.FILLED
    assert broker.get_position("RELIANCE") is None


def test_cancel_all_orders_stops_partial_remainders(
    tmp_path, price_feed, stub_provider,
):
    """``cancel_all_orders`` must reach a PARTIALLY_FILLED remainder too,
    leaving the shares already bought, their fees and the trades alone."""
    stub_provider.set("RELIANCE", 1000)
    broker = _broker_with_partials(tmp_path, price_feed, cap=3)
    partial = broker.buy("RELIANCE", 10, order_type=OrderType.LIMIT,
                         limit_price=1000.0)
    pending = broker.buy("INFY", 1, order_type=OrderType.LIMIT,
                         limit_price=1.0)
    watcher = LimitOrderWatcher(broker, interval_seconds=999)
    watcher.tick()
    before = broker.get_order(partial.id)
    assert before.status == OrderStatus.PARTIALLY_FILLED

    assert broker.cancel_all_orders() == 2

    after = broker.get_order(partial.id)
    assert after.status == OrderStatus.CANCELLED
    assert after.cancelled_at is not None
    assert after.filled_qty == 3
    assert after.fees_paid == before.fees_paid
    assert broker.get_order(pending.id).status == OrderStatus.CANCELLED
    assert broker.get_position("RELIANCE").qty == 3

    watcher.tick()  # nothing left to fill
    assert broker.get_order(partial.id).filled_qty == 3
    assert broker.verify_cash_invariant()


def test_partial_fills_preserve_cash_invariant(
    tmp_path, price_feed, stub_provider,
):
    """The cash ledger invariant must hold across all partial fills."""
    stub_provider.set("INFY", 1500)
    broker = _broker_with_partials(tmp_path, price_feed, cap=2)
    broker.buy(
        "INFY", 8,
        order_type=OrderType.LIMIT, limit_price=1500.0,
    )

    watcher = LimitOrderWatcher(broker, interval_seconds=999)
    for _ in range(4):
        watcher.tick()

    assert broker.verify_cash_invariant()


def test_disabled_config_falls_back_to_full_fill(
    tmp_path, price_feed, stub_provider,
):
    """``PartialFillConfig(enabled=False)`` keeps the legacy all-or-
    nothing behavior."""
    stub_provider.set("RELIANCE", 1000)
    broker = IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "nopart.db",
        account_id="nopart",
        price_feed=price_feed,
        partial_fill_config=PartialFillConfig(enabled=False),
        enforce_market_hours=False,
    )
    broker.buy(
        "RELIANCE", 5,
        order_type=OrderType.LIMIT, limit_price=1000.0,
    )
    LimitOrderWatcher(broker, interval_seconds=999).tick()
    pos = broker.get_position("RELIANCE")
    assert pos.qty == 5  # full fill in one tick


# ── Per-order flat fees are charged once per order ───────────────

_ONLY_DP = {
    "stt_pct_buy": 0.0, "stt_pct_sell": 0.0, "exchange_charge_nse": 0.0,
    "exchange_charge_bse": 0.0, "gst_pct": 0.0, "sebi_charges_pct": 0.0,
    "stamp_duty_pct": 0.0, "dp_charge_per_sell": 13.5,
}


def _fee_broker(tmp_path, price_feed, fee_config, cap):
    from papertrade_india import SettlementConfig, SettlementMode, SlippageConfig

    return IndiaPaperBroker(
        initial_capital=10_000_000,
        db_path=tmp_path / "fees.db",
        account_id="fees",
        price_feed=price_feed,
        fee_config=fee_config,
        partial_fill_config=PartialFillConfig(enabled=True, max_per_tick=cap),
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        slippage_config=SlippageConfig(bps=0.0),
        enforce_market_hours=False,
    )


def _drain(broker, ticks=10):
    # No auto-square-off: it reads the wall clock and would close the
    # intraday position before the limit sell gets to fill.
    w = LimitOrderWatcher(broker, interval_seconds=999,
                          auto_square_off_intraday=False)
    for _ in range(ticks):
        w.tick()


def test_dp_charged_once_per_sell_order_across_slices(
    tmp_path, price_feed, stub_provider,
):
    """One three-slice delivery sell pays one DP charge (₹13.50), not
    one per slice (₹40.50)."""
    from papertrade_india import FeeConfig

    stub_provider.set("RELIANCE", 1000)
    broker = _fee_broker(tmp_path, price_feed, FeeConfig(**_ONLY_DP), cap=1)
    broker.buy("RELIANCE", 3)
    sell = broker.sell("RELIANCE", 3, order_type=OrderType.LIMIT,
                       limit_price=1000.0)
    _drain(broker)

    after = broker.get_order(sell.id)
    assert after.status == OrderStatus.FILLED
    with broker.persistence.read() as conn:
        n_trades = conn.execute(
            "SELECT COUNT(*) AS n FROM trades WHERE order_id = ?", (sell.id,),
        ).fetchone()["n"]
    assert n_trades == 3
    assert after.fees_paid == pytest.approx(13.5)
    assert broker.verify_cash_invariant()


def test_intraday_sell_pays_no_dp(tmp_path, price_feed, stub_provider):
    """No DP on intraday: nothing moves through the demat."""
    from papertrade_india import FeeConfig, ProductType

    stub_provider.set("RELIANCE", 1000)
    broker = _fee_broker(tmp_path, price_feed, FeeConfig(**_ONLY_DP), cap=1)
    broker.buy("RELIANCE", 3, product_type=ProductType.INTRADAY)
    market_sell = broker.sell("RELIANCE", 1, product_type=ProductType.INTRADAY)
    assert market_sell.fees_paid == 0.0
    limit_sell = broker.sell("RELIANCE", 2, order_type=OrderType.LIMIT,
                             limit_price=1000.0,
                             product_type=ProductType.INTRADAY)
    _drain(broker)
    assert broker.get_order(limit_sell.id).status == OrderStatus.FILLED
    assert broker.get_order(limit_sell.id).fees_paid == 0.0


def test_flat_brokerage_and_cap_apply_per_order_across_slices(
    tmp_path, price_feed, stub_provider,
):
    """Every per-order flat component behaves like DP: a flat ₹20 per
    order, or a percentage capped at ₹20 per order, is charged as if
    the order had filled in one piece."""
    from papertrade_india import FeeConfig

    zero = {**_ONLY_DP, "dp_charge_per_sell": 0.0}
    stub_provider.set("RELIANCE", 1000)

    flat = _fee_broker(tmp_path / "flat", price_feed,
                       FeeConfig(**zero, brokerage_flat=20.0), cap=1)
    o = flat.buy("RELIANCE", 3, order_type=OrderType.LIMIT, limit_price=1000.0)
    _drain(flat)
    assert flat.get_order(o.id).filled_qty == 3
    assert flat.get_order(o.id).fees_paid == pytest.approx(20.0)

    capped = _fee_broker(tmp_path / "cap", price_feed,
                         FeeConfig(**zero, brokerage_pct=0.01,
                                   brokerage_max=20.0), cap=1)
    o = capped.buy("RELIANCE", 3, order_type=OrderType.LIMIT,
                   limit_price=1000.0)
    _drain(capped)
    # 1% of ₹3,000 = ₹30, capped at ₹20 for the order (not ₹10 x 3).
    assert capped.get_order(o.id).fees_paid == pytest.approx(20.0)
    assert capped.verify_cash_invariant()
