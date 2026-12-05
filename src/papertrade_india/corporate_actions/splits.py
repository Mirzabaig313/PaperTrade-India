"""Stock split corporate action.

A split adjusts the holding so the total cost basis is preserved:
``new_qty = old_qty * num/den`` and ``new_avg = old_avg * den/num``.
The exchange mechanics are recorded for audit by
:func:`store.record_split`; this module owns the position adjustment.
"""

from __future__ import annotations

import logging
from fractions import Fraction
from typing import TYPE_CHECKING

from ..infrastructure.symbols import normalize_symbol
from . import store as _store

if TYPE_CHECKING:  # pragma: no cover
    from .._context import BrokerContext

logger = logging.getLogger(__name__)


def apply(
    ctx: BrokerContext,
    symbol: str,
    ratio_num: int,
    ratio_den: int = 1,
    ex_date: str | None = None,
    notes: str | None = None,
) -> str:
    """Apply a stock split / bonus issue to the broker's holding.

    Parameters
    ----------
    ctx:
        Shared broker context.
    symbol:
        The split symbol.
    ratio_num, ratio_den:
        New shares per old. A 2:1 split is ``ratio_num=2``, ``ratio_den=1``
        (qty doubles, avg_cost halves). A 1:5 reverse split is
        ``ratio_num=1, ratio_den=5``.
    ex_date:
        ISO date string. Defaults to today (per the broker's clock).
    notes:
        Optional free-text annotation stored on the action row.

    ``symbol`` is normalized (stripped, upper-cased) before use, so
    it matches the position orders created.

    When the account holds the symbol, the same transaction also scales
    its pending T+1 delivery buys by the ratio (the undelivered shares
    are still undelivered, just more or fewer of them) and writes a
    ``corporate_action`` event recording the old and new quantity and
    ``last_trade_rowid``, the account's highest trade rowid at that
    moment, which tells the intraday replay which trades came before
    the split even when they share its timestamp.

    Resting orders: as on the exchange, the account's unexecuted orders
    in the symbol are cancelled when the split takes effect, in the same
    transaction and whether or not the account holds it, because their
    quantities and limit, stop and target prices are wrong by the split
    factor. Every open (PENDING or PARTIALLY_FILLED) order of any type
    is cancelled, AMO and GTT orders and bracket parents and legs
    included, with ``rejection_reason`` "cancelled by N:D split" and an
    ``order_cancelled`` event each (see
    :func:`store.cancel_resting_orders`). A partially filled order keeps
    what it filled. A bracket whose entry already filled loses its open
    exit legs too, so that position is then UNPROTECTED: place new stop
    and target orders at post-split prices. The symbol's in-memory
    order-book queue is emptied after the commit.

    Returns the action id. Idempotency is *not* enforced — calling twice
    applies the split twice. Wrap in your own dedup if needed.
    """
    symbol = normalize_symbol(symbol)
    if ratio_num <= 0 or ratio_den <= 0:
        raise ValueError("ratio components must be positive integers")
    ratio = Fraction(ratio_num, ratio_den)
    ex_date = ex_date or ctx.clock.now().date().isoformat()
    now = ctx.now_iso()

    with ctx.persistence.transaction() as conn:
        action_id = _store.record_split(
            conn,
            symbol=symbol,
            exchange=ctx.default_exchange.value,
            ratio=ratio,
            ex_date=ex_date,
            applied_at_iso=now,
            notes=notes,
        )
        cancelled = _store.cancel_resting_orders(
            ctx, conn, symbol, f"cancelled by {ratio_num}:{ratio_den} split",
        )
        existing = conn.execute(
            "SELECT qty, avg_cost FROM positions "
            "WHERE account_id = ? AND symbol = ?",
            (ctx.account_id, symbol),
        ).fetchone()
        if existing is not None:
            old_qty = existing["qty"]
            old_avg = existing["avg_cost"]
            new_qty = old_qty * (ratio_num / ratio_den)
            new_avg = old_avg * (ratio_den / ratio_num)
            conn.execute(
                "UPDATE positions SET qty = ?, avg_cost = ? "
                "WHERE account_id = ? AND symbol = ?",
                (new_qty, new_avg, ctx.account_id, symbol),
            )
            ctx.settlement.rescale_pending_buys(
                conn, account_id=ctx.account_id, symbol=symbol,
                factor=ratio_num / ratio_den,
            )
            payload = {
                "type": "split",
                "symbol": symbol,
                "ratio_num": ratio_num,
                "ratio_den": ratio_den,
                "ex_date": ex_date,
                "old_qty": old_qty,
                "new_qty": new_qty,
                "last_trade_rowid": _store.last_trade_rowid(
                    conn, ctx.account_id,
                ),
            }
            if cancelled:
                payload["cancelled_order_ids"] = cancelled
            ctx.emit(conn, event_type="corporate_action", payload=payload)

    if cancelled:
        ctx.book_sim.clear_queue(symbol)
    ctx.drain_pending_events()
    if existing is None:
        logger.info(
            "SPLIT %s %d:%d recorded; no holding to adjust (%d open "
            "order(s) cancelled)", symbol, ratio_num, ratio_den,
            len(cancelled),
        )
        return action_id
    logger.info(
        "SPLIT %s %d:%d applied to %s: %g → %g shares (avg ₹%.4f → ₹%.4f)",
        symbol, ratio_num, ratio_den, ctx.account_id,
        old_qty, new_qty, old_avg, new_avg,
    )
    return action_id


__all__ = ["apply"]
