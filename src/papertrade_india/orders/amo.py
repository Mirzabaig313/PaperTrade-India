"""After-Market Order (AMO) queueing and firing.

AMO market orders are persisted as PENDING with ``time_in_force='AMO'``
and fired at the next session open by :func:`fire_pending`.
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
    time_in_force: str,
    product_type: ProductType,
    idempotency: Claim | None = None,
) -> Order:
    """Queue an AMO market order. Fires at next session open via
    :func:`fire_pending` (the watcher calls this automatically).

    Persisted as PENDING with ``order_type=MARKET``,
    ``time_in_force='AMO'``. Distinguishing from a regular pending
    market order is via the TIF — regular markets never persist as
    PENDING, only AMOs do (an AMO bracket's MARKET parent is persisted
    the same way by :func:`orders.bracket.queue`).

    ``idempotency``: when given, the key is claimed in the same write
    transaction as the order row (see
    :class:`~papertrade_india.infrastructure.idempotency.Claim`); a key
    already committed raises ``KeyAlreadyClaimed`` and nothing is written.

    Lifetime: the AMO belongs to the first regular session that opens
    after it was placed. If that session closes with the order still
    unfilled, it is expired (:func:`orders.state.expire_day_orders`)
    rather than rolled into the next session. With
    ``enforce_market_hours=False`` there is no session and the AMO stays
    pending until it fills or is cancelled.
    """
    order_id = uuid.uuid4().hex[:12]
    now = ctx.now_iso()
    with ctx.persistence.transaction() as conn:
        _state.record(
            ctx, conn,
            order_id=order_id, symbol=symbol, side=side, qty=qty,
            order_type=OrderType.MARKET, status=OrderStatus.PENDING,
            filled_qty=0.0, filled_avg_price=None, limit_price=None,
            fees_paid=0.0, realized_pl=0.0, time_in_force=time_in_force,
            created_at=now, filled_at=None, product_type=product_type,
        )
        if idempotency is not None:
            idempotency.take(conn, order_id)
        ctx.emit(conn, event_type="order_submitted", order_id=order_id,
                 payload={"symbol": symbol, "side": side.value, "qty": qty,
                          "order_type": OrderType.MARKET.value,
                          "time_in_force": "AMO",
                          "product_type": product_type.value})
    ctx.drain_pending_events()
    logger.info("QUEUE AMO MARKET %s %s %s (fires at next open)",
                side.value.upper(), qty, symbol)

    with ctx.persistence.read() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE id = ? AND account_id = ?",
            (order_id, ctx.account_id),
        ).fetchone()
    assert row is not None
    return _state.row_to_order(row)


def fire_pending(ctx: BrokerContext) -> int:
    """Fill every pending AMO market order at the current price.

    Covers plain AMO market orders and the MARKET parent of an AMO
    bracket (queued, not filled, at submission).

    Idempotent within a session: orders flip from PENDING to FILLED
    atomically, so a second call after the first fires nothing. This is
    the manual entry point; the watcher fires the same orders one by one
    through the same fill path on every REGULAR tick.

    Each AMO is priced from one quote snapshot by
    :func:`orders.market.market_fill_price`. An AMO refused by market
    conditions (execution price outside the band, locked or too-shallow
    book, stale or delayed quote) is logged, not counted, and stays
    PENDING; the watcher retries it on its next REGULAR tick, so a
    refusal at the open is retried later in the same session. Once that
    session has closed, an AMO still unfilled is expired by
    :func:`orders.state.expire_day_orders` (market hours on only).

    Returns the count of AMO orders fired.
    """
    from .market import fill_pending_market  # noqa: PLC0415

    with ctx.persistence.read() as conn:
        rows = conn.execute(
            "SELECT id FROM orders "
            "WHERE account_id = ? AND status = ? "
            "AND order_type = ? AND time_in_force = 'AMO'",
            (ctx.account_id, OrderStatus.PENDING.value, OrderType.MARKET.value),
        ).fetchall()
    ids = [r["id"] for r in rows]
    n = 0
    for oid in ids:
        try:
            fill_pending_market(ctx, oid)
            n += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("AMO fire failed for %s: %s", oid, e)
    if n:
        logger.info("Fired %d AMO market order(s)", n)
    return n


__all__ = ["queue", "fire_pending"]
