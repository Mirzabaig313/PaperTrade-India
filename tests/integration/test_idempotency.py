"""Tests for idempotency-key handling."""

from __future__ import annotations

import pytest

from papertrade_india import (
    IdempotencyConflict,
    OrderType,
)

pytestmark = pytest.mark.integration


def test_replay_returns_same_order(broker, stub_provider):
    """Same key + same params → second call returns the original order."""
    stub_provider.set("RELIANCE", 2500)
    o1 = broker.buy("RELIANCE", 1, idempotency_key="abc-123")
    o2 = broker.buy("RELIANCE", 1, idempotency_key="abc-123")
    assert o1.id == o2.id


def test_replay_does_not_duplicate_fills(broker, stub_provider):
    """A replayed buy must not deduct cash twice or open a 2-share position."""
    stub_provider.set("RELIANCE", 1000)
    cash0 = broker.get_account().cash
    broker.buy("RELIANCE", 1, idempotency_key="dup-1")
    broker.buy("RELIANCE", 1, idempotency_key="dup-1")  # replay

    pos = broker.get_position("RELIANCE")
    assert pos is not None
    assert pos.qty == 1  # not 2

    # Cash drift = one buy's worth, not two.
    cash1 = broker.get_account().cash
    drift = cash0 - cash1
    # 1 share at 1000 + fees ~few rupees
    assert 1000 < drift < 1100


def test_mismatched_params_raise_conflict(broker, stub_provider):
    """Same key + different params → IdempotencyConflict."""
    stub_provider.set("RELIANCE", 1000)
    broker.buy("RELIANCE", 1, idempotency_key="key-x")
    with pytest.raises(IdempotencyConflict):
        broker.buy("RELIANCE", 2, idempotency_key="key-x")  # different qty


def test_mismatched_side_raises_conflict(broker, stub_provider):
    stub_provider.set("RELIANCE", 1000)
    broker.buy("RELIANCE", 1, idempotency_key="k1")
    with pytest.raises(IdempotencyConflict):
        broker.sell("RELIANCE", 1, idempotency_key="k1")


def test_different_keys_create_separate_orders(broker, stub_provider):
    stub_provider.set("RELIANCE", 500)
    a = broker.buy("RELIANCE", 1, idempotency_key="key-a")
    b = broker.buy("RELIANCE", 1, idempotency_key="key-b")
    assert a.id != b.id

    pos = broker.get_position("RELIANCE")
    assert pos is not None
    assert pos.qty == 2


def test_no_key_means_no_replay(broker, stub_provider):
    """Two buys without keys are independent fills, even with identical params."""
    stub_provider.set("RELIANCE", 500)
    a = broker.buy("RELIANCE", 1)
    b = broker.buy("RELIANCE", 1)
    assert a.id != b.id


def test_replay_works_for_limit_orders(broker, stub_provider):
    """Pending limit orders also dedupe by key."""
    o1 = broker.buy(
        "RELIANCE", 5,
        order_type=OrderType.LIMIT, limit_price=2000.0,
        idempotency_key="limit-1",
    )
    o2 = broker.buy(
        "RELIANCE", 5,
        order_type=OrderType.LIMIT, limit_price=2000.0,
        idempotency_key="limit-1",
    )
    assert o1.id == o2.id
    # Only one pending order in the table.
    pending = broker.get_orders()
    assert sum(1 for o in pending if o.id == o1.id) == 1


def test_replay_after_idempotency_record_orphaned(broker, stub_provider):
    """If the original order is wiped (e.g. by reset()), the idempotency
    table has a dangling pointer. The replay logic falls through to a
    fresh submission rather than crashing."""
    stub_provider.set("RELIANCE", 1000)
    broker.buy("RELIANCE", 1, idempotency_key="orphan")
    broker.reset(initial_capital=1_000_000)  # clears orders + idempotency rows via FK CASCADE

    # After reset, key is gone too — fresh submission works.
    new = broker.buy("RELIANCE", 1, idempotency_key="orphan")
    assert new.id is not None


def test_cleanup_idempotency_keys_drops_old(broker, stub_provider):
    """``cleanup_idempotency_keys`` removes stale rows."""
    stub_provider.set("RELIANCE", 1000)
    broker.buy("RELIANCE", 1, idempotency_key="old-key")

    # TTL = 0 hours means everything is past TTL.
    n = broker.cleanup_idempotency_keys(hours=0)
    assert n == 1

    # With the key cleared, replay no longer dedupes.
    new = broker.buy("RELIANCE", 1, idempotency_key="old-key")
    assert new is not None  # new fill, not a replay


def test_idempotency_key_scoped_per_account(tmp_path, price_feed, stub_provider):
    """Same key across two accounts → independent orders. No cross-account
    contamination."""
    from papertrade_india import IndiaPaperBroker

    db = tmp_path / "scope.db"
    a = IndiaPaperBroker(
        initial_capital=100_000, db_path=db, account_id="alice",
        price_feed=price_feed, enforce_market_hours=False,
    )
    b = IndiaPaperBroker(
        initial_capital=100_000, db_path=db, account_id="bob",
        price_feed=price_feed, enforce_market_hours=False,
    )

    stub_provider.set("RELIANCE", 1000)
    o_a = a.buy("RELIANCE", 1, idempotency_key="shared-key")
    o_b = b.buy("RELIANCE", 1, idempotency_key="shared-key")
    assert o_a.id != o_b.id
    # Each account holds 1 share.
    assert a.get_position("RELIANCE").qty == 1
    assert b.get_position("RELIANCE").qty == 1


# ── Claim + commit are atomic; fingerprint covers execution ──────


class _BarrierProvider:
    """``_StubProvider`` whose first price call per thread waits on a
    barrier. Both submitters have passed the pre-lookup (it runs before
    any price call) by the time they meet here, which is exactly the
    window in which the duplicate used to slip through."""

    def __init__(self, prices: dict[str, float], parties: int) -> None:
        import threading

        self.prices = dict(prices)
        self.barrier = threading.Barrier(parties)
        self.armed = True
        self._waited = threading.local()

    def get_price(self, symbol: str) -> float | None:
        if self.armed and not getattr(self._waited, "done", False):
            self._waited.done = True
            self.barrier.wait(timeout=10)
        return self.prices.get(symbol)


def _minimal_broker(tmp_path, feed, **overrides):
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
        initial_capital=1_000_000.0,
        db_path=tmp_path / "idem-race.db",
        account_id="race",
        price_feed=feed,
        enforce_market_hours=False,
        order_book_config=OrderBookConfig(enabled=False),
        settlement_config=SettlementConfig(mode=SettlementMode.T_PLUS_0),
        slippage_config=SlippageConfig(bps=0.0),
        latency_config=LatencyConfig(submit_ms_mean=0.0),
        rejection_config=RejectionConfig(rate=0.0),
        enforce_fresh_prices=False,
        **overrides,
    )


def test_concurrent_same_key_buys_produce_one_order(tmp_path):
    """Two synchronized buys with one key: one fill, both callers get it,
    neither sees a SQLite IntegrityError."""
    import threading

    from papertrade_india import PriceFeed

    provider = _BarrierProvider({"RELIANCE": 1000.0}, parties=2)
    feed = PriceFeed(providers=[provider], short_cache_ttl_seconds=0)
    broker = _minimal_broker(tmp_path, feed)

    results: list = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def submit():
        try:
            o = broker.buy("RELIANCE", 1, idempotency_key="race-key")
            with lock:
                results.append(o)
        except Exception as e:  # noqa: BLE001 — collected for the assert
            with lock:
                errors.append(e)

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    provider.armed = False  # the asserts below read prices on this thread

    assert errors == []
    assert len(results) == 2
    assert results[0].id == results[1].id
    assert len(broker.get_orders(limit=10)) == 1
    assert broker.get_position("RELIANCE").qty == 1
    assert broker.verify_cash_invariant()


def test_reusing_key_with_different_product_type_conflicts(broker, stub_provider):
    from papertrade_india import ProductType

    stub_provider.set("RELIANCE", 1000)
    broker.buy("RELIANCE", 1, idempotency_key="prod-key")
    with pytest.raises(IdempotencyConflict):
        broker.buy("RELIANCE", 1, idempotency_key="prod-key",
                   product_type=ProductType.INTRADAY)


def test_reusing_key_with_different_stop_price_conflicts(broker, stub_provider):
    stub_provider.set("RELIANCE", 1000)
    broker.sell("RELIANCE", 1, order_type=OrderType.STOP_MARKET,
                stop_price=900.0, idempotency_key="stop-key")
    with pytest.raises(IdempotencyConflict):
        broker.sell("RELIANCE", 1, order_type=OrderType.STOP_MARKET,
                    stop_price=950.0, idempotency_key="stop-key")


def test_reusing_key_with_different_target_price_conflicts(broker, stub_provider):
    stub_provider.set("RELIANCE", 1000)
    broker.buy("RELIANCE", 1, order_type=OrderType.BRACKET,
               limit_price=990.0, stop_price=900.0, target_price=1100.0,
               idempotency_key="tgt-key")
    with pytest.raises(IdempotencyConflict):
        broker.buy("RELIANCE", 1, order_type=OrderType.BRACKET,
                   limit_price=990.0, stop_price=900.0, target_price=1200.0,
                   idempotency_key="tgt-key")


def test_symbol_case_variant_replays_same_key(broker, stub_provider):
    """The fingerprint is taken over the normalized symbol, so the same
    request typed as ``reliance`` replays rather than conflicting."""
    stub_provider.set("RELIANCE", 1000)
    o1 = broker.buy("RELIANCE", 1, idempotency_key="case-key")
    o2 = broker.buy(" reliance", 1, idempotency_key="case-key")
    assert o1.id == o2.id


def test_key_stored_with_legacy_fingerprint_still_replays(broker, stub_provider):
    """Rows written before the fingerprint gained product / stop /
    target / exchange hold the old unversioned hash. An identical
    request must still replay the stored order (not raise a conflict)
    until the row ages out of the TTL."""
    import hashlib

    stub_provider.set("RELIANCE", 1000)
    o1 = broker.buy("RELIANCE", 1, idempotency_key="legacy-key")
    legacy = hashlib.sha256(
        "|".join(("buy", "RELIANCE", "1", "market", "-", "DAY")).encode(),
    ).hexdigest()
    with broker.persistence.transaction() as conn:
        conn.execute(
            "UPDATE idempotency_keys SET request_hash = ? WHERE key = ?",
            (legacy, "legacy-key"),
        )
    o2 = broker.buy("RELIANCE", 1, idempotency_key="legacy-key")
    assert o2.id == o1.id
    with pytest.raises(IdempotencyConflict):
        broker.buy("RELIANCE", 2, idempotency_key="legacy-key")


class _HoldThreadProvider:
    """``_StubProvider`` that parks one named thread at its first price
    call (after the pre-lookup) until released, so another submission
    can commit the same key in between."""

    def __init__(self, prices: dict[str, float], hold_thread: str) -> None:
        import threading

        self.prices = dict(prices)
        self.hold_thread = hold_thread
        self.waiting = threading.Event()
        self.release = threading.Event()

    def get_price(self, symbol: str) -> float | None:
        import threading

        if (
            threading.current_thread().name == self.hold_thread
            and not self.waiting.is_set()
        ):
            self.waiting.set()
            assert self.release.wait(timeout=10)
        return self.prices.get(symbol)


def test_losing_duplicate_replays_instead_of_failing_a_precheck(tmp_path):
    """The winner commits while the loser sits between the pre-lookup and
    the risk pre-check. The cap now looks breached to the loser, but its
    request is the winner's: it must get that order back, with no stray
    ``order_rejected`` event."""
    import threading

    from papertrade_india import PriceFeed, RiskConfig

    provider = _HoldThreadProvider({"RELIANCE": 400.0}, hold_thread="loser")
    feed = PriceFeed(providers=[provider], short_cache_ttl_seconds=0)
    broker = _minimal_broker(
        tmp_path, feed, risk_config=RiskConfig(max_position_notional=600.0),
    )

    out: dict = {}

    def loser():
        try:
            out["order"] = broker.buy("RELIANCE", 1, idempotency_key="dup")
        except Exception as e:  # noqa: BLE001 — asserted below
            out["error"] = e

    t = threading.Thread(target=loser, name="loser")
    t.start()
    assert provider.waiting.wait(timeout=10)
    winner = broker.buy("RELIANCE", 1, idempotency_key="dup")
    provider.release.set()
    t.join(timeout=30)

    assert "error" not in out, out.get("error")
    assert out["order"].id == winner.id
    assert len(broker.get_orders(limit=10)) == 1
    assert broker.get_events(event_types=("order_rejected",)) == []
