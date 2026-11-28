"""Bracket order: parent entry + stop-loss child + target child.

- :func:`queue` — create the three-order bracket atomically.
- The OCO and sibling-rebalancing logic lives in :mod:`orders.state`
  (``cancel_bracket_siblings``, ``rebalance_bracket_sibling_qty``) so
  it can be called from both the limit and market fill paths.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

from ..domain.models import Order, OrderSide, OrderStatus, OrderType, ProductType
from . import state as _state

if TYPE_CHECKING:  # pragma: no cover
    from .._context import BrokerContext
    from ..infrastructure.idempotency import Claim

logger = logging.getLogger(__name__)


def queue(
    ctx: BrokerContext,
    symbol: str,
    qty: float,
    side: OrderSide,
    limit_price: float | None,
    stop_price: float,
    target_price: float,
    time_in_force: str,
    product_type: ProductType = ProductType.DELIVERY,
    idempotency: Claim | None = None,
) -> Order:
    """Queue a bracket: parent entry + child SL + child target.

    Semantics
    ---------
    - Parent: MARKET (when ``limit_price is None``) or LIMIT.
    - Children are queued in PENDING but won't trigger until the parent
      fills. The watcher gates them on parent status.
    - On either child filling, the other is auto-cancelled (OCO).
    - On the parent being cancelled while still PENDING, both children
      are auto-cancelled too.

    Children are the *opposite side* of the parent: a BUY parent spawns
    SELL-stop and SELL-limit children at ``stop_price`` and
    ``target_price`` respectively.

    ``idempotency``: when given, the key is claimed in the same write
    transaction as the parent order row (see
    :class:`~papertrade_india.infrastructure.idempotency.Claim`); a key
    already committed raises ``KeyAlreadyClaimed`` and nothing is written.

    Market entry follows the plain market order: the session rule is
    enforced by the caller (``submit_order``), and the parent is priced
    with :func:`orders.market.market_fill_price` *before* any row is
    written, so a stale quote, a locked book, real depth too shallow for
    ``qty`` or an out-of-band price raises and leaves nothing behind.
    The parent's fill is then written in the same transaction as the
    three order rows: the fill is revalidated (per-order notional and
    position caps, funds, sellable shares) before anything else, and any
    failure, a revalidation error or anything unexpected, propagates
    unchanged and rolls the whole bracket back. So an entry that cannot
    execute raises exactly what a plain market order would
    (:class:`RiskViolation`, :class:`InsufficientFundsError`,
    :class:`InsufficientSharesError`, ...) and leaves no parent, no
    children and no events; nothing would ever retry a pending non-AMO
    market parent. With ``time_in_force='AMO'`` the parent is not filled
    now: it stays PENDING as an AMO market order and fills at the next
    open's AMO sweep, with the children waiting on it as usual.
    """
    from .market import market_fill_price  # noqa: PLC0415

    opposite = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY
    parent_id = uuid.uuid4().hex[:12]
    now = ctx.now_iso()
    parent_type = OrderType.LIMIT if limit_price is not None else OrderType.MARKET
    fill_now = parent_type == OrderType.MARKET and time_in_force != "AMO"
    entry_price = market_fill_price(ctx, symbol, qty, side) if fill_now else None
    entry_fees = (
        ctx.fee_engine_for(now).calculate(
            side, qty, entry_price, ctx.default_exchange,
            product_type=product_type,
        ).total
        if entry_price is not None else 0.0
    )
    try:
        _write_bracket(
            ctx, symbol=symbol, qty=qty, side=side, opposite=opposite,
            parent_id=parent_id, parent_type=parent_type,
            limit_price=limit_price, stop_price=stop_price,
            target_price=target_price, time_in_force=time_in_force,
            product_type=product_type, now=now, idempotency=idempotency,
            entry_price=entry_price, entry_fees=entry_fees,
        )
    except BaseException:
        # Events queued inside the rolled-back transaction must not be
        # published. All of them carry the parent's id; events other
        # work queued meanwhile are kept.
        ctx.pending_events[:] = [
            ev for ev in ctx.pending_events if ev.order_id != parent_id
        ]
        raise
    ctx.drain_pending_events()
    logger.info("QUEUE BRACKET %s %s %s entry=%s SL=₹%.2f TGT=₹%.2f",
                side.value.upper(), qty, symbol,
                f"₹{limit_price:.2f}" if limit_price else "MARKET",
                stop_price, target_price)

    with ctx.persistence.read() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND account_id = ?",
            (parent_id, ctx.account_id),
        ).fetchone()
    assert row is not None
    return _state.row_to_order(row)


def _write_bracket(
    ctx: BrokerContext,
    *,
    symbol: str,
    qty: float,
    side: OrderSide,
    opposite: OrderSide,
    parent_id: str,
    parent_type: OrderType,
    limit_price: float | None,
    stop_price: float,
    target_price: float,
    time_in_force: str,
    product_type: ProductType,
    now: str,
    idempotency: Claim | None,
    entry_price: float | None,
    entry_fees: float,
) -> None:
    """Write the three bracket rows, and the parent's fill when
    ``entry_price`` is set, in one transaction (see :func:`queue`)."""
    from .market import _apply_pending_fill  # noqa: PLC0415

    with ctx.persistence.transaction() as conn:
        if idempotency is not None:
            idempotency.check(conn)
        if entry_price is not None:
            # Same checks, same order and same exceptions as a plain
            # market order, before any write.
            _state.revalidate_fill(ctx, conn, side, symbol, qty,
                                   entry_price, entry_fees, product_type)
        _state.record(
            ctx, conn,
            order_id=parent_id, symbol=symbol, side=side, qty=qty,
            order_type=parent_type, status=OrderStatus.PENDING,
            filled_qty=0.0, filled_avg_price=None, limit_price=limit_price,
            fees_paid=0.0, realized_pl=0.0, time_in_force=time_in_force,
            created_at=now, filled_at=None, stop_price=stop_price,
            target_price=target_price, product_type=product_type,
        )
        if idempotency is not None:
            idempotency.take(conn, parent_id)
        sl_id = uuid.uuid4().hex[:12]
        _state.record(
            ctx, conn,
            order_id=sl_id, symbol=symbol, side=opposite, qty=qty,
            order_type=OrderType.STOP_MARKET, status=OrderStatus.PENDING,
            filled_qty=0.0, filled_avg_price=None, limit_price=None,
            fees_paid=0.0, realized_pl=0.0, time_in_force=time_in_force,
            created_at=now, filled_at=None, stop_price=stop_price,
            parent_order_id=parent_id, product_type=product_type,
        )
        tgt_id = uuid.uuid4().hex[:12]
        _state.record(
            ctx, conn,
            order_id=tgt_id, symbol=symbol, side=opposite, qty=qty,
            order_type=OrderType.LIMIT, status=OrderStatus.PENDING,
            filled_qty=0.0, filled_avg_price=None, limit_price=target_price,
            fees_paid=0.0, realized_pl=0.0, time_in_force=time_in_force,
            created_at=now, filled_at=None, parent_order_id=parent_id,
            product_type=product_type,
        )
        ctx.emit(conn, event_type="order_submitted", order_id=parent_id,
                 payload={"symbol": symbol, "side": side.value, "qty": qty,
                          "order_type": "bracket", "limit_price": limit_price,
                          "stop_price": stop_price, "target_price": target_price,
                          "child_sl_id": sl_id, "child_target_id": tgt_id,
                          "product_type": product_type.value})
        if entry_price is not None:
            row = conn.execute(
                "SELECT * FROM orders WHERE id = ? AND account_id = ?",
                (parent_id, ctx.account_id),
            ).fetchone()
            _apply_pending_fill(ctx, conn, _state.row_to_order(row),
                                entry_price, entry_fees, now)


__all__ = ["queue"]
