"""Tests for the risk engine (unit) and broker integration."""

from __future__ import annotations

import pytest

from papertrade_india import (
    IndiaPaperBroker,
    KillSwitchActive,
    OrderSide,
    RiskConfig,
    RiskContext,
    RiskEngine,
    RiskViolation,
)

# ── RiskEngine in isolation ──────────────────────────────────────────


def _ctx(side=OrderSide.BUY, **overrides):
    base = RiskContext(
        side=side, symbol="RELIANCE", qty=1.0, price=2500.0,
        existing_qty=0.0, existing_avg_cost=0.0, equity=1_000_000.0,
    )
    return RiskContext(**{**base.__dict__, **overrides})


def test_default_config_passes_everything():
    e = RiskEngine()
    e.check(_ctx())  # no exception


def test_kill_switch_via_config():
    e = RiskEngine(RiskConfig(kill_switch=True))
    with pytest.raises(KillSwitchActive):
        e.check(_ctx())


def test_kill_switch_via_env(monkeypatch):
    monkeypatch.setenv("PAPERTRADE_INDIA_KILL_SWITCH", "1")
    e = RiskEngine()
    with pytest.raises(KillSwitchActive):
        e.check(_ctx())


def test_kill_switch_env_truthy_values(monkeypatch):
    for v in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("PAPERTRADE_INDIA_KILL_SWITCH", v)
        assert RiskEngine().is_killed()


def test_kill_switch_env_falsy_values(monkeypatch):
    for v in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("PAPERTRADE_INDIA_KILL_SWITCH", v)
        assert RiskEngine().is_killed() is False


def test_whitelist_blocks_unknown_symbol():
    e = RiskEngine(RiskConfig(symbol_whitelist=frozenset({"INFY", "TCS"})))
    with pytest.raises(RiskViolation, match="not in the whitelist"):
        e.check(_ctx(symbol="RELIANCE"))


def test_whitelist_allows_listed_symbol():
    e = RiskEngine(RiskConfig(symbol_whitelist=frozenset({"RELIANCE"})))
    e.check(_ctx(symbol="RELIANCE"))


def test_empty_whitelist_blocks_everything():
    e = RiskEngine(RiskConfig(symbol_whitelist=frozenset()))
    with pytest.raises(RiskViolation):
        e.check(_ctx())


def test_max_order_notional_blocks_above_cap():
    e = RiskEngine(RiskConfig(max_order_notional=1_000.0))
    with pytest.raises(RiskViolation, match="Order notional"):
        e.check(_ctx(qty=1, price=2_000))


def test_max_order_notional_allows_at_cap():
    e = RiskEngine(RiskConfig(max_order_notional=2_500.0))
    e.check(_ctx(qty=1, price=2_500))  # exactly at cap


def test_max_position_notional_post_fill():
    """Buy 5 at 2500 = 12,500. Cap at 10,000 → reject."""
    e = RiskEngine(RiskConfig(max_position_notional=10_000.0))
    with pytest.raises(RiskViolation, match="Position value"):
        e.check(_ctx(qty=5, price=2500))


def test_max_position_notional_includes_existing_qty():
    """If we already hold 3 and buy 2 more at 100, post = 5 * 100 = 500."""
    e = RiskEngine(RiskConfig(max_position_notional=400.0))
    with pytest.raises(RiskViolation):
        e.check(_ctx(qty=2, price=100, existing_qty=3, existing_avg_cost=100))


def test_position_caps_dont_apply_to_sells():
    """Sells reduce exposure; the post-fill cap shouldn't fire."""
    e = RiskEngine(RiskConfig(max_position_notional=10.0))
    # Sell of 100 shares — would be a huge "post-fill value" if naively
    # computed, but sells don't trigger the post-fill check.
    e.check(_ctx(side=OrderSide.SELL, qty=100, price=1000,
                 existing_qty=200, existing_avg_cost=1000))


def test_max_position_pct_of_equity():
    """Cap at 10%, equity ₹1,000,000 → 100,000. Buy 1 at 200,000 → reject."""
    e = RiskEngine(RiskConfig(max_position_pct_of_equity=0.10))
    with pytest.raises(RiskViolation, match="of equity"):
        e.check(_ctx(qty=1, price=200_000, equity=1_000_000))


def test_kill_switch_evaluated_before_other_checks():
    """Kill switch should fire even when other checks would pass."""
    e = RiskEngine(RiskConfig(
        kill_switch=True,
        symbol_whitelist=frozenset({"RELIANCE"}),
        max_order_notional=1e9,
    ))
    with pytest.raises(KillSwitchActive):
        e.check(_ctx(symbol="RELIANCE", qty=1, price=1))


# ── Broker integration ───────────────────────────────────────────────


@pytest.fixture
def broker_with_risk(tmp_path, stub_provider, price_feed):
    """Helper to spin up a broker with a custom risk_config."""

    def _make(risk_config: RiskConfig):
        return IndiaPaperBroker(
            initial_capital=1_000_000,
            db_path=tmp_path / "risk.db",
            account_id="risk",
            price_feed=price_feed,
            risk_config=risk_config,
            enforce_market_hours=False,
        )

    return _make


def test_broker_kill_switch_blocks_buy(broker_with_risk):
    b = broker_with_risk(RiskConfig(kill_switch=True))
    with pytest.raises(KillSwitchActive):
        b.buy("RELIANCE", 1)


def test_broker_kill_switch_blocks_sell(broker_with_risk):
    """Even sells (which reduce exposure) are blocked when killed."""
    b = broker_with_risk(RiskConfig(kill_switch=True))
    with pytest.raises(KillSwitchActive):
        b.sell("RELIANCE", 1)


def test_broker_whitelist_blocks_off_list(broker_with_risk, stub_provider):
    b = broker_with_risk(RiskConfig(symbol_whitelist=frozenset({"INFY"})))
    stub_provider.set("RELIANCE", 1000)
    with pytest.raises(RiskViolation):
        b.buy("RELIANCE", 1)


def test_broker_max_order_notional(broker_with_risk, stub_provider):
    b = broker_with_risk(RiskConfig(max_order_notional=1_000.0))
    stub_provider.set("RELIANCE", 2500)
    with pytest.raises(RiskViolation):
        b.buy("RELIANCE", 1)


def test_broker_position_pct_of_equity(broker_with_risk, stub_provider):
    """5% of ₹1M = ₹50K. A 100-share buy at ₹600 = ₹60K → reject."""
    b = broker_with_risk(RiskConfig(max_position_pct_of_equity=0.05))
    stub_provider.set("RELIANCE", 600)
    with pytest.raises(RiskViolation):
        b.buy("RELIANCE", 100)


def test_broker_risk_failure_does_not_persist_anything(
    broker_with_risk, stub_provider,
):
    """A risk-rejected order leaves zero rows behind."""
    b = broker_with_risk(RiskConfig(kill_switch=True))
    stub_provider.set("RELIANCE", 1000)
    with pytest.raises(KillSwitchActive):
        b.buy("RELIANCE", 1)
    # No order, no position, no cash drift.
    assert b.get_orders() == []
    assert b.get_position("RELIANCE") is None
    assert b.get_account().cash == 1_000_000


def test_broker_default_has_no_risk_controls(tmp_path, stub_provider, price_feed):
    """A broker constructed without ``risk_config`` accepts everything
    (legacy behavior preserved)."""
    stub_provider.set("RELIANCE", 2500)
    b = IndiaPaperBroker(
        initial_capital=1_000_000,
        db_path=tmp_path / "default.db",
        account_id="d",
        price_feed=price_feed,
        enforce_market_hours=False,
    )
    b.buy("RELIANCE", 1)  # no exception


# ── Fill-time revalidation ─────────────────────────────────────


def test_check_fill_enforces_position_cap_on_buys():
    e = RiskEngine(RiskConfig(max_position_notional=600.0))
    with pytest.raises(RiskViolation):
        e.check_fill(_ctx(qty=1.0, price=400.0, existing_qty=1.0))
    e.check_fill(_ctx(qty=1.0, price=400.0, existing_qty=0.0))


def test_check_fill_does_not_block_exits_or_reapply_submission_gates():
    """Kill switch and whitelist are submission gates, and no fill-time
    cap applies to sells: re-applying any of them to a sell would strand
    an already accepted stop-loss exit."""
    e = RiskEngine(RiskConfig(
        kill_switch=True, symbol_whitelist=frozenset(),
        max_order_notional=1.0, max_position_notional=1.0,
    ))
    e.check_fill(_ctx(side=OrderSide.SELL, qty=10.0, existing_qty=10.0))


def test_check_fill_does_not_reapply_kill_switch_or_whitelist_to_buys():
    e = RiskEngine(RiskConfig(kill_switch=True, symbol_whitelist=frozenset()))
    e.check_fill(_ctx(qty=1.0, price=100.0))


def test_check_fill_enforces_order_notional_on_buys_at_fill_price():
    e = RiskEngine(RiskConfig(max_order_notional=100_000.0))
    with pytest.raises(RiskViolation, match="Order notional"):
        e.check_fill(_ctx(qty=900.0, price=150.0))
    e.check_fill(_ctx(qty=900.0, price=100.0))


def test_check_fill_judges_order_notional_on_the_whole_order():
    """A slice that is small on its own still fails when the order it
    belongs to is over the cap at this fill."""
    e = RiskEngine(RiskConfig(max_order_notional=100_000.0))
    with pytest.raises(RiskViolation, match="Order notional"):
        e.check_fill(_ctx(qty=100.0, price=150.0), order_notional=135_000.0)
    e.check_fill(_ctx(qty=100.0, price=150.0), order_notional=99_000.0)


# ── Order-notional cap for orders that fill later ──────────────


def test_buy_stop_market_checked_at_its_stop_price(
    broker_with_risk, stub_provider,
):
    """900 shares, stop ₹150, last ₹100, cap ₹1,00,000: the order can
    only fill at ₹150 or more, so it is refused at submission."""
    from papertrade_india import OrderType

    b = broker_with_risk(RiskConfig(max_order_notional=100_000.0))
    stub_provider.set("RELIANCE", 100.0)
    with pytest.raises(RiskViolation, match="Order notional"):
        b.buy("RELIANCE", 900, order_type=OrderType.STOP_MARKET,
              stop_price=150.0)
    assert b.get_orders() == []


def test_buy_stop_limit_checked_at_its_limit_price(
    broker_with_risk, stub_provider,
):
    from papertrade_india import OrderType

    b = broker_with_risk(RiskConfig(max_order_notional=100_000.0))
    stub_provider.set("RELIANCE", 100.0)
    with pytest.raises(RiskViolation, match="Order notional"):
        b.buy("RELIANCE", 900, order_type=OrderType.STOP_LIMIT,
              stop_price=110.0, limit_price=150.0)


def test_limit_entry_bracket_checked_at_its_entry_limit(
    broker_with_risk, stub_provider,
):
    from papertrade_india import OrderType

    b = broker_with_risk(RiskConfig(max_order_notional=100_000.0))
    stub_provider.set("RELIANCE", 100.0)
    with pytest.raises(RiskViolation, match="Order notional"):
        b.buy("RELIANCE", 900, order_type=OrderType.BRACKET,
              limit_price=150.0, stop_price=90.0, target_price=200.0)


def test_buy_limit_below_market_is_checked_at_its_limit(
    broker_with_risk, stub_provider,
):
    """A buy limit cannot fill above its limit, so the limit alone is
    the bound: ₹90 × 1,000 fits a ₹1,00,000 cap with last at ₹120."""
    from papertrade_india import OrderStatus, OrderType

    b = broker_with_risk(RiskConfig(max_order_notional=100_000.0))
    stub_provider.set("RELIANCE", 120.0)
    o = b.buy("RELIANCE", 1000, order_type=OrderType.LIMIT, limit_price=90.0)
    assert o.status == OrderStatus.PENDING


def test_amo_placed_without_a_price_is_accepted_then_capped_at_fill(
    tmp_path, stub_provider, price_feed,
):
    """With the feed down the AMO cannot be priced at submission and is
    accepted; at the open it would fill at ₹150 × 900, over the cap, so
    it is rejected at fill with a recorded reason."""
    from datetime import datetime

    from papertrade_india import OrderStatus
    from papertrade_india.infrastructure.clock import ReplayClock
    from papertrade_india.infrastructure.market_hours import IST

    clock = ReplayClock(datetime(2026, 5, 22, 18, 0, tzinfo=IST))
    b = IndiaPaperBroker(
        initial_capital=1_000_000, db_path=tmp_path / "amo.db",
        account_id="amo", price_feed=price_feed, clock=clock,
        risk_config=RiskConfig(max_order_notional=100_000.0),
        enforce_market_hours=True, enforce_fresh_prices=False,
    )
    amo = b.buy("NOPRICE", 900, time_in_force="AMO")
    assert amo.status == OrderStatus.PENDING

    clock.set(datetime(2026, 5, 25, 9, 30, tzinfo=IST))
    stub_provider.set("NOPRICE", 150.0)
    assert b.fire_amo_orders() == 0
    after = b.get_order(amo.id)
    assert after.status == OrderStatus.REJECTED
    assert "RiskViolation" in (after.rejection_reason or "")
    assert b.get_position("NOPRICE") is None
    assert b.verify_cash_invariant()


def test_triggered_buy_stop_over_cap_is_rejected_at_fill(
    tmp_path, price_feed, stub_provider,
):
    """Accepted at submission (stop ₹100 × 900 = ₹90,000), the stop
    fills at ₹150 after a gap: ₹1,35,000 is over the cap, so the order
    is rejected at fill instead of buying."""
    from papertrade_india import LimitOrderWatcher, OrderStatus, OrderType

    stub_provider.set("RELIANCE", 90.0)
    b = _fill_broker(tmp_path, price_feed,
                     RiskConfig(max_order_notional=100_000.0))
    o = b.buy("RELIANCE", 900, order_type=OrderType.STOP_MARKET,
              stop_price=100.0)
    stub_provider.set("RELIANCE", 150.0)
    LimitOrderWatcher(b, interval_seconds=999).tick()

    after = b.get_order(o.id)
    assert after.status == OrderStatus.REJECTED
    assert "RiskViolation" in (after.rejection_reason or "")
    assert b.get_position("RELIANCE") is None
    assert b.verify_cash_invariant()


def test_partial_limit_slices_are_judged_on_the_whole_order(
    tmp_path, price_feed, stub_provider,
):
    """300 of 900 fill at ₹110; the next slice is offered at ₹125. That
    slice alone is ₹37,500, but the order would total ₹1,08,000 over a
    ₹1,00,000 cap, so it is stopped with the first slice kept."""
    from papertrade_india import LimitOrderWatcher, OrderStatus, OrderType
    from papertrade_india.domain.exceptions import OrderRejectedAtFill

    stub_provider.set("RELIANCE", 110.0)
    b = _fill_broker(tmp_path, price_feed,
                     RiskConfig(max_order_notional=100_000.0),
                     partial_cap=300)
    o = b.buy("RELIANCE", 900, order_type=OrderType.LIMIT, limit_price=110.0)
    LimitOrderWatcher(b, interval_seconds=999).tick()
    assert b.get_order(o.id).filled_qty == 300

    with pytest.raises(OrderRejectedAtFill, match="Order notional"):
        b._execute_limit_fill(b.get_order(o.id), 125.0, fill_qty=300)
    after = b.get_order(o.id)
    assert after.status == OrderStatus.CANCELLED
    assert after.filled_qty == 300
    assert "RiskViolation" in (after.rejection_reason or "")
    assert b.get_position("RELIANCE").qty == 300
    assert b.verify_cash_invariant()


def test_queued_limit_buys_cannot_exceed_position_cap_at_fill(
    broker_with_risk, stub_provider,
):
    """Two ₹400 limit buys each pass the ₹600 cap at submission, but
    only the first may fill. The second is rejected at fill time with
    a recorded reason instead of filling (or staying pending)."""
    from papertrade_india import LimitOrderWatcher, OrderStatus, OrderType

    b = broker_with_risk(RiskConfig(max_position_notional=600.0))
    stub_provider.set("RELIANCE", 400.0)
    first = b.buy("RELIANCE", 1, order_type=OrderType.LIMIT, limit_price=400.0)
    second = b.buy("RELIANCE", 1, order_type=OrderType.LIMIT, limit_price=400.0)

    w = LimitOrderWatcher(b, interval_seconds=999)
    w.tick()
    w.tick()  # a second pass must not resurrect the rejected order

    # Whichever the watcher reaches first fills; the other is rejected.
    orders = {o.status: o for o in (b.get_order(first.id), b.get_order(second.id))}
    assert set(orders) == {OrderStatus.FILLED, OrderStatus.REJECTED}
    rejected = orders[OrderStatus.REJECTED]
    assert rejected.filled_qty == 0
    assert "RiskViolation" in (rejected.rejection_reason or "")
    assert b.get_position("RELIANCE").qty == 1
    events = b.get_events(event_types=("order_rejected",))
    assert [ev.order_id for ev in events] == [rejected.id]
    assert b.verify_cash_invariant()


def _fill_broker(tmp_path, price_feed, risk_config=None, capital=1_000_000,
                 partial_cap=None):
    from papertrade_india import (
        PartialFillConfig,
        SettlementConfig,
        SettlementMode,
        SlippageConfig,
    )

    return IndiaPaperBroker(
        initial_capital=capital,
        db_path=tmp_path / "fill.db",
        account_id="fill",
        price_feed=price_feed,
        risk_config=risk_config,
        enforce_market_hours=False,
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        slippage_config=SlippageConfig(bps=0.0),
        partial_fill_config=PartialFillConfig(
            enabled=partial_cap is not None, max_per_tick=partial_cap,
        ),
    )


def test_partially_filled_order_failing_cap_ends_cancelled_keeping_slices(
    tmp_path, price_feed, stub_provider,
):
    """Slices that already filled stay; the order ends CANCELLED (like a
    user cancel of a partial) with the failure as rejection_reason."""
    from papertrade_india import LimitOrderWatcher, OrderStatus, OrderType

    stub_provider.set("RELIANCE", 400.0)
    b = _fill_broker(tmp_path, price_feed,
                     RiskConfig(max_position_notional=1_000.0), partial_cap=1)
    o = b.buy("RELIANCE", 2, order_type=OrderType.LIMIT, limit_price=400.0)
    b.buy("RELIANCE", 1)  # an unrelated fill takes cap room meanwhile
    w = LimitOrderWatcher(b, interval_seconds=999)
    for _ in range(3):
        w.tick()

    after = b.get_order(o.id)
    assert after.status == OrderStatus.CANCELLED
    assert after.filled_qty == 1
    assert "RiskViolation" in (after.rejection_reason or "")
    assert after.cancelled_at is not None
    assert b.get_position("RELIANCE").qty == 2
    assert b.verify_cash_invariant()


def test_queued_buy_without_cash_at_fill_is_rejected_not_retried(
    tmp_path, price_feed, stub_provider,
):
    """Funds spent elsewhere after submission: the limit buy is rejected
    with a reason instead of failing (and logging) on every tick."""
    from papertrade_india import LimitOrderWatcher, OrderStatus, OrderType

    stub_provider.set("RELIANCE", 400.0)
    b = _fill_broker(tmp_path, price_feed, capital=1_000.0)
    o = b.buy("RELIANCE", 2, order_type=OrderType.LIMIT, limit_price=400.0)
    b.buy("RELIANCE", 1)
    LimitOrderWatcher(b, interval_seconds=999).tick()

    after = b.get_order(o.id)
    assert after.status == OrderStatus.REJECTED
    assert "InsufficientFundsError" in (after.rejection_reason or "")
    assert b.get_position("RELIANCE").qty == 1
    assert b.verify_cash_invariant()


def test_rejected_bracket_parent_cancels_its_children(
    tmp_path, price_feed, stub_provider,
):
    from papertrade_india import LimitOrderWatcher, OrderStatus, OrderType

    stub_provider.set("RELIANCE", 400.0)
    b = _fill_broker(tmp_path, price_feed,
                     RiskConfig(max_position_notional=600.0))
    parent = b.buy("RELIANCE", 1, order_type=OrderType.BRACKET,
                   limit_price=400.0, stop_price=380.0, target_price=450.0)
    b.buy("RELIANCE", 1)  # fills the cap room the parent was counting on
    LimitOrderWatcher(b, interval_seconds=999).tick()

    assert b.get_order(parent.id).status == OrderStatus.REJECTED
    children = [o for o in b.get_orders(limit=10)
                if o.parent_order_id == parent.id]
    assert len(children) == 2
    assert all(c.status == OrderStatus.CANCELLED for c in children)
    assert all(c.rejection_reason == "parent rejected" for c in children)
    assert b.get_position("RELIANCE").qty == 1
