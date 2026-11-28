"""Cancelling every open order on one symbol, inside a caller's transaction.

Lives here, below both ``orders/`` and ``corporate_actions/``, because a
split or bonus must cancel resting orders in its own transaction and the
corporate-action layer may not import the order layer. It writes what
:func:`orders.state.cancel` writes for a cancelled order: status
CANCELLED, ``cancelled_at``, a ``rejection_reason`` and an
``order_cancelled`` event.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from ..domain.models import OrderStatus

_OPEN = (OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value)


def cancel_open_orders_for_symbol(
    conn: sqlite3.Connection,
    account_id: str,
    symbol: str,
    reason: str,
    now_iso: str,
    emit: Callable[..., None],
    *,
    event_reason: str,
) -> list[str]:
    """Cancel ``account_id``'s open orders on ``symbol``. Returns their ids.

    Open means PENDING or PARTIALLY_FILLED, whatever the order type or
    time in force: market, limit and stop orders, AMO and GTT orders,
    bracket parents and their exit legs (dormant legs of an unfilled
    parent and live legs of a filled one alike). Each cancelled order
    gets status CANCELLED, ``cancelled_at = now_iso`` and
    ``rejection_reason = reason``, and one ``order_cancelled`` event
    through ``emit(conn, event_type=..., order_id=..., payload=...)``
    (payload: ``reason=event_reason``, ``detail=reason``, ``symbol`` and,
    for a bracket leg, ``parent``). Parents are cancelled before
    children. What a partially filled order already filled (filled
    quantity, average price, fees, trades, the position) is untouched.

    Runs in the caller's write transaction; other accounts' orders and
    other symbols are never touched.
    """
    rows = conn.execute(
        "SELECT id, parent_order_id FROM orders "
        "WHERE account_id = ? AND symbol = ? AND status IN (?, ?) "
        "ORDER BY parent_order_id IS NOT NULL, created_at, id",
        (account_id, symbol, *_OPEN),
    ).fetchall()
    cancelled: list[str] = []
    for order_id, parent in (tuple(r) for r in rows):
        cur = conn.execute(
            "UPDATE orders SET status = ?, cancelled_at = ?, "
            "rejection_reason = ? "
            "WHERE id = ? AND account_id = ? AND status IN (?, ?)",
            (OrderStatus.CANCELLED.value, now_iso, reason, order_id,
             account_id, *_OPEN),
        )
        if cur.rowcount != 1:
            continue
        payload: dict = {"reason": event_reason, "detail": reason,
                         "symbol": symbol}
        if parent is not None:
            payload["parent"] = parent
        emit(conn, event_type="order_cancelled", order_id=order_id,
             payload=payload)
        cancelled.append(order_id)
    return cancelled


__all__ = ["cancel_open_orders_for_symbol"]
